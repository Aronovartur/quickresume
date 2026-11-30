"""Shared storage helpers for Gmail OAuth token management.

Secrets live in gmail_token_manager/secrets/ (gitignored, chmod 600).
accounts.json shape:
{
  "you@gmail.com": {
    "client_id": "...",
    "client_secret": "...",
    "refresh_token": "...",
    "issued_at": "2026-09-11T14:00:00+00:00"
  },
  ...
}
"""
import json
import os
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SECRETS_DIR = BASE_DIR / "secrets"
LOG_DIR = BASE_DIR / "logs"
ACCOUNTS_FILE = SECRETS_DIR / "accounts.json"
ACCESS_CACHE_FILE = SECRETS_DIR / "access_tokens.json"

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"

# Loopback port used by reauthorize.py to capture the OAuth callback.
# Desktop-type OAuth clients accept any localhost port, so this needs no
# registration in the Google Cloud console.
CALLBACK_PORT = 8931
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/"

# Google hard limit for refresh tokens issued by apps in "Testing" status.
REFRESH_TOKEN_LIFETIME_DAYS = 7
WARN_WITHIN_DAYS = 2


def _ensure_dirs():
    for d in (SECRETS_DIR, LOG_DIR):
        d.mkdir(mode=0o700, exist_ok=True)


def _read_json(path):
    if not path.exists():
        return {}
    with open(path) as f:
        return json.load(f)


def _write_json(path, data):
    _ensure_dirs()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_accounts():
    return _read_json(ACCOUNTS_FILE)


def save_accounts(accounts):
    _write_json(ACCOUNTS_FILE, accounts)


def upsert_account(email, client_id, client_secret, refresh_token):
    """Store (or replace) an account's refresh token and reset issued_at."""
    accounts = load_accounts()
    accounts[email] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "issued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_accounts(accounts)


def load_access_cache():
    return _read_json(ACCESS_CACHE_FILE)


def save_access_cache(cache):
    _write_json(ACCESS_CACHE_FILE, cache)


def expiry_info(account):
    """Return (expires_at: datetime, days_remaining: float) for a stored account."""
    issued_at = datetime.fromisoformat(account["issued_at"])
    expires_at = issued_at + timedelta(days=REFRESH_TOKEN_LIFETIME_DAYS)
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds() / 86400
    return expires_at, remaining


def build_consent_url(email, client_id):
    """Direct OAuth consent URL, pre-filled for one account.

    prompt=consent + access_type=offline forces Google to issue a NEW refresh
    token. login_hint preselects the right Google account. The redirect only
    completes if reauthorize.py is listening on CALLBACK_PORT.
    """
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "login_hint": email,
    }
    return AUTH_URI + "?" + urllib.parse.urlencode(params)
