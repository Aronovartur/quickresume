# QuickResume: capability assessment and feature roadmap

Assessment date: September 24, 2026. Source baseline: `d93993a`.

This is a product roadmap grounded in the current repository, not a claim that all integrations have been verified live. It assumes the primary audience remains individual job seekers using a private, self-hosted workspace. Priorities should be revisited if the intended audience becomes agencies, coaches, or a hosted multi-tenant service.

## Recommended direction

Develop QuickResume into a **trusted application workspace**: help a candidate select worthwhile jobs, build truthful application materials, record exactly what they submitted, and use reliable history to prepare for the next step.

The project already has substantial feature breadth. The highest-value next investment is connecting and strengthening those features, especially document revision history, evidence-backed tailoring, submission tracking, and job execution reliability. More generated resumes should not be the primary success measure.

Proposed primary metric: median time from selecting a job to approving an application packet, measured alongside document correctness, user correction rate, and confirmed submission counts. Interview outcomes are valuable secondary signals, but cannot establish that a particular model or resume caused an outcome.

## Current capabilities

“Implemented” below means there is supporting application code; it does not imply a successful end-to-end test against external providers during this assessment.

| Area | Implemented capability | Product implication |
|---|---|---|
| Candidate material | Multiple role-specific master resumes, defaults, duplication, PDF/DOCX import, editing | A useful foundation for a reusable candidate evidence library |
| Tailoring | OpenRouter integration, structured JSON generation, configurable prompts/models, automatic queueing, batch generation, usage/cost recording | Core generation is already substantial; prioritize controllability and reproducibility |
| Documents | Resume editing, PDF generation/download, cover-letter generation/PDF, attached links | Expand consistency and application packet completeness before adding decorative templates |
| Quality | Deterministic PDF parse checks, separate JD keyword coverage, fit analysis, LLM QA with explicit inconclusive status, template checks in CI | Extend existing checks; do not rebuild an “ATS score” feature |
| Applications | Eight stages, board/detail views, notes, live-pipeline funnel and timeline summaries | Needs explicit submission records and durable stage events for historical analysis |
| Job discovery | Company discovery/import/enrichment; Greenhouse, Lever, Ashby, Workday and custom scraping; PostgreSQL full-text search | A broad discovery foundation; freshness and relevance now matter more than connector count |
| Government jobs | Federal ingestion, Ontario browser capture, qualifications extraction, listing types, deadlines, private import-and-tailor handoff | A distinctive basis for structured government application packages |
| Browser capture | Brave/Chrome and Firefox extensions, JD push endpoint, duplicate handling | Improve capture feedback and source context instead of starting another extension |
| Advisor | Tool-based job search/details, shortlist, application lookup, resume/JD context | Extend this into structured preparation and next-action workflows |
| Learning | Candidate profile analysis, accept/reject suggestions, rejection retrospectives, prompt-performance analysis | Valuable groundwork, but learning needs better evidence about submissions and stage history |
| Gmail | OAuth, message deduplication, batch classification, stage changes, summaries, rejection-label handling | Add review, provenance, and undo before increasing automation |
| Model evaluation | Frozen evaluation inputs, staff dashboard, human spot-checks, case-level regression gate, recorded candidate cost and latency | Compare fixed-fixture quality without hiding faithfulness failures in averages |
| Ownership and portability | Owner-linked private records, authenticated document downloads, local mode, data ZIP export excluding live secrets | Preserve these strengths; add restore and stronger credential lifecycle handling |
| Operations | Django/PostgreSQL, server-rendered UI, Docker/native launchers, subprocess jobs, tests and CI | Supports incremental delivery without requiring a frontend rewrite first |

Primary sources: [resume models](../resume/models.py), [routes](../resume/urls.py), [generation](../resume/services/generation.py), [structured output](../resume/services/resume_json.py), [advisor tools](../advisor/services/tools.py), [government jobs](../govjobs/README.md), [model evaluation](../model_gym/models.py), and [data export](../resume/services/data_export.py).

## Findings that determine the order of work

