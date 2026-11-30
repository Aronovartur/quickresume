#!/usr/bin/env python3
"""(Re-)authorize a Gmail account: run the consent flow, capture the OAuth
callback on localhost, exchange the code for a refresh token, and store it
with a fresh issued_at.

Existing account (client creds already stored):
    python reauthorize.py you@gmail.com

New account:
    python reauthorize.py you@gmail.com --client-id X --client-secret Y
    (or omit the flags and you'll be prompted; input is hidden)

By default this opens your browser at the consent screen (pre-filled with the
right account) and waits on http://localhost:8931/ for the callback — so the
whole re-auth is: run command, log in, click Allow. Use --no-browser to just
print the URL and wait.
"""
import argparse
import getpass
import subprocess
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

import token_store as ts


def run_flow(email, client_id, client_secret, open_browser=True):
    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": ts.AUTH_URI,
            "token_uri": ts.TOKEN_URI,
            "redirect_uris": [ts.REDIRECT_URI],
        }
    }
    flow = InstalledAppFlow.from_client_config(client_config, scopes=ts.SCOPES)
    # prompt=consent + access_type=offline forces a NEW refresh token even if
    # the account previously granted access; login_hint preselects the account.
    creds = flow.run_local_server(
        host="localhost",
        port=ts.CALLBACK_PORT,
        access_type="offline",
        prompt="consent",
        login_hint=email,
        open_browser=open_browser,
        authorization_prompt_message=(
            "Waiting for OAuth callback on port "
            f"{ts.CALLBACK_PORT}. If no browser opened, visit:\n{{url}}\n"
        ),
        success_message="Done — refresh token captured. You can close this tab.",
    )
    if not creds.refresh_token:
        sys.exit(
            "Google returned no refresh token (unexpected with prompt=consent). "
            "Try again."
        )
    ts.upsert_account(email, client_id, client_secret, creds.refresh_token)
    _, days = ts.expiry_info(ts.load_accounts()[email])
    print(f"Stored new refresh token for {email}; expires in {days:.1f} days.")
    push_to_container()


def push_to_container():
    """If secrets/sync_target exists, push the updated token file to the
    remote container so the app there picks it up immediately."""
    if not (ts.SECRETS_DIR / "sync_target").exists():
        return
    result = subprocess.run([str(ts.BASE_DIR / "sync_secrets.sh")])
    if result.returncode != 0:
        print(
            "WARNING: push to container failed — the container still has the "
            "OLD refresh token. Fix connectivity and run ./sync_secrets.sh",
            file=sys.stderr,
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("email", help="Gmail address to authorize")
    p.add_argument("--client-id")
    p.add_argument("--client-secret")
    p.add_argument("--no-browser", action="store_true",
                   help="print the consent URL instead of opening a browser")
    args = p.parse_args()

    account = ts.load_accounts().get(args.email, {})
    client_id = args.client_id or account.get("client_id")
    client_secret = args.client_secret or account.get("client_secret")
    if not client_id:
        client_id = input(f"OAuth client_id for {args.email}: ").strip()
    if not client_secret:
        client_secret = getpass.getpass(f"OAuth client_secret for {args.email}: ").strip()
    if not client_id or not client_secret:
        p.error("client_id and client_secret are required for a new account")

    run_flow(args.email, client_id, client_secret, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
