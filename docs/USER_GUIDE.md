# QuickResume user guide

Detailed notes on individual features. Back to the [README](../README.md).

## Prepare a resume

1. Open your web browser and navigate to the local server URL (typically `http://127.0.0.1:8000/`) and sign in (local installs skip the login).
2. **Submit Base Material:** You will be prompted to supply your base resume and the target job description you are applying for.
3. **Configure Settings:** Open Settings and add your own OpenRouter API key, preferred models, and custom prompt. These settings are private to your account.
4. **Tailor Resume:** Trigger the tailored generation. The backend will interface with OpenRouter to refine the resume content.
5. **Export:** Once processed, you can review the results and potentially export them (PDF/Docx features are supported in the backend).

## Record what you actually submitted

Downloading a resume leaves the application stage unchanged. After sending an
application through the employer's site or email, select **Record submission**
on the application board or detail page. Enter the date and destination, then
choose the resume and optional cover letter you used. QuickResume keeps copies
of their saved text and available PDFs, so later draft edits or deletion do not
alter that record. Leave a document unselected if you used an external file or
cannot identify its version. This action records a submission; it does not send
anything to the employer.

The detail page shows confirmed submissions and stage history. Manual changes,
Gmail updates, and generation transitions are recorded with their source. Old
applications begin with a history baseline; earlier stages and submitted files
are unknown. The advisor and rejection analysis use preserved submission
material when available and identify unconfirmed drafts explicitly.

After updating an existing installation, run `python manage.py migrate` (or
use the normal deployment script) to add submission records and stage history.
## Review and restore resume revisions

The resume's **History** page preserves earlier text, compares it with the
current draft, and restores it as a new revision. Both editors reject saves
from an older browser window so they cannot silently overwrite newer work.

Editing content marks its previous PDF and checks as out of date. Regenerate
the PDF before downloading the current draft or recording a submission;
earlier files remain downloadable from History. Checks that finish after an
edit stay attached to the version they checked. Notes alone do not require
a new PDF. Submitted copies remain unchanged by editing or restoring drafts.

New generations preserve their source resume, job description, resolved
messages, model settings and raw output, including delayed batch runs.
History exposes these inputs, and Export My Data includes revisions and
their files. Legacy drafts receive a baseline with unknown generation inputs;
their old PDFs are explicitly unverified until regenerated. Cover letters also have revision history, a manual editor and pair-specific human review;
confirmed submission copies remain preserved.

## Worker recovery and generation controls

Background workers renew a database lease every 20 seconds. The recovery
watchdog checks every 30 seconds and marks a worker failed after its 120-second
lease expires. Untouched queued work can then continue. An interrupted model
call is marked failed with a warning: the provider may already have completed
or charged for it. Review existing results before choosing **Retry generation**
on the application detail page. Retry preserves existing documents.
**Cancel generation** cancels that application's queued or active attempt;
other applications continue. Cancellation cannot undo a provider charge.
Expired or cancelled resume attempts cannot publish later results.

After upgrading, run `python manage.py migrate` and restart application and
worker processes. `runtime.sh`, the Docker configurations, and `deploy.sh`
start the watchdog. For a manually launched server, also run
`python manage.py recover_workers --watch` in a separate process; running the
command without `--watch` performs one recovery pass. The watchdog must share
the server's database, media directory and provider configuration.

Older worker records without a lease cannot be declared dead automatically.
After confirming their processes have stopped, use the Manual Jobs force-reset
control for pipeline runs. Legacy queue runs need an operator to mark their
`CronJobRun` failed through the Django shell before restarting the queue. Primary resume responses are checkpointed (see recovery below). Automatic model-request retries are still deferred; recovery does not promise exactly one
provider charge across network failures.

## Finish a saved generation result

Open **Background Work → Review saved generation results**, or the matching
link on an application. Each new primary resume attempt records its inputs,
resolved prompt, model, response and usage. **Download saved data** exports the
attempt as JSON; Export My Data also includes `generation_checkpoints.json`.
Existing historical resumes are not retroactively assigned invented attempts.

After an interrupted worker stops or its lease expires, **Finish saved result**
uses the stored response to create missing resume text/PDF and run local ATS
checks. It makes no model request and does not rerun model QA. Repeated or
concurrent finalization reuses the same resume and initial PDF and preserves
later edits. If PDF rendering failed after saving text, recovery finishes the
PDF on that same resume. An intentionally deleted resume is not recreated.

