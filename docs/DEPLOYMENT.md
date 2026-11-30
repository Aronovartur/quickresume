# Deploying QuickResume to a server

Back to the [README](../README.md). For running it on your own computer, see the README instead.

These instructions are for a new Ubuntu 24.04 VPS, such as an SSD Nodes or OVH
server. You do not need to install Python, PostgreSQL, nginx, or Docker yourself.

## Before you begin

You need:

1. An Ubuntu 24.04 VPS and its root password or SSH key.
2. A domain or subdomain, such as `resume.example.com`.
3. A Cloudflare Tunnel that sends that domain to `http://127.0.0.1:80` on the
   VPS. This keeps the application behind HTTPS without exposing its web port
   directly.
4. The HTTPS address of this Git repository.

## Recommended: deploy with Docker

First, connect to the VPS. Replace the example IP with the IP address supplied
by your VPS company:

```bash
ssh root@203.0.113.10
```

Install Git, download QuickResume, and enter its folder:

```bash
apt update
apt install -y git
git clone YOUR_REPOSITORY_URL quickresume
cd quickresume
```

Start the installer:

```bash
sudo ./deploy.sh
```

When it asks how to deploy, type `2` and press Enter for **Docker Compose**.
The installer will ask for your domain. Enter only the hostname—for example,
`resume.example.com`, without `https://` or a trailing slash.

The installer then:

- installs Docker if necessary;
- creates secure database and application passwords;
- starts PostgreSQL, QuickResume, and nginx;
- applies database updates; and
- asks you to create the first administrator account.

When it finishes, open your domain in a browser:

```text
https://resume.example.com
```

Sign in with the administrator account you created. An administrator can create
accounts for other people in `/admin/`. Their resumes, job descriptions,
API keys, prompts, and settings remain private to their accounts.

## Check whether it is running

Run:

```bash
cd quickresume
sudo docker compose ps
```

The `db`, `web`, and `nginx` rows should say `running` or `Up`.
If the website does not open, inspect the logs:

```bash
sudo docker compose logs -f web nginx
```

Press `Ctrl+C` to stop watching the logs. This does not stop QuickResume.

## Update QuickResume later

Connect to the VPS and run:

```bash
cd quickresume
git pull
sudo ./deploy.sh --docker
```

Your database and generated documents are kept while the containers are
rebuilt.

## Stop or restart it

```bash
sudo docker compose stop       # stop it
sudo docker compose start      # start it again
sudo docker compose restart    # restart it
```

Do not run `docker compose down --volumes`. The `--volumes` option permanently
deletes the containerized database and generated documents.

## Create another administrator

```bash
sudo docker compose exec web python manage.py createsuperuser
```

## Back up the database

From the `quickresume` folder:

```bash
sudo docker compose exec -T db pg_dump -U quickresume quickresume > quickresume-backup.sql
```

Copy `quickresume-backup.sql` somewhere outside the VPS. Generated PDFs are in
the Docker `media_data` volume and should also be included in your server or
volume backup. A backup stored only on the same VPS will be lost if the VPS is
lost.

## Native deployment option

Advanced users can install PostgreSQL, systemd services, Gunicorn, and nginx
directly on the server instead:

```bash
sudo ./deploy.sh --native
```

Docker is recommended because it is easier to update and keeps the application
components isolated.
