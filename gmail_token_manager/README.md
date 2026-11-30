# Gmail token manager

Keeps testing-mode OAuth refresh tokens usable for a handful of Gmail
accounts. Google expires testing-mode refresh tokens **7 days after issuance**
(fixed, not extendable), so this tool tracks issuance time, warns before the
cliff, and makes re-auth a one-command affair.

Secrets live in `secrets/` (gitignored, chmod 600). Logs in `logs/`
(gitignored). Run everything with the repo venv: `../venv/bin/python`.

## Scripts

| Script | Purpose |
|---|---|
| `reauthorize.py <email>` | Add a new account or re-auth an existing one. Opens the consent screen pre-filled (`login_hint`), captures the callback on `localhost:8931`, exchanges the code, stores the refresh token and resets `issued_at`. New accounts: pass `--client-id`/`--client-secret` or get prompted. |
| `refresh_access_token.py <email>` \| `--all` | Exchanges the stored refresh token for a fresh access token (cached in `secrets/access_tokens.json`, re-fetched only within 5 min of expiry). No human interaction. |
| `check_token_expiry.py` | Computes days left until each account's `issued_at + 7d` hard limit. Logs every account to `logs/expiry_check.log`; if any is ≤ 2 days out it pops a macOS notification and logs the exact re-auth command + direct consent URL. Exit code = number of accounts needing re-auth. |

## Using tokens in your own code (on-demand refresh)

```python
import sys
sys.path.insert(0, "/path/to/quickresume/gmail_token_manager")
from refresh_access_token import get_access_token, TokenRefreshFailed

token = get_access_token("you@gmail.com")  # always valid ≥5 min
# use as: Authorization: Bearer <token>
```

Call it before each Gmail API call — the cache makes repeat calls free, so no
50-minute timer is needed. (If you'd rather have a timer anyway, schedule
`refresh_access_token.py --all` the same way as the check below.)

## Scheduled expiry check

`~/Library/LaunchAgents/com.example.gmail-token-check.plist` runs
`check_token_expiry.py` daily at 09:00 (launchd runs a missed check after
wake, unlike cron). Manage it with:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.gmail-token-check.plist   # load
launchctl bootout   gui/$(id -u)/com.example.gmail-token-check                                # unload
launchctl kickstart gui/$(id -u)/com.example.gmail-token-check                                # run now
```

## Running the app in a remote LXC container

The split: **re-auth (needs a browser) happens on this Mac; token refresh and
Gmail API calls happen in the container.** The Mac is the source of truth for
`accounts.json` and pushes it to the container after every re-auth.

One-time container setup:

```bash
# in the container
mkdir -p /opt/gmail_token_manager && chmod 700 /opt/gmail_token_manager
pip install google-auth requests
```

One-time Mac setup — tell the sync script where the container is (any rsync
target that works over your SSH config, including `ssh lxc-host` +
ProxyJump / `lxc exec`-wrapped rsync if you have that set up):

```bash
echo 'user@container-host:/opt/gmail_token_manager' > secrets/sync_target
./sync_secrets.sh   # first push: scripts + accounts.json
```

After that, `reauthorize.py` auto-runs `sync_secrets.sh` on every successful
re-auth, so the container always has the current refresh token. In the
container, your app uses the same on-demand API:

```python
import sys
sys.path.insert(0, "/opt/gmail_token_manager")
from refresh_access_token import get_access_token
token = get_access_token("you@gmail.com")
```

Both machines can refresh access tokens from the same refresh token
concurrently — Google allows that; each keeps its own local
`access_tokens.json` cache. The daily expiry check + notification stays on
the Mac (the container copy of `check_token_expiry.py` falls back to
notify-send/log-only if you ever cron it there too).

### Alternative: re-auth directly against the container (no sync)

If you'd rather keep tokens only in the container, run the flow there and
tunnel the OAuth callback port through SSH:

```bash
ssh -L 8931:localhost:8931 user@container-host \
  'cd /opt/gmail_token_manager && python3 reauthorize.py you@gmail.com --no-browser'
```

Open the printed URL in your Mac browser; Google redirects to
`localhost:8931` on the Mac, which the tunnel delivers to the waiting script
in the container. (Requires `pip install google-auth-oauthlib` in the
container; Google's device-code flow is not an option — it doesn't allow
Gmail scopes.)

## Re-auth flow (what you do every ~5–7 days per account)

1. Notification / log says `you@gmail.com` is expiring.
2. `cd gmail_token_manager && ../venv/bin/python reauthorize.py you@gmail.com`
3. Browser opens on the consent screen with the account preselected — log in,
   click Allow. Token + `issued_at` are reset automatically.

The consent URL logged by the checker works too, but only if
`reauthorize.py <email> --no-browser` is already waiting for the callback.