Primary-response usage is recorded once when the response is saved, including
malformed responses kept for inspection. An interrupted QA call is not retried
automatically. A missing response can still mean the provider completed or
charged for a request before the process died; there is no exactly-once charge
guarantee across that gap. Preprocessing/QA response checkpoints are not included.
Selecting **Retry generation** still starts a new attempt and may incur a charge;
check saved results first. Apply the new migration before restarting workers.

## Monitor background work

Open **System → Background Work** to see your resume queue, gap analyses,
rejection retrospectives and background jobs in one paginated list. Active work
appears first, with status, available item counts, heartbeat health, errors and
links to results. Refresh the page to update it. Resume items have retry/cancel
controls; individually owned background workers can be stopped. Shared queue
workers cannot be stopped through this page. Other users' items and shared
worker progress labels are excluded.

Resume work runs oldest-first. Gap analysis and rejection retrospectives share
an oldest-first schedule so neither type indefinitely blocks older work of the
other type. Legacy items without a queued timestamp use their creation date.
If a worker fails before acquiring its lease, startup retry delays increase
from 30 seconds to a maximum of 15 minutes. The watchdog resumes startup attempts
after the delay; queued work is preserved. A successfully claimed worker resets
this startup failure sequence. These delays never automatically replay an
interrupted model request.

## Record and transcribe interviews

**Interviews** in the sidebar records a call from your browser as two separate tracks — the meeting's audio and your microphone — uploads them to your own server while you talk, and transcribes them locally with Whisper (`faster-whisper`). Nothing joins the call, so the other side sees nothing. The transcript is labelled *You* / *Them*, with talk-time, filler-word and question lists, and the recording can be linked to an application.

