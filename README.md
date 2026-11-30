# QuickResume

A self-hosted workspace for job hunting: keep your real experience in one
place, tailor a resume and cover letter to each job with an AI model, check
the result, and keep an honest record of what you actually sent.

> **⚠️ Status:** this is a personal project, largely written with AI coding
> tools, and it is used by its author day to day. It is **not**
> production-ready, has not had a security review, and comes with no
> guarantees. Expect bugs, breaking changes and rough edges. Run it on your
> own machine or a server you control, and don't put other people's data in
> it unless you're comfortable with that.

## What it does

**Resumes and cover letters**
- Keep several master resumes (import from PDF/DOCX or write them in the app).
- Tailor one to a job description with any model on
  [OpenRouter](https://openrouter.ai/), or fully offline with
  [Ollama](https://ollama.com/). Single runs, batches, and an automatic queue.
- Code, not the model, does the parts that must be exact: restoring tools and
  projects from your master, fitting the page by measurement, and checking
  that dates, employers and claims still match your source.
- PDF rendering in several templates, a form-based designer with live preview,
  DOCX export, and ATS-style parse and keyword checks.
- Revision history for resumes and cover letters, a section-by-section editor
  with diffs, and an evidence library you can link claims to before approving
  a final "application packet" (PDF + DOCX + plain text + manifest).

**Finding and tracking jobs**
- Application board with stages, notes, confirmed submission records and
  stage history.
- Job sources: company careers pages (Greenhouse, Lever, Ashby, Workday and
  more), Brave Search company discovery, Government of Canada and Ontario
  Public Service postings, and the Remotive remote-jobs API.
- Browser extensions for Brave/Chrome and Firefox that clip a job posting from
  any page into the app.
- Optional Gmail sync that *proposes* stage updates from recruiter emails for
  you to accept or undo.

**Preparing and learning**
- Gap analysis against your master resume, rejection retrospectives, and an
  advisor chat with tool access to your jobs and applications (also exposed as
  an MCP server).
- Interview recording from the browser with local Whisper transcription.
- A model-evaluation dashboard for comparing models on fixed test cases.

Everything is scoped per user, and **Export My Data** gives you a
ZIP of your records and files.

## How generation works

There are two methods, chosen per user on the Settings page:

- **Current (default).** One tailoring call with a short system prompt
  ([`resume/services/openrouter.py`](resume/services/openrouter.py)), followed
  by deterministic post-processing: restore preserved sections, fit the page,
  then fidelity, chronology, AI-phrase and QA checks.
- **New (in progress).** Your master resume becomes a *fact base* of individual
  accomplishments with their metrics, dates and evidence. Scoring and selection
  against the job description happen in code, and the model only drafts
  phrasings that you approve before the resume is assembled and verified. Lives
  in [`factbase/`](factbase/); design notes in
  [`docs/specs/new-generation-method.md`](docs/specs/new-generation-method.md).

**Privacy note:** with a cloud model, your resume text and the job description
are sent to OpenRouter and the model provider you choose. Use an Ollama model
if you want generation to stay on your machine.

## Quick start

### No terminal: double-click installer (Mac / Windows)

1. Download this repository (green **Code** button → **Download ZIP**) and
   unzip it.
2. Double-click the script for your system:

   | Computer | File |
   |---|---|
   | Mac | [`deploy-local-mac.command`](deploy-local-mac.command) |
   | Windows | [`deploy-local-windows.bat`](deploy-local-windows.bat) |

   It installs Docker Desktop if needed, builds a single container with
   PostgreSQL and the app, and opens <http://localhost:8000>. The first run
   takes several minutes; later runs take seconds.
3. Open **Settings** in the app and add an OpenRouter API key (or point it at
   your Ollama server). There's no account to create: local installs sign you
   in automatically.

First-run security prompts: on a Mac, right-click the `.command` file and
choose **Open**; on Windows, click **More info → Run anyway** on the
SmartScreen banner.

After that, the app runs as the `quickresume-local` container in Docker
Desktop; use its Start/Stop buttons. Your data lives in Docker volumes and
survives restarts. It's only removed if you delete those volumes (or run
`docker compose -f docker-compose.local.yml down -v`).

### Already have Docker (including Linux)

```bash
./deploy-local.sh
```

or run the compose file directly:

```bash
docker compose -f docker-compose.local.yml up -d --build
```

> Local mode skips the login on purpose. Never expose a local-mode instance
> beyond your own machine.

### On a server

[`deploy.sh`](deploy.sh) sets up an Ubuntu VPS with Docker Compose (PostgreSQL,
the app, nginx) behind your own domain, with real accounts and logins. See
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Development setup

Requirements: Python 3.12+, PostgreSQL, and Pango for PDF rendering
(`brew install pango`, or `apt-get install libpango-1.0-0 libpangoft2-1.0-0`).

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # set SECRET_KEY and PGPASSWORD at minimum
python manage.py migrate
python manage.py createsuperuser   # or set LOCAL_MODE=True in .env to skip logins
python manage.py runserver
```

Optional extras:
- `pip install -r requirements-transcription.txt` for interview transcription.
- `python manage.py recover_workers --watch` in a second terminal, so stalled
  background workers are recovered (the Docker setups start this for you).

### Configuration

Settings come from `.env` (see [`.env.example`](.env.example)). Most API keys
can also be entered per user on the Settings page.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Django signing key. Required. |
| `DEBUG` | `True` for development. With `False`, also set `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`. |
| `LOCAL_MODE` | `True` signs every request in as one local admin. Localhost only. |
| `PGDATABASE`, `PGUSER`, `PGPASSWORD`, `PGHOST`, `PGPORT` | PostgreSQL connection. |
| `OPENROUTER_API_KEY` | Default OpenRouter key (optional if set in Settings). |
| `BRAVE_SEARCH_API_KEY`, `PERPLEXITY_API_KEY` | Company discovery and enrichment. |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | Gmail sync. |
| `WHISPER_MODEL`, `WHISPER_WORKERS`, … | Interview transcription tuning. |
| `PUBLIC_BASE_URL`, `TIME_ZONE`, `MEDIA_ROOT` | Shareable links, display timezone, file storage. |

### Tests

```bash
python manage.py test
```

The test runner creates a throwaway database, so your Postgres role needs
`CREATEDB`. For coverage: `pip install -r requirements-dev.txt`, then
`coverage run manage.py test && coverage report -m`. CI runs the same suite on
pushes and pull requests to `main`
([`.github/workflows/tests.yml`](.github/workflows/tests.yml)).

## Project layout

A Django monolith on PostgreSQL with server-rendered pages and subprocess
background workers.

| Path | What's there |
|---|---|
| [`resume/`](resume/) | Core app: master resumes, job descriptions, applications, generation, PDF/DOCX, ATS checks, settings. |
| [`factbase/`](factbase/) | The new generation method (fact base, scoring, drafting, assembly). |
| [`workers/`](workers/) | Background worker leases and recovery. |
| [`surveillance/`](surveillance/) | Company tracking, careers-page scrapers, discovery, manual job runs. |
| [`govjobs/`](govjobs/), [`remotejobs/`](remotejobs/) | Government and remote job postings. |
| [`advisor/`](advisor/) | Advisor chat, its tools, and the MCP server. |
| [`analysis/`](analysis/) | Gap analysis, corpus analysis, rejection retrospectives. |
| [`interviews/`](interviews/) | Interview recording and transcription. |
| [`model_gym/`](model_gym/) | Model evaluation runs and regression gate. |
| [`brave-ext/`](brave-ext/), [`firefox-ext/`](firefox-ext/) | Job-posting clipper extensions. |
| [`gmail_token_manager/`](gmail_token_manager/) | Helper scripts for Gmail OAuth tokens in Google's testing mode. |
| [`docs/`](docs/) | User guide, deployment guide, roadmaps and design specs. |

## Documentation

- [User guide](docs/USER_GUIDE.md): revisions, evidence and claim review,
  section editing, packets, Gmail review, Ollama, interviews, government
  screening questions, company discovery, the browser extension, and more.
- [Deployment](docs/DEPLOYMENT.md): running it on a VPS, updates, backups.
- [Feature roadmap](docs/FEATURE_ROADMAP.md) and
  [design specs](docs/specs/).

## License

Apache License 2.0, see [LICENSE](LICENSE). Parts of the tailoring checks and
the resume templates are adapted from
[Resume Matcher](https://github.com/srbhr/Resume-Matcher); see
[NOTICE](NOTICE) for details.
