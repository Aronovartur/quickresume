#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${APP_DIR}/.env"
DOMAIN="${QUICKRESUME_DOMAIN:-}"

if [[ ${EUID} -ne 0 ]]; then
    echo "Run with sudo/root: sudo ./deploy.sh --docker" >&2
    exit 1
fi

if [[ -z "${DOMAIN}" && -t 0 ]]; then
    read -rp "Domain for QuickResume (example: resume.example.com): " DOMAIN
fi
if [[ -z "${DOMAIN}" ]]; then
    echo "Set QUICKRESUME_DOMAIN or run interactively and enter your domain." >&2
    exit 1
fi
DOMAIN="${DOMAIN#https://}"
DOMAIN="${DOMAIN#http://}"
DOMAIN="${DOMAIN%%/*}"
if [[ ! "${DOMAIN}" =~ ^[A-Za-z0-9.-]+$ ]]; then
    echo "Invalid domain '${DOMAIN}'. Enter a hostname such as resume.example.com." >&2
    exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "==> Installing Docker Engine and the Compose plugin"
    apt-get update -qq
    apt-get install -y docker.io
    if ! docker compose version >/dev/null 2>&1; then
        apt-get install -y docker-compose-v2 2>/dev/null || apt-get install -y docker-compose-plugin
    fi
fi

systemctl enable --now docker >/dev/null 2>&1 || true

if ! docker compose version >/dev/null 2>&1; then
    echo "Docker Compose v2 is required (the 'docker compose' command)." >&2
    exit 1
fi

if [[ ! -f "${ENV_FILE}" ]]; then
    cp "${APP_DIR}/.env.example" "${ENV_FILE}"
fi

python3 - "${ENV_FILE}" "${DOMAIN}" <<'PY'
import pathlib
import re
import secrets
import sys

path = pathlib.Path(sys.argv[1])
domain = sys.argv[2]
text = path.read_text()

def get(key):
    match = re.search(rf'^{re.escape(key)}=(.*)$', text, re.MULTILINE)
    return match.group(1).strip() if match else ''

def put(key, value):
    global text
    line = f'{key}={value}'
    pattern = rf'^{re.escape(key)}=.*$'
    if re.search(pattern, text, re.MULTILINE):
        text = re.sub(pattern, line, text, flags=re.MULTILINE)
    else:
        text = text.rstrip() + '\n' + line + '\n'

if get('SECRET_KEY') in ('', 'your-django-secret-key-here'):
    put('SECRET_KEY', secrets.token_urlsafe(50))
if get('PGPASSWORD') in ('', 'your-postgres-role-password-here'):
    put('PGPASSWORD', secrets.token_urlsafe(32))
put('DEBUG', 'False')
put('ALLOWED_HOSTS', domain)
put('CSRF_TRUSTED_ORIGINS', f'https://{domain}')
put('PGDATABASE', get('PGDATABASE') or 'quickresume')
put('PGUSER', get('PGUSER') or 'quickresume')
path.write_text(text)
PY

chmod 600 "${ENV_FILE}"
cd "${APP_DIR}"

echo "==> Building and starting QuickResume with Docker Compose"
docker compose up -d --build

echo "==> Waiting for migrations to finish"
HAS_SUPERUSER=""
for _ in $(seq 1 60); do
    if HAS_SUPERUSER="$(docker compose exec -T web python manage.py shell --no-imports -c \
        "from django.contrib.auth import get_user_model; print(get_user_model().objects.filter(is_superuser=True).exists())" 2>/dev/null)"; then
        break
    fi
    sleep 2
done
if [[ -z "${HAS_SUPERUSER}" ]]; then
    echo "The web container did not become ready. Inspect: docker compose logs web" >&2
    exit 1
fi
if [[ "${HAS_SUPERUSER}" != "True" && -t 0 ]]; then
    echo "==> No superuser found — create one now"
    docker compose exec web python manage.py createsuperuser
fi

echo
echo "==> Docker Compose deployment finished"
echo "    Status:       sudo docker compose ps"
echo "    Logs:         sudo docker compose logs -f web nginx"
echo "    Run command:  sudo docker compose exec web python manage.py <command>"
echo "    Stop:         sudo docker compose down"
echo "    Update:       git pull && sudo ./deploy.sh --docker"
echo "    Backup DB:    sudo docker compose exec -T db pg_dump -U \"\$(grep '^PGUSER=' .env | cut -d= -f2-)\" \"\$(grep '^PGDATABASE=' .env | cut -d= -f2-)\" > quickresume.sql"
echo
echo "Point your Cloudflare Tunnel at http://127.0.0.1:80 and use https://${DOMAIN}."
echo "Persistent data is stored in the Compose postgres_data and media_data volumes."
