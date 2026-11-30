"""
Split a tailored resume's missing JD terms into "reword it in" and "real gap".

The JD coverage report lists terms the posting asks for that the resume does not
mention. That list mixes two very different things:

    reworded    the master resume already supports the term (it says it, or a
                stem/alias of it), so the tailored draft just left it out and it
                can be put back truthfully
    gap         the master never mentions it; adding it would be inventing

Treating both the same invites keyword stuffing for the second kind. This is a
pure function of data already stored (the report's terms, the master's text), so
it is computed at display time, costs no tokens, and cannot go stale.

Adapted from analyze_keyword_gaps() in Resume Matcher
(https://github.com/srbhr/Resume-Matcher, Apache License 2.0),
apps/backend/app/services/refiner.py. See NOTICE.
"""
from .ats.jd.match import _lookup, _phrase_counts


def split_missing_terms(jd_coverage, master_text):
    """Classify a coverage report's missing terms against the master resume.

    Returns None when there is nothing to classify (no report, no terms, or no
    master text to compare against). Otherwise a dict:
        rewordable       missing terms the master supports
        gaps             missing terms the master does not mention
        current_pct      weighted coverage now, 0-100
        potential_pct    weighted coverage if every rewordable term were added, 0-100
    """
    if not jd_coverage or not (master_text or '').strip():
        return None
    terms = jd_coverage.get('terms') or []
    missing = [t for t in terms if not t.get('resume_count')]
    if not terms or not missing:
        return None

    master_counts = _phrase_counts(master_text)[0]
    rewordable = [t for t in missing if _lookup(master_counts, t['term'])]
    gaps = [t for t in missing if not _lookup(master_counts, t['term'])]

    total = sum(t.get('weight', 0) for t in terms)
    matched = sum(t.get('weight', 0) for t in terms if t.get('resume_count'))
    recoverable = sum(t.get('weight', 0) for t in rewordable)

    def pct(weight):
        return round(100 * weight / total) if total else 0

    return {
        'rewordable': [t['term'] for t in rewordable],
        'gaps': [t['term'] for t in gaps],
        'current_pct': pct(matched),
        'potential_pct': pct(matched + recoverable),
    }