1. **Downloading is treated as submitting.** `download_pdf()` moves a `resume_ready` application to `applied`. A person downloading a draft can therefore create an inaccurate application record. Export and confirmed submission need separate actions. [Source](../resume/views.py)
2. **Submitted artifacts are inferred rather than recorded.** Rejection analysis selects the newest resume with a PDF as the resume “actually sent.” It can analyze a later revision instead of the submitted version. Advisor context also defaults to the newest resume. [Sources](../analysis/services/post_mortem.py), [advisor context](../advisor/services/tools.py)
3. **Historical analysis lacks structured history.** Applications store current stage and its latest change time; notes are free text. The funnel explicitly describes the live pipeline, and cannot retain the fact that a subsequently rejected candidate previously interviewed. The retrospective's timeline helper supplies creation/current-stage dates, not the full sequence its prompt anticipates. [Sources](../resume/models.py), [insights](../resume/services/insights.py), [retrospectives](../analysis/services/post_mortem.py)
4. **Editing and artifacts can diverge.** Edit and quick-save paths update resume content in place. They do not themselves regenerate the PDF or invalidate its associated checks. A revision-aware document lifecycle would prevent old files or scores from appearing current. [Source](../resume/views.py)
5. **Queue reliability is partially implemented.** Workers atomically claim queued applications; launcher logic now marks interrupted calls for review and starts untouched queued items when no running worker record exists. This is a foundation to extend with leases, heartbeat-based recovery, retry policy, and idempotent finalization—not a project with no queue at all. [Sources](../resume/management/commands/process_resume_queue.py), [launcher](../surveillance/services/job_runner.py)
6. **There is documentation drift.** The ATS/JD/insights spec still says “proposed,” despite implementation. README references signup, but the root routes do not expose signup. README mentions Word export, while the inspected user routes expose PDF exports and DOCX import, not a DOCX download flow. The Next.js document is a draft replacement contract, not the implemented architecture. [Sources](specs/ats-jd-insights-spec.md), [root routes](../quickresume/urls.py), [resume routes](../resume/urls.py), [rebuild spec](../NEXTJS_REBUILD_SPEC.md)

## Release 1 — trustworthy records and reliable work

Implementation progress: the first R1 slice adds explicit submission records,
preserved document copies, stage history, shared manual/Gmail/generation/admin
transitions, export support and submission-aware advisor/retrospective context.
Historical applications receive a baseline without invented prior events.
The next slice implements R2 for resume drafts: immutable text revisions,
comparison/restoration, stale-editor conflict detection, version-specific PDFs
and checks, and generation-input snapshots for synchronous and batch runs.
Old PDFs are labeled unverified; editing marks them stale rather than guessing
their correspondence to text. The first R3 slice adds exclusive worker leases,
independent heartbeats, expired-worker recovery, commit-safe queue launches,
cooperative cancellation, and owner-scoped resume retries. Interrupted calls are
marked uncertain and require review rather than being automatically replayed.
A watchdog wakes untouched queued work. The next R3 slice adds an owner-scoped,
paginated Background Work page, oldest-first resume scheduling, and oldest-first
scheduling across both analysis types. Failures before a worker acquires its
lease use startup delays of 30 seconds through a 15-minute cap; queued items
stay intact. Primary resume responses now have durable checkpoints, including
raw output, input snapshots and usage. A user can finish a saved result without
another model call; per-attempt locking reuses one resume and initial PDF, even
under concurrent finalization. Sequential and OpenRouter batch items use stable
attempt identities. Automatic model-request retries and checkpoints for
ancillary model calls remain deferred. R4 now adds an owner-scoped review inbox for future Gmail matches, including
unmatched candidates. Acceptance records message identity, summary, rationale
and an actor-attributed event; stale decisions and unconfirmed regressions are
rejected. Undo appends a compensating stage event only when no later stage event
exists. Rejection labeling and archiving are independent opt-ins, applied only
after acceptance. R5 now supplies an account-scoped setup checklist, explicit
no-generation provider checks, and an idle-watchdog heartbeat with stale/error
states. The former Cron Jobs page is labeled Manual Jobs, and documentation
distinguishes manual launches, recovery work and externally installed schedules. Cover-letter revision editing and human consistency review are now added in the R8 slice below;
confirmed submission copies remain preserved by R1.

Deliver these foundations before expanding autonomous behavior. P0 means required for this release; P1 means next priority. Size is relative: S = bounded change, M = a workflow spanning several components, L = cross-cutting schema and workflow work. These are not calendar commitments.

