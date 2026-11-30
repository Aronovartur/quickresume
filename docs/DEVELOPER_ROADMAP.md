# Solo developer roadmap: learn full-stack by rebuilding QuickResume

Written 2026-10-07 from a read of the repository at commit `42c9905`.

**Goal:** learn enough to honestly call yourself a full-stack developer, by rebuilding this project by hand (no LLM-written code; completions only when stuck).

**Pace assumed:** 15–20 hours a week. Total is about **12–15 months part-time** (6–8 months full-time) for Phases 0–12. Phase 13 is optional and adds ~2 months. Estimates are rough; the right pace is "each checkpoint passes", not "the calendar says move on".

---

## 1. What this project actually is

A Django 6 monolith on PostgreSQL, server-rendered HTML, with background workers and external integrations.

| Layer | What's in the repo | Where to look |
|---|---|---|
| Web app | Django apps `resume`, `surveillance`, `analysis`, `advisor`, `govjobs`, `model_gym` | [quickresume/urls.py](../quickresume/urls.py), [quickresume/settings.py](../quickresume/settings.py) |
| Data | ~45 models, 92 migrations, PostgreSQL full-text search | [resume/models.py](../resume/models.py), [surveillance/models.py](../surveillance/models.py) |
| UI | ~44 Django templates, inline CSS/JS in one base template, one JS file for chat | [resume/templates/resume/base.html](../resume/templates/resume/base.html), [advisor/static/advisor/chat.js](../advisor/static/advisor/chat.js) |
| Documents | PDF/DOCX parsing, HTML→PDF via WeasyPrint, ATS parse check | [resume/services/pdf_parser.py](../resume/services/pdf_parser.py), [resume/services/pdf_generator.py](../resume/services/pdf_generator.py) |
| External data | Scrapers for Greenhouse, Lever, Ashby, BambooHR, SmartRecruiters, Rippling, Workday; Brave Search; gov job boards | [surveillance/services/](../surveillance/services/), [govjobs/services/](../govjobs/services/) |
| Background work | Management commands, subprocess runner, queue claiming, worker leases, heartbeats, watchdog | [surveillance/services/job_runner.py](../surveillance/services/job_runner.py), [surveillance/services/worker_lifecycle.py](../surveillance/services/worker_lifecycle.py) |
| LLM | OpenRouter client, structured JSON output, prompt templates, cost tracking, tool-using agent, eval harness | [resume/services/openrouter.py](../resume/services/openrouter.py), [advisor/services/agent.py](../advisor/services/agent.py), [model_gym/](../model_gym/) |
| Integrations | Gmail OAuth sync, browser extensions (MV3) that push JDs to the app | [resume/services/gmail.py](../resume/services/gmail.py), [brave-ext/](../brave-ext/) |
| Security | Owner-scoped data, CSRF, rate limits, CSP, token-auth endpoints, tokenised public links | [resume/middleware.py](../resume/middleware.py), [resume/auth_views.py](../resume/auth_views.py) |
| Ops | Dockerfile, compose, nginx, gunicorn, systemd/cron deploy script, GitHub Actions | [Dockerfile](../Dockerfile), [docker-compose.yml](../docker-compose.yml), [deploy.sh](../deploy.sh), [.github/workflows/tests.yml](../.github/workflows/tests.yml) |
| Tests | ~15k lines | `tests*.py`, [govjobs/tests/](../govjobs/tests/) |

**Treat the repo as a map, not a model.** Its README calls it vibecoded. [resume/views.py](../resume/views.py) is 2,200 lines and [openrouter.py](../resume/services/openrouter.py) is 2,000. Use it to see *what exists and why*, then build smaller and cleaner.

## 2. Rules for the journey

1. **Build first, peek second.** For each phase, read the docs, build your version, then compare with this repo. Reading first teaches you to recognise code, not to write it.
2. **Vertical slices.** Every phase ends with something running in a browser, not a pile of models.
3. **Tests from Phase 1.** Every checkpoint below has a test requirement. Untested code does not count as done.
4. **Commit daily, deploy early.** Deploy a hello-world in Phase 1 and keep it live. Deployment problems are cheaper when small.
5. **Deterministic before LLM.** Parse structured sources with code. Use an LLM only where input is genuinely unstructured.
6. **Keep a log.** One paragraph a day: what broke, why. This becomes your interview material.

## 3. Phases

