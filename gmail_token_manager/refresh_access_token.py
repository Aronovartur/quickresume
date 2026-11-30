#!/usr/bin/env python3
"""Get a fresh Gmail access token from a stored refresh token. No human needed.

CLI:
    python refresh_access_token.py you@gmail.com   # print an access token
    python refresh_access_token.py --all           # refresh every account

Library (use this in your Gmail-checking code):
    from gmail_token_manager.refresh_access_token import get_access_token
    token = get_access_token("you@gmail.com")

Tokens are cached in secrets/access_tokens.json and only re-fetched when
within MIN_VALIDITY_SECONDS of expiry, so calling this before every Gmail API
request is cheap.
"""
import argparse
import sys
from datetime import datetime, timezone

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

import token_store as ts

MIN_VALIDITY_SECONDS = 300


class TokenRefreshFailed(Exception):
    pass


def get_access_token(email, force=False):
    """Return a valid access token for `email`, refreshing if needed."""
    accounts = ts.load_accounts()
    if email not in accounts:
        raise TokenRefreshFailed(
            f"No stored credentials for {email}. Run: python reauthorize.py {email}"
        )
    account = accounts[email]

    cache = ts.load_access_cache()
    cached = cache.get(email)
    now = datetime.now(timezone.utc)
    if cached and not force:
        expires_at = datetime.fromisoformat(cached["expires_at"])
        if (expires_at - now).total_seconds() > MIN_VALIDITY_SECONDS:
            return cached["access_token"]

    creds = Credentials(
        token=None,
        refresh_token=account["refresh_token"],
        token_uri=ts.TOKEN_URI,
        client_id=account["client_id"],
        client_secret=account["client_secret"],
        scopes=ts.SCOPES,
    )
    try:
        creds.refresh(Request())
    except RefreshError as e:
        raise TokenRefreshFailed(
            f"Refresh failed for {email} (token likely expired/revoked — "
            f"testing-mode tokens die 7 days after issuance). "
            f"Re-authorize with: python reauthorize.py {email}\nDetails: {e}"
        ) from e

    expiry = creds.expiry
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    cache[email] = {
        "access_token": creds.token,
        "expires_at": expiry.isoformat(timespec="seconds"),
    }
    ts.save_access_cache(cache)
    return creds.token


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("email", nargs="?", help="Gmail address to refresh")
    p.add_argument("--all", action="store_true", help="refresh every stored account")
    p.add_argument("--force", action="store_true", help="ignore the cache")
    args = p.parse_args()

    emails = list(ts.load_accounts()) if args.all else ([args.email] if args.email else [])
    if not emails:
        p.error("give an email or --all")

    failures = 0
    for email in emails:
        try:
            token = get_access_token(email, force=args.force)
            if args.all:
                print(f"{email}: OK (token ends ...{token[-6:]})")
            else:
                print(token)
        except TokenRefreshFailed as e:
            failures += 1
            print(f"{email}: FAILED — {e}", file=sys.stderr)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
