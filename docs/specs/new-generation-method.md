# New generation method (design notes)

Status: in progress on branch `new-generation-method`, delivered in slices (see "Implementation" below).

## Why

The current method (the default, shipped 2026-11-29) is one tailoring call with a short
`SYSTEM_PROMPT` in `resume/services/openrouter.py`, followed by code: tools lines and projects
restored from the master (`resume/services/preserve.py`), page fit by measuring
(`resume/services/page_fit.py`), then the fidelity, chronology, AI-phrase and QA checks. The model
still selects, rewrites, orders and cuts in that one call. The new method breaks that apart: the
master becomes a fact base, selection happens in code, and the model only drafts phrasings that the
user approves.

## Toggle

- Per-user `AppSettings` key `generation_method`: `current` (default) or `new`, on the Settings
  page. Any other stored value reads as `current`.
- `current` is the pipeline described above and is not changed by this work. The new path is a
  separate app (`factbase/`) that does not import the current path's prompt internals; shared
  helpers (PDF, page fit, fidelity, chronology, AI-phrase scrub, QA, ATS, `preserve.py`) may be
  reused.
- The toggle switches both the master-resume UI and the generation path.
- Each generated resume records which method produced it (`TailoredResume.generation_method`).
- Batch generation, the auto-generation queue, Advisor and agent tools stay on the current method.

## Master resume as a fact base

- The unit is an **accomplishment**: one experience bullet's worth of fact. Single bullet, not a
  situation/action/result record.
- An accomplishment has an ID, its role/job, the fact, metric, scope, tools, and attached evidence.
- Metric, dates and scope live on the accomplishment, not on variants. Variants cannot change them.
- Jobs, skills, education, summary and projects are structured items with IDs as well.
- The existing masters are already in the database. The new structure is seeded from them by an
  explicit, reviewed, one-way import. Old masters stay read-only and unchanged.

## Role families and variants

- Role families: implementation, csm, consulting, developer, fixed in code
  (`factbase.models.FAMILY_CHOICES`). The default phrasing covers everything else.
- Each accomplishment has a default phrasing plus optional per-family variants. A missing variant
  falls back to the default.
- One active variant per accomplishment per family; replacing one keeps the old in history.
- Every variant records provenance: hand-written, imported, or drafted for an application, and when.

## Scoring

- Each item (and variant) is scored per job: helps or hurts, magnitude on a small fixed scale
  (-3..+3), with a one-line reason tied to a JD requirement.
- Two kinds of negative: **irrelevant** (costs space, drop when the page is full) and **harmful**
  (overqualified, wrong field, gap signal; cut or reframe even with room).
- Evidence strength raises magnitude: quantified, verifiable items weigh more.
- Source of score: tags give a base score, a model adjusts only ambiguous cases.
- Tags come from a fixed vocabulary with synonyms (`factbase/services/tags.py`), assigned in code
  on import and to the JD at analysis; the user can edit an accomplishment's tags.
- Near-duplicate items are discounted when selecting.

## Stages

1. Analyze the JD: keyword tiers, weighted role-family mix, what the employer values.
2. Score and select: choose items and best variant to maximize impact within the page budget,
   in code.
3. Fill gaps: where no variant fits the job's family, a model drafts one from the accomplishment's
   facts only, written for the family and not for the single posting. It is checked against the
   metric, scope and dates before the user sees it.
4. Approve: the user approves the draft; it is saved under the family and used. Everything saved
   is approved. No "use once" option.
5. Assemble and fit in code: layout, caps, page-fit trim.
6. Verify: existing fidelity, chronology, AI-phrase and QA checks, per section, with retry of only
   the failing section.

## Rules to enforce in code, not in the prompt

- Metrics from the accomplishment appear in every variant.
- Bullet and role caps.
- Tools line and projects section preserved.
- No invented certifications.

## Decisions (2026-11-29)

- Family list: the four above, fixed in code for v1. User-editable families are a later change.
- Tag vocabulary: fixed vocabulary + synonym lists, matched in code; each tag carries the families
  it signals, which is what the JD analysis uses to weigh the family mix.
- Close family mix: use the top family's variant. If the top two families are within 15 points,
  use whichever of their existing variants overlaps the JD's keywords more; on a tie, the default
  phrasing.

## Open

- Whether outcomes (interviews) eventually feed scores.

## Implementation

Slice 1: setting, data model, import.
- `factbase.models`: `FactBaseImport`, `FactJob`, `Accomplishment` (fact = default phrasing,
  metric, scope, tools, tags, evidence), `AccomplishmentVariant` (family, provenance, one active
  per family, history kept), `FactItem` (header, summary, skills, education, certifications,
  projects, other).
- Import (`factbase/services/importer.py`): the master is converted to the canonical text
  convention, the user corrects it on the review page, then applies. The first import seeds the
  fact base; later imports merge work experience only (a reworded bullet with the same numbers
  becomes the master's family variant, anything else a new accomplishment).
- Variant rules in code (`factbase/services/variants.py`): every metric kept, no new numbers or
  credentials, one line.

Slice 2: analysis, scoring, selection (all in code).
- `factbase/services/analysis.py`: splits the posting into must-have / duties / nice-to-have by its
  own headings, tags each tier, weighs tags (must 3, duties 2, nice 1), computes the family mix from
  the title and tag affinities, and reads seniority from the title.
- `factbase/services/scoring.py`: -3..+3 per accomplishment with a reason naming the matched JD
  requirement; quantified or evidenced items get +1; `irrelevant` is -1; `harmful` is -2
  (people management for a junior role, or only off-field tags for the job's family). Items with a
  thin match are marked ambiguous; only those accept a model's -1/0/+1 adjustment.
- Selection: highest scores first within role caps (6, 5, 4, 3, then 2) and an 18-bullet budget;
  near-duplicates (word overlap >= 0.6) are discounted; harmful items are never used; every role
  keeps its best non-harmful bullet. Phrasing follows the close-mix rule above; a selected item
  with no valid variant for a family the job leans toward (share >= 0.35) is queued for drafting
  (at most 8 per run).
- Fact Base > Scoring preview shows the analysis, every score with its reason, and the selection
  for any saved job description, without model calls.

Slice 3: drafting, approval, assembly, verification.
- `FactGenerationRun` holds one run's stages (queued, analyzing, needs_approval, assembling, done,
  failed); `VariantDraft` holds each drafted phrasing until the user decides. Model calls run in the
  leased worker `run_factbase_generation`, never in a request.
- Drafting (`factbase/services/drafting.py`): one structured call to the chosen model with only the
  selected accomplishments' facts (fact, metric, scope, tools, role, dates) and their family; the
  posting is not sent. Each draft is scrubbed for stock AI phrases and checked with the variant rules
  before the user sees it. When a utility model is set, it first reviews the ambiguous scores
  (-1/0/+1 each, at most 15 items).
- Approval: approve (optionally edited, checked again) saves the draft as the family's active variant
  with provenance `drafted` and the application; reject falls back to the default phrasing. There is
  no "use once".
- Assembly (`factbase/services/assemble.py`): selection is recomputed with the saved variants; header,
  summary, skills, education and certifications are copied verbatim; every role keeps its dates and
  tools line; projects are always included (at most 4). Then the AI-phrase scrub, fidelity check
  against the whole fact base (on a critical failure the experience section is reassembled once
  with default phrasings), chronology and formatting checks, page fit, PDF, ATS report and QA.
- The resume is a normal `TailoredResume` with `generation_method='new'`, so editing, cover letters
  and sharing work as before. Settings > New sends the single Generate Resume page to
  Fact Base > Generate (`?method=current` uses the current page once).
