"""
Hybrid fit: one verdict from two independent reads of the same resume/posting pair.

    deterministic   AtsReport.jd_coverage['weighted_coverage']   does the posting's vocabulary appear?
    model           FitAssessment.fit_level                      does a reader think the person fits?

Neither is trustworthy alone. Coverage is repeatable and free but blind to meaning ("led a
platform migration" covers none of "Kubernetes" yet may be a strong fit), and a cheap utility
model is fluent but noisy and cannot be audited. So the score blends them, and — more useful than
the blend — it reports when they *disagree*, because each direction of disagreement means
something different and tells the user what to do.

This is a pure function of plain data: no database, no model calls, nothing stored. It is derived
at display time so it can never go stale against the two source rows, and it is deliberately not
written into AtsReport.score, which stays a parse-quality number (see jd/match.py).
"""
from dataclasses import asdict, dataclass

from django.core.exceptions import ObjectDoesNotExist

# Weight on the model's read. Higher than coverage's: coverage only sees vocabulary, the model
# sees meaning. Revisit against real outcomes (Application.stage) before trusting the exact value.
MODEL_WEIGHT = 0.6

# Model verdict as a point on the same 0-100 scale as coverage.
LEVEL_POINTS = {'strong': 85, 'moderate': 55, 'weak': 25}

# Score -> verdict.
STRONG_AT = 70
MODERATE_AT = 45

# Coverage (0-1) -> the same three tiers, so the two signals can be compared tier-for-tier.
COVERAGE_STRONG_AT = 0.65
COVERAGE_MODERATE_AT = 0.40

_TIER_ORDER = {'weak': 0, 'moderate': 1, 'strong': 2}

# Why the two disagree, keyed by (coverage tier, model tier) — only the two-tier-apart extremes.
_DISAGREEMENT = {
    ('weak', 'strong'): (
        'covered_by_meaning',
        'A reader sees a strong fit, but the posting\'s wording barely appears in the resume. '
        'Tailoring should mostly be re-phrasing existing experience in the posting\'s terms.',
    ),
    ('strong', 'weak'): (
        'covered_by_words',
        'The resume repeats the posting\'s vocabulary, but a reader still sees a real gap. '
        'Check the critical gap before applying — matching keywords will not close it.',
    ),
}


@dataclass(frozen=True)
class HybridFit:
    level: str                 # 'strong' | 'moderate' | 'weak' | '' when neither signal exists
    score: int | None          # 0-100, None when neither signal exists
    coverage_pct: int | None   # deterministic half, 0-100
    model_level: str           # model half ('' when not assessed)
    coverage_tier: str         # coverage bucketed like the model's levels ('' when no coverage)
    sources: tuple             # which halves contributed: subset of ('coverage', 'model')
    disagreement: str          # '' | 'covered_by_meaning' | 'covered_by_words'
    explanation: str           # human sentence for the disagreement, '' when they agree
    stuffed_terms: tuple       # deterministic warning carried through
    critical_gap: str          # model's biggest gap, '' when none

    @property
    def partial(self):
        return len(self.sources) == 1

    def as_dict(self):
        return asdict(self)


def coverage_tier(weighted_coverage):
    if weighted_coverage >= COVERAGE_STRONG_AT:
        return 'strong'
    if weighted_coverage >= COVERAGE_MODERATE_AT:
        return 'moderate'
    return 'weak'


def level_for_score(score):
    if score >= STRONG_AT:
        return 'strong'
    if score >= MODERATE_AT:
        return 'moderate'
    return 'weak'


def compute_hybrid_fit(jd_coverage, fit_level='', critical_gap=''):
    """Blend deterministic coverage with the model's fit level.

    `jd_coverage` is the dict stored on AtsReport (or None); `fit_level` is FitAssessment.fit_level
    ('' when never assessed or unparseable). Either half may be missing: the score then rests on
    the other alone and `partial` is true, so the UI can say so instead of implying a blend.
    """
    coverage = None
    if jd_coverage and jd_coverage.get('total_terms'):
        coverage = max(0.0, min(1.0, float(jd_coverage.get('weighted_coverage') or 0.0)))
    model_points = LEVEL_POINTS.get((fit_level or '').lower())

    sources = []
    if coverage is not None:
        sources.append('coverage')
    if model_points is not None:
        sources.append('model')

    stuffed = tuple((jd_coverage or {}).get('stuffed_terms') or ())
    gap = (critical_gap or '').strip()
    if gap.lower().rstrip('.') in ('none identified', 'none', 'n/a'):
        gap = ''

    if not sources:
        return HybridFit('', None, None, '', '', (), '', '', stuffed, gap)

    coverage_points = coverage * 100 if coverage is not None else None
    if coverage_points is not None and model_points is not None:
        raw = MODEL_WEIGHT * model_points + (1 - MODEL_WEIGHT) * coverage_points
    else:
        raw = coverage_points if coverage_points is not None else model_points
    score = round(raw)

    c_tier = coverage_tier(coverage) if coverage is not None else ''
    m_tier = (fit_level or '').lower() if model_points is not None else ''
    disagreement, explanation = '', ''
    if c_tier and m_tier and abs(_TIER_ORDER[c_tier] - _TIER_ORDER[m_tier]) == 2:
        disagreement, explanation = _DISAGREEMENT[(c_tier, m_tier)]

    return HybridFit(
        level=level_for_score(score), score=score,
        coverage_pct=round(coverage_points) if coverage_points is not None else None,
        model_level=m_tier, coverage_tier=c_tier, sources=tuple(sources),
        disagreement=disagreement, explanation=explanation,
        stuffed_terms=stuffed, critical_gap=gap,
    )


def hybrid_fit_for(job_description):
    """Convenience wrapper reading the two stored halves off a JobDescription.

    Uses prefetched `cached_fit_analyses` when a list view supplied it, so a table of postings
    costs no extra query per row for the coverage half.
    """
    reports = getattr(job_description, 'cached_fit_analyses', None)
    report = reports[0] if reports else (None if reports is not None else job_description.fit_analyses.first())
    try:
        assessment = job_description.fit_assessment
    except ObjectDoesNotExist:
        assessment = None
    return compute_hybrid_fit(
        report.jd_coverage if report else None,
        assessment.fit_level if assessment else '',
        assessment.critical_gap if assessment else '',
    )
