# Deploy QuickResume to a server

This guide puts QuickResume on a Linux server at your own web address, such as
`https://resume.example.com`. Unlike the local version, the server version has
real accounts and logins: you create one for yourself and one for anyone else
you invite, and each person's resumes, settings and API keys stay private to
their account.

Just want it on your own computer? See [RUN_LOCALLY.md](RUN_LOCALLY.md)
instead. Back to the [README](../README.md).

## How it fits together

```text
browser ──HTTPS──▶ Cloudflare ──tunnel──▶ your server: nginx (127.0.0.1:80) ──▶ QuickResume ──▶ PostgreSQL
```

`deploy.sh --docker` starts four containers with Docker Compose: PostgreSQL,
the QuickResume web app, a watchdog that recovers stalled background jobs, and
nginx.

nginx only listens on `127.0.0.1:80`: it can't be reached from the internet
directly, and it doesn't handle HTTPS. QuickResume requires HTTPS when it runs
as a server (its login cookies are marked secure), so **something in front of
it must provide HTTPS**. The scripts are built for a
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/),
which gives you HTTPS and opens no ports on your server. It's free. If you
already run your own HTTPS reverse proxy, you can point it at
`http://127.0.0.1:80` instead, but that setup isn't covered here.

## What you need

- **A Linux server** running Ubuntu 24.04 (Ubuntu 22.04 and Debian should also
  work, since the script uses `apt`). A small VPS is enough; 2 GB of RAM or
  more is recommended, because the first build compiles the app image. You
  need root access, or a user that can run `sudo`.
- **A domain name managed by Cloudflare.** Adding a domain to a free Cloudflare
  account is enough. You'll serve QuickResume on that domain or a subdomain,
  such as `resume.example.com`.
- **Optional:** an OpenRouter API key for AI features. Each user can add their
  own later on the Settings page.

## Step 1: Connect to your server

From your own computer, open a terminal and connect to the server. Replace
the address with your server's IP address:

```bash
ssh root@203.0.113.10
```

## Step 2: Download QuickResume

```bash
apt update && apt install -y git
```
```bash
git clone https://github.com/Aronovartur/quickresume-pub.git quickresume
```
```bash
cd quickresume
```

## Step 3: Run the installer

```bash
sudo ./deploy.sh --docker
```

1. When asked for a domain, type only the hostname, such as
   `resume.example.com` (no `https://`, no trailing slash).
2. The script installs Docker if needed, generates the database password and
   Django secret key, writes them to `.env`, then builds and starts
   QuickResume. The first build takes several minutes.
3. When it asks you to create a superuser, choose a username, email and
   password. This is your administrator account.

When it prints **"Docker Compose deployment finished"**, QuickResume is running
on the server. You can't open it in a browser yet: that's the next step.