| ID | Priority / size | Feature and user deliverable | Acceptance criteria | Dependencies |
|---|---|---|---|---|
| R1 | P0 / M | **Explicit submission and event history.** “Mark submitted” records date, destination, selected resume/cover letter and a durable stage event | Download never changes application stage; UI and Gmail changes use the same transition service; events record prior/new stage, actor/source and time; corrections preserve audit history | None |
| R2 | P0 / L | **Immutable revisions and generation provenance.** View, compare, restore, and pin exactly what was submitted | Each generation snapshots source resume, JD, resolved prompt, model/settings and output; editing creates a new revision; PDFs and checks reference its hash/version; outdated artifacts are clearly marked; later edits never change submitted packets | Can start independently; integrate with R1 |
| R3 | P0 / L | **Recoverable background work.** One status view with progress, retry and cancellation | Terminate a worker during generation and demonstrate recovery; expired leases are reclaimed; retries have bounded backoff; repeated finalization creates one artifact per attempt identity; completed provider work is checkpointed where possible; cancellations are visible | Existing queues and job records |
| R4 | P1 / M | **Gmail review and undo.** An inbox of proposed application updates with supporting summaries | Ambiguous matches require review; accepted updates retain message identity and rationale; stage regression is explicit; undo restores prior state through an event; Gmail label/move behavior is separately configurable | R1 |
| R5 | P1 / S–M | **Onboarding and operational clarity.** Setup checklist, provider check, worker health, accurate documentation | A new user can import a resume, capture a JD and export a PDF through one guided path; failed prerequisites identify the next action; manual jobs are distinguishable from actual schedules; documented routes match the app | R3 for worker health |

R1 should not fabricate historical events during migration. Existing records should be labeled as imported/current-state history; a user may confirm a submission date and artifact when known. Older generated documents without input snapshots remain explicitly unreproducible.

R3 now processes waiting items oldest-first, so new assignments cannot continually jump ahead of older work. Per-user concurrency limits or round-robin scheduling remain options before increasing worker concurrency. A worker cannot promise exactly one external API charge after every network failure; distinguish an uncertain provider result from a safe retry.

**Release gate:** a candidate can edit, export, submit, regenerate and later review an application without losing the submitted version; a crashed worker does not strand it indefinitely.

## Release 2 — better application deliverables

| ID | Priority / size | Feature and user deliverable | Acceptance criteria | Dependencies |
|---|---|---|---|---|
| R6 | P0 / L | **Candidate evidence library and claim review.** Reusable achievements, skills, projects and approved metrics, linked to resume claims | New claims link to source evidence or are marked unverified; unsupported dates, credentials and numbers are flagged; users can correct evidence and approve a draft; missing metrics trigger questions rather than invented values | R2 |
| R7 | P0 / L | **Guided tailoring editor.** Source/JD/draft comparison with section-level suggestions | Users accept/reject individual changes and undo them; unchanged sections survive regeneration; each change shows its evidence and relevance; all checks reflect the active revision | R2, R6 |
| R8 | P1 / M | **Complete application packet.** Consistent resume, cover letter, plain-text form copy and real DOCX export | All formats derive from the same approved revision; contact details and factual claims agree; document fixtures preserve reading order and avoid clipped text; packet names and manifest identify the job and revision | R2; extend R6 checks across formats |
| R9 | P1 / M | **Government screening workspace.** Essential/asset qualification matrix and evidence-linked screening answers | Separate essential from asset qualifications; reference posting excerpts and candidate evidence; preserve question wording/length constraints when supplied; distinguish inventories from competitions; display the source deadline/timezone; missing evidence stays visible | R6, R8, existing government capture |
| R10 | P1 / M | **Evaluation dashboard and regression gates.** Compare models/prompts by faithfulness, usefulness, cost and latency | Run a fixed, versioned dataset; show failures and faithfulness violations separately from averages; spot-check judge findings against human labels; prevent quality regressions from being hidden by a higher combined score | R2, existing `model_gym` |

