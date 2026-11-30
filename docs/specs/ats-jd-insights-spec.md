# Spec: ATS parse checker, JD keyword coverage, application funnel insights

**Status:** proposed
**Target repo:** `quickresume` (Django 6, WeasyPrint, pypdf)
**Source of design:** `reactive-resume` — `packages/resume/src/ats-pdf/`, `apps/web/src/features/applications/insights.ts`
**Written:** 2026-08-30

---

## 0. Why these three

QuickResume generates tailored resumes with an LLM, renders them to PDF with WeasyPrint, and never
verifies the result. The only quality gate today is `TailoredResume.qa_passed` — a second LLM call
(`resume/services/generation.py:21`, `run_pdf_qa`) that costs tokens, is non-deterministic, and
cannot see the PDF's geometry at all.

Three additions exploit data already in the database and cost zero tokens:

| # | Feature | Uses data already stored | Token cost |
|---|---------|--------------------------|------------|
| 1 | Deterministic ATS parse check | `TailoredResume.pdf_file` | none |
| 2 | JD keyword coverage | `JobDescription.content` + resume text | none |
| 3 | Application funnel insights | `Application.stage` | none |

Read #1 and #2 as one build — they share the extraction layer and render into one report page.
#3 is independent and much smaller; do it first if you want a quick win.

### Honest scoping note

Because QuickResume controls its own PDF generation (single-column WeasyPrint templates in
`resume/services/pdf_styles/`), most parse rules will pass on generated output from day one. The
recurring value is therefore concentrated in three places, in this order:

