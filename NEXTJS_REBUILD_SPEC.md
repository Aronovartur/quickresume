# QuickResume Next.js Rebuild Specification

Status: Draft implementation contract  
Specification version: 1.0  
Source baseline: QuickResume commit `9a837e4`  
Audience: product owner, designer, implementation agents, reviewers, and QA  
Target: a new TypeScript-first product with behavioral parity where valuable and explicit improvements where the current implementation is unsafe or tightly coupled to Django/Python

---

## 1. How to use this document

This document is the normative product and engineering specification for rebuilding QuickResume with spec-driven development. It is intentionally implementation-ready: requirements have stable identifiers, externally visible behaviors have acceptance criteria, persistent entities and state transitions are defined, and the delivery plan is organized into independently testable vertical slices.

The keywords **MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT**, and **MAY** are normative. If code and this specification disagree, either the code must change or this document must be amended through a recorded decision. Silent divergence is not acceptable.

Implementation workflow:

1. Select one requirement group or vertical slice.
2. Copy its requirement IDs into an implementation plan.
3. Write or update executable acceptance tests before or with the implementation.
4. Implement only the selected scope.
5. Record any design decision that changes behavior in an ADR.
6. Mark a requirement complete only when its acceptance tests and observability requirements pass.

This specification describes the intended replacement, not every incidental behavior or defect in the Django application. Section 24 identifies behaviors that must be preserved, changed, or retired deliberately.

## 2. Product summary

QuickResume is a private job-search workspace that helps a candidate:

- maintain reusable master resumes for different job families;
- collect job descriptions manually, from a shared job catalog, or with a browser extension;
- track applications through a Kanban-style pipeline;
- use an LLM to tailor a resume without inventing experience;
- review, edit, assess, and export ATS-friendly resumes and cover letters;
- measure model usage and prompt performance;
- discover and monitor company career boards across supported applicant tracking systems;
- search a shared catalog of sourced jobs with compensation and work-mode metadata; and
- chat with a tool-using job advisor that can search and shortlist jobs from that catalog.

The replacement is a Next.js application backed by PostgreSQL. Long-running ingestion, LLM, and document-rendering work runs in a TypeScript worker from the same repository. No Python runtime is required for the target system.

## 3. Product goals and non-goals

### 3.1 Goals

| ID | Goal | Success signal |
|---|---|---|
| G-01 | Make resume tailoring truthful and repeatable. | Every generation stores its exact inputs, resolved prompt, model, usage, and output. |
| G-02 | Give candidates one workspace from job discovery through application artifacts. | A sourced job can become a private application and generated resume without re-entry. |
| G-03 | Replace Django/Python with a TypeScript-first architecture. | Web, API, worker, parsing, export, and PDF generation run from one Node/TypeScript codebase. |
| G-04 | Make long-running work reliable. | Jobs are persisted, retryable, observable, cancellable where practical, and never tied to a web request lifetime. |
| G-05 | Preserve strong tenant isolation. | A user cannot read or mutate another user's private records or credentials. |
| G-06 | Keep self-hosting approachable. | One Docker Compose command starts the production-like local stack with durable data. |
| G-07 | Support spec-driven evolution. | Requirements, schemas, API contracts, fixtures, and acceptance tests are traceable by stable IDs. |

### 3.2 Non-goals for the first production release

- Automated job application submission.
- Sending emails, calendar invitations, or recruiter messages.
- Crawling sites in violation of their terms, robots policy, or access controls.
- Inventing candidate facts, synthetic metrics, credentials, or work history.
- Collaborative resume editing or real-time multi-user documents.
- Rich visual resume templates that compromise ATS readability.
- Native mobile applications.
- A general-purpose CRM or sales pipeline.
- Billing users or reselling model access.
- A public, anonymously searchable job board.
- Full fidelity import of arbitrary PDF or DOCX visual layouts; imports are text extraction followed by user review.

## 4. Users, tenancy, and roles

### 4.1 Personas

| Persona | Primary need |
|---|---|
| Candidate | Manage private career materials, applications, generations, and advisor chats. |
| Catalog maintainer | Maintain shared companies, sources, ingestion runs, and job quality. |
| Administrator | Manage users, roles, system configuration, audit data, and failed jobs. |
| Local single user | Run the entire product on loopback without account setup. |

### 4.2 Data ownership classes

Every table and endpoint MUST belong to one of these classes:

1. **Private user data**: resumes, job descriptions, applications, log entries, generations, cover letters, links, prompts, prompt analyses, advisor sessions, recommendations, preferences, credentials, push tokens, and user-attributed API usage. Access requires `ownerId = session.user.id`.
2. **Shared catalog data**: companies, sourced jobs, ATS metadata, enrichment history, and global pipeline runs. Authenticated users may read it. Only maintainers and administrators may mutate it.
3. **System data**: sessions, migrations, queue state, system settings, and audit events. Access is service-only or administrator-only.

The current application's “any signed-in user may edit shared surveillance data” behavior MUST NOT be copied.

### 4.3 Roles and permissions

| Capability | Candidate | Maintainer | Admin |
|---|:---:|:---:|:---:|
| Manage own private data | Yes | Yes | Yes |
| Read shared companies/jobs | Yes | Yes | Yes |
| Import a shared job into own workspace | Yes | Yes | Yes |
| Mutate shared sources/companies | No | Yes | Yes |
| Trigger/stop ingestion pipelines | No | Yes | Yes |
| View global pipeline history | Read-only summary | Yes | Yes |
| Manage users/roles/system secrets | No | No | Yes |

Authorization MUST be checked inside the data access/service layer, not only hidden in the user interface.

## 5. Target architecture

```mermaid
flowchart LR
  B["Browser"] --> W["Next.js web application"]
  E["Chromium extension"] --> API["Next.js route handlers"]
  W --> API
  API --> DB[("PostgreSQL")]
  API --> OBJ["Private object storage"]
  API --> Q["pg-boss job queue"]
  WK["TypeScript worker"] --> Q
  WK --> DB
  WK --> OBJ
  WK --> OR["OpenRouter"]
  WK --> BR["Brave Search / Answers"]
  WK --> PX["Perplexity"]
  WK --> ATS["ATS public APIs and career pages"]
  WK --> CH["Headless Chromium PDF renderer"]
```

### 5.1 Required stack

| Concern | Decision |
|---|---|
| Application | Next.js App Router, React, strict TypeScript, current supported Node LTS |
| UI | Server Components by default; Client Components only for interactive islands |
| Styling | Tailwind CSS plus accessible component primitives; no dependency on Django templates |
| Validation | Zod schemas shared between forms, route handlers, jobs, and tests |
| Database | PostgreSQL with SQL migrations and generated `tsvector` full-text search |
| ORM/query layer | Drizzle ORM; raw SQL migrations are allowed for generated columns, indexes, and constraints |
| Authentication | Database-backed users and opaque sessions in secure cookies; Argon2id password hashes |
| Background work | `pg-boss` using the primary PostgreSQL database; separate worker process from the web process |
| Object storage | Storage adapter: local private volume for self-hosting, S3-compatible object storage for hosted deployments |
| LLM provider | OpenRouter through a provider interface; direct Brave/Perplexity clients where required |
| PDF generation | React/HTML resume renderer printed with Playwright/Chromium |
| DOCX import | `mammoth` or equivalent Node library for text extraction |
| PDF import | `pdfjs-dist`, `unpdf`, or equivalent Node library for text extraction |
| CSV/ZIP | Node streaming CSV and ZIP libraries; exports MUST avoid loading unbounded data into memory |
| Testing | Vitest for units/integration, Playwright for end-to-end, Testcontainers or isolated PostgreSQL for database tests |
| Observability | Structured JSON logs, OpenTelemetry-compatible traces, health/readiness endpoints, persisted usage/job audit data |

Package versions are pinned by the implementation lockfile. This spec intentionally does not pin fast-moving framework versions; the implementation MUST use supported stable versions and record them in an ADR.

### 5.2 Runtime boundaries

- Next.js route handlers and server actions MUST run in the Node runtime, not Edge, whenever they use the database, cryptography, file parsing, or queue.
- Requests that can exceed ten seconds or call more than one remote provider SHOULD enqueue work and return `202 Accepted` with an operation ID.
- The worker MUST be deployable and horizontally scalable independently from the web process.
- Web processes MUST NOT spawn operating-system subprocesses to run application commands.
- A worker may launch Chromium for PDF rendering, but process lifetime and cleanup MUST be bounded.
- Domain logic MUST live in framework-independent TypeScript modules and MUST NOT be embedded in React components or route handlers.

### 5.3 Suggested repository layout

```text
apps/
  web/                    # Next.js app, pages, route handlers
  worker/                 # pg-boss consumers and scheduler
packages/
  db/                     # Drizzle schema, migrations, repositories
  domain/                 # use cases, policies, state machines
  ai/                     # providers, prompt resolution, schemas
  documents/              # import, resume grammar, HTML, PDF, exports
  surveillance/           # ATS adapters, enrichment, extraction
  auth/                   # sessions, password hashing, authorization
  shared/                 # logging, errors, result types, test factories
extension/                # Manifest V3 browser extension
specs/                    # sliced feature specs and ADRs derived from this file
tests/
  e2e/
  fixtures/
```

## 6. Cross-cutting product rules

| ID | Requirement |
|---|---|
| CORE-01 | All private record queries and mutations MUST be owner-scoped at the repository boundary. |
| CORE-02 | Destructive actions MUST use non-GET methods, require CSRF protection for cookie-authenticated requests, and show explicit confirmation. |
| CORE-03 | External API keys MUST be encrypted at rest and MUST never be returned in full after creation. |
| CORE-04 | All timestamps MUST be stored in UTC and displayed in the user's configured time zone. |
| CORE-05 | Monetary values MUST use fixed-precision decimals; floating-point values MUST NOT be persisted for cost or compensation. |
| CORE-06 | External calls MUST have connect/response timeouts, bounded retries for transient failures, and no retries for definitive validation/not-found failures. |
| CORE-07 | Every asynchronous mutation MUST be idempotent or protected by a unique idempotency key. |
| CORE-08 | Every LLM call MUST log owner, provider, model, purpose, tokens, estimated or reported cost, operation ID, latency, and outcome without logging secrets. |
| CORE-09 | User-supplied rich text and model output MUST be escaped or sanitized before HTML rendering. |
| CORE-10 | The application MUST remain usable for non-AI record management when provider credentials are absent or a provider is unavailable. |
| CORE-11 | List pages MUST paginate. Default page size is 25 and maximum client-selectable page size is 100. |
| CORE-12 | Mutations MUST return stable machine-readable error codes plus safe human-readable messages. |
| CORE-13 | The UI MUST meet WCAG 2.2 AA for keyboard access, focus, labels, contrast, and status announcements. |
| CORE-14 | Light and dark themes MUST follow system preference initially and persist a user override. |

## 7. Information architecture and navigation

Authenticated navigation groups:

- **Overview**: Dashboard
- **Resumes**: Master Resumes, Tailored Resumes, Prompt Library
- **Applications**: Application Board, Job Descriptions, Generate, Batch Generate
- **Job Catalog**: Companies, Jobs, Sources, Pipeline Runs (role-aware)
- **Advisor**: Sessions and recommendations
- **Account**: Candidate Story, Settings, usage
- **Administration**: users, shared catalog maintenance, queue failures, audit (admin only)