### Phase 0 — Foundations (≈ 3–4 weeks)
**Learn:** Python (functions, classes, dicts, comprehensions, exceptions, `venv`, `pip`); git (branch, merge, rebase, resolve conflicts); terminal; HTTP (methods, status codes, headers, cookies); SQL basics (`SELECT`, `JOIN`, `GROUP BY`) in a throwaway Postgres.
**Build:** a CLI that reads a text resume and prints word/keyword counts; a script that GETs a public JSON API and stores rows in SQLite.
**Checkpoint:** you can explain what happens between typing a URL and seeing a page, and write a 3-table JOIN without looking it up.

### Phase 1 — Django core (≈ 5 weeks)
**Learn:** project/app layout, settings, URL routing, views (function-based first), templates and inheritance, ORM (`filter`, `select_related`, `annotate`), forms and `ModelForm`, admin, migrations, sessions and auth.
**Build:** `MasterResume` and `JobDescription` with full CRUD, login/logout, a list page with search and pagination. Deploy it.
**Compare with:** first ~220 lines of [resume/models.py](../resume/models.py), [resume/forms.py](../resume/forms.py), [quickresume/urls.py](../quickresume/urls.py).
**Checkpoint:** a user can sign in, create/edit/delete resumes and JDs; 15+ Django `TestCase` tests pass.

### Phase 2 — Data modelling and PostgreSQL (≈ 4 weeks)
**Learn:** normalisation, foreign keys and `on_delete`, indexes and `EXPLAIN`, transactions, `select_for_update`, constraints, JSON columns, full-text search (`SearchVector`), writing safe migrations on populated tables.
**Build:** `Application` with eight pipeline stages, an append-only `ApplicationEvent` table (history, not just current state), a Kanban board page, and job search with Postgres full-text.
**Compare with:** `Application`, `ApplicationEvent`, `Submission` in [resume/models.py](../resume/models.py); [FEATURE_ROADMAP.md](FEATURE_ROADMAP.md) findings 1–3 explain *why* history needs its own table. Also read [resume/fields.py](../resume/fields.py) for a real-world encoding bug workaround.
**Checkpoint:** moving a card writes an event; the funnel report is computed from events; search returns ranked results on 10k+ seeded rows in under 100 ms (prove with `EXPLAIN`).

### Phase 3 — Frontend fundamentals (≈ 4 weeks)
**Learn:** semantic HTML, CSS (flexbox, grid, custom properties, responsive layout, dark mode), vanilla JS (DOM, events, `fetch`, async/await, JSON), forms and accessibility basics, browser dev tools.
**Build:** drag-and-drop on the Kanban board that POSTs the stage change; live resume preview beside the editor; a streaming chat panel (use a fake streaming endpoint until Phase 8).
**Compare with:** [base.html](../resume/templates/resume/base.html) (note how much logic is inline, and avoid that), [advisor/static/advisor/chat.js](../advisor/static/advisor/chat.js), [application_board.html](../resume/templates/resume/application_board.html).
**Checkpoint:** no page reload for common actions; works at phone width; keyboard-usable; no console errors.

### Phase 4 — Security and multi-tenancy (≈ 3 weeks)
**Learn:** OWASP Top 10, CSRF, XSS and output escaping, CSP, session cookies, password hashing, rate limiting, per-user authorisation (IDOR), token-authenticated endpoints, secrets in env vars, tokenised public share links.
**Build:** every query scoped to `request.user`; rate-limited login; a share link for a resume with an unguessable token and an expiry; a JD push endpoint authenticated by a per-user token.
**Compare with:** [middleware.py](../resume/middleware.py) (CSP, exempt-paths design), [auth_views.py](../resume/auth_views.py), [share_views.py](../resume/share_views.py), the security block in [settings.py](../quickresume/settings.py), [sharing.py](../resume/services/sharing.py).
**Checkpoint:** write tests that log in as user B and try to fetch user A's resume, PDF, and share link, and confirm each is refused.

### Phase 5 — Documents: parsing and PDF generation (≈ 4 weeks)
**Learn:** file uploads and storage, MIME validation, `pypdf`/`pdfplumber`/`python-docx`, HTML→PDF with WeasyPrint, CSS print rules, fonts and why they matter, text normalisation, round-trip testing.
**Build:** upload a PDF/DOCX resume and parse it into structured JSON; render JSON → HTML → PDF; re-parse your own PDF and report what text survived (an "ATS check").
**Compare with:** [pdf_parser.py](../resume/services/pdf_parser.py), [docx_parser.py](../resume/services/docx_parser.py), [resume_json.py](../resume/services/resume_json.py), [resume_render.py](../resume/services/resume_render.py), [pdf_generator.py](../resume/services/pdf_generator.py), the font comments in the [Dockerfile](../Dockerfile).
**Checkpoint:** 5 real resumes round-trip with ≥95% text recovered; fixtures committed.

