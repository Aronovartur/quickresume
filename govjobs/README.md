# govjobs

Scrapes government job postings into a single table (`GovJobPosting`) that
QuickResume reads directly for tailored resume generation.

Two sources: **GC Jobs** (Government of Canada) and the **Ontario Public
Service** board. They share one model, one write path, and one handoff flag.

```bash
python manage.py scrape_gc_jobs
python manage.py scrape_gojobs_on --start-id <known current Job ID>
```

## Status of each source

| Source | Route | State |
|---|---|---|
| GC Jobs | `scrape_gc_jobs` (cron) | **Working.** Verified end to end against production. |
| Ontario Public Service | Browser extension capture | **Working.** Deterministic DOM parse in your own browser — no LLM, no bot-detection involved. |
| Ontario Public Service | `scrape_gojobs_on` (cron) | **Blocked on access.** Kept for if allowlisted access is ever arranged. |

## GC Jobs — the protocol, and why it does not need a browser

The build spec flagged this source as needing a verification pass before any
scraper was written. It did, and the answer changed the design: the results
list is fetched by JavaScript after page load, but the request that JavaScript
makes is a **plain GET that `requests` can make just as well**. No Playwright,
no headless browser.

The catch is a session handshake that is not obvious from the markup:

```
1.  GET  /psrs-srfp/applicant/page2440
        Establishes the session and sets JSESSIONID. The HTML is only the page
        shell — no postings in it.

2.  GET  /psrs-srfp/applicant/page2440?isSecondPartOfPage=1&isInitialNetworkCheck=1
        The request jobSearch.js makes to populate #bodyPart.
        isInitialNetworkCheck=1 is what promotes the session from provisional
        to established. Without it, every later fragment request returns the
        "Lost Connection" stub — which is what makes this source look like it
        requires a JS engine when it does not.

3.  GET  ...?isSecondPartOfPage=1&requestedPage=N&fromPage=N-1&tab=1&log=false
        Pagination. requestedPage has to ride on the fragment request itself;
        navigating the shell to page N and then asking for the fragment without
        it returns page 1 again.

4.  GET  /psrs-srfp/applicant/page1800?poster={id}
        Detail page, same session, no login.
```

Answers to the spec's five verification questions:

1. **Server-rendered or XHR?** The shell is server-rendered; the results are an
   XHR against the same URL. Plain HTTP is sufficient given the handshake above.
2. **Pagination?** Query parameter (`requestedPage`), not a POST form or token.
   20 postings per page; ~399 public postings over ~20 pages at time of writing.
3. **Detail URL?** `/psrs-srfp/applicant/page1800?poster={id}`. The `poster` id
   is what `external_id` stores. Fetchable without login, in the search session.
4. **Internal vs external postings?** No filtering needed. An anonymous session
   is only ever offered `tab=1`, "Jobs open to the public" — internal postings
   are not in the anonymous result set at all.
5. **robots.txt?** The domain serves no robots.txt (the request does not
   connect). Responses do carry `X-Robots-Tag: noindex, nofollow`, which is a
   search-indexing directive rather than a crawl prohibition, but it is a signal
   that the operator does not want automated collection and is worth weighing
   before this runs on a schedule.

### Externally hosted postings

Separate employers in the wider public service — the Bank of Canada, the
museums, the National Arts Centre, NRC, CFMWS — advertise through GC Jobs but
host the posting on their own site. Their `page1800` serves a "You will leave
the GC Jobs Web site" hand-off notice instead of the job. The scraper
recognises the notice and keeps the listing row, which already carries title,
organisation, location, language, salary and closing date.

The notice *does* carry an outbound link (an earlier version of this file said
otherwise): an anchor whose text is the employer's own job title and whose
href is the real posting. That URL is stored in `external_url`.

**The posting text is fetched separately from the scrape, one page per
posting.** `services/external_jd.py` fetches the page a posting points at and
puts its text in `external_description`. That happens in two places:

- when you press Import & Tailor, if the text is not there yet;
- ahead of time, from `backfill_external_descriptions` (below), so it usually
  is.

Either way the distinction that keeps this from becoming a scraper holds:

