#!/usr/bin/env bash
#
# entrypoint.local.sh — runs PostgreSQL and Django in this one container,
# for docker-compose.local.yml. Not used by the production Dockerfile/
# docker-compose.yml, which run Postgres in its own separate container.
set -Eeuo pipefail

PGDATA_PARENT=/var/lib/postgresql/data
PGDATA="${PGDATA_PARENT}/pgdata"
STATE_DIR=/app/state
MEDIA_DIR=/app/media

# Fresh named volumes mount as root:root — fix ownership before anything
# else touches them. postgres refuses outright to run as root, which is why
# this image (unlike the production one) doesn't drop to a non-root USER
# before ENTRYPOINT: something has to start as root to fix this up.
mkdir -p "${PGDATA_PARENT}" "${STATE_DIR}" "${MEDIA_DIR}"
chown -R postgres:postgres "${PGDATA_PARENT}"
chown -R quickresume:quickresume "${STATE_DIR}" "${MEDIA_DIR}"

# First run only: PG_VERSION is the canonical "is this dir initialized"
# marker (same check the official postgres image uses). Data lives one
# level under the volume mount point so a filesystem's own lost+found at
# the volume root is never mistaken for pre-existing data.
if [ ! -f "${PGDATA}/PG_VERSION" ]; then
    echo "==> First run: initializing PostgreSQL data directory"
    PWFILE="$(mktemp)"
    printf '%s' "${PGPASSWORD}" > "${PWFILE}"
    chown postgres:postgres "${PWFILE}"
    chmod 600 "${PWFILE}"
    su -s /bin/bash postgres -c \
        "initdb -D ${PGDATA} -U ${PGUSER} --pwfile=${PWFILE} --encoding=UTF8 --locale=C.UTF-8 --auth-host=scram-sha-256 --auth-local=trust"
    rm -f "${PWFILE}"
fi

su -s /bin/bash postgres -c "exec postgres -D ${PGDATA} -h 127.0.0.1 -p ${PGPORT}" &
PG_PID=$!

DJANGO_PID=""
WATCHDOG_PID=""
shutdown() {
    # Defaults to a clean exit (0) — used both as the TERM/INT trap handler
    # (called with no args) and explicitly below with a code, e.g. on a
    # startup failure that should still be reported as a failed container.
    local code="${1:-0}"
    echo "==> Shutting down"
    # Signal by process name/cmdline, not by the PID `$!` captured above.
    # `su -c "exec ..."` backgrounds `su` itself — Debian's su commonly
    # forks a child for PAM session handling before that child execs into
    # postgres/python, so the PID we captured may be su's, not the real
    # server's, and plain su isn't guaranteed to forward SIGTERM to it.
    # pkill finds the actual process regardless of that wrapping. `-o`
    # targets only the oldest match for postgres, so this signals the
    # postmaster itself, not the worker processes it then shuts down on its
    # own (SIGTERM to postgres is its documented "smart shutdown" signal,
    # same as `pg_ctl stop -m smart` — waits for sessions to finish rather
    # than aborting them, which is fine for a single local user). runserver
    # runs with --noreload, so there's exactly one matching process for it,
    # no separate reloader child.
    pkill -TERM -f 'manage.py runserver' 2>/dev/null || true
    pkill -TERM -f 'manage.py recover_workers' 2>/dev/null || true
    pkill -TERM -o -x postgres 2>/dev/null || true
    wait "${WATCHDOG_PID}" 2>/dev/null || true
    wait "${DJANGO_PID}" 2>/dev/null || true
    wait "${PG_PID}" 2>/dev/null || true
    exit "${code}"
}
trap shutdown TERM INT

echo "==> Waiting for PostgreSQL to accept connections"
pg_ready=""
for _ in $(seq 1 30); do
    if su -s /bin/bash postgres -c "pg_isready -h 127.0.0.1 -p ${PGPORT} -d postgres" >/dev/null 2>&1; then
        pg_ready=1
        break
    fi
    sleep 1
done
if [ -z "${pg_ready}" ]; then
    echo "PostgreSQL did not become ready in time." >&2
    shutdown 1
fi

DB_EXISTS="$(su -s /bin/bash postgres -c "psql -h 127.0.0.1 -p ${PGPORT} -U ${PGUSER} -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='${PGDATABASE}'\"" 2>/dev/null || true)"
if [ "${DB_EXISTS}" != "1" ]; then
    echo "==> Creating database ${PGDATABASE}"
    su -s /bin/bash postgres -c "createdb -h 127.0.0.1 -p ${PGPORT} -U ${PGUSER} -O ${PGUSER} ${PGDATABASE}"
fi

# Generated once and persisted on the state_data volume, not regenerated on
# every boot — a fresh SECRET_KEY each restart would silently invalidate
# every session cookie and CSRF token in already-open browser tabs.
if [ -z "${SECRET_KEY:-}" ]; then
    KEY_FILE="${STATE_DIR}/secret_key"
    if [ ! -s "${KEY_FILE}" ]; then
        python3 -c "import secrets; print(secrets.token_urlsafe(50))" > "${KEY_FILE}"
        chmod 600 "${KEY_FILE}"
    fi
    export SECRET_KEY="$(cat "${KEY_FILE}")"
fi

echo "==> Running migrate"
su -s /bin/bash quickresume -c "cd /app && python manage.py migrate --noinput"

echo "==> Starting QuickResume on http://0.0.0.0:8000/ — no login, single local admin user."
su -s /bin/bash quickresume -c "cd /app && exec python manage.py runserver 0.0.0.0:8000 --noreload" &
DJANGO_PID=$!
su -s /bin/bash quickresume -c "cd /app && exec python manage.py recover_workers --watch" &
WATCHDOG_PID=$!

# Any process exiting — crash or otherwise — tears down the other and
# stops the container, propagating whichever exit code it died with, so a
# crash shows up as a visibly stopped/unhealthy container in Docker Desktop
# (and triggers `restart: unless-stopped` in docker-compose.local.yml)
# instead of quietly limping along.
wait -n "${PG_PID}" "${DJANGO_PID}" "${WATCHDOG_PID}" && EXIT_CODE=0 || EXIT_CODE=$?
shutdown "${EXIT_CODE}"
