"""
Deterministic resume analysis: ATS parse checking and JD keyword coverage.

No LLM, no token cost. Everything here is a pure function of bytes, text and an
injected clock — the same file and the same clock always produce the same
report.

What this measures, and what it does not: it measures **whether software can
recover the facts on the page**. It does not predict whether an application will
be rejected, and no copy in this package implies that it can.

    from resume.services.ats import analyze_pdf_resume

    report = analyze_pdf_resume(path, job_description=jd.content, now=timezone.now())
"""
import datetime
from dataclasses import asdict, dataclass, field

from .catalog import rule, sort_key
from .extract import build_document, harvest
from .jd import JdMatchReport, match_job_description
from .results import SKIP_LABELS, to_result
from .rules import ALL_CHECKS
from .rules.helpers import CheckContext
from .score import score_checks
from .semantics import analyze as analyze_semantics
from .thresholds import ENGINE_VERSION, MAX_PAGES_ANALYZED
from .types import ExtractedDocument, RawExtraction

__all__ = [
    'AtsAnalysis', 'UnreadablePdf', 'analyze_pdf_resume', 'analyze_document',
    'analyze_text', 'JdMatchReport', 'match_job_description', 'ENGINE_VERSION',
]


class UnreadablePdf(Exception):
    """The file could not be opened as a PDF at all.

    This is deliberately an exception rather than a zero score. A file no reader
    can open yields four applicable checks out of seventy-five, and reporting
    the perfect score that renormalises out of those four would be the most
    misleading number this package could produce. Callers already wrap the
    analysis in try/except, so the honest answer is no report.
    """


@dataclass(frozen=True)
class AtsAnalysis:
    engine_version: int
    score: int
    capped_by: list = field(default_factory=list)
    categories: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    tips: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    applicable_checks: int = 0
    passed_checks: int = 0
    skipped_checks: int = 0
    jd_coverage: dict = None
    word_count: int = 0
    page_count: int = 0

    def as_model_kwargs(self):
        """The subset that maps onto AtsReport fields."""
        return {
            'engine_version': self.engine_version,
            'score': self.score,
            'capped_by': self.capped_by,
            'categories': self.categories,
            'findings': self.findings,
            'tips': self.tips,
            'skipped': self.skipped,
            'applicable_checks': self.applicable_checks,
            'passed_checks': self.passed_checks,
            'skipped_checks': self.skipped_checks,
            'jd_coverage': self.jd_coverage,
        }

    def as_dict(self):
        return asdict(self)


def analyze_pdf_resume(path_or_file, *, job_description=None, now=None,
                       file_name='', file_size=0, max_pages=MAX_PAGES_ANALYZED):
    """Analyse a PDF on disk or a file-like object.

    `now` is injected so the same bytes and the same clock always produce the
    same report. Without it, FUTURE_DATED_ENTRY makes tests fail in January.
    """
    file_size = file_size or _size_of(path_or_file)
    raw = harvest(path_or_file, file_name=file_name, file_size=file_size, max_pages=max_pages)
    # An encrypted file is a different thing: it opened, it just cannot be read,
    # and ENCRYPTED_PDF says so in the report. A file with no pages at all never
    # opened, and there is nothing truthful to report about it.
    if not raw.metadata.is_encrypted and not raw.pages and not raw.page_count:
        raise UnreadablePdf(f'could not read {file_name or path_or_file!r} as a PDF')
    return analyze_document(raw, job_description=job_description, now=now)