- it is one page per posting, on a site the posting already links to;
- it never follows links out of that page and never walks a listing;
- so there is no per-employer engine to maintain — a single readability-style
  extraction (densest text block, deterministic, no model call) covers every
  destination.

The scrape itself still never fetches these pages: doing it inside the nightly
walk would turn a single-source scraper into a crawler of a dozen employer
sites, with no pacing of its own. The backfill is a separate, throttled step.

Results are cached in `external_description`, a column no scrape ever writes,
so a later run refreshing the hand-off note cannot clobber the fetched text.

It declines rather than working around anything:

| Situation | What happens |
|---|---|
| `robots.txt` disallows the path | Reported, nothing fetched. The link is still in the row. |
| Bot challenge served | Reported. Same stance as the Ontario board. |
| Link expired (Njoyn URLs carry a session token) | Reported as the HTTP error it is. |
| Page is JS-rendered (Workday, SuccessFactors) | Reported: the HTML holds no posting, only chrome. |

That last row is a real limit, not a bug. NRC's SuccessFactors page contains
no posting text at all for a client that does not run scripts, and the
extractor says so rather than storing the navigation menu as a job
description. A failure never fails the import — the JD is still created with
the listing facts and the employer's link.

### Backfilling employer-hosted postings

```bash
python manage.py backfill_external_descriptions [--limit 40] [--per-host 5] [--min-delay 8] [--max-delay 15] [--include-closed] [--dry-run]
```

Fetches the text for every open GC Jobs posting that has an `external_url` and
no `external_description`. Scheduled nightly right after `scrape_gc_jobs` and
the purge (see Scheduling), so it sees the links the scrape just refreshed —
some carry session tokens that expire.

It is built to be unattended and polite:

| Rule | Value |
|---|---|
| Concurrency | None. One request at a time. |
| Gap between two requests to the same employer | 8–15 s, jittered (`--min-delay`/`--max-delay`; the floor is 3 s) |
| Gap between any two requests | 1–2 s |
| Per run | 40 postings overall, 5 per employer, so a backlog drains over several nights |
| Order | Interleaved across employers, never-tried first, newest first |
| `robots.txt` | Honoured. A disallowed posting is not asked for again. |
| Bot challenge, HTTP 429 or 503 | Stops talking to that employer for the rest of the run. Never retried or worked around. |
| A page that fails | Retried after 3 days, up to 3 attempts, then left alone. You can still import it; that tries once more. |

Attempts are recorded on the row (`external_fetch_attempts`,
`external_fetch_attempted_at`, `external_fetch_error`), none of which a scrape
ever writes. Ontario rows are excluded: that board is behind bot protection and
is only ever read from your own browser.

Each run ends with a summary line:

```
external_jd backfill: 12 eligible, 12 attempted, 9 fetched, 3 failed, 0 skipped
```

### Fit

The list shows a **Fit** column: how much of each posting's key terms your default
master resume already covers (`services/fit.py`). It is the same free keyword coverage
the Jobs list and the ATS checker use, so there is no model call and no cost, and a
posting scores in a few milliseconds. On the federal fixture posting an audit resume
covers 50% of its terms and a developer resume 0%.

| Control | What it does |
|---|---|
| Sort → Best fit to my resume | Ranks the newest 1,000 matches by coverage; unscored ones sink |
| Sort → Closest in meaning | Ranks by cosine similarity of local-Ollama embeddings (below) |
| Resume | Shown when you have several master resumes; the default one is used otherwise |

Scores are cached per (posting, resume) in `PostingMatch` and recomputed when the
resume is edited or the posting's text changes. Opening the page scores at most 300
uncached postings, and `score_postings` (chained into the nightly cron after the
backfill) keeps the cache warm for every account's default resume.

It is a sort order, not a verdict: it sees shared vocabulary, not seniority, years of
experience or a required clearance. Coverage and similarity are deliberately not blended
into one number, because the weights would be a guess. A posting that only links to an
employer's site has no text to score until the backfill has fetched it, and shows "—".

**The model's read (optional, paid).** Set **Govt Fit Scoring Model** in Settings and the
list gains a *Reader* column, and each posting page a card, with an **Assess** button. One
click is one call to that model (about 3,000 tokens in and 150 out) and returns Strong /
Moderate / Weak plus the biggest gap, which shows as the badge's tooltip. It sees what
keyword coverage cannot: seniority, years of experience, degree equivalency, clearance.