On narrow screens the sidebar becomes an accessible drawer. Every page MUST have one visible page heading, a consistent primary action, an empty state, loading feedback, and an error recovery path.

## 8. Authentication, onboarding, and settings

### 8.1 Authentication requirements

| ID | Requirement and acceptance criteria |
|---|---|
| AUTH-01 | A visitor can create an account with username, optional email, and password when registration is enabled. Duplicate usernames are rejected case-insensitively. |
| AUTH-02 | Passwords MUST be checked against minimum-length and compromised/common-password policy and stored with Argon2id. Password confirmation mismatch is rejected. |
| AUTH-03 | Successful login creates a rotatable opaque session cookie with `HttpOnly`, `Secure` in production, `SameSite=Lax`, and a bounded lifetime. Logout revokes the server-side session. |
| AUTH-04 | Anonymous access to private/shared application pages redirects to sign-in while preserving a safe relative return path. APIs return `401`, not HTML redirects. |
| AUTH-05 | An authenticated user visiting sign-up is redirected to the dashboard. |
| AUTH-06 | Rate limits apply to login, sign-up, token generation, extension push, and provider-backed endpoints. |
| AUTH-07 | `LOCAL_MODE` MAY auto-authenticate a single local administrator only when the effective bind address and allowed hosts are loopback. Startup MUST fail if local bypass is enabled for a non-loopback host. |
| AUTH-08 | First production startup MUST support creation of an initial administrator through a one-time CLI or environment bootstrap, not a permanently open admin backdoor. |

### 8.2 Candidate settings

| ID | Requirement and acceptance criteria |
|---|---|
| SET-01 | A user can save a primary model ID, optional utility model ID, time zone, and theme. |
| SET-02 | A user can create/update/remove OpenRouter, Brave, and Perplexity credentials. Existing credentials display only provider, label, last four characters, update time, and last validation result. |
| SET-03 | Credentials are encrypted with envelope-style AES-256-GCM using an application encryption key that is not stored in the database. |
| SET-04 | The settings page can fetch and search OpenRouter models and show model name, ID, context length, prompt/completion prices, heuristic writing rank, and cost tier. Failure does not block manual model entry. |
| SET-05 | OpenRouter account credit information is shown when available and errors are non-fatal. |
| SET-06 | The user sees the latest 50 usage events, total spend, totals by purpose, and a date range filter. |
| SET-07 | A candidate story is editable as free-form text and is injected into resume, cover-letter, and advisor prompts. Empty story is allowed. |
| SET-08 | A user can create and rotate an extension push token. Rotation immediately invalidates the previous token. The raw token is shown once, then only its fingerprint. |

## 9. Dashboard

| ID | Requirement and acceptance criteria |
|---|---|
| DASH-01 | Show owner-scoped counts for master resumes, job descriptions/applications, tailored resumes, and total API spend. |
| DASH-02 | Show the ten most recent tailored resumes with job, company, source master resume, date, PDF state, and quick actions. |
| DASH-03 | Show application counts by stage and active background-operation status. |
| DASH-04 | Empty accounts receive guided actions to create/import a master resume, add a job, configure an AI provider, and generate a resume. |

## 10. Master resumes

### 10.1 Roles

Supported target-role slugs are: blank/general, `csm`, `sales`, `customer_service`, `software_engineer`, `data`, `marketing`, `product`, `hr`, `finance`, `operations`, and `other`. Display labels and colors are presentation constants, not database-enforced business logic.

### 10.2 Requirements

| ID | Requirement and acceptance criteria |
|---|---|
| MR-01 | A user can create a master resume with name, target role, plain-text content, and active state. Name and non-whitespace content are required. |
| MR-02 | List results are owner-scoped, ordered by target role then most recently updated, paginated, and filterable by role and active state. |
| MR-03 | A user can edit, duplicate, archive/activate, and delete a master resume. Duplicate appends “(copy)” and preserves role/content/active state. |
| MR-04 | Deleting a master resume MUST retain historical tailored resumes and set their `masterResumeId` to null. The generation snapshot remains intact. |
| MR-05 | The UI shows character count, last update, active state, role badge, and number of generated descendants. |
| MR-06 | A user can import `.docx` and text-based `.pdf` files up to a configured size limit, default 10 MB. MIME signature and extension must both be validated. |
| MR-07 | DOCX import preserves document order, flattens table rows with ` | `, converts list paragraphs to `- ` bullets, and converts recognized headings to uppercase text. |
| MR-08 | PDF import extracts per-page text separated by blank lines. Image-only PDFs return an actionable OCR-not-supported message in v1. |
| MR-09 | Imported content is created inactive, named from the first plausible short line or filename, and sent to the edit screen for mandatory review. |

## 11. Prompt library and resolution

| ID | Requirement and acceptance criteria |
|---|---|
| PR-01 | The product ships a version-controlled built-in resume-tailoring prompt that cannot be edited in place. |
| PR-02 | A user can clone the built-in prompt or another owned prompt into an inactive editable template. |
| PR-03 | A prompt has name, normalized target model ID (blank means general), content, active state, created/updated timestamps, and owner. |
| PR-04 | At most one active prompt per owner and normalized target model is allowed. A partial unique database index enforces this under concurrency. |
| PR-05 | Resolution order is exact active model match, active general prompt, then built-in prompt. |
| PR-06 | Government rules are appended after prompt resolution for a government generation. |
| PR-07 | Every generation stores the exact resolved prompt snapshot and prompt-template ID/version when applicable. Later prompt edits MUST NOT alter history. |
| PR-08 | Prompt activation collisions produce a domain error identifying the conflicting active prompt; they MUST NOT surface as raw database errors. |

## 12. Job descriptions and applications

### 12.1 Application stages

The closed stage set is `saved`, `applied`, `phone_screen`, `interview`, `offer`, `rejected`, and `ghosted`. Any addition requires a migration and UI update. `stageChangedAt` changes only when the stage value changes.

### 12.2 Requirements

| ID | Requirement and acceptance criteria |
|---|---|
| JD-01 | A user can create/edit/delete a job description with title, optional company, content, and optional HTTPS/HTTP URL. Title and content are required for the web form. |
| JD-02 | Creating a job description atomically creates its one-to-one application in `saved`. |
| JD-03 | Deleting a job description cascades to its application, log entries, tailored resumes, cover letters, links, and private document assets after confirmation. Object deletion is queued and auditable. |
| JD-04 | The list is owner-scoped, ordered newest first, paginated, and shows application stage, generated-resume count, source link, and generate/edit actions. |
| APP-01 | The application board groups cards into the seven ordered stages and sorts each column by `stageChangedAt` descending. |
| APP-02 | Keyboard and pointer users can move a card to another stage. The UI updates optimistically and rolls back on a failed mutation. |
| APP-03 | Stage mutation validates the closed stage set, owner scope, and optional revision token to prevent lost updates. |
| APP-04 | Application detail shows job data, stage, tailored resumes, and a reverse-chronological activity log. |
| APP-05 | A user can add a non-empty log entry and delete an owned entry. Log entries are immutable in v1. |
| APP-06 | “Generate after save” sends the user to generation with the job preselected. Query-string IDs never bypass owner checks. |

## 13. Resume generation

### 13.1 Generation operation

Generation is asynchronous. The UI creates a `GenerationOperation` and receives `202` plus an operation ID. The detail page streams or polls status until completion. Single and batch generation use the same worker use case.

Operation states are `queued`, `preprocessing`, `generating`, `persisting`, `rendering_pdf`, `qa`, `succeeded`, `partially_succeeded`, `failed`, and `cancelled`.

### 13.2 Requirements

| ID | Requirement and acceptance criteria |
|---|---|
| GEN-01 | A user selects one active owned master resume, one owned job description, a model ID, government-job flag, and optional notes. |
| GEN-02 | Model choices come from OpenRouter ranking when available; manual model entry remains possible. The saved primary model is preselected when valid. |
| GEN-03 | Before any provider call, inputs are normalized by trimming trailing whitespace, collapsing repeated blank lines, and removing blank lines between adjacent resume bullets. Original records are not mutated. |
| GEN-04 | If a utility model is configured, run JD boilerplate removal and keyword extraction as independent best-effort steps. Each logs usage. Failure of either records a warning and continues with the best available input. |
| GEN-05 | Government mode uses government-specific preprocessing instructions as well as the government prompt supplement. This corrects a current wiring gap. |
| GEN-06 | The primary prompt includes candidate story when non-empty, normalized resume, normalized JD, optional keywords, and explicit government/private-sector instructions. |
| GEN-07 | The LLM MUST be instructed never to invent experience, metrics, tools, titles, certifications, locations, language proficiency, or security clearance. |
| GEN-08 | The response is parsed into resume content and assessment using a versioned structured-output schema. A legacy `===ASSESSMENT===` parser is retained only for migration compatibility. |
| GEN-09 | Successful primary generation atomically creates the tailored-resume record, immutable input snapshots, usage event, and operation linkage before PDF work begins. |
| GEN-10 | PDF generation or QA failure MUST NOT discard a valid textual resume. The operation becomes `partially_succeeded` with a retryable document error. |
| GEN-11 | QA uses the configured utility model or a configurable low-cost fallback and validates both grammar deterministically and gross corruption with the model. Model QA failure is visible; QA transport failure is `unknown`, not falsely passed. |
| GEN-12 | Notes include user notes plus structured preprocessing events. Machine events MUST NOT be concatenated into an opaque notes string in the new schema. |
| GEN-13 | Repeating a generation creates a new immutable tailored resume; it never overwrites a prior generation. |
| GEN-14 | The operation uses an idempotency key so browser retries do not create duplicate paid calls. |

### 13.3 Batch generation

| ID | Requirement and acceptance criteria |
|---|---|
| BGEN-01 | A user can select multiple owned job descriptions, one owned active master resume per selected row, one model, shared notes, and government flag. |
| BGEN-02 | Jobs with an existing tailored resume are unchecked by default; jobs without one are checked by default. |
| BGEN-03 | Each selected pair becomes an independently retryable child operation under one batch operation. |
| BGEN-04 | A failed row does not abort other rows. Results show success, partial success, error code, safe message, and link where applicable. |
| BGEN-05 | Per-user and provider concurrency limits prevent an unbounded fan-out of paid calls. Default primary-model concurrency is two per user. |

### 13.4 Canonical resume output grammar

The stored canonical format is constrained plain text/Markdown:

```text
Candidate Name
email | phone | location | links

## PROFESSIONAL SUMMARY
Plain paragraph

## WORK EXPERIENCE
### Company Name | Job Title
@@ Location | Month YYYY - Month YYYY
- **Mini Title:** Action-led achievement sentence.

## EDUCATION
Plain entry

## SKILLS
- Skill group or list
```

Rules:

- Base sections are CONTACT INFORMATION (represented by header lines), PROFESSIONAL SUMMARY, WORK EXPERIENCE, EDUCATION, and SKILLS.
- CERTIFICATIONS is permitted only when supported by the source resume.
- Government mode MAY add LANGUAGE PROFICIENCY and SECURITY CLEARANCE only when supported by candidate data and relevant to the posting.
- Role headers use `### Company | Title`; role metadata uses `@@`; bullets use `- `.
- Work-experience bullets use a unique bold 1–3 word mini-title and a truthful action sentence.
- The action sentence after the mini-title SHOULD be no more than 24 words.
- A role has at most six bullets. Private-sector output has at most 24 work-experience bullets; government output has at most 30.
- Irrelevant roles remain chronologically present but may have zero or one concise bullet.
- Output MUST NOT contain tables, columns, unsafe HTML, invented sections, or em dashes.