- **Capturing the meeting's audio:** route it through a loopback device (BlackHole on macOS, VB-Cable on Windows, a PipeWire sink on Linux) or share the meeting's browser tab in Chrome/Edge. The record page has a **Browser tab / Loopback device** switch with the matching steps right beneath it, the in-app **Setup guide** compares the two, and **Test levels** on the record page shows live meters before you start.
- **Already have a recording?** Use **Upload audio** (m4a, mp3, wav, webm, mp4…). One mixed file works; separate *them*/*you* files give speaker labels.
- **Transcription engine:** `pip install -r requirements-transcription.txt` (already in the local Docker image). The model (`WHISPER_MODEL`, default `small`) downloads the first time you transcribe and then works offline. Without the engine, recordings are kept and wait in the queue.
- **Capacity:** transcription is CPU-heavy, so by default one recording is transcribed at a time and the rest wait their turn (capturing is never limited). `WHISPER_WORKERS` (1-8) lets several run at once, each with its own copy of the model in memory, and `WHISPER_CPU_THREADS` sets the threads per job (default: the CPU cores shared between the workers). To size these with real numbers, time your own machine: `python manage.py benchmark_transcription --file clip.m4a --parallel 2` (a few minutes of real speech; `--recording ID` reuses an interview). It reports speed versus real time, memory, and whether the extra workers raise throughput.
- **Consent:** each recording asks you to confirm you're allowed to record it, with an optional note. Recording laws and employers' interview terms vary — that decision is yours.
- AI analysis of the transcript (questions, feedback, follow-ups) is planned; the page shows what it will cover.

## Generate resumes locally with Ollama

1. Install [Ollama](https://ollama.com/) and download a local text-generation model
   with `ollama pull MODEL:TAG`. Start Ollama (`ollama serve` if it is not already running).
2. In **Settings**, set **Ollama server address** to `http://localhost:11434` and save.
   Installed models appear as **Ollama (local)** in the model list. No OpenRouter key is required.
3. Choose an Ollama model on **Generate Resume**, or copy its ID (`ollama/MODEL:TAG`)
   into **Primary Model**. Set **Batch Model** to the same ID for queued/batch generation,
   or leave Batch Model blank to inherit Primary Model.

Ollama resume runs use the selected local model for master-resume selection,
JD preprocessing, structured resume generation and text QA, even if a cloud
Utility Model is configured. Errors never trigger a cloud generation fallback.
PDF rendering, ATS checks, revision history and generation snapshots work as
usual. Tokens are tracked with zero API cost. Local batches run sequentially;
OpenRouter's asynchronous Batch API is not used. Other workflows, such as Gmail,
advisor tools or company discovery, keep their existing provider configuration.

The integration uses Ollama's native [chat API](https://docs.ollama.com/api/chat)
with JSON-schema output and [installed-model listing](https://docs.ollama.com/api/tags).
It requests a 32,768-token context; use a model and machine with enough memory.
Generation can take several minutes. Live generation text appears after a local
response completes. Empty, truncated and malformed responses fail visibly.

For Docker Desktop, use `http://host.docker.internal:11434`. The address is reached
from the Django/worker host, so `localhost` inside a container refers to that
container. On Linux Docker, configure a host-gateway mapping or an Ollama service
on the same Docker network and use its reachable address. Ollama must listen on
an interface reachable from that network; keep access limited to your trusted
machine/network. The server URL is stored separately for each QuickResume user.


## Review Gmail updates and undo decisions

New Gmail syncs create proposals under **Gmail Review**; they no longer move
application stages or file messages automatically. Each proposal preserves the
account/message identity, sender, subject, received time, model summary and
rationale. Raw email bodies are not saved. Ambiguous or unmatched candidates
stay in the review inbox for manual matching or dismissal.

Choose an application and stage, then **Accept update**. The choices show current
application stages. Moving backwards requires the explicit regression checkbox.
If the application changed after the review page loaded, reload before accepting.
Duplicate acceptance creates no extra event or log. Existing Gmail history is
retained; old processed messages are not retroactively turned into proposals.

**Undo acceptance** restores the prior stage through a new audit event only when
no later stage event exists. If later work intervened, make a manual correction
instead. Undo retains logs and does not reverse Gmail filing or analyses already
queued/started after a rejection. Accepting an update already at the selected
stage records the review but does not invent a stage transition.

In Settings, **Label accepted rejection emails** and **Archive accepted rejection
emails** are separate options, both off by default. Filing runs only after an
accepted rejection; a filing failure is shown on the review without rolling back
the accepted stage. Filing in progress when a worker stops may have an uncertain
outcome; it is not automatically replayed. No email is sent. Reviews survive a
Gmail disconnect and are included in Export My Data (`gmail_reviews.json`).
Apply the Gmail review migration and restart workers when upgrading.


## Setup checklist and operational health

Open **Setup & Health** (`/setup/`) from the dashboard or System sidebar. The
account-scoped checklist guides you through importing an active master resume,
adding a JD, choosing a model, generating a resume, and reviewing a current PDF.
A missing file, stale PDF or unverified legacy PDF does not satisfy the final
step; regenerate it from its resume page. Checklist completion reflects saved
artifacts, not proof that you personally reviewed or submitted them.

**Check primary connection** and **Check batch connection** run only when clicked.
They verify the selected Ollama model is installed, or verify the OpenRouter key
and selected model's catalog entry. They do not send source content, generate a
resume, or incur model-generation charges. They do not guarantee model quality,
capacity or credit balance. Ordinary setup page loads do not contact providers.

The recovery watchdog records its last pass, including idle passes. Setup and
Background Work show a recent, error, stale (over two minutes), or unknown
heartbeat. A one-shot `recover_workers` run does not advertise ongoing health.
Multiple installations sharing the same database report the latest observed
watchdog pass; this is not per-host monitoring or proof that every worker is healthy.
Run migrations and restart/rebuild services to enable this heartbeat after upgrading.

**Manual Jobs** (`/surveillance/cron/`) is the renamed Cron Jobs page; its URL and
run history remain unchanged. The separate job-posting browser is at
`/surveillance/jobs/`. Starting a manual command never creates a schedule.
`deploy.sh` installs external schedules for Gmail sync (every three hours) and
GC Jobs scraping (nightly at 05:30, in the server's cron timezone); the app does
not inspect whether those schedules are active. Local/Docker runtime watchdogs
only recover workers and wake queued work, not schedule new scraping or inbox scans.

## Candidate evidence and claim review

Open **Evidence Library** (`/evidence/`) to save achievements, skills, projects,
credentials or metrics. Select a master resume and paste an exact excerpt to
preserve a source snapshot and character span. Statements without excerpts are
self-attested. Corrections create new evidence versions; earlier review snapshots
remain readable and exportable.

Each tailored resume has **Claim review**. Review every nonempty line except
section headings, link current evidence or explicitly self-attest, and explain
why the whole statement is accurate. Simple hints call attention to numbers,
dates, credentials and achievements without metrics. These are human review aids,
not a factual verifier; no model calls or invented metrics are involved.

Approval is bound to one immutable resume revision and freezes its decisions.
Edits require a fresh review. Superseded evidence blocks a new approval and shows a
warning on existing reviews, including approved ones. Historical reviews can be
selected on the review page. Approval records human judgment, not independent
verification, and does not gate exports or submissions.

On **Generate Resume**, optionally select up to 20 current evidence entries
(32,000 characters of serialized statements and excerpts maximum). Selection
confirms those facts for that request; it does not approve generated claims.
Only selected statements and excerpts are added to the primary model prompt,
including for local Ollama. Full source snapshots stay in generation provenance
and are not appended to the prompt. The selected master resume is still sent as
usual. Review source excerpts before selecting them for a remote provider.

The background worker rejects unavailable or superseded selections before
preprocessing rather than silently substituting corrected facts. At preparation,
it captures immutable evidence versions in generation inputs and checkpoints.
Corrections after that point do not rewrite an in-flight request. Recovery uses
the saved response and snapshots. The claim review page shows the evidence
originally supplied, without automatically linking or approving claims.

The single Generate Resume page offers evidence selection; bulk and automatic
queue flows still use their existing inputs by default. Both synchronous and
native batch providers carry explicitly selected evidence through the shared
pipeline. Prompt instructions request factual context preservation, omission of
conflicting additions, and clarification questions instead of invented metrics;
model compliance still requires human review. Evidence, claim decisions and
approvals are included in Export My Data.

## Guided section editing

Open **Section editor** on a tailored resume to compare the source resume, job
posting and current draft. Captured generation inputs are shown when available;
legacy drafts label their current source/posting as a fallback. Sections follow
`## HEADING` markers, with the contact/introduction block handled separately.
Documents without these markers are treated as one section.

Load a section, edit its text, explain the job relevance and factual basis, and
optionally link evidence. Saving creates a proposal and a diff without changing
the draft. Accepting splices only that section and creates a revision; rejecting
leaves the draft untouched. Acceptance rejects changed target sections and
corrected evidence. A proposal can still be accepted after edits elsewhere when
its section is uniquely identifiable and its text is exactly unchanged. Reload
the editor first: submissions from older browser versions still fail safely.

Undo reverses only that proposal's section, preserving edits to other sections.
It remains available after unrelated changes when the applied section is still
uniquely identifiable and unchanged. Duplicate headings, removed sections and
structural changes use the conservative fallback: the full document must match
the relevant saved revision. Changes inside the target section block acceptance
or undo. No fuzzy matching is used. Each decision records the actual revision it
was applied to, the resulting revision, and any undo revision. Legacy proposals
retain compatibility without fabricated historical metadata. Revision history
remains available for conflicts that need manual resolution. Existing PDF/QA/claim checks follow the standard
revision invalidation rules. Proposals and decisions are included in data export.

The editor also offers **Generate section suggestion** for the loaded section.
Choose a synchronous OpenRouter or `ollama/` model, describe the desired change,
and optionally select evidence. It sends the section, captured source resume/job
(or labeled current fallbacks), editing instruction and selected evidence to that
provider. Suggestions run in private background workers and become reviewable
proposals; they never alter the draft automatically. Manual proposals make no
model calls. An accepted proposal is not an automatic claim approval.

Each AI request snapshots its inputs and records its response and usage once.
Duplicate form submissions reuse their request ID. An interrupted or timed-out
call is never automatically repeated: the provider may have charged for it.
If a response was saved before interruption, **Recover saved response** creates
the proposal without a new provider call once the worker stops or expires.
Invalid responses remain saved, including suggestions that change section
boundaries. A changed target section makes a completed suggestion stale and
prevents its acceptance; unrelated section edits can be preserved. Stop running suggestions in Background Work and refresh the editor
for progress. The editor shows the 20 latest requests; full request records are
included in Export My Data. Native batch-only models are not supported for
individual section suggestions.

## Approved resume packets

Use **Export approved resume packet** on the resume or Claim Review page to
download a ZIP containing a freshly rendered PDF, an editable DOCX, plain-text
form copy, and `manifest.json`. Complete and approve claim review for the current
revision first. Changed drafts, missing claim reviews, and corrected or missing
linked evidence block packet export. Existing individual PDF downloads retain
their current behavior.

Every format derives from the same frozen approved revision through the existing
resume display parser. The DOCX uses native headings, paragraphs, emphasis and
bullets with Letter-size pages; it does not embed a PDF or use layout tables.
Before creating the ZIP, the exporter compares complete ordered Word text and
normalized PDF text with the shared document blocks. Failures return no partial
packet. The manifest identifies the job, resume revision, content hash, approval
time, each file's checksum/size, and verification results. These checks confirm
text consistency, not independent factual truth or a screening probability.

A new edit made during rendering does not change the snapshot being exported;
the manifest still identifies the originally requested approved revision.
Internal notes, prompts, assessments and evidence-source documents are excluded.
Downloading neither records a submission nor replaces the current stored PDF.
Packet creation runs locally in the app without a model call, uses temporary
files, and does not require LibreOffice in production. Word and PDF pagination
may differ. A synthetic two-page fixture was rendered and visually inspected in
both formats during development; review final layout for your own content too.

For a combined packet, open the cover-letter editor, approve the exact saved
letter/resume pair, then choose **Export approved application packet**. The ZIP
contains separate PDF, editable DOCX and plain-text files for both documents,
plus a manifest with both revision identities, approval identity and file hashes.
The existing **Export approved resume packet** action continues to produce only
the resume.

Combined export requires current resume claim approval and evidence, and a human
consistency review of the exact cover-letter/resume pair. Missing letters, changed
versions, corrupt revisions and text verification failures block the entire export.
The files are freshly rendered from one frozen snapshot, so an edit during rendering
does not mix document versions or overwrite stored PDFs.

Packet cover letters contain only the saved, reviewed text. Enter any desired date,
address, subject and contact details in the editor before approving. The standalone
cover-letter PDF retains its existing automatic header; packet formats add no new
header text. One-page and two-page synthetic cover letters were visually checked
in PDF and rendered DOCX, including accented characters and multi-line signatures.
Human review is an attestation, not automatic factual verification across documents.

## Cover-letter revisions and review

Open **Edit and review cover letter · History** from a tailored resume. Save a
manual letter or edit a generated draft; each changed text creates a new revision.
Regeneration preserves earlier versions, and stale editor windows cannot overwrite
newer text. Copy text from history into the editor to restore it as a new revision.
Earlier PDFs remain downloadable from history, with legacy files labeled unverified.
Edits clear the current PDF; use **Render saved letter PDF** before downloading it.

Review the saved letter alongside the resume, first completing the resume claim
review. Record how you checked contact details and factual claims. Approval is a
human attestation for that exact letter/resume pair, not automated verification.
Editing either document requires a new pair review; corrected resume evidence
also marks the earlier review as needing attention. Earlier reviews remain visible.
Export My Data includes letter revisions, their PDFs and review records.

Generation snapshots preserve the resume version and sent text, job text, model
and user story. If either document changes during a model call, the response page
shows the generated text for manual recovery without overwriting the current draft.
These responses are not yet durable background checkpoints.


## Government screening workspace

Open **Screening questions** from an application's detail page. Government posting
imports now create a private workspace with a frozen copy of the imported text,
listing type and closing instant. Existing applications can start a workspace from
their current job description. Later posting refreshes and JD edits do not silently
rewrite its source; the workspace warns when the current JD differs.

Add each exact screening question under **Essential** or **Asset**, paste a supporting
excerpt from the saved posting, and record the supplied word or character limit.
Question wording, excerpts, offsets and limits remain fixed. To correct a question,
archive it and add a replacement; archived questions and answer history remain
accessible and can be restored.

Draft answers can be saved with missing evidence or over the limit, with visible
warnings. To mark a revision human reviewed, provide non-empty text, current evidence
from your library, review notes, and an answer within the supplied limit. Each save
appends an answer revision; stale browser saves cannot overwrite newer work. Evidence
snapshots survive later corrections or deletion, which flag the current answer for
review. Revisions do not inherit a checked approval checkbox.

Character counts use Unicode code points and normalized line breaks; word counts
split on whitespace. The employer's form may count differently, so check there before
submission. New imports retain the original deadline text, recognized source timezone, and
normalization assumptions alongside the closing instant. Date-only deadlines explicitly
show the assumed 23:59 Eastern time; older imports keep their unknown provenance.
Screening snapshots freeze this metadata, and reviewed packet manifests preserve it.
An inventory stays labeled as an inventory. Older manually created workspaces show
unknown listing type and deadline rather than inferring them from prose.

This slice is manual preparation: it makes no model calls and does not submit answers.
Export My Data includes owner-scoped workspace, question and answer history.
**Find suggestions** extracts explicitly labeled English essential/asset sections
from the frozen posting locally. Consecutive explicit `Question 1`, `Question 2`
blocks become separate suggestions with their own instructions and limits. Sections
with introductory/shared instructions or uncertain numbering stay intact;
select **Review in question form**, confirm the employer's wording, split multiple
questions, and verify any suggested limit before adding it. Ambiguous limits stay
blank. Suggestions overlapping already linked excerpts (including archived questions) are omitted. The helper
reads sections up to 20,000 characters and shows at most 20 suggestions; unsupported layouts still need
manual entry. Preview and selection do not create questions or answers. Model-assisted
question-level extraction remains follow-up work.

Use **Export reviewed screening packet** in the screening workspace to select an
approved resume, with an optional approved cover letter. The ZIP includes the usual
document formats, one plain-text file containing each active answer exactly, and a
JSON question index preserving question wording, supplied limits and answer revision
identities. The manifest records the screening source hash and hashes of every file.
Private evidence statements, source documents and review notes are excluded.

Every active question must have a reviewed, non-empty answer with current evidence
and a satisfied supplied limit. An added/archived question, a new answer revision,
a changed selected document, or a mismatch with the current JD blocks stale export
requests. Rendering uses one frozen snapshot; later edits cannot mix versions in a
packet. Archived questions are excluded. Downloading does not record submission or
assert that the employer's eligibility criteria have been met.


## Model evaluations

Staff users can open **System → Model evaluations** (`/evaluations/`) to inspect
shared evaluation runs. The dashboard makes no provider calls. It separates failed
or empty outputs, missing/invalid scores and faithfulness concerns from per-dimension
means, recorded candidate cost and observed latency. Judge costs and uncertain failed
call charges are not included in the cost total.

New `run_eval` runs freeze their selected test cases, dataset fingerprint and judge
rubric fingerprint. The detail page shows those original inputs, output, retained
system prompt and judge reasoning. Legacy runs remain explicitly unknown and cannot
pass comparison. Staff can append human agreement/disagreement checks with evidence
notes; changed output or judge results invalidate prior checks.

Compare a run with a baseline on the dashboard, or use the no-provider-call gate:

```bash
python manage.py check_eval_regression --baseline 1 --candidate 2
```

The command exits nonzero for incomparable or blocked runs. Passing requires the same
frozen dataset/rubric, candidate model set and judge model, exactly one valid scored
output per case/model, no generation failures or faithfulness concerns, no case-level
score decreases, and at least one current agreeing human spot-check per model in each
run with no current disagreements. This is a strict fixed-fixture gate, not statistical
proof or a real-world hiring prediction. Cost/latency remain visible diagnostics rather
than quality tradeoffs. Prompt experiments should be described in run notes and checked
against retained prompts; full generation configuration provenance and provider/judge
cost accounting remain follow-up work.

To populate results, administrators use `seed_test_cases` and `run_eval`. **`run_eval
--dry-run` still makes paid provider calls** for one test case; it is not an offline
preview. No live evaluation is launched by opening the dashboard.
---

## Surveillance — Automated Company Discovery

The `surveillance` app tracks companies and scrapes their careers pages for job postings. Companies can be added manually, imported from a CSV, or **discovered automatically** by sweeping Brave Search.

### How it works

`discover_companies` queries Brave Search across every combination of a Greater Toronto Area city and a SaaS/software industry keyword (`GTA_CITIES x SAAS_KEYWORDS`, ~1,225 combinations), excluding known directory/aggregator sites (Crunchbase, LinkedIn, G2, Indeed, etc.). Each result is:

1. Filtered — obvious non-company pages (listicles like "10 Best…", blog/news posts, directory sites) are skipped.
2. Turned into a candidate company name (from the page title, falling back to its domain).
3. Deduped against both existing companies and anything already discovered earlier in the same run.
4. Saved as a new `Company` row with `enrichment_status=pending`, ready for the Brave Answers enrichment lookup (`enrich_companies_via_brave` — careers URL, ATS, description) — triggered manually, either from the in-app "Enrich via Brave" button or the Manual Jobs dashboard. No enrichment timer is installed by this workflow. Note: Brave Answers is a separate paid plan from the regular Search plan used by the sweep above (brave.com/search/api) — a Search-only key works for discovery but gets rejected for enrichment until Answers is subscribed too.

Run it manually:

```bash
python manage.py discover_companies --limit 5 --dry-run   # preview without creating anything
python manage.py discover_companies                       # full sweep
```

| Flag | Description |
|---|---|
| `--output` | Path to a JSONL audit log of raw per-query results (default: `surveillance_discovery_results.jsonl`). |
| `--delay` | Seconds between queries, floored at 5 (default: 5). |
| `--skip` / `--limit` | Resume an interrupted run / stop early for a quick test. |
| `--dry-run` | Run filtering, name extraction, and dedup, but don't create `Company` rows. |

It's also available from the in-app **Manual Jobs** dashboard (`/surveillance/cron/`) as "Discover Companies," alongside the other surveillance jobs (Greenhouse/Lever/Ashby/BambooHR/SmartRecruiters/Rippling/Workday sync, enrichment) — every launch from that page is manual; deployment-managed schedules are configured separately. Requires `BRAVE_SEARCH_API_KEY` to be set (Settings page or `.env`).

---

## Brave Extension — JD Clipper

The `brave-ext/` directory contains a Brave/Chrome extension that lets you clip a job posting directly from any web page and push it to your local QuickResume instance with one click.

### How it works

1. You open a job posting in Brave.
2. You click the extension icon and press **Pick Element on Page**.
3. You hover over the job description element on the page (it highlights in blue) and click it.
4. The extension sends the element's HTML to OpenRouter, which extracts the job title, company, and description text into structured JSON.
5. That JSON is pushed to your local QuickResume server (`/api/job-descriptions/push/`).
6. A green **✓ JD Added** toast appears on the page confirming success.

### Loading the extension in Brave

1. Open `brave://extensions` in Brave.
2. Enable **Developer mode** (toggle in the top-right corner).
3. Click **Load unpacked**.
4. Select the `brave-ext/` folder from this project.

The extension icon will appear in your toolbar. Pin it for easy access.

### Configuration

Click the extension icon to open the settings popup:

| Setting | Description |
|---------|-------------|
| **OpenRouter API Key** | Your key from [openrouter.ai/keys](https://openrouter.ai/keys). Required. |
| **Model** | The OpenRouter model used to parse the HTML. Defaults to `meta-llama/llama-3.2-3b-instruct:free`. Recommended: `google/gemini-flash-1.5-8b` for more reliable JSON extraction. |
| **QuickResume URL** | Base URL of your QuickResume server, e.g. `http://localhost:8000` locally (any localhost/127.0.0.1 port works, whichever way you launched it) or `https://your-domain` in production. |
| **QuickResume API Key** | Optional. Only needed when the server is *not* running in `LOCAL_MODE` — a personal push token, generated on the Settings page, that ties the pushed job description to your account. Leave it blank for a single-user local server; the push is accepted with no key when `LOCAL_MODE=True`. |

Settings are saved automatically when you click out of each field.

If you point the extension at a non-localhost URL, also add that origin to
`host_permissions` in `brave-ext/manifest.json` and reload the extension —
Chrome/Brave only let extensions bypass CORS for origins listed there. Any
`localhost`/`127.0.0.1` port is already covered.

### Requirements

- The Django server must be running and reachable at the URL configured above.
- A valid OpenRouter API key and a matching QuickResume API key must be set in the extension popup.

### Reloading after changes

| File changed | Action required |
|---|---|
| `manifest.json` | Reload extension on `brave://extensions` |
| `background.js` | Reload extension on `brave://extensions` |
| `content.js` | Reload extension + refresh the target page |
| `popup.html` / `popup.js` | Close and reopen the popup — no reload needed |