- **One read per posting, ever.** A posting that has been read is never read again: not
  after a resume edit, not when its text changes, not when you change the model setting, not
  the next day. This is enforced by a unique row per posting, and the posting is locked while
  the call is in flight, so a double-click or an overlapping batch pays once. The read records
  the resume and model it used, for information only. To redo one deliberately, delete its
  `PostingAssessment` row in the admin.
- **Only before import.** Once a posting is imported its application gets the board's own fit
  assessment, so the Reader skips imported postings (no button, and `assess_postings` leaves
  them out). A read made before the import stays visible.
- The model is the one in that setting and nothing else. Blank turns the feature off; it does
  not fall back to the Utility Model.
- Nothing runs on its own and it is not in the cron. `assess_postings --top 25` reads the best
  keyword fits that have never been read, and stops after three failures in a row.
- Every call is logged as API usage with purpose `govt_fit_scoring`, including one whose
  reply could not be used.
- It is shown beside the Fit %, never blended into it.

**Embeddings, without a vector database.** `score_postings --embed` embeds postings
with your own Ollama server (Settings → Ollama address, model `nomic-embed-text` by
default), so nothing leaves your machine. Vectors are stored as JSON lists
(`PostingEmbedding`) and compared in Python; at a few hundred postings that takes
milliseconds, so pgvector would add an extension and a migration for no gain. Revisit it
if the table reaches tens of thousands of rows.

### Refreshing from the Background Work page

**Background Work** has a *Government JDs refresh* card: one on/off switch per step, and a
**Queue run** button. Switched-on steps run one after another in a single background job, always
in this order, whatever order you flipped the switches:

| Step | Runs | Cost |
|---|---|---|
| Pull new postings | `scrape_gc_jobs` | free |
| Fetch employer-hosted text | `backfill_external_descriptions` (40 pages max, rate-limited) | free |
| Score keyword fit | `score_postings` | free |
| Read best fits with your model | `assess_postings --top 25` | tokens; off by default |

- Your switches are remembered. The paid step stays off, with a note, until a Govt Fit Scoring
  Model is set in Settings, and the server refuses it without one.
- One refresh runs at a time across the whole app, because the steps share the government sites
  and the rows. A run queued meanwhile shows as *Waiting* and starts when the one ahead of it
  ends, or is started by the watchdog (`recover_workers`) if that one died. *Remove* takes a
  waiting run out of the queue. An identical waiting run is not queued twice, and at most five
  may wait.
- A step that fails does not stop the later ones (a scrape that hit maintenance still leaves
  postings worth scoring), but the run is reported as failed. Each step's outcome is listed on
  the card. A running refresh also appears in the job list below, where *Stop worker* ends it
  at the next step boundary; a step already in flight (a scrape, say) finishes first.
- Ontario is not a step: that board is only read from your own browser with the extension.

### Whose credentials a run uses

**A background run uses the credentials, resume and settings of the user who started it, and never
another account's or the server's.** Specifically:

- The Government JDs refresh (and `assess_postings`) run as the user who queued them. The model,
  the OpenRouter key and the resume all come from that user's own Settings. A queued run starts
  with its *owner's* credentials, not those of whoever's run finished ahead of it, and the worker
  refuses a job whose starter is not the run's owner.
- A model read is private to its owner (unique per posting *and* user). Another account never sees
  it or is blocked by it, and one account's resume is never sent under another account's key.
- A process started by a user gets only that user's keys in its environment; the server's own
  `OPENROUTER_API_KEY`, `BRAVE_SEARCH_API_KEY` and `PERPLEXITY_API_KEY` are removed first, so a user
  with no key of their own gets "no key configured" rather than the server's.
- `discover_companies` used to rotate across every user's Brave key and the server's. It now bills the
  starting user's own key only and refuses to run from cron or a bare shell.

The free steps (scrape, backfill, score) call public sites or run locally and use no one's key.
`tests/test_credentials.py` holds these in place.

### Maintenance windows

