# QuickResume

> Tailor your resume and cover letter to any job description using any AI model — self-hosted, offline-capable, with ATS checks and a full application tracker.

[![Tests](https://github.com/Aronovartur/quickresume/actions/workflows/tests.yml/badge.svg)](https://github.com/Aronovartur/quickresume/actions/workflows/tests.yml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)
![Django 6](https://img.shields.io/badge/django-6-0C4B33.svg)

A self-hosted workspace for job hunting: keep your real experience in one
place, tailor a resume and cover letter to each job with an AI model, check
the result, and keep an honest record of what you actually sent.

![QuickResume dashboard — AI-generated resume history with model and cost breakdown](docs/samples/dashboard.webp)

![Applications board — pipeline funnel, ATS gap scores, and submission tracking](docs/samples/applications.webp)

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

## Getting started

Pick the setup that fits:

| You want to… | Use | Guide |
|---|---|---|
| Try it or use it yourself, on your own computer | Local Docker: one container, no login, nothing exposed to the network | [Run it locally](docs/RUN_LOCALLY.md) |
| Use it from anywhere, or share it with other people | A Linux server with your own domain, HTTPS and real accounts | [Deploy to a server](docs/DEPLOYMENT.md) |
| Work on the code | Python virtual environment | [Development setup](#development-setup) |

### Run it locally (short version)

1. Download this repository (**Code → Download ZIP**) and unzip it.
2. Start it:
   - **Mac:** double-click `deploy-local-mac.command` (the first time,
     right-click it and choose **Open**).
   - **Windows:** double-click `deploy-local-windows.bat` (if SmartScreen
     appears, click **More info → Run anyway**).
   - **Linux, or Docker already installed:** run `./deploy-local.sh`.

   The script installs Docker if needed, builds QuickResume (5–15 minutes the
   first time), and opens <http://localhost:8000>.
3. In the app, open **Settings** and add an OpenRouter API key, or your Ollama
   address (`http://host.docker.internal:11434`).

Your data is kept in Docker volumes, so it survives restarts and updates. The
[full guide](docs/RUN_LOCALLY.md) covers updating, stopping, backups and
troubleshooting.

> The local version has no login on purpose and only listens on your own
> computer. To let anyone else use it, deploy it to a server instead.

### Deploy to a server (short version)

On an Ubuntu server, with a domain on Cloudflare:

```bash
git clone https://github.com/Aronovartur/quickresume.git && cd quickresume
```
```bash
sudo ./deploy.sh --docker
```

Enter your domain and create an administrator account when asked, then point a
Cloudflare Tunnel at `http://localhost:80`. HTTPS is required for logins to
work. The [deployment guide](docs/DEPLOYMENT.md) walks through every step,
including the tunnel, inviting users, scheduled jobs, backups and updates.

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
- [Run it locally](docs/RUN_LOCALLY.md): Docker on your own computer, step by step.
- [Deploy to a server](docs/DEPLOYMENT.md): your own domain with HTTPS and accounts, updates, backups.
- [Feature roadmap](docs/FEATURE_ROADMAP.md) and
  [design specs](docs/specs/).

## Contributing

Contributions are welcome, from bug reports to new job sources and resume
templates. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up, run the
tests and open a pull request. Issues labelled `good first issue` are a good
place to start.

## License

Apache License 2.0, see [LICENSE](LICENSE). Parts of the tailoring checks and
the resume templates are adapted from
[Resume Matcher](https://github.com/srbhr/Resume-Matcher); see
[NOTICE](NOTICE) for details.