R6 first slice is implemented: an owner-scoped evidence library with exact source snapshots/spans, append-only corrections, per-line human claim reviews with evidence snapshots or explicit self-attestation, deterministic number/date/credential hints and missing-metric questions, revision-bound approval, historical review access, and data export. Corrections block new approval against obsolete evidence and warn on existing approvals. Explicit evidence selection now feeds current owner-scoped statements and excerpts into generation, including Ollama. Selections are bounded and revalidated before preprocessing; exact evidence snapshots persist through checkpoints, native batch requests and generated draft provenance. Claim review shows those original inputs without auto-approving or auto-linking claims. This is not automated factual verification and does not gate exports/submissions. Guided section editing, bulk evidence selection and broader claim extraction remain follow-up work.

R7 first slice is implemented: source/JD/current-draft comparison, human-authored section proposals with relevance and evidence snapshots, per-proposal diffs, accept/reject decisions, and section-scoped undo. Accepted proposals splice exact section spans and use normal revision/check invalidation. Changed target sections and superseded evidence block acceptance. Model-generated section suggestions now run through private leased workers with explicit model/evidence selection, immutable input snapshots, durable responses, at-most-once automatic provider execution and saved-response recovery. Suggestions preserve section boundaries and remain pending until accepted; suggestions cannot overwrite newer edits to their target section. OpenRouter synchronous models and Ollama are supported. Independent proposals can now be accepted across later revisions when their uniquely identifiable target sections are exactly unchanged. Undo splices only the applied section and preserves unrelated edits; ambiguous headings or structural changes require an exact document match. Applied offsets and acceptance/undo revisions are recorded, while older browser submissions still fail safely. Richer inline editing remains follow-up work.

R6 should begin with evidence spans in existing source resumes and a small achievement form, rather than a complex knowledge graph. Preserve the current separation between PDF readability and JD coverage. Neither measure should be presented as a probability of passing an employer's screening system.

R8 first slice is implemented: approved resume packets containing freshly rendered PDF, native editable DOCX, plain-text form copy and a manifest with revision/job identifiers and file hashes. All formats use the shared resume parser and one frozen approved revision, with ordered text verification before ZIP delivery. Corrected or missing evidence blocks export; downloads do not mark submissions or replace stored PDFs. A two-page synthetic fixture was visually checked in both PDF and DOCX renders. The next slice adds cover-letter revision history, manual editing/restoration, preserved historical PDFs, version-bound rendering, generation input snapshots, and explicit human consistency approval tied to the exact letter/resume pair. Stale edits and generation finalization cannot overwrite newer documents. Resume claim approval and current evidence are required for pair review; changes to either document require a new review. Historical letters retain unknown source provenance, and legacy PDFs remain unverified. Backup exports include letter history and reviews. Combined application packets now include separate PDF, editable DOCX and plain-text formats for both documents. Export requires current resume/evidence review and approval of the exact letter/resume pair; document identities, approval identity, file hashes and text checks are recorded in the manifest. Packets use only reviewed letter text, without a generated date/recipient/subject. One-page and two-page cover-letter fixtures were visually inspected in PDF and rendered DOCX. Per-claim cover-letter evidence links and automated cross-document inconsistency hints remain follow-up work. Human consistency review is an attestation, not an automated cross-document factual check; conflicting synchronous generation results are shown for manual recovery rather than durably checkpointed.

R9 first slice is implemented: private application-linked screening workspaces with frozen posting snapshots, separate essential/asset questions, exact excerpt offsets, supplied character/word limits, append-only answer revisions and evidence snapshots. Manual review requires current evidence, notes, non-empty text and an answer within the supplied limit; incomplete drafts remain saveable with visible warnings. Stale browser writes are rejected, corrected or removed evidence is flagged, and questions can be archived/restored without losing history. New government imports preserve listing type and the normalized deadline; existing applications start with explicitly unknown metadata. New imports also preserve the original deadline text, recognized source timezone and normalization assumptions. Date-only deadlines explicitly identify the assumed 23:59 Eastern time; older imports retain unknown provenance. Frozen screening snapshots and packet manifests carry this metadata alongside the UTC instant. Backup exports include all owner-scoped screening records. Reviewed screening packets now combine an approved resume, optional approved cover letter, exact per-answer text files and a JSON question index preserving question wording, limits and revision identities. All active answers must pass manual-review/evidence/length checks. Signed selections reject changed question sets, answer revisions and document versions; source/JD mismatches also block export. The manifest includes source and file hashes, while private evidence and review notes are excluded. Local assisted extraction now finds explicit English essential/asset sections in the frozen posting and prefills a review form. It splits consecutive explicit numbered Question labels while preserving each question’s instructions and limits; sections with introductory/shared instructions or uncertain numbering stay grouped. It suggests only an unambiguous supported limit, omits suggestions overlapping already linked excerpts, and requires an explicit save. Signed selections are owner/workspace/source-bound and expire after one hour. Unsupported layouts need manual entry; model-assisted question-level extraction remains follow-up work. This is human preparation and review, not automated eligibility verification or submission.

