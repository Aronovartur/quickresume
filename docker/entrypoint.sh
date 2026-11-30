#!/bin/sh
set -eu

python - <<'PY'
import os
import time
import psycopg

config = {
    'dbname': os.environ.get('PGDATABASE', 'quickresume'),
    'user': os.environ.get('PGUSER', 'quickresume'),
    'password': os.environ.get('PGPASSWORD', ''),
    'host': os.environ.get('PGHOST', 'db'),
    'port': os.environ.get('PGPORT', '5432'),
}
for attempt in range(30):
    try:
        with psycopg.connect(**config):
            break
    except psycopg.OperationalError:
        if attempt == 29:
            raise
        time.sleep(2)
PY

if [ "${RUN_MIGRATIONS:-0}" = "1" ]; then
    python manage.py migrate --noinput
    python manage.py collectstatic --noinput
fi

exec "$@"