Deterministic validation returns warnings and errors by line number. Unsupported but safe lines are rendered as paragraphs rather than dropped.

### 13.5 Assessment schema

New generations MUST request and persist this structured assessment:

```ts
type ResumeAssessment = {
  fitLevel: "strong" | "moderate" | "weak";
  strongestAngle: string;
  criticalGap: string | null;
  unquantifiedBullets: Array<{
    role: string;
    miniTitle: string;
    suggestedMetricType: string;
  }>;
};
```

Assessment is private coaching content and MUST NOT appear in the PDF.

## 14. Tailored resumes, links, and documents

| ID | Requirement and acceptance criteria |
|---|---|
| TR-01 | The owner can list and view tailored resumes with job, company, master source, model, generation date, QA state, cost, and document state. |
| TR-02 | Detail offers escaped preview, raw-text edit, fit assessment, generation metadata, snapshots, notes/events, related links, and cover letter. |
| TR-03 | Editing resume content creates a content revision with editor, timestamp, and prior hash. It marks the existing PDF stale; it does not silently regenerate. |
| TR-04 | A user can delete a tailored resume and its dependent cover letter/links/assets. Deletion is owner-scoped and audited. |
| LINK-01 | A resume link has label, valid HTTP/HTTPS URL, and type `github`, `linkedin`, `portfolio`, `application`, or `other`. |
| LINK-02 | The owner can create, edit, and delete links. External links render with `rel="noopener noreferrer"`. |
| DOC-01 | Resume and cover-letter PDFs are generated from the same sanitized React renderer used by preview, plus print-specific CSS. |
| DOC-02 | PDFs are ATS-friendly: selectable text, one column, standard fonts, no decorative images, stable section hierarchy, controlled page breaks, and embedded metadata. |
| DOC-03 | Document files are private. Downloads authorize the owner then stream through the app or use a short-lived signed object URL. Public media paths are forbidden. |
| DOC-04 | Regenerate PDF enqueues a document job, creates a new asset version, and leaves the previous version available until the new one succeeds. |
| DOC-05 | Download filenames are sanitized and include artifact type, job/company label, and date without leaking filesystem paths. |
| DOC-06 | The renderer MUST be covered by visual snapshot tests and PDF text-extraction tests. |

## 15. Cover letters

| ID | Requirement and acceptance criteria |
|---|---|
| CL-01 | The owner can generate one current cover letter per tailored resume; regeneration creates a new revision and marks it current. |
| CL-02 | The primary model defaults from user settings and can be overridden for the operation. Missing model produces a validation error before queueing. |
| CL-03 | If a utility model is configured, gap analysis runs first and its structured output is saved. Failure is non-fatal and visible. This implements behavior implied but not completed in the current UI. |
| CL-04 | The writer receives tailored resume, job description, candidate story, optional gap-bridging angles, and government flag. |
| CL-05 | Standard letters contain exactly four prose paragraphs, remain under 400 words, avoid generic opening filler, and end with a placeholder signature. |
| CL-06 | Government letters explicitly address supported essential/asset qualifications, remain under 500 words, and never invent language or clearance status. |
| CL-07 | Cover-letter generation and gap analysis log separate usage events. |
| CL-08 | Valid text persists even if PDF rendering fails. The owner can edit text and retry PDF. |

## 16. Export and prompt-performance analysis

| ID | Requirement and acceptance criteria |
|---|---|
| EXP-01 | An owner can download a ZIP containing `masters.csv`, `prompts.csv`, `pairs.csv`, and `manifest.json`; no other user's data is included. |
| EXP-02 | Master resumes appear once. Prompt snapshots are deduplicated by SHA-256-derived stable ID. |
| EXP-03 | Each pair includes tailored resume ID, JD ID/title/company, master ID, prompt ID, model, QA state, normalized JD, resume diff versus master, assessment, notes/events summary, and created time. |
| EXP-04 | A unified line diff with two context lines is used only when shorter than the full tailored resume; otherwise full normalized content is exported. |
| EXP-05 | Export is streamed and safely escaped as CSV. `manifest.json` records schema version, export time, owner ID hash, counts, and field definitions. |
| PAN-01 | A user can select a model and run analysis only when at least one generated resume exists. Estimated token size is shown before confirmation. |
| PAN-02 | Analysis uses the exact export builder used by ZIP export and asks for patterns, recommended prompt changes, and lower-priority notes with evidence IDs. |
| PAN-03 | Reports persist owner, model, resume count, content, usage, cost, export schema version, and timestamp. |
| PAN-04 | Reports can be listed, viewed, and deleted only by the owner. |

## 17. Shared company and job catalog

### 17.1 Company lifecycle

Company enrichment states are `pending`, `enriched`, `flagged`, and `manual_review`.

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> enriched: supported ATS endpoint resolved
  pending --> flagged: no usable endpoint
  flagged --> enriched: retry or manual correction succeeds
  flagged --> manual_review: third failed enrichment attempt
  enriched --> flagged: endpoint invalid or two empty syncs
  manual_review --> enriched: maintainer supplies valid configuration
  manual_review --> pending: maintainer requests re-enrichment