1. **JD coverage (#2)** — runs against a different job description every generation. Genuinely
   recurring signal, and the thing your current pipeline most conspicuously fails to measure.
2. **Imported resumes** — `master_resume_import` (docx) and `resume/services/pdf_parser.py` accept
   user files whose quality you do not control. This is where parse checks earn their keep per-file.
3. **Template regression harness** — run the checker over `pdf_styles/` output in CI. Catches the
   day a CSS change introduces a gutter, shrinks body text below 9pt, or breaks font embedding.
   High value once, then static — but it is the kind of static that stays correct for years.

Do not oversell #1 as a per-generation quality gate on your own templates. Sell it as (2) + (3).

---

## 1. Feature 1 — deterministic ATS parse check

### 1.1 What it measures, and what it does not

It measures **whether software can recover the facts on the page**. It does not predict whether an
application will be rejected, and no report copy should imply it can. Reactive Resume is careful
about this in its own docstrings and the discipline is worth keeping: the moment a score claims to
predict outcomes, every number in it becomes indefensible.

### 1.2 Architecture — four layers, strictly separated

The single most valuable structural idea to copy: **the extraction layer never names its PDF
library**. In reactive-resume, `harvest.ts` accepts any object with the right shape, so the same
engine runs under pdf.js in a browser, under Node on a server, and under a test fixture with no PDF
at all. Ported to Python:

```
resume/services/ats/
    __init__.py         # analyze_pdf_resume() — the only public entrypoint
    catalog.py          # every rule: severity, category, cap/deduction, meaning, action
    thresholds.py       # every magic number, in one place
    extract.py          # Layer 1→2: pdfplumber/pypdf → RawExtraction → ExtractedDocument
    semantics.py        # Layer 3: headings, contact, dates, text quality
    score.py            # Layer 4: check results → score (direct port, ~70 lines)
    rules/
        __init__.py     # ALL_CHECKS registry
        parseability.py
        layout.py
        sections.py
        contact.py
        dates.py
        content.py
    jd/
        match.py        # Feature 2 (see §2)
        tokenize.py
        stopwords.py
        aliases.py
```

**Layer 1 — `RawExtraction`.** Plain, serializable dataclasses (or TypedDicts) describing what a PDF
reader handed back, unmassaged. Fields: file name/size/magic-bytes-ok, page count, truncated flag,
per-page `width/height/rotation/items[]`, `fonts[]`, `links[]`, document metadata
(`producer, creator, title, author, language, pdf_version, is_encrypted, is_xfa, is_collection,
is_tagged, has_acroform`), and `operators_available`.

Each text item: `str`, `transform` (6-float PDF text matrix), `width`, `height`, `font_ref`,
`has_eol`. Read font facts **from the font object itself**, never from a synthesised CSS family
name — reactive-resume calls this out explicitly in `types.ts` and it matters: the CSS family is a
guess, the PostScript name (`ABCDEE+Calibri`) is a fact.

**Layer 2 — `ExtractedDocument`.** Geometry derived purely from layer 1, normalised to a
**top-left origin in points**. Groups items into `TextLine`s with bounding boxes, modal font size,
dominant font ref, and — critically — `mean_stream_index`, the average position of the line's spans
in the content stream. Per page it computes:

- `inversion_ratio` — share of adjacent line pairs whose stream order disagrees with geometric
  order, in [0,1]. A clean single-column page threads at ~0. **This is the reading-order signal**,
  and it is the one metric that most directly predicts "the ATS read my resume as word soup".
- `gutter` — a full-height empty vertical band: `{x, width, coverage, split_ratio}`. `coverage` is
  the fraction of text-bearing height the band stays clear; `split_ratio` (in [0, 0.5]) is the
  lighter side's share of spans that sit wholly on one side. Near 0.5 = a real two-column page;
  near 0 = one wide column with a stub beside it. **Both are required** — coverage alone
  misclassifies a resume with a wide right margin as two-column.
- `margins`, `text_area_ratio`.

Document-wide: `full_text` (geometric reading order, one line per line, blank line between pages),
`char_count`, `word_count`, `modal_font_size`, `modal_font_ref`, `distinct_font_refs`.

**Layer 3 — `ResumeSemantics`.** Resume meaning read off the geometry: detected headings (with a
`distinguished` flag — does it stand out by size, case, or weight?), contact entities, date tokens,
text-quality ratios, bullet/role-line/all-caps counts, employment gaps, repeated bullet openings,
repeated running heads.

**Layer 4 — checks and score.** Each check is `(code, run(context) -> Outcome)`.

### 1.3 Tri-state outcomes — do not skip this

Every check returns `pass`, `skip(reason)`, or `fail(findings)`. `skip` reasons are enumerated:
`no-text`, `no-operators`, `not-english`, `not-applicable`, `encrypted`, `insufficient-data`.

This exists so the report can state a **truthful denominator**. "38 of 41 applicable checks passed"
is a real sentence; "38 of 52 checks passed" when 11 could not run is a lie that makes every good
resume look mediocre. The section checks are the clearest case: heading recognition works off an
English alias list, so a German resume must `skip("not-english")`, never assert "no work history
found".

Wrap every check in try/except and convert a raised exception to `skip("insufficient-data")`.
Reactive-resume's comment on this is right and worth reproducing: real files are stranger than any
fixture, and a report missing one row is worth far more to the person holding the file than no
report at all.

### 1.4 The scoring algorithm — port exactly

Two properties make the number defensible. **Warnings are charged once per code** however many times
they fire, so a resume with nine malformed dates is not punished nine times for one habit. And
**blockers put a hard ceiling on the total**, not merely a deduction — a file with no text layer
cannot average its way to 82 on the strength of its margins. Tips are counted nowhere; they are
reported beside the score, never inside it.

```python
# resume/services/ats/score.py
from dataclasses import dataclass

# Contribution of each scored category. Sums to 100 by construction.
CATEGORY_WEIGHTS = {
    'parseability': 35,
    'layout':       20,
    'sections':     20,
    'contact':      15,
    'dates':        10,
}
SCORED_CATEGORIES = list(CATEGORY_WEIGHTS)   # note: 'content' is deliberately absent

# What a blocker costs its own category, on top of the ceiling it puts on the overall score.
BLOCKER_CATEGORY_PENALTY = 60


def _clamp(value):
    return min(100, max(0, value))


@dataclass
class CategoryScore:
    category: str
    score: int
    weight: int
    applicable_checks: int
    passed_checks: int
    skipped_checks: int


@dataclass
class ScoreBreakdown:
    score: int                  # 0-100 integer. A parse check has no business reporting 82.4.
    categories: list
    capped_by: list
    applicable_checks: int
    passed_checks: int
    skipped_checks: int


def score_checks(results):
    scored = [r for r in results if r.severity != 'tip']
    categories = []

    for category in SCORED_CATEGORIES:
        in_cat = [r for r in scored if r.category == category]
        failed = [r for r in in_cat if r.status == 'fail']

        penalty = sum(
            BLOCKER_CATEGORY_PENALTY if r.severity == 'blocker' else rule_deduction(r.code)
            for r in failed
        )

        categories.append(CategoryScore(
            category=category,
            score=_clamp(100 - penalty),
            weight=CATEGORY_WEIGHTS[category],
            applicable_checks=len([r for r in in_cat if r.status != 'skip']),
            passed_checks=len([r for r in in_cat if r.status == 'pass']),
            skipped_checks=len([r for r in in_cat if r.status == 'skip']),
        ))

    weighted = sum(c.score * c.weight for c in categories) / 100

    caps = sorted(
        ((r.code, rule_cap(r.code) or 100)
         for r in scored if r.status == 'fail' and r.severity == 'blocker'),
        key=lambda pair: (pair[1], pair[0]),
    )
    ceiling = 100 if not caps else min(cap for _, cap in caps)

    return ScoreBreakdown(
        score=_clamp(min(round(weighted), ceiling)),
        categories=categories,
        capped_by=[code for code, _ in caps],
        applicable_checks=len([r for r in scored if r.status != 'skip']),
        passed_checks=len([r for r in scored if r.status == 'pass']),
        skipped_checks=len([r for r in scored if r.status == 'skip']),
    )
```

Two Python gotchas when porting: `round()` is banker's rounding (`round(2.5) == 2`), unlike JS
`Math.round`. For scores in 0–100 the difference is a single point at exact `.5` boundaries — either
accept it or use `math.floor(x + 0.5)` to match reactive-resume bit for bit. Pick one and write a
test that pins it. Second, `capped_by` must be sorted by `(cap, code)` so report output is stable
across runs.

### 1.5 The rule catalog

One auditable dict, mirroring `packages/resume/src/ats-pdf/catalog.ts`. Every rule carries
`severity`, `category`, `cap` (blockers) or `deduction` (warnings, one of 5/10/15), plus `meaning`
and `action` strings. Keeping meaning/action **in the catalog rather than the template** is what lets
you render the same rule in the report page, an API response, and a management command without
duplicating copy.

```python
# resume/services/ats/catalog.py
ATS_RULE_CATALOG_V1 = {
    'NO_TEXT_LAYER': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 10,
        'meaning': 'The file carries no extractable text, so a parser recovers nothing from it.',
        'action': 'Export the resume as a text PDF rather than an image or a scan.',
    },
    'MULTI_COLUMN_LAYOUT': {
        'severity': 'blocker', 'category': 'layout', 'cap': 55,
        'meaning': 'The page is laid out in columns and the text extracts out of order, '
                   'interleaving the columns.',
        'action': 'Use a single-column layout for anything a parser must read in sequence.',
    },
    'NO_EMAIL': {
        'severity': 'blocker', 'category': 'contact', 'cap': 50,
        'meaning': 'No email address was found. Email is the field most systems key a candidate '
                   'record on.',
        'action': 'Put a plain email address near the top of the first page.',
    },
    # ... full catalog below
}


def rule_severity(code):  return ATS_RULE_CATALOG_V1[code]['severity']
def rule_category(code):  return ATS_RULE_CATALOG_V1[code]['category']
def rule_cap(code):       return ATS_RULE_CATALOG_V1[code].get('cap')
def rule_deduction(code): return ATS_RULE_CATALOG_V1[code].get('deduction', 0)
```

#### Full rule set, with portability assessment

Source severities and caps are reactive-resume's. The **Port** column is an assessment against
`pypdf` + `pdfplumber` (see §1.6 for why pdfplumber).

**Parseability** (weight 35)

| Code | Sev | Cap/Ded | Port | Signal |
|---|---|---|---|---|
| `NO_TEXT_LAYER` | blocker | 10 | easy | `char_count < 40` |
| `IMAGE_ONLY_DOCUMENT` | blocker | 10 | easy | image coverage ≥0.6 and <120 chars/page on ≥50% of pages |
| `GARBLED_TEXT` | blocker | 25 | medium | English-only: lexicon hit ratio <0.25 or vowelless ratio >0.25 |
| `TYPE3_FONT` | blocker | 25 | easy | font `/Subtype /Type3` in page resources |
| `INVALID_EMBEDDED_FONT` | blocker | 25 | **hard — defer** | needs a font parser that reports failure; pypdf does not |
| `FILE_TOO_LARGE` | blocker | 40 | easy | >2,500,000 bytes |
| `ENCRYPTED_PDF` | blocker | 40 | easy | `PdfReader.is_encrypted` |
| `XFA_FORM` | blocker | 40 | easy | `/Root /AcroForm /XFA` present |
| `PDF_PORTFOLIO` | warning | 15 | easy | `/Root /Collection` present |
| `REPLACEMENT_CHARACTERS` | warning | 15 | easy | U+FFFD share >0.02 |
| `PRIVATE_USE_CHARACTERS` | warning | 15 | easy | U+E000–U+F8FF share >0.02 |
| `LIGATURE_CHARACTERS` | warning | 10 | easy | ≥3 of ﬀ ﬁ ﬂ ﬃ ﬄ |
| `NON_EMBEDDED_FONTS` | warning | 5 | easy | no `/FontFile`, `/FontFile2`, `/FontFile3` on a referenced font |
| `INVISIBLE_TEXT` | warning | 15 | **verify** | text render mode 3; confirm pdfminer exposes it in your version, else defer |
| `WHITE_TEXT` | warning | 15 | medium | pdfplumber `char['non_stroking_color'] == (1,1,1)` |
| `LOW_TEXT_DENSITY` | warning | 10 | easy | <90 words/page |
| `HIGH_IMAGE_COVERAGE` | warning | 10 | easy | image area ≥50% of page box |
| `LOST_WORD_SPACING` | warning | 10 | easy | >3% of alphabetic tokens longer than 24 chars |
| `SPLIT_CHARACTER_SPACING` | warning | 10 | medium | >50% of text items carry exactly one char (min 50 items) |
| `VERTICAL_TEXT` | warning | 10 | easy | pdfplumber `char['upright'] is False` |
| `ROTATED_PAGES` | warning | 5 | easy | `page.rotation != 0` |
| `ACROFORM_FIELDS` | warning | 10 | easy | `/AcroForm /Fields` non-empty |
| `NON_STANDARD_PAGE_SIZE` | warning | 5 | easy | not A4/Letter/Legal within 6pt |
| `UNTAGGED_PDF` | tip | — | easy | no `/MarkInfo /Marked true` |
| `MISSING_DOCUMENT_LANGUAGE` | tip | — | easy | no `/Root /Lang` |
| `LARGE_FILE_SIZE` | tip | — | easy | >1,000,000 bytes |
| `TRUNCATED_ANALYSIS` | tip | — | easy | page count >30 |

**Layout** (weight 20) — all of these come off layer-2 geometry, so all are `medium` (real work, no
blockers) once `extract.py` exists.

| Code | Sev | Cap/Ded | Signal |
|---|---|---|---|
| `MULTI_COLUMN_LAYOUT` | blocker | 55 | gutter coverage ≥0.9 and split ratio ≥0.25 on ≥50% of pages |
| `READING_ORDER_INVERSION` | blocker | 55 | `inversion_ratio` ≥0.45 (min 15 lines) |
| `READING_ORDER_RISK` | warning | 15 | `inversion_ratio` ≥0.25 |
| `COLUMN_GUTTER` | warning | 15 | gutter coverage ≥0.85 and split ratio ≥0.25 |
| `TABLE_LIKE_LAYOUT` | warning | 10 | ≥20% of lines (min 6) show ≥3 columns separated by gaps ≥2.5× font size |
| `TEXT_IN_MARGIN_ZONE` | warning | 10 | email/phone within 18pt of page top or bottom edge |
| `TIGHT_LINE_SPACING` | warning | 5 | line pitch <1.05× font size |
| `SMALL_BODY_TEXT` | warning | 10 | modal font size <9pt |
| `MANY_DISTINCT_FONTS` | warning | 5 | >6 distinct font refs |
| `NARROW_PAGE_MARGINS` | warning | 5 | any margin <8pt |
| `TEXT_OUTSIDE_PAGE` | warning | 10 | line box outside page box by >1pt |
| `NON_STANDARD_BULLET_GLYPHS` | warning | 5 | bullet char outside the known-safe set |
| `REPEATED_HEADER_FOOTER` | tip | — | identical line in same margin zone on every page |
| `DENSE_PAGE` | tip | — | `text_area_ratio` >0.55 |

**Sections** (weight 20) — pure text, all `easy`. Every one guards on
`skip('no-text')` then `skip('not-english')`.

| Code | Sev | Cap/Ded | Signal |
|---|---|---|---|
| `NO_EXPERIENCE_SECTION` | blocker | 60 | no experience **and** no volunteer **and** no projects heading |
| `NO_RECOGNIZED_HEADINGS` | warning | 15 | zero recognised section types |
| `FEW_SECTION_HEADINGS` | warning | 10 | fewer than 2 (skip when zero — `NO_RECOGNIZED_HEADINGS` owns that) |
| `NO_EDUCATION_SECTION` | warning | 10 | — |
| `NO_SKILLS_SECTION` | warning | 10 | — |
| `HEADINGS_NOT_DISTINGUISHED` | warning | 10 | <50% of headings stand out by size/case/weight |
| `VERY_SHORT_DOCUMENT` | warning | 15 | <150 words |
| `NO_BULLET_POINTS` | warning | 5 | zero bullet lines |
| `NO_ROLE_LINES` | warning | 10 | zero `Title, Company` / `Company — Location` shaped lines |
| `NO_SUMMARY_SECTION` | tip | — | — |

Note the `NO_EXPERIENCE_SECTION` nuance: volunteer and project history stand in for employment often
enough that firing a 60-cap blocker on their presence would be wrong. Port that condition verbatim.

**Contact** (weight 15) — all `easy` except the link check, which needs `/Annots`.

| Code | Sev | Cap/Ded | Signal |
|---|---|---|---|
| `NO_EMAIL` | blocker | 50 | — |
| `NO_PHONE` | warning | 15 | — |
| `NO_NAME_LINE` | warning | 15 | top of page 1 does not look like a name |
| `CONTACT_NOT_ON_FIRST_PAGE` | warning | 10 | skip when no contact found at all |
| `EMAIL_SPLIT_ACROSS_ITEMS` | warning | 15 | address broken across text runs mid-token |
| `LINK_TEXT_URL_MISMATCH` | warning | 10 | visible text names a different destination than `/A /URI` |
| `MULTIPLE_EMAILS` | tip | — | >1 address |
| `NO_PROFESSIONAL_LINK` | tip | — | no profile/portfolio/repo link |
| `BARE_URL_WITHOUT_PROTOCOL` | tip | — | `www.` or `foo.com` with no scheme |
| `PHONE_FORMAT_UNUSUAL` | tip | — | fails `^\+?[\d\s().-]{7,20}$` |

**Dates** (weight 10) — all `easy`, pure text.

| Code | Sev | Cap/Ded | Signal |
|---|---|---|---|
| `NO_DATES_FOUND` | blocker | 60 | zero date tokens |
| `FEW_DATES` | warning | 15 | <2 parsed ranges (skip when doc <150 words) |
| `UNPARSEABLE_DATE_RANGE` | warning | 15 | looks like a range, matched no format |
| `REVERSED_DATE_RANGE` | warning | 15 | end before start |
| `FUTURE_DATED_ENTRY` | warning | 10 | start in the future |
| `MIXED_DATE_FORMATS` | warning | 5 | ≥2 shapes each occurring ≥2× |
| `NO_CURRENT_ROLE_MARKER` | tip | — | no range ends in "Present" |
| `AMBIGUOUS_NUMERIC_DATE` | tip | — | `03/04/2022`-style |

**Content** (unscored — every rule is a tip, and the category has no weight)

`NO_QUANTIFIED_IMPACT` (<20% of bullets carry a number), `WEAK_ACTION_VERBS` (<50% open with a
concrete verb), `FIRST_PERSON_PRONOUNS` (>2 mentions), `LONG_BULLETS`, `HIGH_PAGE_COUNT` (>3),
`EMPLOYMENT_GAP` (>1 year between dated roles), `ALL_CAPS_RUNS` (≥4 lines), `REPEATED_PHRASES`.

These are human-preference advice and must stay out of every number. `HIGH_PAGE_COUNT` and
`EMPLOYMENT_GAP` in particular are framed carefully in the source — "length is not a defect", "a gap
is not a problem; an unexplained gap invites a guess" — keep that register. A tool that scolds
someone for a career break is a tool they close.

#### Suggested v1 cut

Ship **sections + contact + dates + content** first (45 of 100 weight, all pure-text, no geometry
work). They need only `full_text` and page-1 line text, which `pdf_parser.py` almost produces today.
Add **parseability** next (the easy 20 of its 27 rules; defer `INVALID_EMBEDDED_FONT` and
`INVISIBLE_TEXT`). Add **layout** last — it is the only part needing real geometry, and it is also
the part your own WeasyPrint templates will always pass.

When a category has no implemented checks yet, its `CategoryScore.score` is 100 with
`applicable_checks == 0`. Decide deliberately: either exclude unimplemented categories from
`CATEGORY_WEIGHTS` and renormalise, or ship them as 100 and accept inflated early scores. **Prefer
renormalising** — a score of 100 on a category you never checked is the exact kind of lie the skip
machinery exists to prevent.

### 1.6 Extraction layer

Add `pdfplumber` to `requirements.txt`. `pypdf` (already pinned at 6.14.2) stays for
document-level facts; pdfplumber supplies per-character geometry that `extract_text()` throws away.

```
pdfplumber==0.11.*
```

| Fact | Source |
|---|---|
| `is_encrypted`, `/XFA`, `/Collection`, `/AcroForm`, `/MarkInfo`, `/Lang`, producer/creator | `pypdf.PdfReader` |
| Font subtype, `/FontFile*` presence, PostScript name | `pypdf` page `/Resources /Font` |
| Link annotations (`/Annots` → `/A /URI` + `/Rect`) | `pypdf` |
| Per-char `x0/x1/top/bottom/size/fontname/upright/non_stroking_color` | `pdfplumber` `page.chars` |
| Image bboxes for coverage | `pdfplumber` `page.images` |
| Page width/height/rotation | either |

`page.chars` preserves content-stream order, which is what makes `mean_stream_index` — and therefore
`inversion_ratio` — computable. Do not sort chars before recording their index.

Cap analysis at **30 pages** and fire `TRUNCATED_ANALYSIS` past that. Budget the whole analysis; a
pathological file should return a partial report, never hang a request.

Two dataclass-hygiene notes: make `RawExtraction` and friends `@dataclass(frozen=True)` so a check
cannot mutate shared context, and give `analyze_pdf_resume` an injected `now: datetime` parameter.
Reactive-resume injects the clock explicitly so the same bytes and the same clock always produce the
same report — without it, `FUTURE_DATED_ENTRY` makes your tests fail in January.

### 1.7 Data model

```python
# resume/models.py
class AtsReport(models.Model):
    tailored_resume = models.ForeignKey(
        TailoredResume, on_delete=models.CASCADE, related_name='ats_reports',
        null=True, blank=True,
    )
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.CASCADE, related_name='ats_reports',
        null=True, blank=True,
    )
    engine_version = models.PositiveSmallIntegerField(default=1)
    score = models.PositiveSmallIntegerField()
    capped_by = models.JSONField(default=list)
    categories = models.JSONField(default=list)
    findings = models.JSONField(default=list)
    tips = models.JSONField(default=list)
    applicable_checks = models.PositiveSmallIntegerField(default=0)
    passed_checks = models.PositiveSmallIntegerField(default=0)
    skipped_checks = models.PositiveSmallIntegerField(default=0)
    jd_coverage = models.JSONField(null=True, blank=True)   # Feature 2 payload
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(tailored_resume__isnull=False)
                        | models.Q(master_resume__isnull=False),
                name='ats_report_has_a_subject',
            ),
        ]
```

Store the whole report as JSON rather than normalising findings into rows. The catalog is the schema,
reports are immutable once written, and you will want to diff two reports far more often than you
will want to query across findings. `engine_version` lets a future catalog change coexist with old
reports instead of silently reinterpreting them — bump it whenever a threshold or weight moves.

Django 6 uses `condition=` on `CheckConstraint`; the old `check=` kwarg was removed.

Denormalise the headline number onto `TailoredResume` for list views:

```python
ats_score = models.PositiveSmallIntegerField(null=True, blank=True)
```

### 1.8 Integration points

**On generation** — `resume/services/generation.py`, right after the PDF is written (currently
`generation.py:166-173`):

```python
from resume.services.ats import analyze_pdf_resume

report = analyze_pdf_resume(pdf_path, job_description=jd.content, now=timezone.now())
AtsReport.objects.create(tailored_resume=tailored, **report.as_model_kwargs())
tailored.ats_score = report.score
tailored.save(update_fields=['ats_score'])
```

Wrap in try/except and log on failure. A parse-check exception must never fail a generation the user
already paid tokens for.

**On import** — `master_resume_import` and any PDF upload path. This is where per-file value is
highest, so surface the report inline on the import confirmation screen rather than burying it.

**As a management command** — `python manage.py check_ats_templates`, rendering each
`pdf_styles/` template with fixture content and asserting a floor score. Wire into CI.

### 1.9 Views, URLs, templates

```python
path('resumes/<int:pk>/ats/',        views.ats_report,     name='ats_report'),
path('resumes/<int:pk>/ats/run/',    views.ats_run,        name='ats_run'),      # POST
```

Report page structure, following `features/ats-checker/report/`:

- **Score header** — big number, the score ring, and when `capped_by` is non-empty an explicit
  "capped at N by *blocker name*" line. Never show a capped score without saying it was capped;
  an unexplained 55 on a tidy resume reads as a bug.
- **Category bars** — five rows, each `score`/`weight`/`passed of applicable`.
- **Findings list** — grouped by severity then category then code, each row showing `meaning`,
  `action`, and the evidence snippet. Sort order: blocker → warning → tip, then category order
  `parseability, layout, sections, contact, dates, content`, then code alphabetically.
- **Tips** — a separate unscored block, visually distinct, labelled as advice.
- **Skipped checks** — collapsed, with reasons. This is what makes the denominator legible.
- **JD coverage panel** — §2.

Reactive-resume renders each finding's `meaning`/`action` as a two-line pair (title + action); the
copy in the catalog above is already written in that shape, so templates can use it directly.

### 1.10 Tests

`resume/tests.py` (or split into `resume/tests/test_ats.py`):

1. **Score unit tests** — the two defining properties, tested directly. One code firing three
   findings deducts once. A blocker caps the total below what the weighted average would give.
   Tips never move the number.
2. **Catalog integrity** — every code has a severity/category/meaning/action; every blocker has a
   `cap`; every warning has a `deduction` in {5,10,15}; every tip has neither; `CATEGORY_WEIGHTS`
   sums to 100; every check in the registry has a catalog entry and vice versa.
3. **Rule tests from synthetic `ResumeSemantics`** — build the layer-3 dataclass directly and assert
   each check's outcome. Fast, and it lets you test `skip` paths that are near-impossible to trigger
   with a real file.
4. **Golden-file tests** — commit 4–6 small PDFs: a clean WeasyPrint export, a two-column resume, an
   image-only scan, an encrypted file, a non-English resume. Assert the score and the fired codes.
5. **Determinism** — same bytes + same injected `now` ⇒ byte-identical report JSON.

---

## 2. Feature 2 — JD keyword coverage

Source: `packages/resume/src/ats-pdf/jd/`. This is the highest recurring-value item in the spec.

### 2.1 The framing that makes it defensible

Coverage is reported as **"24 of 31 terms"** and **never folded into the parse score**. The two
measure different things: one is whether software can read the file, the other is whether this
posting's vocabulary appears in it. Mixing them produces a number that means nothing.

### 2.2 Pipeline

```
normalize → split into runs → tokenize → build n-grams → canonicalize → weigh → select → match
```

**Normalize.** NFKC, then fold smart quotes to `'`/`"`, every dash variant (‐‑‒–—―−) to `-`, exotic
spaces to `" "`, lowercase. This exists because a pasted job description and PDF-extracted text
differ cosmetically in ways that silently destroy matches.

**Split into runs.** A phrase never crosses a sentence, a bullet, or a line — "React. Node" is not
the phrase "react node". Split on `[\n\r]+`, on whitespace following `.!?;:`, and on
`•▪◦‣·|,()[]{}`.

**Tokenize.** The subtle part. Naive word segmentation splits `C++` into three pieces and `Node.js`
into three more — precisely the terms candidates are searched on. Segment first, then merge
connectors back:

- **Joining connectors** `. / - _` attach only when a word follows immediately: `ci/cd`, `node.js`,
  `back-end` join; a sentence-ending `.` does not.
- **Trailing connectors** `+ #` attach to the end of a token: `c++`, `c#`, `f#`.

Python has no `Intl.Segmenter`. Use `regex` (`\p{L}\p{N}` classes) or hand-roll the fallback branch
reactive-resume already ships for older runtimes — for Latin text it produces identical tokens:
`re.findall(r'[^\W_]+|[^\w\s]|_', text)` then the same merge pass. Do not reach for a full NLP
library; the merge rules are 40 lines and a tokenizer you cannot read is a tokenizer you cannot fix.

**N-grams.** Scan windows up to 4 tokens, but keep only:
- any phrase the curated alias list recognises as a single skill (at any length), or
- 1–2 word phrases with no stopword in them.

The reasoning is worth internalising: a posting's "hands-on Kubernetes and Terraform in production"
is a sentence, not a search term. No resume matches it verbatim, so reporting it as missing is advice
the reader cannot act on. Every term in the report must be something a person could actually add.

**Stopwords.** Two groups. Ordinary English function words, and — the part that matters — the
boilerplate every posting shares: "equal opportunity employer", "competitive salary", "fast-paced
environment". A resume gains nothing by matching the parts of a posting identical across every
posting.

**Weighting.**

```python
REQUIREMENTS_BOOST    = 1.5   # terms under a requirements heading
KNOWN_SKILL_BOOST     = 2     # a name the curated skill list recognises
PHRASE_BONUS_PER_WORD = 0.4   # each extra word makes a phrase more specific

weight = count * (1 + 0.4 * (words - 1)) \
              * (1.5 if in_requirements else 1) \
              * (2 if is_known_skill else 1)
```

A requirements heading is detected with a regex over run text —
`requirement | qualification | must-have | nice-to-have | what you'll need/bring/do | about you |
we're looking for | your profile/background | you have/bring | minimum | preferred` — and flips a
flag on for subsequent runs. The heading itself contributes no terms.

**Selection.** Keep the top 35 by weight, dropping any phrase already fully represented by a
higher-ranked one (`chosen.term in entry.term or entry.term in chosen.term`, and
`entry.count <= chosen.count`). Without this, "react", "react hooks" and "react hooks experience"
appear as three separate gaps for one missing skill.

**Matching.** Count every 1–4 word phrase in the resume under **both** its own spelling and its
stem, so `manage`/`managing`/`managed` collapse. Reactive-resume uses the Porter2 stemmer; in Python
use `PyStemmer` or `nltk.stem.SnowballStemmer('english')` — or, to avoid a dependency, a small
suffix-stripping function, since the stemming here only needs to fold inflections. Look a term up
under all its alias surface forms and take the max count.

**Stuffing detection.** Deliberately hard to trigger — all three conditions must hold:

```python
STUFFING_MIN_COUNT   = 8      # absolute floor
STUFFING_MULTIPLIER  = 5      # ≥5× the posting's own usage
STUFFING_MIN_DENSITY = 0.015  # ≥1.5% of all resume tokens
```

The density condition is the one that keeps the check honest. A specialist repeats their own field
far more than a posting does — a Unity developer writes "Unity" in every role while the posting
writes it once — so ratio-to-posting alone accuses honest resumes.

**Hidden-text flag.** `document_has_hidden_text` rides along on the report: the file draws text a
reader cannot see, so a match may be against invisible keyword stuffing. Reactive-resume is careful
here — which specific term matched invisibly is not knowable from an operator summary, and the
report does not pretend otherwise. Report the document-level flag, do not attribute it to terms.

### 2.3 Output

```python
@dataclass(frozen=True)
class JdMatchReport:
    terms: list          # [{term, jd_count, resume_count, weight}], most important first
    matched_terms: list
    missing_terms: list
    total_terms: int
    matched_count: int
    weighted_coverage: float   # [0,1] — matched weight / total weight
    stuffed_terms: list
    document_has_hidden_text: bool
```

### 2.4 Where it runs in QuickResume

You have the resume/JD pair on `TailoredResume` already. Two call sites:

1. **At generation** — against the *generated text* (`TailoredResume.content`), not the PDF. Cheaper,
   and it isolates content coverage from PDF extraction quality. Store on `AtsReport.jd_coverage`.
2. **On the report page** — against extracted PDF text, so what you measure is what an ATS would
   actually see.

Run both. When the two disagree materially, that gap *is* a finding: it means your WeasyPrint
template is losing content between the model's output and the page.

### 2.5 The feature this unlocks

`missing_terms` is directly actionable in your existing pipeline: feed it back into the generation
prompt as a second pass, or surface it on `tailored_resume_detail` as "the posting asks for these 7
things your resume does not mention". That is a better use of a token budget than
`run_pdf_qa`'s open-ended LLM critique, because the gaps are computed deterministically and the model
is only asked to write, not to judge.

### 2.6 Tests

Golden pairs: a JD and a resume with a known term list. Assert selected terms, coverage, and that
subsumed phrases collapse. Assert stuffing does **not** fire for a legitimate specialist resume —
that is the regression that matters, and it is the one a naive implementation gets wrong.

---

## 3. Feature 3 — application funnel insights

Source: `apps/web/src/features/applications/insights.ts`. ~90 lines, pure function, independently
testable. Smallest item here by an order of magnitude.

### 3.1 Stage mapping

QuickResume's `Application.STAGE_CHOICES` maps almost 1:1. The forward pipeline excludes terminal
outcomes:

```python
# resume/services/insights.py
FORWARD = ['saved', 'applied', 'phone_screen', 'interview', 'offer']
TERMINAL = ['rejected', 'withdrawn']
```

Reactive-resume has no `withdrawn` stage and no `phone_screen` (it uses `screening`). Both slot in
cleanly — but note that adding `phone_screen` shifts every index in the source, so port by name, not
by number.

### 3.2 The algorithm

```python
def compute_insights(by_stage):
    """`by_stage`: [{'stage': str, 'count': int}] — one row per stage, from a values().annotate()."""
    counts = {row['stage']: row['count'] for row in by_stage}
    at = lambda stage: counts.get(stage, 0)
    total = sum(counts.values())
    rejected = at('rejected')
    withdrawn = at('withdrawn')

    # reached[i] = active applications that got at least as far as FORWARD[i].
    # Assumes the pipeline is monotonic for currently-active applications: an app sitting at
    # Interview must have passed through Phone Screen.
    reached = [sum(at(s) for s in FORWARD[i:]) for i in range(len(FORWARD))]
    applied_on = reached[1]          # everything past 'saved'

    funnel = []
    for i, stage in enumerate(FORWARD):
        prev = reached[i] if i == 0 else reached[i - 1]
        funnel.append({
            'label': dict(Application.STAGE_CHOICES)[stage],
            'color': Application.STAGE_COLORS[stage],
            'count': at(stage),
            'reached': reached[i],
            'pct': round(reached[i] / total * 100) if total else 0,
            'conv': f'{round(reached[i] / prev * 100)}%' if prev else '—',
        })

    interviews = at('interview') + at('offer')
    response_rate = round(reached[2] / applied_on * 100) if applied_on else 0

    tiles = [
        {'label': 'Total applications', 'value': total,         'sub': 'in this view'},
        {'label': 'Applied',           'value': applied_on,     'sub': 'past saved'},
        {'label': 'Response rate',     'value': f'{response_rate}%',
                                                                'sub': 'reached phone screen'},
        {'label': 'Interviews',        'value': interviews,     'sub': 'interview or beyond'},
        {'label': 'Offers',            'value': at('offer'),
         'sub': f'{rejected} rejected' if rejected else 'so far'},
    ]

    return {'total': total, 'tiles': tiles, 'funnel': funnel,
            'rejected': rejected, 'withdrawn': withdrawn}
```

The monotonic-pipeline assumption is load-bearing and should stay in the docstring, because it is
only true of **currently active** applications. A rejected application that reached Interview is
counted in `rejected`, not in `reached[3]` — so the funnel describes the live pipeline, not lifetime
history. That is the right default for a job-search dashboard, but say so on the page, or the numbers
will read as wrong to anyone who does the arithmetic.

### 3.3 Timeline

```python
def compute_timeline(dates, weeks=8):
    """Bucket application dates into the last `weeks` Sunday-started calendar weeks."""
```

Application velocity over time — a dimension the funnel and tiles do not capture. Port directly;
guard the `dates` list against timezone-aware/naive mixing, which is the one place Django will
differ from the JS original.

### 3.4 Rendering

Query:

```python
by_stage = (Application.objects
            .filter(owner=request.user)
            .values('stage')
            .annotate(count=Count('id')))
```

One query for the funnel, one `values_list('created_at', flat=True)` for the timeline.

Render on `application_board.html` as a collapsible panel above the board, or as a new
`applications/insights/` route. Bars are `<div>`s with a percentage width and
`Application.STAGE_COLORS` — no chart library. For the timeline, use the sparkline helper below.

### 3.5 Sparkline + delta helpers

From `statistics.utils.ts` — 20 lines, no dependencies, and directly usable in Django templates via
an inline `<svg><polyline points="{{ points }}"/></svg>`.

```python
def compute_delta(series, window):
    """Percent change of the last `window` points vs the `window` before.
    Returns None when the prior period had no activity — no baseline, no fake growth."""
    recent = sum(series[-window:])
    previous = sum(series[-window * 2:-window])
    if previous == 0:
        return None
    return round((recent - previous) / previous * 100)


def sparkline_points(values, width, height):
    """Polyline points, or None for degenerate input (<2 points, or all zero)."""
    if len(values) < 2 or not any(values):
        return None
    top = max(max(values), 1)
    step = width / (len(values) - 1)
    return ' '.join(
        f'{i * step:.1f},{height - (v / top) * height:.1f}'
        for i, v in enumerate(values)
    )
```

The `None` returns are the whole point. A delta of `+∞%` against a zero baseline and a flat line
drawn through an all-zero series are both worse than showing nothing.

### 3.6 Tests

`compute_insights` and `compute_timeline` are pure functions of plain data — test them with dict
literals, no fixtures, no database. Cases: empty input; every application at `saved`; a single offer;
conversion when a middle stage is empty (an app at Interview with nothing at Phone Screen must still
count toward `reached` for Phone Screen); `prev == 0` producing `'—'` rather than a ZeroDivisionError.

---

## 4. Build order

| Phase | Scope | Rough size |
|---|---|---|
| 1 | Feature 3 — insights + sparkline + tests + board panel | half a day |
| 2 | Feature 2 — JD coverage engine + tests, run on `TailoredResume.content`, panel on detail page | 2–3 days |
| 3 | Feature 1a — catalog, thresholds, score, tri-state harness, sections/contact/dates/content rules over existing `pdf_parser.py` text | 2–3 days |
| 4 | Feature 1b — pdfplumber extraction layer, parseability rules, `AtsReport` model, report page | 3–4 days |
| 5 | Feature 1c — layout rules (geometry), `check_ats_templates` management command, CI wiring | 2–3 days |

Phase 2 before phase 3 is deliberate: JD coverage delivers recurring value immediately and needs no
PDF work at all, since it runs on text you already have in the database.

---

## 5. Non-goals

- **No LLM in any of this.** The value proposition is determinism and zero token cost. An AI review
  tier can sit *beside* the deterministic report later (reactive-resume has one), but it must never
  feed the score.
- **No structured resume schema migration.** These three features work against
  `TailoredResume.content` as text. Migrating to a validated JSON resume model is a separate,
  much larger project — worth doing eventually, since it is what makes section-level editing,
  multi-template rendering, and JSON-pointer deep-links possible, but not a prerequisite here.
- **No claim of ATS outcome prediction**, in code, copy, or model naming.

---

## 6. Reference map

Read the originals before porting; the comments carry the reasoning, which is most of the value.

| Concern | File in `reactive-resume` |
|---|---|
| Rule catalog | `packages/resume/src/ats-pdf/catalog.ts` |
| Scoring | `packages/resume/src/ats-pdf/score.ts` |
| Thresholds | `packages/resume/src/ats-pdf/rules/thresholds.ts` |
| Check helpers, tri-state | `packages/resume/src/ats-pdf/rules/helpers.ts` |
| Rules | `packages/resume/src/ats-pdf/rules/{parseability,layout,sections,contact,dates,content}.ts` |
| Layer types | `packages/resume/src/ats-pdf/types.ts` |
| Reader-agnostic extraction | `packages/resume/src/ats-pdf/harvest.ts` |
| Geometry | `packages/resume/src/ats-pdf/extract.ts` |
| Pipeline entrypoint | `packages/resume/src/ats-pdf/index.ts` |
| JD matching | `packages/resume/src/ats-pdf/jd/match.ts` |
| Tokenizer | `packages/resume/src/ats-pdf/jd/tokenize.ts` |
| N-grams / stopwords / aliases | `packages/resume/src/ats-pdf/jd/{ngrams,stopwords,aliases}.ts` |
| Funnel insights | `apps/web/src/features/applications/insights.ts` |
| Sparkline / delta | `apps/web/src/routes/builder/$resumeId/-sidebar/right/sections/statistics.utils.ts` |
| Report UI structure | `apps/web/src/features/ats-checker/report/` |
