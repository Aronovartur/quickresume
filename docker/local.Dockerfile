FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# PostgreSQL 17 via the official PGDG apt repo — Debian's own default
# `postgresql` package lags behind (bookworm ships 15), and this keeps the
# major version aligned with production's postgres:17-alpine. procps
# provides pkill, which entrypoint.local.sh uses for shutdown — python-slim
# doesn't include it by default.
#
# libpango/libpangoft2 are also installed here — they pull in HarfBuzz,
# Fontconfig, and GObject as apt dependencies, the full set WeasyPrint
# dlopen()s at import time for PDF generation.
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates gnupg lsb-release postgresql-common procps \
        libpango-1.0-0 libpangoft2-1.0-0 \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-17 \
    && apt-get purge -y --auto-remove curl gnupg lsb-release \
    && rm -rf /var/lib/apt/lists/*
ENV PATH="/usr/lib/postgresql/17/bin:${PATH}"

RUN addgroup --system quickresume \
    && adduser --system --ingroup quickresume --home /app quickresume

# requirements-transcription.txt is the local speech-to-text engine used by the
# Interviews feature (faster-whisper). The model itself downloads on first use.
COPY requirements.txt requirements-transcription.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt -r requirements-transcription.txt

COPY . .
RUN chmod +x /app/docker/entrypoint.local.sh \
    && mkdir -p /app/media/resumes /app/media/cover_letters /app/state \
    && chown -R quickresume:quickresume /app

# Local mode — single container, no accounts, no nginx. See
# resume/middleware.py (LOCAL_MODE) and docker/entrypoint.local.sh.
# PGPASSWORD is fixed and non-secret on purpose: Postgres here is reachable
# only via loopback inside this one container — docker-compose.local.yml
# never publishes 5432 to the host — so there's nothing to protect it from.
ENV LOCAL_MODE=True \
    DEBUG=True \
    ALLOWED_HOSTS=localhost,127.0.0.1 \
    PGHOST=127.0.0.1 \
    PGPORT=5432 \
    PGDATABASE=quickresume \
    PGUSER=quickresume \
    PGPASSWORD=quickresume-local

EXPOSE 8000

# Stays root — the entrypoint needs root briefly to chown fresh volumes and
# to start postgres as the `postgres` system user, then drops to
# `quickresume` for Django itself. (Unlike the production Dockerfile, which
# sets USER quickresume here directly — there, postgres runs in its own
# separate container and never needs this image to touch it.)
ENTRYPOINT ["/app/docker/entrypoint.local.sh"]