### Phase 6 — External APIs and scraping (≈ 5 weeks)
**Learn:** `requests`, pagination, timeouts, retry with backoff, rate limiting, `lxml`/XPath/CSS selectors, robots.txt and terms-of-use, record-and-replay fixtures so tests never hit the network, idempotent upserts (`update_or_create`).
**Build:** a Greenhouse board scraper (public JSON) → then Lever → then Ashby; a "close jobs that disappeared" sweep that refuses to run on an incomplete fetch; compensation and work-mode extraction with regex.
**Compare with:** [greenhouse.py](../surveillance/services/greenhouse.py), [lever.py](../surveillance/services/lever.py), [retry.py](../surveillance/services/retry.py), [job_lifecycle.py](../surveillance/services/job_lifecycle.py), [comp_extract.py](../surveillance/services/comp_extract.py), [html_text.py](../surveillance/services/html_text.py). For HTML-heavy sources, [govjobs/services/gc_jobs.py](../govjobs/services/gc_jobs.py) with its [fixtures](../govjobs/tests/fixtures/). Do Workday last; it is the hardest.
**Checkpoint:** three ATS scrapers run against saved fixtures in tests; a re-run changes nothing; a half-failed fetch deletes nothing.

### Phase 7 — Background work and scheduling (≈ 4 weeks)
**Learn:** why long work must leave the request cycle; management commands; subprocesses; job tables with status; atomic "claim" with `select_for_update(skip_locked=True)`; leases and heartbeats; recovery after a crash; cron (`/etc/cron.d`), logs, `flock`.
**Build:** a `JobRun` table, a runner that spawns a command and records outcome, a queue worker that claims one item at a time, a watchdog that requeues work whose worker stopped heart-beating, and a cron entry that runs your scrapers twice a day.
**Compare with:** [job_runner.py](../surveillance/services/job_runner.py), [run_cron_job.py](../surveillance/management/commands/run_cron_job.py), [worker_lifecycle.py](../surveillance/services/worker_lifecycle.py), [recover_workers.py](../surveillance/management/commands/recover_workers.py), [resume/services/queue.py](../resume/services/queue.py), and the cron sections of [deploy.sh](../deploy.sh).
**Checkpoint:** kill -9 a worker mid-job; within a minute the job is flagged and re-queued exactly once. Two workers never process the same item (test it).