GC Jobs takes scheduled outages. A 502/503/504 raises `SiteUnavailable`, which
ends the run cleanly and logs a warning rather than raising — the next scheduled
run picks up from there. Ordinary network failures, timeouts, 429s and other
5xxs are retried with exponential backoff and jitter.

## Ontario — captured from your browser, not scraped

OPS is collected through the QuickResume browser extension rather than a cron
scraper, for the reasons in the next section. The important properties:

- **No LLM.** The general JD Clipper sends page HTML to OpenRouter for
  extraction. The OPS path does not: `gojobs.js` reads the board's label/value
  markup directly with DOM selectors and sends structured rows. No API key, no
  per-posting cost, no extraction variance.
- **Only the OPS board.** The content script is scoped to
  `*://*.gojobs.gov.on.ca/*` in the manifest. It does not run anywhere else,
  and it does not change how the existing clipper works on any other site.
- **Only what you actually load.** It reads the page you are already looking
  at. It never follows links, requests other pages, or crawls in the
  background — so there is no automated traffic for the board to object to,
  and nothing that would trip its bot protection.

It handles both page types:

| Page | What it captures |
|---|---|
| A results/search page | Every posting row on screen — id, title, organisation, city, salary |
| `Preview.aspx` | The single posting in full, including the description body |

Postings land in `GovJobPosting` with `source='gojobs_on'` and
`fed_to_quickresume=False`, exactly like scraped rows, so QuickResume consumes
both sources through the same query.

### Setup

1. Load `brave-ext/` or `firefox-ext/` as an unpacked extension (both are
   identical apart from the manifest).
2. In the extension popup, set the QuickResume URL and, unless the server runs
   with `LOCAL_MODE=True`, the API key from your Settings page — the same token
   the JD Clipper already uses.
3. Browse the OPS board normally. A toast reports what was captured
   (`3 new, 12 updated`).

The endpoint is `POST /govjobs/api/capture/`:

```json
{"source": "gojobs_on", "postings": [{"external_id": "231045", "title": "...", "...": "..."}]}
```

It authenticates with the same `X-API-Key` / `JDPushToken` pair as the JD push
endpoint, treats every field as untrusted input, and validates each posting
independently — one malformed row is reported in `rejected` rather than losing
the rest of the batch.

### A caveat worth knowing

The label list in `gojobs.js` (`FIELD_LABELS`) and in
`gojobs_on._FIELD_ALIASES` is written against the board's documented field
names. Neither has been checked against a live OPS page, because the site
refuses the automated clients used to build this. The parsers match on label
*text* and handle `<dl>`, table, and inline-`<strong>` markup, so they should
bend rather than break — but the first real capture is the one that confirms
it. If a field comes back empty, add its actual on-page label to `FIELD_LABELS`.

## Why Ontario is not scraped

Two things differ from what the build spec assumed, and both are worth stating
plainly because they change what is possible.

**robots.txt disallows both discovery paths, not just one:**

```
User-Agent: *
Disallow: /alljobs.aspx
Disallow: /ReadPDF.aspx
```

The spec described `ALLJobs.aspx` → `ReadPDF.aspx` as the primary daily
discovery route with the ID walk as a fallback. In fact the whole PDF route is
disallowed, not just the PDF half of it. What robots.txt does permit is
`Preview.aspx`, so the sequential Job ID walk is the primary strategy here
rather than a fallback.

**The site is behind Radware Bot Manager.** Requests from non-browser clients
are 302'd to `validate.perfdrive.com`, and the site will serve an outright
CAPTCHA page once a client is flagged — during this work it began doing so to a
real browser too. This is an access control the OPS deliberately operates.
`scrape_gojobs_on` therefore detects the challenge and stops with an
explanation; it does not attempt to satisfy, solve, or route around it, and
using a headless browser to clear the challenge would be the same thing wearing
a different hat.

None of this blocks collecting OPS postings — it only rules out scraping them
from a server. A browser the user is actually driving is served normally,
which is what the extension route above relies on. `scrape_gojobs_on` stays in
the tree for the day an allowlisted arrangement exists; until then it detects
the challenge and stops.

## Government JDs (the UI)

