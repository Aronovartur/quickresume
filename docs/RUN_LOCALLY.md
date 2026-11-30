# Run QuickResume on your own computer

This guide sets QuickResume up on your own Mac, Windows or Linux computer
with Docker. You don't need to know how to code. You don't install Python or
PostgreSQL yourself, and there's no account to create: the local version
signs you in automatically.

Want to put it on a server that other people can reach instead? See
[DEPLOYMENT.md](DEPLOYMENT.md). Back to the [README](../README.md).

## What you need

- **Mac:** on macOS 14 (Sonoma) or newer the installer uses Docker
  Desktop. On older versions it uses Colima, a lighter Docker
  that runs in the background without a window.
- **Windows:** Windows 10 or 11 with an administrator account. Docker Desktop
  needs WSL 2 and virtualization turned on. The installer sets up Docker
  Desktop, but Windows may ask you to restart once.
- **Linux:** Docker Engine with the Compose plugin, already installed.
- About 5 GB of free disk space and an internet connection for the first run.
- **For AI features (optional, can be added later):** an
  [OpenRouter API key](https://openrouter.ai/keys), or
  [Ollama](https://ollama.com/) running on your computer if you'd rather keep
  everything offline.

## Step 1: Download QuickResume

1. On the project's GitHub page, click the green **Code** button, then
   **Download ZIP**.
2. Unzip the file. On a Mac, double-click it. On Windows, right-click it and
   choose **Extract All**.
3. Move the unzipped folder somewhere permanent, such as Documents. Keep the
   files inside it together, because the installer needs the files next to it.

If you use git, `git clone` the repository instead.

## Step 2: Start it

### Mac

Double-click **`deploy-local-mac.command`** in the folder.

The first time, macOS may block it because it's "from an unidentified
developer". Right-click (or Control-click) the file, choose **Open**, then
click **Open** again. You only need to do this once.

The script may ask for your Mac password while it installs Homebrew and
Docker. If a dialog asks you to install the Xcode Command Line Tools, finish
that, then double-click the script again.

### Windows

Double-click **`deploy-local-windows.bat`** in the folder.

If a blue "Windows protected your PC" banner appears, click **More info**,
then **Run anyway**. If Windows asks to restart after installing Docker
Desktop, restart, then double-click the script again.

### Linux (or any computer that already has Docker)

Open a terminal in the folder and run:

```bash
./deploy-local.sh
```

Run it as your normal user, not with `sudo`. Your user needs to be allowed to
use Docker (on most distributions, that means being in the `docker` group).

### What happens next

A terminal window opens and prints progress. Leave it open. The script:

1. Installs Docker if it's missing (Mac and Windows only) and starts it.
2. Builds QuickResume. The first time this takes 5–15 minutes, depending on
   your internet connection.
3. Starts it and opens <http://localhost:8000> in your browser.

When you see **"QuickResume is running at http://localhost:8000"**, it's done.
You can close the terminal window. QuickResume keeps running in the
background.

**First time opening Docker Desktop:** Docker may show a license agreement or
a welcome screen. Accept or finish it. If the script stopped while that screen
was open, double-click the script again.

## Step 3: Set it up in the app

1. Open **Settings**.
2. Choose how resumes are generated:
   - **OpenRouter:** paste your API key. Some models are free to use; others
     use paid credits on your OpenRouter account.
   - **Ollama:** set **Ollama server address** to
     `http://host.docker.internal:11434` (not `localhost`, because QuickResume
     runs inside Docker). Your installed Ollama models then appear in the
     model list.
3. Open **Setup & Health** from the dashboard and follow the checklist: add a
   master resume, add a job description, generate a tailored resume, then
   review its PDF.

## Day to day

QuickResume starts again on its own after you restart Docker or your
computer.

- **Docker Desktop:** QuickResume appears as **quickresume-local** in the
  Containers list, with Start, Stop and Restart buttons.
- **Colima (older Macs) or Linux:** open a terminal in the QuickResume folder
  and use:

  ```bash
  docker compose -f docker-compose.local.yml stop
  ```
  ```bash
  docker compose -f docker-compose.local.yml start
  ```

  On an older Mac, if Docker isn't running after a restart, run `colima start`
  first, or double-click the installer again.

Running the installer again is always safe. It skips whatever is already
installed, restarts QuickResume if needed, and opens the browser.

## Your data

Your resumes, job descriptions, generated files and database are stored in
Docker volumes, not in the QuickResume folder. They survive stopping,
restarting, rebuilding and updating.

They are deleted only if you delete the `quickresume-local` volumes in Docker
Desktop, or run `docker compose -f docker-compose.local.yml down -v`. Do this
only if you want to start over from nothing.

To keep a copy of your data, use **Export My Data** in the app. It downloads a
ZIP of your records and files.

## Updating to a newer version

1. Download the new version (Step 1). You can delete the old folder first:
   your data isn't stored in it.
2. Run the installer again (Step 2). It rebuilds QuickResume with the new
   code and keeps your data.

With git, run `git pull` in the folder, then run the installer again.

## If something goes wrong

| What you see | What to do |
|---|---|
| The script closes right away, or says `docker-compose.local.yml not found` | You're running a copy of the script outside the QuickResume folder. Run the one inside the unzipped folder. |
| "Docker Desktop hasn't finished starting yet" | Open Docker Desktop yourself, wait until it says it's running, finish any dialog it shows, then run the script again. |
| "QuickResume didn't come up in time" | The first build can be slow. Wait a minute and open <http://localhost:8000>. If it still doesn't load, check the logs (below). |
| The build fails with `port is already allocated` or mentions port 8000 | Another program is using port 8000. Close it (often another development server) and run the script again. |
| The browser shows an error page | Check the logs (below) for the error. |
| You want to start completely fresh | Delete the `quickresume-local` containers and volumes in Docker Desktop (or run `docker compose -f docker-compose.local.yml down -v`), then run the script again. **This deletes all your data.** |

**Viewing logs:** in Docker Desktop, click **quickresume-local** in the
Containers list. Or run this in the QuickResume folder:

```bash
docker compose -f docker-compose.local.yml logs -f
```

## Keep it on your own computer

The local version has no login on purpose. It only accepts connections from
your own computer (`127.0.0.1`). Don't change that, and don't forward port
8000 on your router. To let other people use QuickResume, set up a server
with real accounts instead: see [DEPLOYMENT.md](DEPLOYMENT.md).
