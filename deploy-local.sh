#!/usr/bin/env bash
#
# deploy-local.sh — run QuickResume on this machine only, in Docker.
#
# What this does:
#   1. Builds and starts the single-container local image
#      (docker-compose.local.yml + docker/local.Dockerfile), which bundles
#      PostgreSQL and Django together — no separate services to wire up
#   2. Waits for it to respond, then prints the URL
#
# No accounts to create — every request auto-authenticates as a single local
# admin user (see resume/middleware.py, settings.LOCAL_MODE). Never point
# this at anything but localhost; LOCAL_MODE is an intentional login bypass.
#
# Requires Docker (with the `docker compose` v2 plugin) already installed and
# running. This script won't install it for you — that needs sudo, and this
# script deliberately doesn't ask for it. Get Docker from
# https://docs.docker.com/get-docker/ if you don't have it.
#
# On Mac or Windows and don't have Docker yet? Use deploy-local-mac.command
# or deploy-local-windows.bat instead — those install Docker Desktop for you
# first, then run this same single-container setup.
#
# Run as your normal user — do NOT use sudo.
# Safe to re-run any time; your data persists in Docker volumes across runs.

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${APP_DIR}"

if [[ ${EUID} -eq 0 ]]; then
  echo "Run this as your normal user, not root/sudo — it only touches this checkout." >&2
  exit 1
fi

if [[ ! -f "${APP_DIR}/docker-compose.local.yml" ]]; then
  echo "docker-compose.local.yml not found in ${APP_DIR} — run this script from the repo root." >&2
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "Docker is required but not installed." >&2
  echo "Install it from https://docs.docker.com/get-docker/, then re-run this script." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Docker Compose v2 (the 'docker compose' command) is required. Update Docker, then re-run." >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "Docker is installed but not usable right now — is it running, and is your user in the" >&2
  echo "'docker' group? Fix that, then re-run this script." >&2
  exit 1
fi

echo "==> Building and starting QuickResume (first run downloads and builds an image, a few minutes)"
docker compose -f docker-compose.local.yml up -d --build

echo "==> Waiting for QuickResume to respond"
READY=""
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/ >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 2
done

if [[ -z "${READY}" ]]; then
  echo "QuickResume didn't come up in time. Check the logs:" >&2
  echo "  docker compose -f docker-compose.local.yml logs -f" >&2
  exit 1
fi

command -v xdg-open >/dev/null 2>&1 && xdg-open "http://localhost:8000" >/dev/null 2>&1 || true

echo ""
echo "== QuickResume is running at http://localhost:8000 =="
echo "No login — every request is auto-authenticated as a single local admin user."
echo "Add your OpenRouter API key from the app's Settings page to enable AI tailoring."
echo ""
echo "It's running in the background as the 'quickresume-local' Docker Compose project."
echo "Stop it with:   docker compose -f docker-compose.local.yml stop"
echo "Remove it with: docker compose -f docker-compose.local.yml down"
echo "Re-run this script any time; it's safe to repeat."
