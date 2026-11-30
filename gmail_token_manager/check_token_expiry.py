#!/usr/bin/env python3
"""Daily check: how long until each account's testing-mode refresh token hits
the 7-day hard limit (issued_at + 7 days)?

For every account it appends a status line to logs/expiry_check.log. For any
account within WARN_WITHIN_DAYS (2) of expiry — or already expired — it also:
  * pops a macOS notification (via osascript), and
  * logs the one-command re-auth (`python reauthorize.py <email>`) plus the
    direct pre-filled consent URL.

Exit code: number of accounts needing re-auth (0 = all healthy).
"""
import subprocess
import sys
from datetime import datetime, timezone

import token_store as ts

ALERT_LOG = ts.LOG_DIR / "expiry_check.log"


def notify(title, message):
    """Best-effort desktop notification; the log always gets written."""
    try:
        if sys.platform == "darwin":
            script = 'display notification "{}" with title "{}" sound name "Basso"'.format(
                message.replace("\\", "\\\\").replace('"', '\\"'),
                title.replace("\\", "\\\\").replace('"', '\\"'),
            )
            subprocess.run(["osascript", "-e", script], check=False, timeout=10)
        else:  # headless container: notify-send if present, else log-only
            subprocess.run(["notify-send", title, message], check=False, timeout=10)
    except Exception:
        pass


def main():
    ts._ensure_dirs()
    accounts = ts.load_accounts()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [f"--- expiry check {now} ---"]
    expiring = []

    if not accounts:
        lines.append("no accounts configured yet (run reauthorize.py to add one)")

    for email, account in sorted(accounts.items()):
        expires_at, days = ts.expiry_info(account)
        status = "EXPIRED" if days <= 0 else ("EXPIRING SOON" if days <= ts.WARN_WITHIN_DAYS else "ok")
        lines.append(
            f"{email}: {status} — {days:.1f} days left "
            f"(hard expiry {expires_at.isoformat(timespec='seconds')})"
        )
        if days <= ts.WARN_WITHIN_DAYS:
            expiring.append((email, days))
            lines.append(f"  re-auth (one command, opens browser pre-filled):")
            lines.append(f"    cd {ts.BASE_DIR} && ../venv/bin/python reauthorize.py {email}")
            lines.append(f"  direct consent URL (needs reauthorize.py --no-browser "
                         f"already waiting on port {ts.CALLBACK_PORT} to capture the callback):")
            lines.append(f"    {ts.build_consent_url(email, account['client_id'])}")

    with open(ALERT_LOG, "a") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))

    if expiring:
        summary = ", ".join(
            f"{email} ({'expired' if d <= 0 else f'{d:.1f}d left'})" for email, d in expiring
        )
        notify(
            "Gmail refresh token expiring",
            f"Re-auth needed: {summary}. See gmail_token_manager/logs/expiry_check.log",
        )

    sys.exit(len(expiring))


if __name__ == "__main__":
    main()