To skip the domain question, set it in advance. When the installer runs
without a terminal (for example from a provisioning script), it also skips
creating the administrator; make one afterwards with the command under
[Day-to-day tasks](#day-to-day-tasks).

```bash
sudo QUICKRESUME_DOMAIN=resume.example.com ./deploy.sh --docker
```

## Step 4: Connect your domain with a Cloudflare Tunnel

1. In the [Cloudflare dashboard](https://dash.cloudflare.com/), open
   **Zero Trust → Networks → Tunnels** and choose **Create a tunnel**. Pick the
   **Cloudflared** connector type and give the tunnel a name.
2. Cloudflare shows an install command for your server's operating system
   (Debian/Ubuntu). Copy it and run it in your server's terminal. It installs
   `cloudflared` as a service that starts on boot.
3. Back in the dashboard, add a **public hostname**:
   - **Subdomain / Domain:** the address you entered in Step 3, such as
     `resume` + `example.com`.
   - **Service:** type `HTTP`, URL `localhost:80`.
4. Save. Under **SSL/TLS → Edge Certificates** for your domain, turn on
   **Always Use HTTPS**.

Cloudflare's own guide has screenshots of these steps:
[Create a tunnel (dashboard)](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/get-started/create-remote-tunnel/).

## Step 5: Sign in and invite people

1. Open `https://resume.example.com` and sign in with the administrator
   account from Step 3.
2. Open **Settings** to add your OpenRouter key (or an Ollama server
   address), then follow the **Setup & Health** checklist.
3. To add other people, open `https://resume.example.com/admin/`, go to
   **Users → Add user**, and give them a username and password. There's no
   public sign-up page.

## Optional settings

Server-wide settings live in `.env` in the `quickresume` folder. Open it with
`nano .env`. After changing it, run the installer again to apply the change.
It keeps your existing passwords and data.

```bash
sudo ./deploy.sh --docker
```

| Setting | When you need it |
|---|---|
| `OPENROUTER_API_KEY` | A default OpenRouter key for users who haven't added their own. |
| `BRAVE_SEARCH_API_KEY`, `PERPLEXITY_API_KEY` | Company discovery and enrichment. |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | Gmail sync. In Google Cloud Console, create an OAuth client of type *Web application* with the redirect URI `https://resume.example.com/settings/gmail/callback/`. |
| `PUBLIC_BASE_URL` | Shareable resume links and QR codes, such as `https://resume.example.com`. |
| `TIME_ZONE` | The time zone dates are shown in (default `America/New_York`). |

Leave `DEBUG=False`, and never set `LOCAL_MODE=True` on a server: it turns off
logins for everyone.

### Scheduled jobs

The Docker setup doesn't schedule anything. Gmail sync and the job-board
refreshes only run when someone starts them from **Manual Jobs** in the app.
To run them automatically, add them to the server's cron. Run `crontab -e` as
root and add the lines you want, adjusting `/root/quickresume` if you cloned
QuickResume somewhere else:

```text
# Gmail sync, every 3 hours
0 */3 * * *   cd /root/quickresume && docker compose exec -T web python manage.py sync_gmail
# Government of Canada jobs, nightly at 5:30
30 5 * * *    cd /root/quickresume && docker compose exec -T web sh -c "python manage.py scrape_gc_jobs && python manage.py purge_stale_postings && python manage.py backfill_external_descriptions && python manage.py score_postings"
# Remote jobs, twice a day
15 6,18 * * * cd /root/quickresume && docker compose exec -T web sh -c "python manage.py fetch_remote_jobs && python manage.py sync_remote_companies && python manage.py purge_stale_remote_jobs && python manage.py score_remote_jobs"
```

## Day-to-day tasks

Run these from the `quickresume` folder on the server (`cd ~/quickresume`).

**Check it's running.** The `db`, `web`, `worker-watchdog` and `nginx` rows
should say `running`:

```bash
sudo docker compose ps
```

**Watch the logs** (press `Ctrl+C` to stop watching; QuickResume keeps
running):

```bash
sudo docker compose logs -f web nginx
```

**Update to the latest version.** Database changes are applied automatically,
and your data is kept:

```bash
git pull && sudo ./deploy.sh --docker
```

**Stop, start or restart:**

```bash
sudo docker compose stop
```
```bash
sudo docker compose start
```
```bash
sudo docker compose restart
```

QuickResume starts again on its own when the server reboots.

**Create another administrator:**

```bash
sudo docker compose exec web python manage.py createsuperuser
```

> **Never run `docker compose down -v` (or `--volumes`).** It permanently
> deletes the database and every generated document.

## Backups

Back up both the database and the generated files, and copy the backups off
the server. A backup that only exists on the same server is lost with it.

```bash
sudo docker compose exec -T db pg_dump -U quickresume quickresume > quickresume-backup.sql
```
```bash
sudo docker compose cp web:/app/media ./media-backup
```

Then copy them to your own computer. Run this on **your computer**, not the
server:

```bash
scp -r root@203.0.113.10:quickresume/quickresume-backup.sql root@203.0.113.10:quickresume/media-backup .
```

**Restoring** onto a fresh install (after Step 3). This replaces everything
in the new install's database. Stop the app, empty the database, load the
backup, then start the app and copy the files back:

```bash
sudo docker compose stop web worker-watchdog
```
```bash
sudo docker compose exec -T db psql -U quickresume quickresume -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
```
```bash
sudo docker compose exec -T db psql -U quickresume quickresume < quickresume-backup.sql
```
```bash
sudo docker compose start web worker-watchdog
```
```bash
sudo docker compose cp ./media-backup/. web:/app/media
```
```bash
sudo docker compose exec -u root web chown -R quickresume:quickresume /app/media
```

If you changed `PGUSER` or `PGDATABASE` in `.env`, use those names instead of
`quickresume` in the commands above.

## Troubleshooting

| Problem | Likely cause and fix |
|---|---|
| Cloudflare shows a **502** or **Bad gateway** page | The tunnel can't reach nginx. Check that the tunnel's service URL is `http://localhost:80`, and that `sudo docker compose ps` shows `nginx` and `web` running. |
| The login page reloads, or says **CSRF verification failed** | The site isn't being served over HTTPS, or the address in the browser doesn't match the domain you gave the installer. Turn on **Always Use HTTPS** in Cloudflare. To change the domain, run the installer again and enter the new one. |
| **Bad Request (400)** | The address doesn't match the domain in `.env` (`ALLOWED_HOSTS`). Run the installer again with the right domain. |
| `Set PGPASSWORD in .env` | `.env` is missing or was edited by hand. Run `sudo ./deploy.sh --docker` to fill it in again. |
| "The web container did not become ready" | Check `sudo docker compose logs web` for the error. A server with very little memory can fail during the first build. |

## Advanced: install without Docker

`sudo ./deploy.sh --native` installs PostgreSQL, Gunicorn, systemd services
and nginx directly on the server. It also installs the scheduled jobs above
in `/etc/cron.d`. It doesn't ask for a domain: edit `DOMAIN` near the top of
`deploy.sh` first. It also expects a Cloudflare Tunnel pointed at
`http://127.0.0.1:80`. Docker is recommended because it's easier to update and
keeps everything self-contained.