R10 now provides a staff-only shared evaluation dashboard with separate failure, unscored/invalid and faithfulness counts, per-dimension means, latency denominators and recorded candidate costs. New runs freeze selected test cases and dataset/judge-rubric fingerprints; legacy provenance remains unknown. Judge failures persist and judge responses require strict integer scores and boolean flags. Append-only human spot-checks bind to exact output/source/judge fingerprints. Dashboard and CLI baseline gates require matching frozen inputs and candidate/judge models, complete unique case coverage, no failures/faithfulness concerns, no case-level dimension decreases, and current agreeing spot-checks without current disagreements. No dashboard action launches model calls. Full generation configuration provenance, complete provider/judge cost accounting, statistical thresholds and automated CI baseline selection remain follow-up work. The CLI gate is available for explicit integration; passing is not a real-world quality guarantee.

R8 needs both extraction checks and rendered-file inspection. A DOCX that opens successfully can still have a different reading order, pagination, or facts from its PDF counterpart.

**Release gate:** a candidate can approve a coherent application packet, inspect the basis for its claims, and export matching formats without reconstructing their work in another editor.

## Release 3 — stronger targeting, preparation and learning

| ID | Priority / size | Feature and user deliverable | Acceptance criteria | Dependencies |
|---|---|---|---|---|
| R11 | P1 / L | **Explainable opportunity shortlist.** Ranked jobs using candidate preferences and evidence | Separate hard constraints from preferences; distinguish unknown salary/eligibility from a mismatch; normalize pay period/currency before numeric comparison; explain matches/gaps; preserve source, first-seen/last-seen and deadline context | R6; existing discovery/search |
| R12 | P1 / M | **Saved searches and scheduling.** A digest of fresh, relevant opportunities and due actions | User-selected schedule and quiet settings; deduplicated results; timezone-correct deadlines; source failures visible; schedule behavior consistent across local/Docker/native installs; no new crawling through blocked sources | R3, R11 |
| R13 | P1 / M | **Interview preparation workspace.** Role-specific questions, STAR story bank and evidence-backed practice feedback | Ground questions in the JD and approved candidate evidence; let users save/improve answers; reuse the submitted resume when selected; clearly separate practice feedback from employer feedback | R1, R6, existing advisor |
| R14 | P1 / M | **Historical outcome dashboard.** Cohort funnel, time in stage, source effectiveness and version-linked outcomes | Rejections retain stages previously reached; denominators distinguish confirmed submissions and unknown history; show sample sizes and pending applications; retrospective assertions cite actual evidence; comparisons do not imply causation | R1, R2 |
| R15 | P2 / M | **Practical next actions.** Follow-up reminders, interview tasks and application checklists | Every task has a due date/status/application link; reminders are optional; completing a task is distinct from sending a message or submitting an application | R1, R12 |

For R11, begin with explicit preferences and explainable matching on existing data. Validate shortlist relevance with user feedback before adding a separate embedding index or expanding job sources.

**Release gate:** users receive fewer irrelevant opportunities, can prepare using their actual application material, and can learn from a historically accurate record.

## Parallel maintenance work

