"""
Turning check results into a number.

Two properties make the number defensible, and both are worth stating plainly:

* **Warnings are charged once per code**, however many times they fire. A resume
  with nine malformed dates is not punished nine times for one habit.
* **Blockers put a hard ceiling on the total**, not merely a deduction. A file
  with no text layer cannot average its way to 82 on the strength of its margins.

Tips are counted nowhere. They are reported beside the score, never inside it.
"""
import math
from dataclasses import asdict, dataclass, field

from .catalog import rule_cap, rule_deduction

# Contribution of each scored category. Sums to 100 by construction.
CATEGORY_WEIGHTS = {
    'parseability': 35,
    'layout':       20,
    'sections':     20,
    'contact':      15,
    'dates':        10,
}
SCORED_CATEGORIES = list(CATEGORY_WEIGHTS)   # note: 'content' is deliberately absent

# What a blocker costs its own category, on top of the ceiling it puts on the
# overall score.
BLOCKER_CATEGORY_PENALTY = 60


def _clamp(value):
    return min(100, max(0, value))


def _round(value):
    """Half-up, matching the source implementation.

    Python's built-in round() is banker's rounding — round(2.5) == 2 — and for
    scores in 0..100 that differs by a single point at exact .5 boundaries.
    Pinned here deliberately so the difference is a decision, not an accident.
    """
    return math.floor(value + 0.5)


@dataclass(frozen=True)
class CategoryScore:
    category: str
    score: int
    weight: int
    applicable_checks: int
    passed_checks: int
    skipped_checks: int


@dataclass(frozen=True)
class ScoreBreakdown:
    score: int                  # 0-100 integer. A parse check has no business
                                # reporting 82.4.
    categories: list = field(default_factory=list)
    capped_by: list = field(default_factory=list)
    applicable_checks: int = 0
    passed_checks: int = 0
    skipped_checks: int = 0

    def as_dict(self):
        return asdict(self)


def score_checks(results, *, weights=None):
    """Score a list of CheckResult.

    `weights` renormalises over the categories actually implemented. Scoring a
    category at 100 because nothing checked it is the exact kind of lie the skip
    machinery exists to prevent, so the caller passes only the weights it can
    stand behind.
    """
    weights = weights or CATEGORY_WEIGHTS
    scored = [r for r in results if r.severity != 'tip']
    categories = []

    for category in weights:
        in_cat = [r for r in scored if r.category == category]
        failed = [r for r in in_cat if r.status == 'fail']

        penalty = sum(
            BLOCKER_CATEGORY_PENALTY if r.severity == 'blocker' else rule_deduction(r.code)
            for r in failed
        )

        categories.append(CategoryScore(
            category=category,
            score=_clamp(100 - penalty),
            weight=weights[category],
            applicable_checks=len([r for r in in_cat if r.status != 'skip']),
            passed_checks=len([r for r in in_cat if r.status == 'pass']),
            skipped_checks=len([r for r in in_cat if r.status == 'skip']),
        ))

    # Renormalise over the categories that actually ran something. Scoring a
    # category at 100 because nothing could check it is the exact kind of lie
    # the skip machinery exists to prevent — it inflates every text-only or
    # geometry-less analysis to a perfect number.
    counted = [c for c in categories if c.applicable_checks > 0]
    total_weight = sum(c.weight for c in counted)
    weighted = (
        sum(c.score * c.weight for c in counted) / total_weight if total_weight else 0
    )

    # Sorted by (cap, code) so report output is stable across runs.
    caps = sorted(
        ((r.code, rule_cap(r.code) or 100)
         for r in scored if r.status == 'fail' and r.severity == 'blocker'),
        key=lambda pair: (pair[1], pair[0]),
    )
    ceiling = 100 if not caps else min(cap for _, cap in caps)

    return ScoreBreakdown(
        score=_clamp(min(_round(weighted), ceiling)),
        categories=categories,
        capped_by=[code for code, _ in caps],
        applicable_checks=len([r for r in scored if r.status != 'skip']),
        passed_checks=len([r for r in scored if r.status == 'pass']),
        skipped_checks=len([r for r in scored if r.status == 'skip']),
    )