def analyze_document(raw, *, job_description=None, now=None):
    """Analyse an already-harvested RawExtraction. No PDF library involved."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    document = build_document(raw)
    semantics = analyze_semantics(document, now=now)
    context = CheckContext(raw=raw, document=document, semantics=semantics, now=now)

    results = _run_checks(context)
    breakdown = score_checks(results)

    jd_coverage = None
    if job_description:
        jd_coverage = match_job_description(
            job_description, document.full_text,
            has_hidden_text=_has_hidden_text(results),
        ).as_dict()

    return _assemble(breakdown, results, jd_coverage, document, raw.page_count)


def analyze_text(text, *, job_description=None, now=None, page_count=1):
    """Analyse plain resume text — no PDF, so every geometry check skips.

    This is the generation-time call site: it runs against the model's own
    output, which isolates content coverage from PDF extraction quality.
    """
    raw = RawExtraction(
        page_count=page_count,
        pages=(),
        operators_available=False,
    )
    document = _document_from_text(raw, text)
    semantics = analyze_semantics(document, now=now or datetime.datetime.now(datetime.timezone.utc))
    context = CheckContext(
        raw=raw, document=document, semantics=semantics,
        now=now or datetime.datetime.now(datetime.timezone.utc),
    )

    results = _run_checks(context)
    breakdown = score_checks(results)

    jd_coverage = None
    if job_description:
        jd_coverage = match_job_description(job_description, text).as_dict()

    return _assemble(breakdown, results, jd_coverage, document, page_count)


def _document_from_text(raw, text):
    """A minimal layer-2 document carrying only what pure-text checks read."""
    from .types import PageGeometry, TextLine

    lines = tuple(
        TextLine(text=line, x0=0.0, x1=0.0, top=float(index), bottom=float(index),
                 font_size=0.0, font_ref='', mean_stream_index=float(index), page_index=0)
        for index, line in enumerate(text.splitlines()) if line.strip()
    )
    page = PageGeometry(index=0, width=0.0, height=0.0, rotation=0, lines=lines,
                        char_count=len(text), word_count=len(text.split()))
    return ExtractedDocument(
        raw=raw, pages=(page,), full_text=text,
        char_count=len(text), word_count=len(text.split()),
    )


def _run_checks(context):
    """Run every registered check, converting an exception to a skip.

    Real files are stranger than any fixture, and a report missing one row is
    worth far more to the person holding the file than no report at all.
    """
    from .results import skip

    results = []
    for code in sorted(ALL_CHECKS):
        try:
            outcome = ALL_CHECKS[code](context)
        except Exception:
            outcome = skip('insufficient-data')
        results.append(to_result(code, outcome))
    return results


def _has_hidden_text(results):
    return any(result.code == 'WHITE_TEXT' and result.status == 'fail' for result in results)


def _assemble(breakdown, results, jd_coverage, document, page_count):
    findings = []
    tips = []
    skipped = []

    for result in sorted(results, key=lambda r: sort_key(r.code)):
        entry = rule(result.code)
        row = {
            'code': result.code,
            'severity': result.severity,
            'category': result.category,
            'meaning': entry['meaning'],
            'action': entry['action'],
            'findings': result.findings,
        }
        if result.status == 'fail':
            (tips if result.severity == 'tip' else findings).append(row)
        elif result.status == 'skip':
            skipped.append({
                'code': result.code,
                'category': result.category,
                'reason': result.reason,
                'reason_label': SKIP_LABELS.get(result.reason, result.reason),
            })

    return AtsAnalysis(
        engine_version=ENGINE_VERSION,
        score=breakdown.score,
        capped_by=list(breakdown.capped_by),
        categories=[
            {
                'category': category.category,
                'score': category.score,
                'weight': category.weight,
                'applicable_checks': category.applicable_checks,
                'passed_checks': category.passed_checks,
                'skipped_checks': category.skipped_checks,
            }
            for category in breakdown.categories
        ],
        findings=findings,
        tips=tips,
        skipped=skipped,
        applicable_checks=breakdown.applicable_checks,
        passed_checks=breakdown.passed_checks,
        skipped_checks=breakdown.skipped_checks,
        jd_coverage=jd_coverage,
        word_count=document.word_count,
        page_count=page_count,
    )


def _size_of(path_or_file):
    import os
    try:
        if hasattr(path_or_file, 'seek'):
            position = path_or_file.tell()
            path_or_file.seek(0, os.SEEK_END)
            size = path_or_file.tell()
            path_or_file.seek(position)
            return size
        return os.path.getsize(path_or_file)
    except Exception:
        return 0