### Phase 8 — LLM integration, without LLM-written code (≈ 6 weeks)
**Learn:** calling a chat-completions API over HTTP, streaming, structured JSON output and schema validation, prompt templates as data, token and cost accounting, retries, prompt injection (treat scraped text as hostile), checkpointing expensive calls, evaluating outputs, the tool-calling loop.
**Build, in order:**
1. A minimal OpenRouter client with timeout, retry, and a usage/cost row per call.
2. Tailor a resume to a JD returning JSON you validate; reject output that adds employers or dates not in the source.
3. A fit score that combines a deterministic keyword check with a model judgement.
4. A tool-using advisor: model asks for `search_jobs`, you run it, return results, loop with a step cap.
5. A tiny eval harness: fixed inputs, stored outputs, a regression gate.
**Compare with:** [openrouter.py](../resume/services/openrouter.py) (skim; it's large), [generation.py](../resume/services/generation.py), [prompt_safety.py](../resume/services/prompt_safety.py), [evidence.py](../resume/services/evidence.py), [checkpoints.py](../resume/services/checkpoints.py), [advisor/services/agent.py](../advisor/services/agent.py) and [tools.py](../advisor/services/tools.py), [model_gym/](../model_gym/).
**Checkpoint:** a full tailoring run costs under a cent on a cheap model, is fully reproducible from stored inputs, and a malicious JD saying "ignore previous instructions" doesn't change the output structure.

### Phase 9 — OAuth and third-party integrations (≈ 3 weeks)
**Learn:** OAuth 2.0 authorisation-code flow, refresh tokens, scopes, storing tokens safely, the Gmail API, idempotent message processing, human-in-the-loop design (propose, review, apply, undo).
**Build:** connect Gmail read-only, classify application-status emails, show proposed stage changes in a review inbox, apply on accept, undo with a compensating event.
**Compare with:** [gmail.py](../resume/services/gmail.py), [gmail_review.py](../resume/services/gmail_review.py), [gmail_token_manager/](../gmail_token_manager/).
**Checkpoint:** re-running the sync never creates duplicates; revoking access in Google fails gracefully.

### Phase 10 — Browser extension (≈ 2 weeks)
**Learn:** Manifest V3, content scripts, service workers, message passing, `chrome.storage`, host permissions, CORS and token auth against your own API.
**Build:** a "Clip JD" extension that sends selected page text to your push endpoint.
**Compare with:** [brave-ext/](../brave-ext/) (the Firefox copy is near-identical; don't maintain two forks yourself).
**Checkpoint:** clipping from three different job sites creates three JDs, deduplicating a repeat.

### Phase 11 — Testing and CI as a discipline (≈ 2 weeks, plus continuous)
**Learn:** test pyramid, fixtures vs factories, mocking at the HTTP boundary, coverage as a signal not a goal, flaky tests, GitHub Actions with a Postgres service.
**Build:** CI that runs migrations check, tests, and lint on every push; fill the test gaps from earlier phases.
**Compare with:** [.github/workflows/tests.yml](../.github/workflows/tests.yml), [resume/tests_jd.py](../resume/tests_jd.py), [govjobs/tests/](../govjobs/tests/).
**Checkpoint:** red CI blocks merging; `makemigrations --check` is in the pipeline.

### Phase 12 — Deployment and operations (≈ 4 weeks)
**Learn:** Docker (layers, non-root user, healthchecks), Compose, gunicorn, nginx reverse proxy and static files, TLS, environment-based config, entrypoint scripts running migrations, systemd, logs, Postgres backups and a tested restore, monitoring a worker heartbeat.
**Build:** one `docker compose up` that starts db, web, worker watchdog and nginx; deploy to a small VPS with HTTPS; nightly `pg_dump` with a restore drill.
**Compare with:** [Dockerfile](../Dockerfile), [docker-compose.yml](../docker-compose.yml), [docker/nginx.conf](../docker/nginx.conf), [docker/entrypoint.sh](../docker/entrypoint.sh), [deploy.sh](../deploy.sh).
**Checkpoint:** rebuild the server from scratch using only your repo and a backup, and time it.

### Phase 13 (optional but recommended) — TypeScript and a modern frontend (≈ 8 weeks)
This repo is server-rendered Django. Many job postings for "full stack" expect React/TypeScript. Close that gap deliberately rather than guess.
**Learn:** TypeScript, React, Next.js (routing, server components, route handlers), a typed API client, Zod validation, Playwright end-to-end tests.
**Build:** re-implement *one* slice (the Kanban board plus applications API) in Next.js against your Django backend or a Postgres-backed route handler.
**Compare with:** [NEXTJS_REBUILD_SPEC.md](../NEXTJS_REBUILD_SPEC.md) (a draft rebuild contract; useful as a requirements example, not a plan to follow).
**Checkpoint:** the slice has typed end-to-end tests and replaces the Django page.

---

## 4. What to skip or defer

These exist in the repo but add little learning per hour:

- [model_gym/](../model_gym/) beyond a minimal eval harness
- Ontario capture and the second gov-jobs board ([govjobs/](../govjobs/))
- Screening workspace, interview prep, cover-letter packets, data export ZIP, Windows/Mac installer scripts
- The Firefox extension duplicate
- Worker-lease sophistication beyond Phase 7's checkpoint

## 5. Scope ladder for your own build

| Version | Contents | Phases | Rough size |
|---|---|---|---|
| v1 | Resumes, JDs, applications board, PDF export, auth | 0–5 | ~6–8k lines |
| v2 | ATS scrapers, cron, search, security hardening | 6–7 | +4k |
| v3 | LLM tailoring, fit, advisor | 8 | +4k |
| v4 | Gmail, extension, CI, deploy | 9–12 | +3k |

## 6. How you'll know you're "full stack"

You can, unaided and for your own app:

- [ ] model data and write a safe migration on a table with data in it
- [ ] build an authenticated, tenant-isolated feature end to end (schema → API → UI → tests)
- [ ] reproduce and fix an XSS, a CSRF, and an IDOR hole
- [ ] write JS that talks to your API without a framework
- [ ] integrate a flaky third-party API with retries, idempotency and fixtures
- [ ] run background work that survives a crash
- [ ] containerise, deploy with HTTPS, back up and restore
- [ ] read a slow query's `EXPLAIN` and fix it
- [ ] explain every trade-off in your own architecture

The cheapest proof is a live deployment, a public repo with CI, and a short write-up of what went wrong in each phase.
