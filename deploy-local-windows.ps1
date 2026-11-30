# deploy-local-windows.ps1 — run via deploy-local-windows.bat (double-click
# that instead). Sets up and runs QuickResume on Windows. No Python, no
# PostgreSQL install, no accounts.
#
# What this does, in order, skipping any step that's already done:
#   1. Installs Docker Desktop via winget if you don't have it
#   2. Starts Docker Desktop and waits for it to be ready
#   3. Builds and starts the single-container local image (docker-compose.local.yml)
#   4. Opens http://localhost:8000 in your browser
#
# Safe to re-run any time — every step is skipped if already satisfied, and
# your data (Postgres included) persists in Docker volumes across runs.

$ErrorActionPreference = "Stop"

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

if (-not (Test-Path (Join-Path $AppDir "docker-compose.local.yml"))) {
    Write-Host "docker-compose.local.yml not found next to this script - did you move it out of the repo?" -ForegroundColor Red
    exit 1
}

Write-Host "== QuickResume local setup =="
Write-Host ""

$dockerInstalled = Get-Command docker -ErrorAction SilentlyContinue
if (-not $dockerInstalled) {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if (-not $winget) {
        Write-Host "Docker isn't installed, and winget isn't available to install it automatically." -ForegroundColor Red
        Write-Host "Install Docker Desktop yourself from https://www.docker.com/products/docker-desktop/, then re-run this script."
        exit 1
    }
    Write-Host "==> Installing Docker Desktop via winget (this can take a few minutes)"
    winget install -e --id Docker.DockerDesktop --accept-package-agreements --accept-source-agreements
    Write-Host "==> Docker Desktop installed. Windows may require a restart to finish enabling WSL2/virtualization."
    Write-Host "    If Docker doesn't start below, restart your PC and re-run this script."
} else {
    Write-Host "==> Docker already installed"
}

function Test-DockerReady {
    docker info *> $null
    return $LASTEXITCODE -eq 0
}

Write-Host "==> Making sure Docker Desktop is running"
if (-not (Test-DockerReady)) {
    $dockerExe = "$Env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerExe) {
        Start-Process $dockerExe
    }
    Write-Host "    Waiting for Docker to start (first launch may ask you to accept its license and grant permissions)..."
    $ready = $false
    for ($i = 0; $i -lt 90; $i++) {
        if (Test-DockerReady) {
            $ready = $true
            break
        }
        Start-Sleep -Seconds 2
    }
    if (-not $ready) {
        Write-Host ""
        Write-Host "Docker Desktop hasn't finished starting yet." -ForegroundColor Yellow
        Write-Host "Finish any setup dialog it opened, wait for it to say 'Docker Desktop is running', then re-run this script." -ForegroundColor Yellow
        exit 1
    }
}
Write-Host "    Docker is ready"

Write-Host "==> Building and starting QuickResume (first run downloads and builds an image, a few minutes)"
docker compose -f docker-compose.local.yml up -d --build

Write-Host "==> Waiting for QuickResume to respond"
$responding = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/" -UseBasicParsing -TimeoutSec 2
        if ($resp.StatusCode -ge 200) {
            $responding = $true
            break
        }
    } catch {
        # not up yet
    }
    Start-Sleep -Seconds 2
}

Start-Process "http://localhost:8000"

Write-Host ""
Write-Host "== QuickResume is running at http://localhost:8000 =="
Write-Host "No login - every request is auto-authenticated as a single local admin user."
Write-Host "Add your OpenRouter API key from the app's Settings page to enable AI tailoring."
Write-Host ""
Write-Host "It's now running in the background under Docker Desktop's 'quickresume-local'"
Write-Host "project - start/stop/remove it from there any time, or re-run this script."