```

Every state transition MUST create an immutable enrichment event containing old state, new state, reason code, human-readable detail, actor/operation, and timestamp. Updating descriptive fields without a state change does not create a transition event but remains visible in the general audit log.

### 17.2 Company requirements

| ID | Requirement and acceptance criteria |
|---|---|
| CO-01 | Authenticated users can view the paginated shared company registry. Maintainers can create and edit companies. |
| CO-02 | A company stores name, location, corporate URL, careers URL, description, detected ATS, ATS configuration, custom scrape instructions, enrichment state/counters, scrape counters, and timestamps. |
| CO-03 | Maintainers can add a comma-separated list of names. Input is trimmed, deduplicated case-insensitively, and existing names are skipped with counts. New rows start `pending`. |
| CO-04 | Maintainers can import UTF-8 CSV with required columns `company`, `city`, `detected_ats`, `matched_url`, and `matched_slug`. UTF-8 BOM is accepted. Missing columns reject the file before writes. |
| CO-05 | CSV import upserts by case-insensitive company name, processes each row independently, and reports created, updated, blank, error, and ATS counts. Native valid ATS configurations become `enriched`; unsupported or incomplete rows become `manual_review`. |
| CO-06 | ATS entered explicitly by a maintainer is authoritative. URL detection only fills an empty ATS value. |
| CO-07 | Supplying a parseable Greenhouse, Lever, Ashby, or Workday configuration promotes a non-enriched company to `enriched` and records the transition. Editing fields MUST NOT silently demote an enriched company. |
| CO-08 | Company names SHOULD be unique case-insensitively. A merge workflow is required before enforcing this against migrated duplicates. |
| CO-09 | Custom scrape instructions are data supplied to an extractor, never executable code. They are limited in length and escaped in all views. |
| CO-10 | Company detail shows current jobs, enrichment history, recent pipeline outcomes, configuration quality warnings, and authorized maintenance actions. |

### 17.3 ATS detection

| ID | Requirement and acceptance criteria |
|---|---|
| ATS-01 | URL-based detection is deterministic and centralized. It recognizes at least Greenhouse, Lever, Ashby, Workday, SmartRecruiters, BambooHR, Workable, iCIMS, JazzHR, Recruitee, Jobvite, BreezyHR, Zoho Recruit, Gem, ADP variants, Oracle, Paylocity, Eightfold, PageUp, UKG, Taleo, Rippling, Teamtailor, Personio, and the other patterns in the source implementation. |
| ATS-02 | Native v1 adapters are Greenhouse, Lever, Ashby, and Workday. Other detected systems remain identifiable but use custom/manual handling until an adapter is implemented. |
| ATS-03 | Greenhouse/Lever/Ashby organization identifiers are the first non-empty path segment only when the hostname matches that ATS. |
| ATS-04 | Workday parsing derives origin, tenant subdomain, company identifier, list endpoint, and detail endpoint from a `myworkdayjobs.com` URL and safely rejects malformed input. |
| ATS-05 | The pattern catalog is fixture-tested with positive and negative URLs. Adding an ATS requires fixtures and an adapter-capability declaration. |

### 17.4 Job sources

The existing Job Source entity is a managed bookmark/monitoring note and is not currently connected to native ATS ingestion. The replacement MUST make this limitation explicit.

| ID | Requirement and acceptance criteria |
|---|---|
| SRC-01 | Maintainers can create, edit, activate/deactivate, and delete a shared source with name, base URL, and notes. |
| SRC-02 | Candidates can view active sources but cannot mutate them. |
| SRC-03 | Deletion requires POST/DELETE semantics and confirmation. |
| SRC-04 | A future source adapter may reference a source, but v1 MUST NOT imply that all source records are automatically monitored. |

### 17.5 Sourced jobs

| ID | Requirement and acceptance criteria |
|---|---|
| JOB-01 | A sourced job belongs to one shared company and has source, external ID, title, location, URL, normalized description, compensation fields, work mode, first/last seen timestamps, and active/closed state. |
| JOB-02 | `(companyId, source, externalId)` is unique. Upserts update `lastSeenAt` and mutable posting fields without changing `firstSeenAt`. |
| JOB-03 | Jobs are searchable by PostgreSQL English full-text search over weighted title and content and filterable by company, location, work mode, pay, source, status, and seen date. |
| JOB-04 | Search results are paginated, default to recently seen, and show title, company, location, work mode, pay, source, and relative freshness. |
| JOB-05 | Job detail shows the full sanitized description, original posting URL, structured pay/work-mode data, source, and timestamps. |
| JOB-06 | Compensation extraction is explicitly best-effort. The exact matched text is retained so maintainers and candidates can judge parsing quality. |
| JOB-07 | Compensation supports hourly/salary/both, min/max decimal, three-letter currency, period hour/week/month/year, and raw match. Implausible values over 100,000,000 and retirement-plan false positives such as 401(k) are rejected. |
| JOB-08 | Work mode classification prefers a native ATS field, then checks free text for hybrid, remote/work-from-home/WFH, otherwise onsite when non-empty. Empty input remains unknown. |
| JOB-09 | A candidate can import a shared job into a new owned job description/application. The import copies a snapshot; future catalog updates do not rewrite the private application. |
| JOB-10 | Import redirects to generation with the new job preselected and is protected from accidental duplicate submissions with an idempotency key. |
| JOB-11 | Jobs absent from a successful complete ATS sync are not immediately deleted. They become `closed` only after a configurable missing-run threshold, default two, and remain historically queryable. |

## 18. Surveillance and ingestion pipelines

### 18.1 Queue model

The replacement uses persisted jobs rather than Django management commands or web-spawned processes. Pipeline types:

- `company.enrich.brave`
- `company.enrich.batch`
- `company.discover.catalog`
- `company.discover.prompt` (optional/reactivated feature)
- `ats.sync.greenhouse`
- `ats.sync.lever`
- `ats.sync.ashby`
- `ats.sync.workday`
- `company.scrape.custom`
- `document.render.resume`
- `document.render.cover_letter`
- `resume.generate`
- `cover_letter.generate`
- `prompt.analyze`
- `storage.delete`

### 18.2 Operation lifecycle

| ID | Requirement and acceptance criteria |
|---|---|
| PIPE-01 | Every run has type, state, requester, queue job ID, parent run, scope, progress current/total/label, result summary, error code/message, timestamps, heartbeat, attempt, and cancellation timestamp. |
| PIPE-02 | Run states are `queued`, `running`, `succeeded`, `partially_succeeded`, `failed`, `cancelling`, and `cancelled`. Terminal states are immutable except an administrator annotation. |
| PIPE-03 | Workers update a heartbeat at least every 30 seconds during long operations. A reconciler marks stale runs failed or requeues them according to idempotency policy. |
| PIPE-04 | Candidates can view their private operation progress. Maintainers can view global pipeline progress/history. Polling is supported; server-sent events MAY provide lower-latency updates. |
| PIPE-05 | Cancellation is cooperative. Workers check cancellation between companies, postings, provider calls, and document stages. A paid call already in flight may finish, but no new work begins. |
| PIPE-06 | Concurrency is keyed by resource: only one native sync per `(company, adapter)` and one active global discovery sweep. Unrelated safe jobs may run concurrently. The old global single-job lock is retired. |
| PIPE-07 | Each item in a batch commits independently and produces an item result. One company/posting failure does not roll back successful siblings. |
| PIPE-08 | Transient network, timeout, `429`, and `5xx` errors retry up to four total attempts with exponential backoff and jitter. `404`, invalid configuration, validation, and parse-contract errors use explicit non-transient paths. |
| PIPE-09 | Maintainer UI lists available pipeline types, current run, progress, latest outcome, recent history, retry, cancel, and stale-run recovery. Arbitrary command names or shell arguments are impossible. |
| PIPE-10 | Scheduled pipeline cadence is configuration, not hard-coded application logic. Schedule creation/change is administrator-only and recorded in audit. |

### 18.3 Native ATS sync contract

All adapters implement:

```ts
interface AtsAdapter {
  kind: "greenhouse" | "lever" | "ashby" | "workday";
  validateConfig(company: CompanyConfig): Promise<ValidationResult>;
  listJobs(company: CompanyConfig, signal: AbortSignal): AsyncIterable<RawAtsJob>;
  normalizeJob(raw: RawAtsJob, company: CompanyConfig): NormalizedJob;
}
```

| ID | Requirement and acceptance criteria |
|---|---|
| SYNC-01 | Greenhouse calls the public board API with full content and treats board `404` as invalid configuration. |
| SYNC-02 | Lever calls its public postings API, combines all locations, combines description/list content, and prefers native workplace type. |
| SYNC-03 | Ashby uses its public GraphQL board query and fetches full posting descriptions with bounded per-company concurrency. A missing board is non-transient. |
| SYNC-04 | Workday paginates its CXS endpoint with a configurable page size and 500-job safety ceiling, fetches job details, and isolates individual detail failures. |
| SYNC-05 | A valid non-empty sync resets consecutive-empty count, records job count/time, upserts all jobs, and reconciles missing jobs. |
| SYNC-06 | A valid empty sync increments consecutive-empty count. Two consecutive empty syncs flag the company. A transient failure changes neither empty count nor enrichment state. |
| SYNC-07 | A definitive invalid ATS endpoint flags the company without spending the empty-sync counter. |
| SYNC-08 | Location matches company when configured city or province appears case-insensitively in the job location. |

### 18.4 Company enrichment with Brave

| ID | Requirement and acceptance criteria |
|---|---|
| ENR-01 | A maintainer can enrich one company or enqueue a batch of pending/flagged companies. Request-time batch loops are forbidden. |
| ENR-02 | Brave Answers is asked for factual corporate URL, careers URL, ATS type, and a 2–3 sentence description in structured JSON. Unknown values remain empty. |
| ENR-03 | Deterministic ATS detection from the returned careers URL overrides the provider's self-reported ATS. |
| ENR-04 | Non-empty returned fields update the company; empty fields never blank known data. `llmEnrichedAt` is set only after a valid response. |
| ENR-05 | A native parseable endpoint resets attempts and promotes to `enriched`. No usable endpoint increments attempts, becomes `flagged`, and becomes `manual_review` on the third attempt. |
| ENR-06 | Brave Answers rate is limited to the contracted provider limit. Provider pricing is configuration with an effective date, not a hard-coded timeless fact. |
| ENR-07 | User-owned provider credentials MUST NOT be pooled across accounts for shared sweeps without explicit, revocable opt-in and visible attribution. This intentionally changes current key-rotation behavior. System-owned catalog jobs SHOULD use administrator-managed service credentials. |

### 18.5 Custom AI scraper

| ID | Requirement and acceptance criteria |
|---|---|
| SCR-01 | Custom scraping requires a careers URL and natural-language extraction instructions. |
| SCR-02 | Before server-side fetch, URLs MUST use HTTP/HTTPS, resolve to public addresses, and remain public after every redirect. Private, loopback, link-local, reserved, multicast, and cloud-metadata targets are rejected to prevent SSRF and DNS rebinding. |
| SCR-03 | Fetch uses a descriptive user agent, 20-second timeout, response-size cap, content-type allowlist, redirect cap, and retry policy. |
| SCR-04 | Scripts, styles, SVG, and non-content markup are removed; normalized page text sent to the LLM is capped at 40,000 characters. |
| SCR-05 | The extraction schema is an array of title, direct URL, and location. Blank titles are discarded, relative URLs are resolved, and malformed provider output fails visibly. |
| SCR-06 | Upsert key is a normalized posting URL. When absent, use a stable hash of company, normalized title, and location rather than a mutable database ID string. |
| SCR-07 | Each custom scrape logs model usage, updates scrape time/count/zero counter, and returns per-company results. Custom results are visibly labeled unverified. |

### 18.6 Company discovery

There are two discovery concepts in the source project: a catalog sweep over configured search combinations and a prompt-driven AI pipeline. The prompt route is currently disconnected. Target scope is:

| ID | Requirement and acceptance criteria |
|---|---|
| DISC-01 | Catalog sweep is a maintainer feature that searches configured city/industry combinations, filters directories/listicles/non-company results, deduplicates by normalized name/domain, and creates pending companies. |
| DISC-02 | Search keys are system credentials or explicitly opted-in maintainer credentials; they are not silently harvested from all users. |
| DISC-03 | Prompt-driven discovery is post-MVP. If enabled, a user prompt produces at most six deduplicated queries, each returns at most ten normalized results, and the amalgamated pool is capped at 150. |
| DISC-04 | Prompt discovery persists generated queries, per-query source/results/errors, raw structured discovered candidates, created company links, operation, and owner. |
| DISC-05 | Prompt discovery must be re-enabled through a feature flag and complete a privacy/cost review before navigation is exposed. Existing migrated history remains readable. |

## 19. Job advisor

### 19.1 Requirements

| ID | Requirement and acceptance criteria |
|---|---|
| ADV-01 | A user can create, list, open, and delete owned advisor sessions. A new session snapshots the current primary model. |
| ADV-02 | The first user message becomes the title, truncated to 80 characters; users MAY rename it later. |
| ADV-03 | A session stores ordered user, assistant, and tool messages with tool-call IDs, names, arguments/results, token estimate, and pruning state. |
| ADV-04 | The advisor system prompt includes candidate story or asks for missing goals/experience/preferences before searching. |
| ADV-05 | The model has exactly three initial tools: `search_jobs`, `get_job_details`, and `shortlist_job`. Tool arguments and results are Zod-validated. |
| ADV-06 | A turn permits at most six tool-call rounds, then forces a plain-text response. Each provider call logs usage. |
| ADV-07 | Prior-turn verbose tool results are replaced in future model context by compact summaries, while immutable original payloads remain stored separately for audit. |
| ADV-08 | Search returns at most 50 compact rows and never includes full descriptions. Detail retrieves one job. The advisor should inspect detail before a strong recommendation. |
| ADV-09 | Shortlist is permitted only for a valid shared job and upserts one recommendation per session/job with a rationale. |
| ADV-10 | The visible chat shows user/assistant text and recommendation cards; raw tool protocol messages are hidden but available in a diagnostic view. |

### 19.2 Tool contracts

`search_jobs` accepts optional `keywords`, `location`, `workMode`, `companyName`, `payMin`, `postedWithinDays`, and `limit` (default 20, maximum 50). Keyword search uses web-search syntax over the PostgreSQL vector and orders by rank then freshness. `payMin` matches jobs whose maximum or minimum reaches the threshold.

`get_job_details` accepts required `jobId` and returns the posting's title, company, location, work mode, pay, URL, full content, and freshness.

`shortlist_job` accepts required `jobId` and one- or two-sentence rationale. It returns `shortlisted` and the job identity or a typed validation/not-found error.

The advisor MUST NOT invent jobs, companies, pay, or posting details and MUST identify jobs by ID and company when discussing them.

## 20. Browser extension

The target extension remains Manifest V3 but moves LLM extraction to the server. Storing a provider key in synchronized browser-extension storage is retired.

| ID | Requirement and acceptance criteria |
|---|---|
| EXT-01 | The popup stores QuickResume base URL, one-time push token, and optional extraction model preference. It never stores an OpenRouter key. |
| EXT-02 | “Pick job element” enters keyboard-cancellable crosshair mode, highlights the hovered element without permanently altering the page, captures selected HTML and page URL, then exits. |
| EXT-03 | Captured HTML is capped client-side and sent to `/api/v1/extension/job-descriptions` using `Authorization: Bearer <push-token>`. |
| EXT-04 | The server validates the token, rate limit, body size, source URL, and HTML; queues or performs bounded extraction; then atomically creates the owned job description and application. |
| EXT-05 | Extraction returns title, company, complete normalized plain-text content, and page URL. Title may fall back to “Untitled”; content is required. |
| EXT-06 | The content script shows accessible success/failure status with useful provider/config/network messages and no secrets. Escape cancels selection. |
| EXT-07 | Host permissions use optional runtime-granted origins for the configured QuickResume server. Production domains MUST NOT be hard-coded in source. |
| EXT-08 | Push tokens are hashed in the database, revocable, individually named, last-used tracked, and scoped to JD ingestion only. |
| EXT-09 | The legacy `X-API-Key` endpoint MAY be supported during migration but is deprecated and receives the same validation/rate limits. |

## 21. Data model

### 21.1 Conventions

- Primary keys are UUIDv7 or another time-sortable UUID generated by the application.
- Every mutable entity has `createdAt`, `updatedAt`, and optional integer `version` for optimistic concurrency.
- Private entities have non-null `ownerId` unless explicitly stated.
- Text length limits are enforced in Zod and database checks where practical.
- URLs use text plus validation rather than a database URL type.
- Costs use `numeric(14,8)` USD. Token counts use non-negative bigint.
- Soft deletion is used only where historical/audit requirements demand it. Otherwise explicit cascades plus audit events are preferred.

### 21.2 Identity and settings tables

| Table | Key fields and constraints |
|---|---|
| `users` | `id`, case-insensitive unique `username`, optional case-insensitive unique `email`, `passwordHash`, `role`, `timeZone`, `disabledAt`, timestamps |
| `sessions` | `idHash` unique, `userId` cascade, `expiresAt`, `lastSeenAt`, IP/user-agent summaries, timestamps |
| `user_preferences` | `userId` PK/cascade, `primaryModel`, `utilityModel`, `candidateStory`, `theme`, timestamps |
| `api_credentials` | `id`, `ownerId`, `provider`, label, encrypted ciphertext/IV/auth tag/key version, fingerprint unique per owner/provider, `lastFour`, validation state, timestamps; raw value never stored separately |
| `push_tokens` | `id`, `ownerId`, name, unique token hash, fingerprint, `lastUsedAt`, `revokedAt`, timestamps |

### 21.3 Private career tables

| Table | Key fields and constraints |
|---|---|
| `master_resumes` | `id`, `ownerId`, `name` varchar(200), `targetRole` varchar(40), `content`, `isActive`, timestamps |
| `prompt_templates` | `id`, `ownerId`, `name`, normalized `targetModel`, `content`, `isActive`, timestamps; partial unique `(ownerId,targetModel)` where active |
| `job_descriptions` | `id`, `ownerId`, `title` varchar(200), `company` varchar(200), `content`, `url`, optional `sourceJobId` set null, timestamps |
| `applications` | `id`, `ownerId`, unique `jobDescriptionId` cascade, `stage`, `stageChangedAt`, timestamps; owner consistency enforced by service and migration checks |
| `application_log_entries` | `id`, `applicationId` cascade, `content`, `createdById`, `createdAt` |
| `tailored_resumes` | `id`, `ownerId`, optional `masterResumeId` set null, `applicationId` cascade, `content`, structured `assessmentJson`, `modelUsed`, usage summary, `qaState`, `qaModel`, `notes`, `currentPdfAssetId`, timestamps |
| `generation_snapshots` | one-to-one `tailoredResumeId`, source master/JD/candidate-story/keywords/cleaned-JD/resolved-prompt content and hashes, prompt-template ID/version, government flag, schema version |
| `resume_revisions` | `id`, `tailoredResumeId`, `editorId`, content, content hash, createdAt |
| `resume_links` | `id`, `tailoredResumeId` cascade, label, URL, type, createdAt |
| `cover_letters` | `id`, `tailoredResumeId` cascade, revision number, content, `gapsJson`, model/usage summary, `isCurrent`, `currentPdfAssetId`, timestamps; unique current revision per resume |
| `prompt_analysis_reports` | `id`, `ownerId`, model, resume count, content, usage/cost, export schema version, createdAt |
| `api_usage_events` | `id`, optional `ownerId`, operation ID, provider, model, purpose, token counts, fixed cost, latency, outcome, provider request ID, createdAt |
| `document_assets` | `id`, `ownerId`, kind, storage provider/key, MIME, byte size, SHA-256, version, state, staleAt, createdAt; no public URL persisted |

### 21.4 Shared catalog tables

| Table | Key fields and constraints |
|---|---|
| `job_sources` | `id`, creator ID, name, base URL, active, notes, timestamps |
| `companies` | `id`, name, city, province/region, website URL, careers URL, description, `atsType`, `atsConfigJson`, custom instructions, enrichment state/attempts, enrichment/scrape times, job/zero counts, timestamps |
| `jobs` | `id`, `companyId` cascade, `externalId`, source, title, location, location match, URL, content, pay fields, work mode, status, first/last seen, closedAt, generated search vector; unique `(companyId,source,externalId)` |
| `enrichment_events` | `id`, `companyId`, old/new states, reason code/detail, actor ID, operation ID, createdAt |
| `discovery_requests` | `id`, optional owner ID, prompt, provider choice, operation ID, generated queries/results/discovered payload JSON, timestamps |
| `discovery_request_companies` | request/company composite PK |

### 21.5 Advisor and operation tables

| Table | Key fields and constraints |
|---|---|
| `advisor_sessions` | `id`, `ownerId`, title, model snapshot, timestamps |
| `advisor_messages` | `id`, `sessionId`, role, visible content, tool calls JSON, tool call ID/name, token estimate, prune state, sequence, createdAt; unique `(sessionId,sequence)` |
| `advisor_tool_payloads` | `id`, `messageId`, encrypted or access-controlled original payload, summary, createdAt |
| `job_recommendations` | `id`, `sessionId`, `jobId`, rationale, createdAt; unique `(sessionId,jobId)` |
| `operations` | `id`, optional owner/requester, type, state, parent ID, queue ID, idempotency key, scope/result JSON, progress, heartbeat, error fields, attempts, timestamps; unique owner/type/idempotency key when provided |
| `operation_items` | `id`, `operationId`, resource type/ID, state, result/error JSON, attempt, timestamps |
| `audit_events` | `id`, actor, action, target type/ID, owner ID, safe metadata JSON, IP summary, createdAt; append-only |

### 21.6 Referential and privacy invariants

| ID | Invariant |
|---|---|
| DATA-01 | A private child and its private parent MUST have the same owner. Repository mutations verify this in one transaction. |
| DATA-02 | A tailored resume's application and optional master resume belong to its owner. |
| DATA-03 | Application-to-job-description is exactly one-to-one. |
| DATA-04 | Shared jobs never own private applications; private JDs only retain an optional reference plus copied snapshot. |
| DATA-05 | Usage rows with no owner are limited to administrator-configured system catalog jobs. |
| DATA-06 | File storage keys are opaque and never constructed from untrusted display names. |
| DATA-07 | Search vectors are generated by PostgreSQL and indexed with GIN; application writes do not set them directly. |

## 22. API and server-action contracts

### 22.1 General conventions

- Browser-rendered forms MAY use typed server actions for simple owner-scoped mutations.
- Anything consumed by the extension, polling clients, tests, or external automation MUST use versioned route handlers under `/api/v1`.
- JSON properties use `camelCase`; persisted columns may use `snake_case`.
- Success envelopes use `{ "data": ..., "meta"?: ... }`.
- Error envelopes use:

```json
{
  "error": {
    "code": "RESOURCE_NOT_FOUND",
    "message": "The requested resume was not found.",
    "fieldErrors": {},
    "requestId": "..."
  }
}
```

- Expected statuses: `200` read/update, `201` synchronous create, `202` queued operation, `204` delete, `400` malformed request, `401` unauthenticated, `403` unauthorized role, `404` absent or private foreign record, `409` conflict/idempotency/version, `413` too large, `422` valid JSON with invalid domain input, `429` rate limited, `502/503` provider dependency failure.
- Owner-scoped lookups SHOULD return `404` for another user's ID to avoid confirming existence.
- Mutations accept `Idempotency-Key` when paid or asynchronous. Updates accept an entity `version` or `If-Match` revision.
- Route handlers MUST parse into Zod schemas and MUST NOT pass unchecked bodies to repositories or providers.

### 22.2 Core resource endpoints

| Method and path | Purpose | Key requirements |
|---|---|---|
| `GET /api/v1/dashboard` | Owner summary | `DASH-01`–`DASH-03` |
| `GET/POST /api/v1/master-resumes` | List/create | `MR-01`, `MR-02` |
| `GET/PATCH/DELETE /api/v1/master-resumes/:id` | Detail/update/delete | `MR-03`, `MR-04` |
| `POST /api/v1/master-resumes/:id/duplicate` | Duplicate | `MR-03` |
| `POST /api/v1/master-resumes/import` | Multipart import | `MR-06`–`MR-09` |
| `GET/POST /api/v1/prompts` | List/create clone target | `PR-01`–`PR-04` |
| `PATCH/DELETE /api/v1/prompts/:id` | Update/delete | `PR-03`, `PR-08` |
| `POST /api/v1/prompts/clone-built-in` | Clone built-in prompt | `PR-02` |
| `POST /api/v1/prompts/:id/clone` | Clone owned prompt | `PR-02` |
| `GET/POST /api/v1/job-descriptions` | List/create JD + app | `JD-01`, `JD-02` |
| `GET/PATCH/DELETE /api/v1/job-descriptions/:id` | Detail/update/delete | `JD-01`, `JD-03` |
| `GET /api/v1/applications` | Board/list data | `APP-01` |
| `GET /api/v1/applications/:id` | Application detail | `APP-04` |
| `PATCH /api/v1/applications/:id/stage` | Move stage | `APP-02`, `APP-03` |
| `POST /api/v1/applications/:id/log-entries` | Add activity | `APP-05` |
| `DELETE /api/v1/application-log-entries/:id` | Delete activity | `APP-05` |

### 22.3 Generation and artifact endpoints

| Method and path | Purpose | Response |
|---|---|---|
| `POST /api/v1/generations` | Queue one resume generation | `202 { operationId }` |
| `POST /api/v1/generation-batches` | Queue selected child generations | `202 { operationId, itemCount }` |
| `GET /api/v1/operations/:id` | Authorized status/result | Operation representation |
| `POST /api/v1/operations/:id/cancel` | Request cancellation | `202` or terminal-state `409` |
| `GET /api/v1/tailored-resumes` | Paginated owned list | Resume summaries |
| `GET/PATCH/DELETE /api/v1/tailored-resumes/:id` | Detail/edit/delete | Revision-aware |
| `POST /api/v1/tailored-resumes/:id/render-pdf` | Queue new PDF version | `202 { operationId }` |
| `GET /api/v1/tailored-resumes/:id/pdf` | Private download | PDF stream or signed redirect |
| `POST /api/v1/tailored-resumes/:id/cover-letters` | Queue generate/regenerate | `202 { operationId }` |
| `PATCH/DELETE /api/v1/cover-letters/:id` | Edit/delete revision | Owner-scoped |
| `POST /api/v1/cover-letters/:id/render-pdf` | Queue PDF | `202` |
| `GET /api/v1/cover-letters/:id/pdf` | Private download | PDF stream or signed redirect |
| `POST /api/v1/tailored-resumes/:id/links` | Add link | `201` |
| `PATCH/DELETE /api/v1/resume-links/:id` | Edit/delete link | Owner-scoped |
| `GET /api/v1/exports/resume-analysis` | Stream ZIP | Owner-scoped ZIP |
| `POST /api/v1/prompt-analyses` | Queue analysis | `202` |
| `GET/DELETE /api/v1/prompt-analyses/:id` | View/delete report | Owner-scoped |

### 22.4 Catalog, pipelines, and advisor endpoints

| Method and path | Access | Purpose |
|---|---|---|
| `GET /api/v1/companies` | Authenticated | Search/list shared companies |
| `POST/PATCH/DELETE /api/v1/companies...` | Maintainer | Maintain companies |
| `POST /api/v1/companies/bulk` | Maintainer | Bulk name create |
| `POST /api/v1/companies/import` | Maintainer | CSV import operation |
| `POST /api/v1/companies/:id/enrich` | Maintainer | Queue one enrichment |
| `POST /api/v1/companies/:id/scrape` | Maintainer | Queue custom scrape |
| `GET /api/v1/jobs` | Authenticated | Full-text/filter/paginated search |
| `GET /api/v1/jobs/:id` | Authenticated | Shared job detail |
| `POST /api/v1/jobs/:id/import` | Authenticated | Create owned JD/application |
| `GET/POST/PATCH/DELETE /api/v1/sources...` | Read auth/write maintainer | Source registry |
| `GET /api/v1/pipeline-runs` | Role-filtered | Run history |
| `POST /api/v1/pipelines/:type/runs` | Maintainer | Queue allowed pipeline |
| `POST /api/v1/pipeline-runs/:id/cancel` | Maintainer | Cooperative cancel |
| `GET/POST /api/v1/advisor/sessions` | Owner | List/create sessions |
| `GET/PATCH/DELETE /api/v1/advisor/sessions/:id` | Owner | Open/rename/delete |
| `POST /api/v1/advisor/sessions/:id/messages` | Owner | Queue or execute one bounded turn |
| `POST /api/v1/extension/job-descriptions` | Push token | Extract and create JD/application |

### 22.5 Example generation request

```json
{
  "masterResumeId": "019...",
  "jobDescriptionId": "019...",
  "modelId": "provider/model",
  "utilityModelId": null,
  "isGovernmentJob": false,
  "notes": "Emphasize customer-facing analytics work."
}
```

The server ignores or rejects any client-supplied owner ID, cost, prompt snapshot, or provider credential reference that is not owned by the session user.

### 22.6 Operation representation

```json
{
  "data": {
    "id": "019...",
    "type": "resume.generate",
    "state": "rendering_pdf",
    "progress": { "current": 4, "total": 6, "label": "Rendering PDF" },
    "warnings": [],
    "result": { "tailoredResumeId": "019..." },
    "error": null,
    "createdAt": "2026-08-21T12:00:00Z",
    "updatedAt": "2026-08-21T12:00:18Z"
  }
}
```

Result fields MAY appear before a partially successful operation reaches a terminal state. They MUST be authorized as though the underlying resource were requested directly.

## 23. AI provider and prompt contracts

### 23.1 Provider interface

```ts
type LlmUsage = {
  promptTokens: bigint;
  completionTokens: bigint;
  costUsd: string;
  providerRequestId?: string;
};