`/govjobs/` — linked in the sidebar under **Jobs** as **Government JDs**.

These postings live in their own table and their own page, deliberately apart
from `resume.JobDescription`:

| | Government JDs | Job Descriptions |
|---|---|---|
| What it is | Public board postings, shared, unowned | The user's own clipped JDs, private, per-owner |
| How many | Hundreds; most will never be applied to | A handful; each one is a real intent to apply |
| Where from | `scrape_gc_jobs` + the browser capture | The JD Clipper extension, or entered by hand |

Merging them would bury the few that matter under hundreds that don't. A
posting becomes a `JobDescription` only when the user presses **Import &
Tailor**, which copies it into their own list, creates the `Application`, marks
the posting `fed_to_quickresume=True`, and drops them on the generate page —
the same shape as `surveillance.views.create_job_description_from_job`. The
shared posting itself is never consumed, so it stays browsable.

The list filters by source, import status, and a text search over title,
ministry, division and city, and paginates at 50.

### What the detail page actually contains

`page1800` is a run of `<div id="…"><h2>…</h2>` sections. Only the first of
them, `aboutPosition`, labels its sub-blocks with `<b>` — Duties, Work
environment, Intent of the process, and so on. The **qualifications half of
the posting does not**:

| Section id | Stored as | Has `<b>` labels |
|---|---|---|
| `aboutPosition` | About the position | yes |
| `youNeed` | Essential qualifications | no |
| `langReq` | Language requirements | no |
| `mayNeedAsset` | Asset qualifications | no |
| `conditionEmp` | Conditions of employment | no |
| `operationalReq` | Operational requirements | no |