- **Credential lifecycle:** app settings and Gmail tokens are persisted in ordinary text fields. Add application-level encryption with keys outside the database, rotation/revocation paths, and redacted logging. Preserve the existing exclusion of live secrets from exports. This is a targeted engineering recommendation, not a completed security audit.
- **Backup and restore:** extend the existing ZIP export with a validated import/restore workflow, schema compatibility checks and a dry-run preview. Verify recovery of relationships and PDFs into a clean instance. A readable export alone is not a tested restore process.
- **Coverage visibility:** CI runs Django tests and PDF template checks, but `.coveragerc` measures only `resume`, `advisor`, and `surveillance`. Include `analysis`, `govjobs`, and `model_gym`; add regression scenarios for cross-feature boundaries rather than chasing a raw test count.
- **Cost controls:** extend existing usage accounting with batch estimates, optional user budgets and per-purpose spend. Reserve estimated budget for concurrent work, reconcile actual usage, and explain uncertain provider charges.
- **Source and extension health:** maintain versioned parser fixtures, capture diagnostics and adapter status. Keep the documented Ontario browser-capture boundary; its live field-label validation remains a documented uncertainty.
- **Accessibility:** verify keyboard navigation and focus states for editing and board workflows; provide an alternative to dragging cards; check readable status/error messages.

## Architecture and scope decisions

Keep the Django application as the default delivery path unless a TypeScript migration is an explicit product constraint. The existing app boundaries and service layer can support the first releases; none of the highest-priority user outcomes inherently requires a frontend rewrite.

The draft [Next.js rebuild contract](../NEXTJS_REBUILD_SPEC.md) is useful prior planning. This roadmap does not silently replace or authorize it. If that rebuild is chosen, map R1–R15 to its requirement IDs, implement them as vertical slices, and require data migration plus PDF/parser behavior parity before cutover. Avoid running a full rewrite and a divergent feature program simultaneously.

Use a few clear domain concepts regardless of stack:

- `ApplicationEvent` for transitions and corrections.
- `GenerationRun` for immutable inputs, prompt/configuration and attempt identity.
- `DocumentRevision` for content and attached, revision-specific checks/files.
- `Submission` for the exact packet sent and the user's confirmed date/destination.
- `EvidenceItem` for candidate-approved source material and claim references.

Centralize transitions so board actions, Gmail, generation completion and future APIs apply the same rules. Preserve the distinction between shared discovered postings and a user's private application workspace.

Defer automatic application submission, broad outbound messaging, coach/team workspaces, native mobile apps, dozens of additional scrapers and elaborate visual templates. They add maintenance or change the audience before the core application record is dependable. Reconsider them using demonstrated demand, not as assumed roadmap commitments.

## Measurement and first implementation backlog

Instrument a baseline before setting numerical improvement targets. Collect product events without copying resume/email bodies into telemetry.

| Outcome | Proposed measure |
|---|---|
| Faster preparation | Median active review time from first draft to approved packet; distinguish active time from worker wait |
| More trustworthy content | Fraction of reviewed claims linked to evidence; unsupported-claim corrections per packet |
| Consistent files | Export attempts with revision mismatch, failed extraction or visible layout defects |
| Reliable work | Completion rate, oldest queued age, recovery time and duplicate finalizations |
| Better targeting | Shortlist items explicitly saved/dismissed, with reasons and source freshness |
| Useful learning | Confirmed submissions reaching screen/interview, grouped by submission cohort and accompanied by sample size |
| Sustainable cost | Total generation, QA and revision spend per approved packet |

Start with these implementation tickets, in order:

1. Separate PDF download from submission; add a confirmed submission action and regression coverage.
2. Add structured application events and route manual/Gmail changes through one transition service.
3. Add document revision identity, stale-artifact indicators, and submission-to-revision links.
4. Snapshot generation inputs/configuration and teach advisor/retrospectives to select submitted versus current material explicitly.
5. Add worker leases, recovery scenarios and idempotent finalization.
6. Deliver a small evidence-linked editor slice for one experience section; measure correction time before expanding it.

## Assessment scope and verification

Reviewed models, routes, generation/rendering services, queue execution, advisor tools, Gmail synchronization, analyses, exports, government-source documentation, tests/CI configuration and existing specifications. Django's `manage.py check` completed with no issues. A source scan found 714 `def test_` declarations across the inspected test files; this is not a test execution or coverage result.

The full suite, browser workflows, live provider APIs, external source freshness, PDF/DOCX visual output and production deployment were not exercised. Recommendations are grounded in the inspected code and documented behavior; release estimates require backlog sizing and an agreed team capacity.