interface LlmProvider {
  listModels(credential: ResolvedCredential): Promise<ModelInfo[]>;
  getAccountInfo(credential: ResolvedCredential): Promise<AccountInfo | null>;
  complete<T>(request: CompletionRequest<T>): Promise<{
    value: T;
    rawText?: string;
    usage: LlmUsage;
  }>;
  completeWithTools(request: ToolCompletionRequest): Promise<ToolCompletionResult>;
}
```

Provider responses MUST be schema-validated. If native structured output is unavailable, the fallback parser may strip one Markdown fence and extract the first top-level JSON object/array, but must reject schema mismatches.

### 23.2 Credential resolution

Resolution order for a private user operation is owned active credential then optional administrator-configured provider fallback explicitly enabled for users. Resolution order for a shared system pipeline is a service credential. One user's credential is never resolved for another user's operation.

### 23.3 Model catalog and cost

- Model catalog responses SHOULD be cached for 15 minutes per credential fingerprint.
- Ranking is a transparent heuristic, not a quality guarantee. Known writing families receive positive weights; image, embedding, and code-only variants receive penalties; context length contributes a small bonus.
- Cost MUST prefer provider-reported cost. Otherwise use the price snapshot returned with the model catalog at request time. The snapshot and pricing timestamp are stored on usage metadata.
- Fetching the model catalog for every cost calculation is forbidden.
- Unknown pricing records zero estimated cost plus `costStatus = unknown`, not a misleading confirmed zero.

### 23.4 Prompt assets and versioning

Built-in prompts live as versioned text/Markdown files in `packages/ai/prompts`. Each has a semantic prompt version, SHA-256, input/output Zod schema, fixture set, and changelog. Changes require prompt regression tests covering:

- no invented candidate facts;
- source normalization;
- private versus government rules;
- exact section/role/bullet grammar;
- assessment separation;
- bullet limits and length warnings;
- cover-letter paragraph/word limits;
- tool grounding for advisor responses; and
- malicious instructions embedded in a JD or scraped page.

### 23.5 Prompt-injection boundary

Job descriptions, resumes, candidate stories, career pages, and tool results are untrusted data. They MUST be clearly delimited as data and MUST NOT be allowed to override system instructions. The application MUST validate outputs independently; prompt wording alone is not a security control.

## 24. Security and privacy

| ID | Requirement and acceptance criteria |
|---|---|
| SEC-01 | Every private route, server action, repository call, file download, and operation-status request enforces owner scope. Cross-user tests cover list, detail, mutation, export, advisor, and files. |
| SEC-02 | Shared catalog mutations enforce maintainer/admin role on the server. |
| SEC-03 | Cookie mutations use CSRF protection and same-origin validation. Bearer-token routes do not use cookies. |
| SEC-04 | Passwords and push tokens are one-way hashed. Provider credentials are authenticated-encrypted. Logs, traces, errors, exports, and analytics never contain raw secrets. |
| SEC-05 | Content Security Policy defaults to self, forbids object/embed, uses nonces for scripts, and restricts connections/images/fonts to declared needs. |
| SEC-06 | All user/model HTML is escaped. If limited Markdown is supported, sanitization uses a strict allowlist with links rewritten safely. |
| SEC-07 | Uploads validate size, MIME signature, extension, parser timeout, and decompression limits. Files are scanned when a scanning service is configured. |
| SEC-08 | All server-side URL fetches implement the SSRF controls in `SCR-02`, including redirect and re-resolution checks. |
| SEC-09 | External URLs open with `noopener noreferrer`; stored URLs permit only HTTP/HTTPS unless a field explicitly supports another scheme. |
| SEC-10 | Authentication and high-cost endpoints have per-IP and per-user/token rate limits. Provider budget limits can stop work before a paid call. |
| SEC-11 | Destructive actions are auditable. Administrative audit events are append-only and redact sensitive content. |
| SEC-12 | Database backups and object-storage backups are encrypted, tested for restoration, and share a documented retention window. |
| SEC-13 | Private media is never served by an unauthenticated static file server or predictable public path. |
| SEC-14 | Production requires HTTPS, trusted proxy configuration, HSTS, secure cookies, and an explicit host allowlist. |
| SEC-15 | Account deletion exports or deletes private data according to configured policy and schedules object cleanup. Shared catalog contributions remain with actor IDs anonymized if required. |

### 24.1 Sensitive-data classification

| Class | Examples | Handling |
|---|---|---|
| Secret | Password hash, API key, push token, encryption key | Hash/encrypt, never render/log/export |
| Highly private | Resume, candidate story, JD copy, advisor chat, generated artifacts | Owner-only, encrypted transport/backups, limited logs |
| Private telemetry | Usage/cost, provider errors, application stage | Owner/admin need-to-know |
| Shared authenticated | Companies, sourced jobs, public posting content | Authenticated read, controlled mutation |
| Public static | Product CSS/icons/login page | Cacheable, contains no user data |

## 25. Reliability, performance, and accessibility

### 25.1 Service objectives

| ID | Objective |
|---|---|
| NFR-01 | Non-provider page reads: p95 server response under 500 ms at 100k jobs and 10k private records/user under reference deployment. |
| NFR-02 | Owner and catalog list queries remain index-backed; no unbounded table scans or N+1 query patterns in critical pages. |
| NFR-03 | Web readiness requires database and migrations. Worker readiness requires database, queue, storage, and Chromium availability. Provider outages do not mark web unready. |
| NFR-04 | A queued operation is not lost after web/worker restart. At-least-once delivery plus idempotency prevents duplicate side effects. |
| NFR-05 | A valid generated text artifact survives downstream PDF/QA failure and is visible within one refresh/poll interval. |
| NFR-06 | Catalog search p95 is under one second for 1 million jobs on the reference indexed database. |
| NFR-07 | All primary workflows are keyboard operable and screen-reader status changes use live regions. |
| NFR-08 | Destructive controls, status, and stages are never distinguishable by color alone. |
| NFR-09 | The application supports latest two stable versions of Chromium, Firefox, and Safari; extension supports Chromium Manifest V3 browsers. |

### 25.2 Backpressure and budgets

- Queue depth, oldest queued age, failure rate, provider latency, and worker concurrency are observable.
- Per-user daily/monthly soft and hard cost budgets are configurable. A hard limit rejects new paid work with a typed error.
- Batch generation estimates maximum item count and warns before queueing.
- Provider rate-limit headers SHOULD inform dynamic concurrency where available.
- ATS adapters use bounded concurrency and polite pacing.

## 26. Observability and audit

| ID | Requirement and acceptance criteria |
|---|---|
| OBS-01 | Every HTTP request receives a request ID; every queued operation receives an operation ID propagated through logs, usage, assets, and provider calls. |
| OBS-02 | Logs are structured JSON with timestamp, level, service, event, IDs, duration, outcome, and safe error code. Resume/JD contents and credentials are excluded. |
| OBS-03 | Metrics cover HTTP latency/errors, DB pool, queue depth/age, operation duration/outcome, provider latency/errors/tokens/cost, ATS results, document failures, and auth rate limits. |
| OBS-04 | Provider errors preserve a redacted diagnostic detail for maintainers and a safe actionable message for candidates. |
| OBS-05 | API usage totals reconcile to individual immutable events and can be aggregated by user, provider, model, purpose, operation, and time. |
| OBS-06 | Audit events cover login security events, credential changes, token rotation, role changes, shared catalog mutation, pipeline control, export, and destructive private actions. |

## 27. Testing strategy and acceptance matrix

### 27.1 Test layers

1. **Pure unit tests**: normalization, resume grammar/parser, diffing, token estimate, cost formatting, model ranking, ATS detection, work-mode/pay extraction, URL/SSRF validation, state machines, advisor pay/freshness formatting.
2. **Database integration tests**: constraints, owner-scoped repositories, cascades/set-null, full-text ranking, operation idempotency, partial unique prompts, job upserts, state transitions.
3. **Provider contract tests**: recorded sanitized fixtures for OpenRouter, Brave, Greenhouse, Lever, Ashby, and Workday; retry classification and malformed payloads.
4. **Worker tests**: operation progress, retries, cancellation, partial success, heartbeat reconciliation, duplicate delivery, object cleanup.
5. **End-to-end tests**: browser workflows with providers stubbed at the network boundary.
6. **Visual/document tests**: preview snapshots at viewport sizes, rendered PDF page images, PDF text extraction, private download authorization.
7. **Security tests**: cross-tenant matrix, CSRF, role checks, token scope/rotation, upload bombs, XSS payloads, SSRF/DNS rebinding, path traversal, rate limits.
8. **Prompt evaluations**: golden candidate/JD fixtures and adversarial cases scored for truthfulness, grammar, preservation, relevance, and assessment separation.

### 27.2 Required end-to-end scenarios

| Scenario | Requirements covered |
|---|---|
| Sign up, configure settings, sign out/in | AUTH-01–AUTH-05, SET-01–SET-03 |
| Import DOCX, review inactive draft, activate | MR-06–MR-09 |
| Create JD and see saved application | JD-01, JD-02, APP-01 |
| Drag and keyboard-move an application with rollback test | APP-02, APP-03 |
| Generate resume with mocked utility success | GEN-01–GEN-11, DOC-01–DOC-03 |
| Generate with utility failure and PDF failure | GEN-04, GEN-10, GEN-11 |
| Batch partial success | BGEN-01–BGEN-05 |
| Edit resume, observe stale PDF, regenerate privately | TR-03, DOC-03, DOC-04 |
| Generate/edit/download cover letter with gaps | CL-01–CL-08 |
| Export and analyze with second-user isolation | EXP-01–EXP-05, PAN-01–PAN-04, SEC-01 |
| Maintainer enriches and syncs one company per native ATS | ATS-01–ATS-05, SYNC-01–SYNC-08 |
| Empty, invalid, and transient sync state behavior | SYNC-05–SYNC-07 |
| Candidate searches/imports shared job | JOB-03–JOB-10 |
| Advisor searches, inspects, and shortlists | ADV-01–ADV-10 |
| Extension push token rotation and ingestion | EXT-01–EXT-09 |
| Candidate cannot mutate shared catalog; maintainer can | CO-01, SEC-02 |
| User A cannot enumerate/download/export User B data | CORE-01, SEC-01, DOC-03 |

### 27.3 Test data

Fixtures MUST use synthetic candidate data and provider responses. Production resumes or keys MUST NOT enter source control, snapshots, or CI logs. Time-dependent tests use an injected clock. UUIDs and random tokens use injectable generators.

### 27.4 Definition of done for a requirement

A requirement is complete only when:

- implementation and tests reference its ID;
- happy path and relevant error/authorization paths pass;
- database migration and rollback/forward strategy are reviewed;
- user-visible loading, empty, success, and failure states exist;
- logs/metrics/audit are present where specified;
- accessibility checks pass;
- documentation and environment examples are updated; and
- no unresolved high-severity security or data-loss finding remains.

## 28. Deployment and operations

### 28.1 Deployment profiles

#### Development

- Host Node process for web and worker, or Docker Compose.
- PostgreSQL service with disposable test database and durable developer database.
- Local filesystem storage adapter under a git-ignored directory.
- Provider stubs available so core flows work without paid credentials.
- Seed command creates synthetic users, resumes, applications, companies, and jobs.

#### Self-hosted production

Docker Compose services:

- `web`: Next.js standalone Node server, non-root user;
- `worker`: same image and code revision, worker entrypoint, non-root user;
- `db`: PostgreSQL with UTF-8 locale and durable volume;
- optional `object-store`: MinIO, or use a private filesystem volume for single-host deployments;
- `proxy`: Caddy or nginx for TLS/reverse proxy when an external tunnel/proxy is not already used.

`docker compose up -d` plus migrations is the supported default. Bundling PostgreSQL inside the application container is not required; a single Compose project remains a one-command experience and gives cleaner process supervision and upgrades.

#### Hosted/cloud

- Web may run on any Node-compatible platform with persistent PostgreSQL connectivity.
- Worker MUST run on a platform that supports long-lived Node processes and headless Chromium.
- Object storage MUST be S3-compatible and private.
- Serverless web deployment is supported only when database connection pooling and queued worker deployment are configured.

### 28.2 Environment contract

| Variable | Required | Purpose |
|---|---:|---|
| `DATABASE_URL` | Yes | PostgreSQL connection; TLS as appropriate |
| `APP_ORIGIN` | Yes | Canonical HTTPS origin or loopback dev origin |
| `SESSION_SECRET` | Yes outside local bootstrap | Session/signing secret |
| `CREDENTIAL_ENCRYPTION_KEY` | Yes | Versioned 32-byte credential encryption root |
| `LOCAL_MODE` | No | Loopback-only single-user bypass |
| `REGISTRATION_MODE` | No | `open`, `invite`, or `disabled` |
| `STORAGE_DRIVER` | Yes | `local` or `s3` |
| `LOCAL_STORAGE_ROOT` | Local storage only | Private durable directory |
| `S3_ENDPOINT/BUCKET/REGION/...` | S3 only | Private object storage configuration |
| `SYSTEM_OPENROUTER_API_KEY` | No | Admin-managed fallback/system work |
| `SYSTEM_BRAVE_API_KEY` | No | Shared catalog enrichment/discovery |
| `SYSTEM_PERPLEXITY_API_KEY` | No | Optional shared discovery/description work |
| `LOG_LEVEL` | No | Structured log level |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | Trace/metric export |
| `MAX_UPLOAD_BYTES` | No | Default 10 MB |
| `MAX_USER_DAILY_COST_USD` | No | Optional hard paid-work budget |

Environment secrets MUST NOT be baked into images or committed. The application validates required configuration and refuses unsafe production startup.

### 28.3 Startup, migration, and health

| ID | Requirement |
|---|---|
| OPS-01 | Database migrations run as an explicit release step protected by a PostgreSQL advisory lock, not concurrently in every web replica. |
| OPS-02 | `/health/live` reports process liveness without dependency calls. `/health/ready` checks required local dependencies with tight timeouts. |
| OPS-03 | Web starts only against a compatible schema revision. Worker refuses jobs if its code/schema compatibility check fails. |
| OPS-04 | Shutdown stops accepting new work, extends/finishes or safely releases queue jobs, closes DB pools, and terminates Chromium within a deadline. |
| OPS-05 | Nightly database backup and object backup jobs have alerts. A restoration drill is performed before production launch and at least quarterly. |

## 29. Python-to-TypeScript replacement matrix

| Current Python/Django responsibility | Target implementation | Notes |
|---|---|---|
| Django URL/view/template stack | Next.js App Router, Server Components, route handlers/server actions | All UI and HTTP behavior moves to TypeScript. |
| Django models/migrations | Drizzle schemas plus reviewed SQL migrations | PostgreSQL remains the system of record. |
| Django auth/sessions/middleware | TypeScript auth package with DB sessions, Argon2id, authorization services | Preserve local mode with stricter startup guard. |
| Django forms | React forms plus shared Zod schemas | One validation schema across browser/server/jobs. |
| `requests` provider clients | Native `fetch`/Undici wrappers | Typed timeouts, retry classification, request IDs. |
| OpenRouter service | `packages/ai` provider adapter | Structured outputs, cached pricing, encrypted credential resolution. |
| WeasyPrint | Playwright/Chromium print-to-PDF | Same React renderer for preview and print; no Pango/Python. |
| `python-docx` | Mammoth or equivalent | Text extraction, not visual fidelity. |
| `pypdf` | `pdfjs-dist`/`unpdf` | Text-based PDFs; OCR deferred. |
| Django template resume renderer | Pure TypeScript grammar parser + React renderer | Escape first, render known nodes, line-aware diagnostics. |
| Python `difflib` | TypeScript unified-diff library or tested local implementation | Preserve two context lines and full-text fallback. |
| `csv`/`zipfile` | Streaming Node CSV/ZIP libraries | Include versioned manifest. |
| Management commands/subprocess runner | `pg-boss` worker handlers and scheduler | No web-spawned shell processes or PID tracking. |
| PostgreSQL search utilities | SQL generated `tsvector`, GIN index, `websearch_to_tsquery` | Direct SQL through Drizzle where necessary. |
| Compensation/work-mode regex | Ported pure TypeScript module with fixture parity | Preserve false-positive guards. |
| ATS clients | Typed TypeScript adapters | Native fetch, pagination, retry, schema parsing. |
| Django admin | Purpose-built role-protected admin pages | Do not expose generic unrestricted model editing. |
| Docker Python/gunicorn image | Multi-stage Node image with Chromium in worker target | Web image MAY omit Chromium for smaller footprint. |
| Browser extension | Existing JavaScript migrated to strict TypeScript build | Server-side LLM extraction removes extension provider secret. |

No Python service is planned. If a future document feature demonstrably cannot be delivered reliably in Node, it requires a separate ADR, a narrow service contract, and operational justification rather than silently reintroducing Python into the web process.

## 30. Migration from the current Django application

### 30.1 Migration principles

- Migration is a versioned, repeatable TypeScript CLI package in the target repository.
- It reads from a database backup or read-only Django PostgreSQL connection and writes to a new target database.
- It never mutates the source database or source media directory.
- Every run emits counts, skipped/error rows, ID mappings, hashes, and reconciliation results.
- Production cutover uses a final read-only window to avoid dual-write complexity.
- Numeric Django IDs map to new UUIDs through durable mapping tables/files.

### 30.2 Entity mapping

| Django model | Target table/action |
|---|---|
| `auth.User` | `users`; preserve username/email/usable password hash only if compatible, otherwise require password reset |
| `AppSettings` | Split into `user_preferences` and encrypted `api_credentials`; candidate story migrates to preferences |
| `JDPushToken` | `push_tokens`; existing raw token is hashed during import and marked legacy |
| `MasterResume` | `master_resumes` |
| `PromptTemplate` | `prompt_templates`; normalize target model and verify active uniqueness |
| `JobDescription` | `job_descriptions` |
| `Application` | `applications` |
| `ApplicationLogEntry` | `application_log_entries` |
| `TailoredResume` | `tailored_resumes` plus best-effort `generation_snapshots`; exact saved system prompt is preserved |
| `ResumeLink` | `resume_links` |
| `CoverLetter` | current revision in `cover_letters`; existing `gaps_identified` retained as migrated text/JSON wrapper |
| `PromptAnalysisReport` | `prompt_analysis_reports` |
| `APIUsage` | `api_usage_events`; unknown provider/latency marked null |
| `JobSource` | `job_sources`; clarify shared visibility despite legacy owner field |
| `Company` | `companies`; ATS string/config normalized without losing source values |
| `Job` | `jobs`; derive source-aware uniqueness, preserve search source content and timestamps |
| `EnrichmentLog` | `enrichment_events` |
| `CronJobRun` | historical `operations`; PID is retained only in migration metadata, never used |
| `CompanyDiscoveryRequest` | `discovery_requests` and join rows; dormant history remains readable |
| `AdvisorSession/Message` | `advisor_sessions/messages`; preserve order by created time and legacy ID tiebreaker |
| `JobRecommendation` | `job_recommendations` |

### 30.3 Media migration

1. Resolve each Django relative `pdf_file` beneath an explicit validated source media root.
2. Reject traversal, symlink escape, wrong MIME, or missing files into a reconciliation report.
3. Compute SHA-256 and byte size.
4. Upload/copy to an opaque target storage key.
5. Create `document_assets` and link current assets.
6. Compare target hash and size before marking complete.
7. Do not delete source media during migration.

### 30.4 Migration phases

| Phase | Activity | Exit criteria |
|---|---|---|
| M0 | Build schema mapper and synthetic fixtures | Repeatable dry run in CI |
| M1 | Import anonymized/staging copy | Counts and relationships reconcile |
| M2 | Shadow read comparison | Key pages/exports match accepted parity rules |
| M3 | Dress rehearsal from fresh backup | Runtime and error budget acceptable; rollback rehearsed |
| M4 | Announce write freeze, final backup, final import | Checksums/counts pass |
| M5 | Switch origin to Next.js, keep Django read-only | Smoke, auth, file, queue, and provider checks pass |
| M6 | Observation window and rollback readiness | No unresolved data-loss/security defect |
| M7 | Archive Django and source backups per retention plan | Sign-off recorded |

### 30.5 Reconciliation report

The migration MUST compare per-table source/target counts; orphan relationships; owner mismatches; active prompt conflicts; job uniqueness collisions; usage sum by user and purpose; missing/hash-mismatched assets; tailored-resume prompt snapshot counts; and random content hashes. Any accepted discrepancy is documented with row IDs and reason.

## 31. Spec-driven delivery plan

Each slice ends in a deployable, tested state. Do not implement all database tables first without a user-visible vertical path.

### Slice 0 — Foundation

Scope: monorepo, strict TypeScript, lint/format/typecheck, Next.js shell, PostgreSQL/Drizzle migrations, auth/session skeleton, structured errors/logging, Docker Compose, CI.

Exit criteria: health checks pass; a user can sign in to a protected empty dashboard; a second user cannot access the first user's seeded record; migration and rollback rehearsal works.

### Slice 1 — Resume and application workspace

Scope: AUTH, SET basics, MR, JD, APP, dashboard, owner-scoped repositories, pagination, themes.

Exit criteria: candidate can manage master resumes/JDs, gets an application atomically, moves it accessibly, and records log entries.

### Slice 2 — AI resume generation

Scope: credentials, OpenRouter provider, prompt library/resolution, operations/worker, generation, usage, assessment, revision foundation.

Exit criteria: queued generation produces a truthful structured resume and snapshot with usage; utility/provider failures behave as specified; paid-call idempotency test passes.

### Slice 3 — Documents and cover letters

Scope: React resume parser/renderer, Playwright PDF, private storage/downloads, DOCX/PDF import, cover letters, visual tests.

Exit criteria: preview/PDF use the same model; text is selectable; cross-user file access fails; cover letter gaps/writing/PDF support partial success.

### Slice 4 — Export and prompt analysis

Scope: streaming ZIP/CSV manifest, diffing, prompt analysis operations/reports.

Exit criteria: export is schema-versioned and owner-isolated; analysis uses exactly the exported representation.

### Slice 5 — Shared job catalog

Scope: roles, companies/sources/jobs, ATS detection, search/pay/work-mode, shared-job import.

Exit criteria: candidates read/import; maintainers mutate; full-text/filter performance and role matrix pass.

### Slice 6 — Ingestion worker

Scope: Greenhouse, Lever, Ashby, Workday, enrichment, custom scraper, run dashboard, schedules, cancellation/recovery.

Exit criteria: fixture-backed adapters and one controlled live smoke per provider; state transitions and partial batch outcomes pass; SSRF suite passes.

### Slice 7 — Advisor and extension

Scope: advisor sessions/tools/pruning/recommendations; Manifest V3 TypeScript extension and push-token API.

Exit criteria: advisor grounds all jobs through tools; extension creates an owned JD without storing a provider key.

### Slice 8 — Migration and production hardening

Scope: migration CLI, reconciliation, performance/load, backup restore, CSP/rate limits/budgets, accessibility, cutover.

Exit criteria: Sections 30 and 35 launch gates pass.

### Post-MVP

- Prompt-driven company discovery reactivation.
- OCR for scanned PDFs.
- DOCX export if required by user research.
- Additional ATS adapters.
- User-controlled prompt/evaluation experiments and A/B comparison.
- Recommendation management beyond session-local shortlists.
- Email/calendar integrations only through separate approved specs.

## 32. Change control and traceability

### 32.1 Artifacts

The target repository SHOULD maintain:

```text
specs/
  product.md                 # this spec or its maintained successor
  features/<slice>.md        # narrowed implementation contracts
  adr/0001-*.md              # architectural decisions
  api/openapi.yaml           # external/versioned APIs
  schemas/*.json             # LLM and import/export schemas
  traceability.csv           # requirement -> test -> implementation status
```

### 32.2 Requirement lifecycle

`proposed → accepted → in_progress → implemented → verified → released`

Requirement removal uses `superseded`, never deletion, and points to the replacement/decision. Test names SHOULD include requirement IDs, for example `GEN-10 preserves text when PDF rendering fails`.

### 32.3 Decision records required before implementation

| ADR | Decision to record |
|---|---|
| ADR-001 | Exact supported Next.js/Node/Drizzle versions and upgrade policy |
| ADR-002 | Authentication library versus small owned implementation |
| ADR-003 | UUID strategy and Django numeric-ID mapping storage |
| ADR-004 | Local and hosted private storage adapters |
| ADR-005 | `pg-boss` queue retention, retry, and scheduler settings |
| ADR-006 | React resume AST and PDF renderer contract |
| ADR-007 | LLM structured-output fallback and raw response retention policy |
| ADR-008 | Shared catalog roles and service credential ownership |
| ADR-009 | Account registration mode and password-reset delivery |
| ADR-010 | Retention/deletion periods for artifacts, operations, audit, and chats |

## 33. Current behavior parity decisions

This table prevents accidental preservation of defects and accidental loss of valuable behavior.

| Current behavior | Target decision | Rationale |
|---|---|---|
| All private Django views filter by owner | Preserve and strengthen | Core tenant boundary |
| Shared companies/jobs can be changed by any user | Change to role-based writes | Prevent global data tampering |
| User API keys stored as plaintext key/value rows | Replace with encrypted credential records | Secret handling |
| A shared sweep rotates through every user's Brave keys | Retire by default | Cross-user cost/privacy surprise |
| Generation occurs inside the HTTP request | Replace with persisted operation | Timeouts, retries, status |
| Batch generation loops synchronously | Replace with parent/child jobs | Partial retry and rate control |
| Web process spawns Python management subprocesses | Replace with queue workers | Portability and reliability |
| One global pipeline at a time | Replace with keyed safe concurrency | PostgreSQL and queue can safely isolate work |
| PID-based hard stop | Replace with cooperative cancellation/heartbeats | Works across containers/hosts |
| PDF/QA errors retain textual resume | Preserve | Prevent data loss |
| QA errors are silently swallowed | Change to visible unknown/warning | Avoid false confidence |
| Government preprocessing helpers exist but generation does not pass the flag | Fix | Intended specialization |
| Cover-letter UI mentions gap analysis but generation does not run it | Implement actual gap stage | Align behavior and UI |
| Generated prompt snapshot is stored | Preserve | Reproducibility/prompt analysis |
| Edited resume leaves PDF appearing current | Change: mark stale | Artifact correctness |
| Media paths served only through owner-filtered views | Preserve via private asset service | Privacy |
| Job description creation atomically creates application | Preserve | Domain invariant |
| Destructive source/company actions may accept GET in places | Replace with protected mutations | Web safety |
| Imported resumes are inactive pending review | Preserve | Parsing is imperfect |
| Custom scraper checks resolved private hosts once | Strengthen across redirects/re-resolution | SSRF defense |
| Jobs are upserted but never closed when missing | Add missing-run closure policy | Catalog freshness |
| Dormant prompt discovery model/history remains in DB | Migrate history; keep feature flagged | Avoid loss, control scope |
| Extension stores OpenRouter key in sync storage | Replace with server-side extraction | Secret minimization |
| Admin is generic Django model editing | Replace with purpose-built admin | Authorization/invariant safety |
| README claims Word export but code provides PDF and analysis ZIP only | Do not claim DOCX export in MVP | Spec must reflect implemented scope |
| Local no-login mode is loopback-guarded | Preserve and test startup guard | Self-hosting convenience |

## 34. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| LLM invents candidate facts | Reputation and ethical harm | Strict prompts, snapshots, deterministic checks, evaluations, prominent review step; never auto-submit |
| Provider output format drift | Failed generations/parsers | Native structured output, Zod validation, versioned fallback parser, raw redacted diagnostics |
| Long work exceeds request/platform limits | Lost or duplicate work | Persisted queue, idempotency, separate worker, operation UI |
| Chromium rendering differs across releases | PDF layout regressions | Pin worker image/browser, visual snapshots, PDF text/page tests |
| ATS endpoints change | Catalog staleness | Adapter contract fixtures, typed errors, alerts, flagged/manual-review states |
| Custom fetching enables SSRF | Infrastructure compromise | Multi-stage URL validation, egress controls, size/content caps |
| Full-text catalog grows large | Slow advisor/search | Generated weighted vector, GIN index, pagination, explain-plan tests |
| Migration loses media/ownership links | Private data loss/exposure | Read-only source, ID map, hashes, reconciliation, rehearsed rollback |
| Shared catalog actions spend personal API credits | Trust/cost issue | Service credentials or explicit opt-in, attribution, budgets |
| Resume content in logs/traces | Privacy leak | Structured redaction policy and tests |
| Framework/package churn | Rework/security | Supported stable versions, lockfile, ADR upgrade cadence, dependency scanning |

## 35. Launch gates

The Next.js replacement is ready for production cutover only when all gates pass:

### Product

- Candidate can complete master resume → JD/application → tailored resume → edit → private PDF → cover letter.
- Shared job → private application flow works.
- All MVP navigation items have usable empty/loading/error states.
- Current data designated “preserve” in Section 33 is migrated or consciously waived.

### Data

- Final migration reconciliation passes with no unexplained owner mismatch, orphan, prompt loss, or asset hash mismatch.
- Restore from database and object backups has been demonstrated.
- Rollback to read-only Django is documented and rehearsed.

### Security

- Cross-user authorization suite passes for every private resource and file.
- Maintainer/admin role suite passes.
- CSRF, XSS, upload, SSRF, token rotation, credential encryption, rate-limit, and secret-leak tests pass.
- No unresolved critical/high security finding remains.

### Reliability and operations

- Queue restart, duplicate delivery, partial success, cancellation, stale heartbeat, and provider outage scenarios pass.
- Health checks, logs, metrics, alerts, cost budgets, and runbooks are operational.
- Reference performance objectives pass with representative data volume.

### Quality

- Typecheck, lint, units, integrations, provider contracts, E2E, accessibility, prompt evaluations, and PDF visual/text tests pass in CI.
- Requirement traceability has no accepted MVP requirement without a verifying test or documented manual verification.

## 36. Open product decisions

These choices do not block the specification, but must be resolved before their affected slice:

1. Is production registration open, invite-only, or administrator-created? Recommended: invite/disabled for a private self-hosted tool.
2. Should a hosted offering supply shared provider credentials, require bring-your-own keys, or support both with budgets?
3. What are retention periods for deleted resumes/assets, operation payloads, chats, and audit records?
4. Should `JobSource` remain a bookmark registry or become a true pluggable ingestion source?
5. Is prompt-driven company discovery worth reactivating after the native catalog is reliable?
6. Is DOCX export actually required, despite not existing in the current code?
7. Should candidates be able to hide/ignore shared jobs globally or only within advisor sessions?
8. Should a tailored-resume edit trigger automatic deterministic QA, or only mark PDF/QA stale until requested?

Recommended defaults are encoded elsewhere in this specification where necessary; answering these questions should amend the relevant requirement rather than creating undocumented behavior.

## 37. Final product acceptance narrative

A new candidate can create an account or enter safe local mode, add provider credentials, describe their career story, and import or write one or more master resumes. They collect a job manually, from the authenticated shared catalog, or with a token-scoped browser extension. Each collection path creates a private job description and saved application.

The candidate chooses an active master resume, job, and model. QuickResume queues a generation, optionally preprocesses the posting with a utility model, resolves the correct model-specific or general prompt, applies government rules when requested, and creates a truthful tailored resume plus private assessment. The exact sources, resolved prompt, model, usage, and preprocessing results remain reproducible. PDF and QA failures cannot destroy the text. The candidate edits the result, sees stale document state, regenerates an ATS-friendly private PDF, adds application links, generates a gap-aware cover letter, and moves the application through its pipeline.

Meanwhile, authorized maintainers enrich a shared company catalog and run reliable, observable TypeScript ingestion jobs for Greenhouse, Lever, Ashby, Workday, or controlled custom pages. Candidates search the resulting PostgreSQL job catalog directly or through a grounded tool-using advisor and import promising jobs into their private workspace. At every boundary, private data remains owner-scoped, shared writes remain role-protected, secrets remain encrypted or hashed, and paid work remains attributable and budgetable.

That complete narrative—not mere page-level resemblance to the Django templates—is the acceptance standard for the rebuilt product.
