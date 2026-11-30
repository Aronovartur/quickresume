#!/usr/bin/env bash
#
# deploy.sh — QuickResume production deploy for a Proxmox LXC container.
#
# What this does:
#   1. Creates/updates a venv and installs requirements (plus the optional
#      local speech-to-text engine for Interviews, requirements-transcription.txt)
#   2. Installs PostgreSQL if missing and creates a dedicated app role +
#      database (idempotent — safe to re-run on every redeploy)
#   3. Sets up .env with correct permissions (not committed to the repo)
#   4. Runs migrate + collectstatic
#   5. Installs a systemd unit for gunicorn, bound to localhost only
#   6. Installs a cron job that runs manage.py sync_gmail every 3 hours
#   7. Installs a cron job that runs manage.py scrape_gc_jobs nightly, then
#      purges closed+unimported GovJobPosting rows, then backfills the posting
#      text of employer-hosted postings (rate-limited)
#   8. Installs an nginx site config that reverse-proxies to gunicorn
#      and serves static/media directly
#   9. Enables and (re)starts all services
#
# Company enrichment (manage.py enrich_companies_via_brave) is NOT scheduled
# by this script on purpose — it only runs when you trigger it yourself,
# via the in-app "Enrich via Brave" button or the Cron Jobs dashboard.
#
# Assumptions (edit the CONFIG block below if any of these are wrong):
#   - You've already cloned the repo onto this LXC and this script lives
#     at the repo root, next to manage.py
#   - nginx is already installed (apt install nginx)
#   - The LXC is reached from the internet via a Cloudflare Tunnel that's
#     already pointed at 127.0.0.1:80 on this box — this script does not
#     touch cloudflared config
#   - PostgreSQL runs on this same box (this script installs and configures
#     it) — moved off SQLite because its single-writer lock started
#     producing real "database is locked" errors under concurrent use
#
# Run as root or with sudo: sudo ./deploy.sh
# Add --quiet (or -q) to suppress normal step output and only print something
# if the deploy actually fails.

set -euo pipefail

print_usage() {
    echo "Usage: ./deploy.sh [--native|--docker|--local] [--quiet|-q]"
    echo "  --native  Install PostgreSQL, gunicorn, systemd, and nginx on the host (sudo)"
    echo "  --docker  Deploy PostgreSQL, Django, and nginx with Docker Compose (sudo)"
    echo "  --local   Single Docker container, localhost only, no accounts, no domain — no sudo"
    echo "  --quiet, -q"
    echo "            Print nothing on success — only on failure, with the full log."
    echo "            Implies non-interactive: skips the .env confirmation prompt, and"
    echo "            creates a superuser from DJANGO_SUPERUSER_* env vars if set, or"
    echo "            skips that step entirely if not."
}

# Explicit flags make the script automation-friendly; an interactive run with
# none of them offers the same choice to a person deploying for the first
# time. Parsed as a loop (not a single case on $1) so --quiet can be combined
# with an engine flag in either order, e.g. `--native --quiet` or `-q --local`.
ENGINE=""
QUIET=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --docker|--compose) ENGINE="docker"; shift ;;
        --local)            ENGINE="local"; shift ;;
        --native)           ENGINE="native"; shift ;;
        --quiet|-q)         QUIET=1; shift ;;
        --help|-h)          print_usage; exit 0 ;;
        *)
            echo "Unknown option: $1" >&2
            print_usage >&2
            exit 2
            ;;
    esac
done

case "${ENGINE}" in
    docker)
        exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy-docker.sh"
        ;;
    local)
        exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy-local.sh"
        ;;
    native|"")
        # Quiet implies non-interactive — there's no output to prompt with —
        # so skip the menu even on a tty and fall through to the native deploy.
        if [[ "${ENGINE}" == "" && "${QUIET}" -eq 0 && -t 0 ]]; then
            echo "Choose a deployment method:"
            echo "  1) Native host (systemd + nginx + local PostgreSQL)"
            echo "  2) Docker Compose"
            echo "  3) Local only (single Docker container) — no accounts, no domain, no sudo"
            read -rp "Selection [1]: " DEPLOY_CHOICE
            case "${DEPLOY_CHOICE:-1}" in
                2) exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy-docker.sh" ;;
                3) exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/deploy-local.sh" ;;
            esac
        fi
        ;;
