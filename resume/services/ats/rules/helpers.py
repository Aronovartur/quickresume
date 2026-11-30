"""Shared guards for checks.

Each check is `(code, run(context) -> Outcome)`. The context carries everything
the four layers produced; a check reads what it needs and returns one of three
states.
"""
from dataclasses import dataclass

from ..results import fail, pass_, skip
from ..thresholds import MIN_TEXT_CHARS


@dataclass(frozen=True)
class CheckContext:
    raw: object          # RawExtraction
    document: object     # ExtractedDocument
    semantics: object    # ResumeSemantics
    now: object          # datetime, injected


def needs_text(context):
    """skip('no-text') when there is effectively nothing to read."""
    if context.document.char_count < MIN_TEXT_CHARS:
        return skip('no-text')
    return None


def needs_english(context):
    """skip('not-english') — heading recognition is an English alias list.

    A German resume must skip here, never assert "no work history found".
    """
    if not context.semantics.is_english:
        return skip('not-english')
    return None


def needs_geometry(context):
    """skip('no-operators') when the reader gave no per-character geometry."""
    if not context.raw.operators_available or not context.document.pages:
        return skip('no-operators')
    return None


def needs_visual_lines(context):
    """skip when lines came from the fallback reader rather than the geometry.

    Their font size and weight are placeholders, and list markers never survive
    at all — WeasyPrint draws them as separate runs that live in the geometry
    this mode has thrown away. A check that reads any of that must stand down
    rather than report an absence it cannot see.
    """
    if context.raw.degraded_extraction:
        return skip('insufficient-data')
    return None


def guard(context, *guards):
    for check in guards:
        outcome = check(context)
        if outcome is not None:
            return outcome
    return None


def verdict(failed, *findings):
    return fail(*findings) if failed else pass_()