Parsing by `<b>` label therefore dropped every requirement a posting states —
the degree, the years of experience, the certifications, the security
clearance, the `BBB/BBB` language profile — while keeping the boilerplate. On
the fixture posting that is 2,736 characters missing out of 7,127, and it is
precisely the half a resume gets tailored against. Sections are now read by
container id, which is stable where the headings are prose ("You need
(essential for the job)").

`ourCommitment` and `diversity` are deliberately not stored: identical on
every posting, and about the employer rather than the job.

Two details worth keeping in mind if this parser is touched again. Sections
are keyed by **id**, not heading text. And the body is assembled with a line
break at each `<b>`, `<div>`, `<p>`, `<br>` and `<li>` boundary rather than
with `text_content()`, which glues a label to its body ("DutiesAs an Audit
Professional") and hands the tokenizer one unmatchable word.

### Not every row is a vacancy

`listing_type` separates three things the board mixes together:

| | What it is | How many (2026-08-30) |
|---|---|---|
| `regular` | An ordinary competition for stated positions | 337 |
| `inventory` | A candidate pool, not a specific job | 61 |
| `ongoing_recruitment` | A standing programme with no deadline | 1 |

Fifteen percent of the federal board is inventories. Ranking one against a
dated competition compares things that are not alike, so the list filters on
**Kind** and the row carries a badge.

Classification (`services/listing_type.py`) reads the board's own label out of
the *title* — the word set off by a dash, colon, brackets, or standing at
either end — and deliberately not out of the description, so a warehouse job
that describes inventory duties stays a vacancy. The one title shape excluded
is the word followed directly by the noun it modifies ("Inventory Analyst",
"Inventory Control Clerk"): jobs *about* inventory, not pools.

### Student-programme rows

Four postings in the public result set link to the student recruitment site
(`/srs-sre/page01.html`) rather than a `page1800` detail page. Requiring a
detail link dropped all four silently. They are stored with their poster id
namespaced (`fswep-2002`), because that id sequence is a different one — a
four-digit id there is not the same posting as a four-digit id on the job
site — and they carry no detail fetch, since building a `page1800` URL out of
one of those ids would fetch an unrelated posting.

With them included a full walk now discovers **399**, matching the count the
board states in its own tab label. It was 395.

### One thing to know about deadlines

The project runs `TIME_ZONE = 'UTC'`, but both boards state closing times as
23:59 *local*. Rendered in UTC a Toronto deadline of `Aug 30, 23:59` displays
as `Aug 31, 03:59` — a whole extra day to apply, which is the dangerous
direction to be wrong in. These templates and the imported JD body therefore
render deadlines in `America/Toronto` explicitly rather than inheriting the
project default. If you ever change `TIME_ZONE`, that override stays correct.

## The QuickResume handoff

**Integration Option A: shared database, separate app.** Both apps are in this
Django project and this Postgres instance, so the handoff is an ORM query, not
an HTTP hop. Option B (a DRF endpoint) buys decoupling that only pays for itself
once the two are on separate hosts; `services/handoff.py` is the seam to put a
client behind if that day comes, and nothing else in QuickResume changes.

```python
from govjobs.services.handoff import unfed_postings, mark_fed

batch = list(unfed_postings(limit=50))
...                       # QuickResume does its work
mark_fed(batch)           # only after that work is durably recorded
```

The contract is narrow on purpose: QuickResume reads rows where
`fed_to_quickresume` is False and flips the flag when done. It writes no other
column, and govjobs never reads QuickResume's tables.

Re-scraping a posting refreshes its content but leaves the flag alone, so a
posting is handed over once. `requeue()` offers one again deliberately.

## Scheduling

Both commands are independent and safe to re-run — writes go through
`update_or_create` on `(source, external_id)`, and a second run over the same
postings reports `0 new, 0 inserted`.

On a native deploy (`deploy.sh` / `deploy.sh --native`), `scrape_gc_jobs` is
installed automatically as `/etc/cron.d/quickresume-govjobs-gc-jobs`, running
nightly at 5:30am (after the usual overnight maintenance window), immediately
followed by `purge_stale_postings` (see below) and
`backfill_external_descriptions` and `score_postings`, all logging to
`/var/log/quickresume-govjobs-gc-jobs.log`:

```cron
30 5 * * *  quickresume  /path/to/quickresume/venv/bin/python /path/to/quickresume/manage.py scrape_gc_jobs >> /var/log/quickresume-govjobs-gc-jobs.log 2>&1 && /path/to/quickresume/venv/bin/python /path/to/quickresume/manage.py purge_stale_postings >> /var/log/quickresume-govjobs-gc-jobs.log 2>&1 && /path/to/quickresume/venv/bin/python /path/to/quickresume/manage.py backfill_external_descriptions >> /var/log/quickresume-govjobs-gc-jobs.log 2>&1 && /path/to/quickresume/venv/bin/python /path/to/quickresume/manage.py score_postings >> /var/log/quickresume-govjobs-gc-jobs.log 2>&1
```

`scrape_gojobs_on` (Ontario) is deliberately **not** scheduled anywhere — it's
blocked behind Radware bot protection and stops itself with an explanation
rather than run unattended (see "Why Ontario is not scraped" above). Run it by
hand only once allowlisted access is arranged:

```bash
cd /path/to/quickresume && ./venv/bin/python manage.py scrape_gojobs_on --start-id <known current Job ID>
```

Deploying with Docker Compose or running locally? Neither installs this cron
job for you — it's tied to `deploy.sh`'s native systemd/cron path. Run
`scrape_gc_jobs` by hand, wire it into your own container's scheduler, or add
it to the in-app Cron Jobs dashboard (`surveillance/services/job_runner.py`,
`AVAILABLE_COMMANDS`) for on-demand/manual runs instead.

Every run ends with a summary line, in the shape the spec asked for:

```
gc_jobs: 399 discovered, 41 new, 41 inserted, 12 closed, 0 failed
```

`new` counts postings not previously in the table; `inserted` counts rows that
actually made it in. The two diverge exactly when a write fails, which is the
gap worth seeing. `closed` counts postings that have left the board — see
below.

## Open, closed, and what actually gets deleted

Re-scraping refreshes a posting in place — no scraper ever deletes a row —
so left alone the table would accumulate far more than the ~400 postings open
on any given day. Whether a row is still live is tracked by two columns:

| Column | Meaning |
|---|---|
| `scraped_at` | First seen. `auto_now_add`, so it never moves. |
| `last_seen_at` | The most recent run that still found this posting. |
| `is_active` | False once a complete walk no longer turns it up. |

Any write reopens a posting and stamps `last_seen_at` — being on the board is
what a write means — so a posting that comes back needs no special handling.
`unfed_postings()` withholds closed postings by default, since tailoring a
resume against a posting nobody can apply to spends a generation for nothing.

### `purge_stale_postings` — the one thing that does delete

```bash
python manage.py purge_stale_postings [--dry-run]
```

Deletes rows that are **both** closed (`is_active=False`) **and** never
imported (`fed_to_quickresume=False`). Nothing else qualifies:

- A posting that's still open is never deleted, no matter how long it's sat
  unimported — someone could still apply to it.
- A posting you've imported (`fed_to_quickresume=True`) is never deleted,
  no matter how long ago it closed — your `Application`/`JobDescription` may
  still reference it for context.

Scheduled nightly right after `scrape_gc_jobs` (see above), since `is_active`
is only trustworthy once that scrape's expiry sweep has run — and that sweep
already refuses to fire on an incomplete walk (see below), so chaining the
purge straight after it is safe even on a night the scrape only partially
completes: `is_active` simply stays untouched, and the purge deletes nothing
extra. Only GC Jobs postings are ever eligible — Ontario postings never get
`is_active=False` in the first place (see "Only GC Jobs expires anything"
below), so the browser-captured board is never touched by this command.

### The sweep is deliberately hard to trigger

Closing what a walk did not find is the one operation here that can empty the
board, and the failure mode is quiet: a run that stopped short looks exactly
like a run that found a shrinking board. `close_unseen()` therefore refuses an
empty result set, and `scrape_gc_jobs` refuses to call it at all unless **every**
one of these holds:

- the walk ran to exhaustion — no `SiteUnavailable`, no `BotChallengeBlocked`;
- it was not `--dry-run`, `--limit` or `--max-pages`;
- the board's own count was readable; and
- the run discovered **at least** that many postings.

That last one is the check that matters. It is the only signal that
distinguishes a complete walk from one that ended early and still reported
success — which is exactly what happens if the posting count ever outgrows the
page window the paginator renders. The mismatch is reported whether or not
expiry was going to run:

```
Only 120 of the 399 postings GC Jobs reports were discovered —
not closing anything on an incomplete walk.
```

### Only GC Jobs expires anything

Expiry needs a complete enumeration of the source. `scrape_gc_jobs` has one:
it walks every results page. `scrape_gojobs_on` does not — it walks a window
of Job IDs upward from the highest one stored, so it can never assert that
what it did not visit is gone. Neither can the browser capture endpoint, which
only ever sees the page you are looking at. Both mark postings seen; neither
closes any.

## Manners

Sequential requests only, with a jittered 0.5–1.0s pause between fetches, per
source. The User-Agent identifies the crawler rather than impersonating a
browser. Duplicate-key errors are logged and counted, never fatal to a run.

## Options

```
scrape_gc_jobs         --max-pages N   --limit N   --skip-details   --dry-run
scrape_gojobs_on       --start-id N    --count N   --stop-after-misses N   --dry-run
purge_stale_postings   --dry-run
score_postings         --username U   --embed   --include-closed
assess_postings        --username U   --top N   --include-closed   --dry-run
backfill_external_descriptions   --limit N   --per-host N   --min-delay S   --max-delay S   --include-closed   --dry-run
```

`scrape_gojobs_on` resumes from one past the highest stored Job ID, and needs
`--start-id` to seed the first run. `--stop-after-misses` ends the walk once
that many consecutive IDs come back "not current", since past the end of the
allocated range every ID is a miss.

## Tests

```bash
python manage.py test govjobs
```

The GC Jobs fixtures in `tests/fixtures/` are real captured responses, so the
tests fail if the site's markup moves. The Ontario fixtures are synthetic, for
the reason given above.


## Private screening preparation

Importing a posting also creates the importing user's screening workspace alongside
their application. **Screening questions** on the application detail page opens a
frozen copy of the imported text with its listing type and normalized closing instant.
Shared posting refreshes never rewrite this private snapshot or its answers. Users
record essential/asset questions, exact source excerpts, supplied limits and evidence-
linked answer revisions. The original source timezone label is currently unavailable;
the workspace explicitly says so and displays the stored instant in UTC. No additional
scraping or model generation is introduced by this workspace.