esac

# ============================================================
# CONFIG — edit these before running
# ============================================================
APP_NAME="quickresume"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"   # repo root, auto-detected
APP_USER="quickresume"                                     # dedicated system user to run the app
APP_GROUP="${APP_USER}"
GUNICORN_BIND="127.0.0.1:8000"                              # localhost only — nginx fronts this
DOMAIN="resume.example.com"                                  # <-- CHANGE THIS if your domain differs
MEDIA_ROOT="/var/lib/${APP_NAME}/media"
PYTHON_BIN="python3"
PG_DATABASE="${APP_NAME}"                                   # Postgres role name = database name = APP_NAME
PG_PASSWORD_FILE="/root/.${APP_NAME}_pg_password"           # generated on first run, reused after

# ============================================================
# Quiet mode — buffer every command's output into a log file instead of the
# terminal. On a clean exit the log is just discarded (deleted with nothing
# ever shown); on any failure — set -e triggers this same EXIT trap — the
# whole log is dumped to the *real* stderr (saved on fd 3 before the
# redirect, since fd 2 itself now points at the log) so the failure is still
# fully diagnosable.
# ============================================================
if [[ "${QUIET}" -eq 1 ]]; then
    DEPLOY_LOG="$(mktemp "/tmp/${APP_NAME}-deploy.XXXXXX.log")"
    exec 3>&2
    exec >"${DEPLOY_LOG}" 2>&1
    trap '
        status=$?
        if [[ ${status} -ne 0 ]]; then
            echo "==> deploy.sh failed (exit ${status}). Full output:" >&3
            cat "${DEPLOY_LOG}" >&3
        fi
        rm -f "${DEPLOY_LOG}"
    ' EXIT
fi

# ============================================================
# 0. Sanity checks
# ============================================================
if [[ $EUID -ne 0 ]]; then
  echo "Run this with sudo/root — it creates a system user and writes to /etc." >&2
  exit 1
fi

if [[ ! -f "${APP_DIR}/manage.py" ]]; then
  echo "manage.py not found in ${APP_DIR} — run this script from the repo root." >&2
  exit 1
fi

echo "==> Deploying ${APP_NAME} from ${APP_DIR}"

# ============================================================
# 1. Create dedicated system user (no login, no home shell)
# ============================================================
if ! id -u "${APP_USER}" &>/dev/null; then
  echo "==> Creating system user ${APP_USER}"
  useradd --system --no-create-home --shell /usr/sbin/nologin "${APP_USER}"
fi

# ============================================================
# 2. Persistent storage for media, outside the git checkout
#    (so `git pull` never touches your data)
# ============================================================
mkdir -p "${MEDIA_ROOT}"
chown -R "${APP_USER}:${APP_GROUP}" "${MEDIA_ROOT}"
chmod 750 "${MEDIA_ROOT}"

# ============================================================
# 3. PostgreSQL — install if missing, create a dedicated role + database.
#     Not using the postgres superuser for the app (principle of least
#     privilege). Idempotent: safe to re-run on every redeploy — an
#     existing role/database is left alone, only its password is kept in
#     sync with PG_PASSWORD_FILE in case that file was restored from a
#     backup that predates the role.
# ============================================================
if ! command -v psql &>/dev/null; then
  echo "==> Installing PostgreSQL"
  apt-get update -qq
  apt-get install -y postgresql
fi

# ============================================================
# 3b. System libraries for WeasyPrint (PDF generation) — libpango and
#     libpangoft2 pull in HarfBuzz, Fontconfig, and GObject as apt
#     dependencies, the full set WeasyPrint dlopen()s at import time.
#     Not bundled with the Python package; a bare `pip install` succeeds
#     but PDF generation fails at runtime without these.
# ============================================================
if ! dpkg -s libpango-1.0-0 &>/dev/null; then
  echo "==> Installing WeasyPrint system libraries"
  apt-get update -qq
  apt-get install -y libpango-1.0-0 libpangoft2-1.0-0
