#!/bin/bash
# Push the token-manager scripts + accounts.json to the remote LXC container
# where the app runs. Target comes from $1 or secrets/sync_target, in rsync
# form: user@host:/remote/path/gmail_token_manager
#
#   echo 'user@container:/opt/gmail_token_manager' > secrets/sync_target
#   ./sync_secrets.sh
#
# reauthorize.py runs this automatically after every successful re-auth when
# secrets/sync_target exists.
set -euo pipefail
cd "$(dirname "$0")"

TARGET="${1:-$(cat secrets/sync_target 2>/dev/null || true)}"
if [ -z "$TARGET" ]; then
    echo "usage: ./sync_secrets.sh user@host:/remote/path/gmail_token_manager" >&2
    echo "(or write that target into secrets/sync_target)" >&2
    exit 1
fi

rsync -a token_store.py refresh_access_token.py check_token_expiry.py "$TARGET/"
rsync -aR --chmod=D700,F600 secrets/accounts.json "$TARGET/"
echo "synced accounts.json + scripts to $TARGET"
