#!/usr/bin/env bash
#
# deploy-local-mac.command — double-click this file in Finder to run
# QuickResume on your Mac. No Python, no PostgreSQL, no accounts.
#
# What this does, in order, skipping any step that's already done:
#   1. Installs Homebrew if you don't have it
#   2. Installs a Docker runtime if you don't have one — Docker Desktop on
#      macOS Sonoma (14)+, or Colima (a lighter, GUI-less Docker runtime
#      with no OS-version floor) on anything older, since Docker Desktop's
#      Homebrew cask now refuses to install below Sonoma
#   3. Starts it and waits for it to be ready
#   4. Builds and starts the single-container local image (docker-compose.local.yml)
#   5. Opens http://localhost:8000 in your browser
#
# Safe to re-run any time — every step is skipped if already satisfied, and
# your data (Postgres included) persists in Docker volumes across runs.
#
# Do NOT use sudo to run this.

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${APP_DIR}"

if [[ ${EUID} -eq 0 ]]; then
  echo "Run this as your normal user, not root/sudo." >&2
  exit 1
fi

if [[ ! -f "${APP_DIR}/docker-compose.local.yml" ]]; then
  echo "docker-compose.local.yml not found next to this script — did you move it out of the repo?" >&2
  exit 1
fi

echo "== QuickResume local setup =="
echo ""

if ! xcode-select -p >/dev/null 2>&1; then
  echo "==> Installing Xcode Command Line Tools (needed by Homebrew) — a system dialog will pop up"
  xcode-select --install
  echo "    Finish that install, then re-run this script."
  read -n 1 -s -r -p "Press any key to close this window..."
  exit 1
fi

if ! command -v brew >/dev/null 2>&1; then
  echo "==> Installing Homebrew (you may be asked for your password)"
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  if [[ -x /opt/homebrew/bin/brew ]]; then
    eval "$(/opt/homebrew/bin/brew shellenv)"
  elif [[ -x /usr/local/bin/brew ]]; then
    eval "$(/usr/local/bin/brew shellenv)"
  fi
else
  echo "==> Homebrew already installed"
fi

# Docker Desktop's Homebrew cask depends_on macOS >= Sonoma (14). Older
# Macs (e.g. a 2019 MacBook Pro still on Ventura or earlier) fail that
# install with "docker: Unsatisfied dependencies" — Colima sidesteps it
# entirely: it's just a Lima VM + the docker CLI, no GUI app, no OS floor.
MACOS_MAJOR="$(sw_vers -productVersion | cut -d. -f1)"
USE_COLIMA=0
if [[ "${MACOS_MAJOR}" -lt 14 ]]; then
  USE_COLIMA=1
fi

if [[ "${USE_COLIMA}" -eq 1 ]]; then
  echo "==> macOS ${MACOS_MAJOR} detected — Docker Desktop needs macOS 14 (Sonoma) or newer, using Colima instead"
  if ! command -v colima >/dev/null 2>&1 || ! command -v docker >/dev/null 2>&1; then
    echo "==> Installing Colima + the Docker CLI via Homebrew"
    brew install colima docker docker-compose
  else
    echo "==> Colima already installed"
  fi
  # `docker compose` (the subcommand this script uses below) only exists if
  # the docker-compose binary is registered as a CLI plugin — Homebrew's
  # formula installs the binary but doesn't do this wiring itself.
  mkdir -p ~/.docker/cli-plugins
  DOCKER_COMPOSE_BIN="$(brew --prefix)/opt/docker-compose/bin/docker-compose"
  if [[ -x "${DOCKER_COMPOSE_BIN}" && ! -e ~/.docker/cli-plugins/docker-compose ]]; then
    ln -s "${DOCKER_COMPOSE_BIN}" ~/.docker/cli-plugins/docker-compose
  fi
else
  if ! command -v docker >/dev/null 2>&1; then
    echo "==> Installing Docker Desktop via Homebrew"
    brew install --cask docker
  else
    echo "==> Docker already installed"
  fi
fi

echo "==> Making sure Docker is running"
if ! docker info >/dev/null 2>&1; then
  if [[ "${USE_COLIMA}" -eq 1 ]]; then
    echo "    Starting Colima (first start downloads a small Linux VM image, a couple of minutes)..."
    colima start
  else
    open -a Docker
    echo "    Waiting for Docker to start (first launch may ask you to accept its license and grant permissions)..."
    for _ in $(seq 1 90); do
      if docker info >/dev/null 2>&1; then
        break
      fi
      sleep 2
    done
  fi
  if ! docker info >/dev/null 2>&1; then
    echo "" >&2
    if [[ "${USE_COLIMA}" -eq 1 ]]; then
      echo "Colima hasn't finished starting yet. Re-run this script, or run 'colima start' yourself first." >&2
    else
      echo "Docker Desktop hasn't finished starting yet." >&2
      echo "Finish any setup dialog it opened, wait for the whale icon in the menu bar to settle, then re-run this script." >&2
    fi
    read -n 1 -s -r -p "Press any key to close this window..."
    exit 1
  fi
fi
echo "    Docker is ready"

echo "==> Building and starting QuickResume (first run downloads and builds an image, a few minutes)"
docker compose -f docker-compose.local.yml up -d --build

echo "==> Waiting for QuickResume to respond"
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/ >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

open "http://localhost:8000" 2>/dev/null || true

echo ""
echo "== QuickResume is running at http://localhost:8000 =="
echo "No login — every request is auto-authenticated as a single local admin user."
echo "Add your OpenRouter API key from the app's Settings page to enable AI tailoring."
echo ""
if [[ "${USE_COLIMA}" -eq 1 ]]; then
  echo "It's now running in the background as Docker Compose project 'quickresume-local'."
  echo "Stop it with: docker compose -f docker-compose.local.yml down"
  echo "(Colima itself keeps running in the background — 'colima stop' shuts down the VM entirely.)"
else
  echo "It's now running in the background under Docker Desktop's 'quickresume-local'"
  echo "project — start/stop/remove it from there any time, or re-run this script."
fi
echo ""
read -n 1 -s -r -p "Press any key to close this window..."