fi

if [[ -f "${PG_PASSWORD_FILE}" ]]; then
  PG_APP_PASSWORD="$(cat "${PG_PASSWORD_FILE}")"
else
  echo "==> Generating PostgreSQL password for role ${PG_DATABASE}"
  PG_APP_PASSWORD="$(openssl rand -base64 24 | tr -d '=+/')"
  echo "${PG_APP_PASSWORD}" > "${PG_PASSWORD_FILE}"
  chmod 600 "${PG_PASSWORD_FILE}"
fi

PG_ROLE_EXISTS=$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='${PG_DATABASE}'")
if [[ "${PG_ROLE_EXISTS}" != "1" ]]; then
  echo "==> Creating PostgreSQL role ${PG_DATABASE}"
  sudo -u postgres psql -c "CREATE ROLE ${PG_DATABASE} WITH LOGIN CREATEDB PASSWORD '${PG_APP_PASSWORD}';"
else
  sudo -u postgres psql -c "ALTER ROLE ${PG_DATABASE} WITH PASSWORD '${PG_APP_PASSWORD}';" >/dev/null
fi

PG_DB_EXISTS=$(sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='${PG_DATABASE}'")
if [[ "${PG_DB_EXISTS}" != "1" ]]; then
  echo "==> Creating PostgreSQL database ${PG_DATABASE}"
  sudo -u postgres psql -c "CREATE DATABASE ${PG_DATABASE} OWNER ${PG_DATABASE};"
fi

# ============================================================
# 4. Virtual environment + dependencies
# ============================================================
echo "==> Setting up venv"
if [[ ! -d "${APP_DIR}/venv" ]]; then
  "${PYTHON_BIN}" -m venv "${APP_DIR}/venv"
fi
"${APP_DIR}/venv/bin/pip" install --upgrade pip --quiet
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt" --quiet
# Interview transcription engine (faster-whisper). Optional: without it recordings
# are still captured and wait in the queue, so a failed install must not abort the deploy.
if ! "${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements-transcription.txt" --quiet; then
  echo "WARNING: could not install requirements-transcription.txt; interview recordings will" >&2
  echo "         wait in the queue until it is installed (pip install -r requirements-transcription.txt)." >&2
fi
"${APP_DIR}/venv/bin/pip" install gunicorn --quiet

# ============================================================
# 5. .env — created once, never overwritten by this script.
#    You still have to fill in real values the first time.
# ============================================================
ENV_FILE="${APP_DIR}/.env"
if [[ ! -f "${ENV_FILE}" ]]; then
  echo "==> Creating .env from .env.example — YOU MUST EDIT THIS with real values"
  cp "${APP_DIR}/.env.example" "${ENV_FILE}"
fi

# Force the production-relevant values regardless of what's in .env.example,
# so a stale example file can't silently leave DEBUG on. Auto-generates a
# strong random value for SECRET_KEY the first time, since settings.py now
# refuses to start with DEBUG=False if it's blank.
python3 - "$ENV_FILE" "$MEDIA_ROOT" "$DOMAIN" "$PG_DATABASE" "$PG_APP_PASSWORD" <<'PYEOF'
import secrets, sys, re, pathlib

env_path, media_root, domain, pg_database, pg_password = sys.argv[1:6]
p = pathlib.Path(env_path)
text = p.read_text()

def set_kv(text, key, value):
    pattern = re.compile(rf"^{key}=.*$", re.MULTILINE)
    line = f"{key}={value}"
    if pattern.search(text):
        return pattern.sub(line, text)
    return text.rstrip("\n") + f"\n{line}\n"

def current_value(text, key):
    m = re.search(rf"^{key}=(.*)$", text, re.MULTILINE)
    return m.group(1).strip() if m else ""

text = set_kv(text, "DEBUG", "False")
text = set_kv(text, "MEDIA_ROOT", media_root)
text = set_kv(text, "ALLOWED_HOSTS", domain)
text = set_kv(text, "CSRF_TRUSTED_ORIGINS", f"https://{domain}")
text = set_kv(text, "PGDATABASE", pg_database)
text = set_kv(text, "PGUSER", pg_database)
text = set_kv(text, "PGPASSWORD", pg_password)
text = set_kv(text, "PGHOST", "localhost")
text = set_kv(text, "PGPORT", "5432")

# Placeholder values from .env.example must never reach production — replace
# them (and any blank value) with a freshly generated secret.
placeholders = {"", "your-django-secret-key-here"}
if current_value(text, "SECRET_KEY") in placeholders:
    text = set_kv(text, "SECRET_KEY", secrets.token_urlsafe(50))

p.write_text(text)
PYEOF

chown "${APP_USER}:${APP_GROUP}" "${ENV_FILE}"
chmod 600 "${ENV_FILE}"

echo "    NOTE: SECRET_KEY was auto-generated if blank."
echo "    Open ${ENV_FILE} and confirm OPENROUTER_API_KEY is set, and that"
echo "    ALLOWED_HOSTS / CSRF_TRUSTED_ORIGINS match your real domain."
# Quiet mode has nothing to prompt with, so it trusts .env as-is and moves on
# rather than blocking forever on stdin.
if [[ "${QUIET}" -eq 0 ]]; then
  read -rp "Press Enter once .env is confirmed, or Ctrl+C to stop and edit it now: "
fi

# ============================================================
# 6. Hand ownership of the whole checkout (including the venv
#    just created as root) to the app user BEFORE running
#    anything as that user — sudo -u will fail with a confusing
#    "Permission denied" otherwise.
# ============================================================
echo "==> Setting ownership on ${APP_DIR}"
chown -R "${APP_USER}:${APP_GROUP}" "${APP_DIR}"

# ============================================================
# 7. Django migrate + collectstatic, run as the app user
# ============================================================
echo "==> Running migrate"
sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/manage.py" migrate --noinput

echo "==> Running collectstatic"
sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/manage.py" collectstatic --noinput

# Static files dir — adjust STATIC_ROOT here if your settings.py differs
STATIC_ROOT="${APP_DIR}/staticfiles"

# Every page now requires login (see resume/middleware.py) — make sure at
# least one account exists to log in with. --no-imports is required here:
# without it, `manage.py shell -c` prints a "N objects imported
# automatically" banner to stdout ahead of the real output, which this
# comparison would otherwise treat as part of HAS_SUPERUSER and always
# read as "not True" — prompting to create a superuser on every single
# deploy even when one already exists.
HAS_SUPERUSER=$(sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/manage.py" shell --no-imports -c \
  "from django.contrib.auth import get_user_model; print(get_user_model().objects.filter(is_superuser=True).exists())")
if [[ "${HAS_SUPERUSER}" != "True" ]]; then
  if [[ "${QUIET}" -eq 1 ]]; then
    # createsuperuser is interactive by nature, so quiet mode can only do this
    # non-interactively via Django's own env-var convention. Without those
    # set, skip rather than hang — the deploy itself still succeeds.
    if [[ -n "${DJANGO_SUPERUSER_USERNAME:-}" && -n "${DJANGO_SUPERUSER_PASSWORD:-}" ]]; then
      echo "==> No superuser found — creating one from DJANGO_SUPERUSER_* environment variables"
      sudo -u "${APP_USER}" env \
        DJANGO_SUPERUSER_USERNAME="${DJANGO_SUPERUSER_USERNAME}" \
        DJANGO_SUPERUSER_EMAIL="${DJANGO_SUPERUSER_EMAIL:-}" \
        DJANGO_SUPERUSER_PASSWORD="${DJANGO_SUPERUSER_PASSWORD}" \
        "${APP_DIR}/venv/bin/python" "${APP_DIR}/manage.py" createsuperuser --noinput
    else
      echo "==> No superuser found — skipping interactive creation in quiet mode."
      echo "    Set DJANGO_SUPERUSER_USERNAME/EMAIL/PASSWORD before deploying to have one"
      echo "    created automatically, or run 'manage.py createsuperuser' by hand later."
    fi
  else
    echo "==> No superuser found — create one now to log in to the app"
    sudo -u "${APP_USER}" "${APP_DIR}/venv/bin/python" "${APP_DIR}/manage.py" createsuperuser
  fi
fi

# collectstatic may have created files as the app user; re-assert ownership
# in case any step above touched something as root.
chown -R "${APP_USER}:${APP_GROUP}" "${APP_DIR}"

# ============================================================
# 8. systemd unit for gunicorn
# ============================================================
echo "==> Installing systemd service"
cat > "/etc/systemd/system/${APP_NAME}.service" <<EOF
[Unit]
Description=${APP_NAME} gunicorn daemon
After=network.target

[Service]
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/venv/bin/gunicorn \\
    --workers 3 \\
    --timeout 360 \\
    --bind ${GUNICORN_BIND} \\
    --access-logfile - \\
    --error-logfile - \\
    quickresume.wsgi:application
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# NOTE: this assumes the Django project package is named "quickresume"
# (i.e. quickresume/wsgi.py exists next to manage.py). If your project
# package has a different name, edit the ExecStart line above.

cat > "/etc/systemd/system/${APP_NAME}-workers.service" <<EOF
[Unit]
Description=${APP_NAME} worker recovery watchdog
After=network.target ${APP_NAME}.service

[Service]
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/venv/bin/python manage.py recover_workers --watch
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "${APP_NAME}"
systemctl restart "${APP_NAME}"
systemctl enable "${APP_NAME}-workers"
systemctl restart "${APP_NAME}-workers"

# ============================================================
# 9. Cron job for Gmail application-status sync, every 3 hours.
#    sync_gmail only looks at mail since each connection's last successful
#    sync, so re-running it on a schedule is safe and cheap (see
#    resume/management/commands/sync_gmail.py). Written to /etc/cron.d
#    (not `crontab -e` for APP_USER) so it's root-owned, idempotent to
#    re-run, and visible in one place alongside the rest of this script.
# ============================================================
echo "==> Installing Gmail sync cron job (every 3 hours)"
GMAIL_SYNC_LOG="/var/log/${APP_NAME}-gmail-sync.log"
touch "${GMAIL_SYNC_LOG}"
chown "${APP_USER}:${APP_GROUP}" "${GMAIL_SYNC_LOG}"

cat > "/etc/cron.d/${APP_NAME}-gmail-sync" <<EOF
0 */3 * * * ${APP_USER} ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py sync_gmail >> ${GMAIL_SYNC_LOG} 2>&1
EOF
chmod 644 "/etc/cron.d/${APP_NAME}-gmail-sync"

# ============================================================
# 9b. Cron job for GC Jobs government-postings scrape, nightly, followed by
#     a purge of closed+unimported postings.
#     Only scrape_gc_jobs is scheduled here — scrape_gojobs_on (Ontario) is
#     blocked behind Radware bot protection and stops itself with an
#     explanation rather than run unattended (see govjobs/README.md). Writes
#     go through update_or_create, so re-running this nightly is safe even
#     if a run overlaps a GC Jobs maintenance window and comes back empty.
#
#     purge_stale_postings runs with `&&` right after, deleting rows that
#     are both closed (is_active=False) and never imported
#     (fed_to_quickresume=False). is_active only ever flips to False through
#     scrape_gc_jobs's own expiry sweep, which already refuses to run on an
#     incomplete walk (see govjobs/README.md, "The sweep is deliberately hard
#     to trigger") — so chaining straight after it is safe: an aborted or
#     partial scrape simply leaves is_active untouched, and the purge deletes
#     nothing extra that night. Open postings and imported postings are never
#     deleted, no matter how old.
#
#     backfill_external_descriptions runs last, with `&&`, so it sees the
#     external_url values the scrape just refreshed (some carry session tokens
#     that expire). It fetches at most 40 employer pages per night, 5 per host,
#     8-15s apart per host, and stops talking to a host that challenges or
#     rate-limits it (see govjobs/README.md, "Backfilling employer-hosted
#     postings").
#
#     score_postings runs after that, so postings whose text was just fetched
#     are scored too: it caches each account's keyword-coverage fit for the
#     Government JDs list (free, no model call; see govjobs/README.md, "Fit").
# ============================================================
echo "==> Installing GC Jobs scrape + purge + description backfill cron job (nightly, 5:30am)"
GOVJOBS_SYNC_LOG="/var/log/${APP_NAME}-govjobs-gc-jobs.log"
touch "${GOVJOBS_SYNC_LOG}"
chown "${APP_USER}:${APP_GROUP}" "${GOVJOBS_SYNC_LOG}"

cat > "/etc/cron.d/${APP_NAME}-govjobs-gc-jobs" <<EOF
30 5 * * * ${APP_USER} ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py scrape_gc_jobs >> ${GOVJOBS_SYNC_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py purge_stale_postings >> ${GOVJOBS_SYNC_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py backfill_external_descriptions >> ${GOVJOBS_SYNC_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py score_postings >> ${GOVJOBS_SYNC_LOG} 2>&1
EOF
chmod 644 "/etc/cron.d/${APP_NAME}-govjobs-gc-jobs"

# ============================================================
# 9c. Cron job for the Remotive remote-jobs fetch, twice daily, followed by a
#     purge of closed+unimported postings and a keyword-fit scoring pass.
#     Remotive's terms ask for no more than 4 fetches a day (and block more than
#     2 requests a minute); two a day stays well inside that, and fetch_remote_jobs
#     itself skips a fetch when one succeeded in the last 6 hours. sync_remote_companies
#     then adds any new company to surveillance Companies (free; the paid Brave lookup
#     is manual only). Postings must be
#     shown with a link back to Remotive (see remotejobs/README.md).
# ============================================================
echo "==> Installing Remotive remote-jobs fetch cron job (6:15am and 6:15pm)"
REMOTEJOBS_LOG="/var/log/${APP_NAME}-remotejobs.log"
touch "${REMOTEJOBS_LOG}"
chown "${APP_USER}:${APP_GROUP}" "${REMOTEJOBS_LOG}"

cat > "/etc/cron.d/${APP_NAME}-remotejobs" <<EOF
15 6,18 * * * ${APP_USER} ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py fetch_remote_jobs >> ${REMOTEJOBS_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py sync_remote_companies >> ${REMOTEJOBS_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py purge_stale_remote_jobs >> ${REMOTEJOBS_LOG} 2>&1 && ${APP_DIR}/venv/bin/python ${APP_DIR}/manage.py score_remote_jobs >> ${REMOTEJOBS_LOG} 2>&1
EOF
chmod 644 "/etc/cron.d/${APP_NAME}-remotejobs"

# ============================================================
# 10. nginx site config
# ============================================================
echo "==> Installing nginx config"
cat > "/etc/nginx/sites-available/${APP_NAME}" <<EOF
server {
    listen 80;
    server_name ${DOMAIN};

    client_max_body_size 20M;  # resume/JD uploads — bump if you hit 413s

    location /static/ {
        alias ${STATIC_ROOT}/;
    }

    # No /media/ location on purpose — resume/cover-letter PDFs are personal
    # data and must go through Django's login-protected download views
    # (/resumes/<pk>/download/, /cover-letter/download/), not be served
    # directly off disk by nginx to anyone who guesses/finds a filename.

    location / {
        proxy_pass http://${GUNICORN_BIND};
        # Resume generation chains multiple sequential LLM calls (JD cleanup,
        # keyword extraction, then the main generation call) in one request,
        # whose main OpenRouter response can take up to 300 seconds. Keep this above
        # gunicorn's --timeout above so nginx never cuts the connection first.
        proxy_read_timeout 360s;
        proxy_send_timeout 360s;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        # This box is only reachable via the Cloudflare Tunnel (see header
        # comment above) with "Always Use HTTPS" on at Cloudflare, so every
        # request that reaches nginx originated as HTTPS at the edge even
        # though nginx itself speaks plain HTTP to the tunnel. Django's
        # SECURE_PROXY_SSL_HEADER trusts this to decide the request is secure.
        proxy_set_header X-Forwarded-Proto https;
    }
}
EOF

ln -sf "/etc/nginx/sites-available/${APP_NAME}" "/etc/nginx/sites-enabled/${APP_NAME}"
nginx -t
systemctl reload nginx

# ============================================================
# Done
# ============================================================
echo ""
echo "==> Deploy finished."
echo "    Service:       systemctl status ${APP_NAME}"
echo "    Logs:          journalctl -u ${APP_NAME} -f"
echo "    Gmail sync:    runs every 3 hours via /etc/cron.d/${APP_NAME}-gmail-sync"
echo "                   (log: ${GMAIL_SYNC_LOG})"
echo "    GC Jobs scrape: runs nightly at 5:30am via /etc/cron.d/${APP_NAME}-govjobs-gc-jobs,"
echo "                   followed by purge_stale_postings (deletes closed + unimported rows)"
echo "                   backfill_external_descriptions (rate-limited fetch of employer-hosted postings)"
echo "                   and score_postings (cached fit against your default resume)"
echo "                   (log: ${GOVJOBS_SYNC_LOG})"
echo "    Ontario (gojobs_on) is NOT scheduled — blocked by bot protection, see govjobs/README.md."
echo "    Company enrichment is manual-only — no timer is installed. Trigger it from"
echo "    the in-app \"Enrich via Brave\" button or the Cron Jobs dashboard, or run:"
echo "      cd ${APP_DIR} && sudo -u ${APP_USER} ${APP_DIR}/venv/bin/python manage.py enrich_companies_via_brave"
echo ""
echo "Still manual, on purpose — not safe to script blindly:"
echo "  1. Point your Cloudflare Tunnel at http://127.0.0.1:80 if not already done,"
echo "     and in the Cloudflare dashboard enable 'Always Use HTTPS' for ${DOMAIN}"
echo "     (SSL/TLS app settings) — nginx trusts every request it gets as HTTPS,"
echo "     so this has to actually be true at the edge."
echo "  2. In the Brave extension popup, set QuickResume URL to https://${DOMAIN}"
echo "     and paste in each user's own push token from their Settings page"
echo "     (QuickResume API Key field) — it's still pointing at your dev server"
echo "     with no key otherwise."
echo "  3. API keys entered through the app Settings page are stored in the"
echo "     Postgres database in plaintext and scoped to the account that saved"
echo "     them. Protect database backups accordingly."
echo "  4. First time moving this box from SQLite to Postgres, with real"
echo "     existing data? Do NOT just let this script's own 'migrate' step"
echo "     (above) run against the fresh empty database and then loaddata"
echo "     afterward — migrate's resume.0006_add_owner data migration"
echo "     creates a throwaway 'admin' superuser when it finds none, and by"
echo "     the time you loaddata your real users in, that fake one is stuck"
echo "     in there too (harmless — unusable password, owns nothing — but"
echo "     confusing, and deploy.sh's own superuser check above will have"
echo "     already skipped the createsuperuser prompt because it found it)."
echo "     Instead, BEFORE running this script against a box that has real"
echo "     SQLite data: dump it (on the OLD box, with SQLite still active):"
echo "       manage.py dumpdata --natural-foreign --natural-primary \\"
echo "         -e contenttypes -e auth.permission -e sessions --indent 2 -o backup.json"
echo "     Copy backup.json here, run this script once (creates the Postgres"
echo "     role/db and an empty schema — say n / ctrl-c at the createsuperuser"
echo "     prompt if it appears), then: manage.py loaddata backup.json."
echo "     Postgres role password: cat ${PG_PASSWORD_FILE}"
echo "     Already hit this? The auto-created user always has username 'admin'"
echo "     and an unusable password (Django's unusable-password values always"
echo "     start with '!'), so this only ever touches that one, never a real"
echo "     account: manage.py shell -c \"from django.contrib.auth import"
echo "     get_user_model(); get_user_model().objects.filter(username='admin',"
echo "     password__startswith='!').delete()\""
echo ""
echo "Re-running this script after a git pull is safe — it won't overwrite an"
echo "existing .env, and migrate/collectstatic/systemctl restart are all idempotent."
