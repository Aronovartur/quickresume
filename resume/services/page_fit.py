"""
Code-enforced page limit for a tailored resume.

The system prompt asks the model to stay under a bullet budget, but asking is not
measuring. After generation this module renders the draft, and only when it is
over the page limit drops the fewest bullets needed, chosen by a deterministic
ranking rather than by the model:

    relevance   how much of the posting's weighted vocabulary the bullet covers
                (the same extractor as the JD keyword report); a bullet with a
                number gets a small bonus, so quantified bullets are cut last
    order       least relevant entry first, then its least relevant bullet
    floor       no entry is ever cut below one bullet, and only work/project-style
                entries are touched (never education, skills or certifications)

Page count only goes down as more bullets are dropped, so the smallest sufficient
cut is found by binary search over that fixed order (a handful of renders).

A resume already within the limit is returned byte-for-byte unchanged. If the
page count cannot be measured, nothing is trimmed.

Adapted from trim_order() and fit_to_one_page() in Resume Matcher
(https://github.com/srbhr/Resume-Matcher, Apache License 2.0),
apps/backend/app/services/bullet_selector.py. See NOTICE.
"""
import logging
import re
from dataclasses import dataclass, field

from .ats.jd.match import _lookup, _phrase_counts, extract_jd_terms

logger = logging.getLogger(__name__)

MAX_RENDERS = 6
METRIC_BONUS = 0.25

_BULLET_RE = re.compile(r'^\s*[-*•]\s+(.*\S)\s*$')
_SKIP_SECTIONS = re.compile(r'educat|skill|certif|licen|summary|award|language|interest|publication|reference', re.I)

FITS, TRIMMED, OVER, UNAVAILABLE = 'fits', 'trimmed', 'over', 'unavailable'


@dataclass
class FitResult:
    content: str
    status: str
    pages: int | None
    dropped: list = field(default_factory=list)  # bullet texts removed, in drop order
    renders: int = 0


@dataclass(frozen=True)
class _Bullet:
    entry: int
    line: int
    text: str
    score: float


def _score(text, terms):
    counts = _phrase_counts(text)[0]
    relevance = sum(term['weight'] for term in terms if _lookup(counts, term['term']))
    return relevance + (METRIC_BONUS if re.search(r'\d', text) else 0.0)


def _bullets(lines, terms):
    """Trimmable bullets, each tagged with its entry (a '###' block in an eligible section)."""
    found = []
    section_ok = False
    entry = -1
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith('## '):
            section_ok = not _SKIP_SECTIONS.search(stripped)
            entry = -1
        elif stripped.startswith('### ') and section_ok:
            entry += 1
        elif entry >= 0 and section_ok:
            match = _BULLET_RE.match(line)
            if match:
                found.append(_Bullet(entry, index, match.group(1), _score(match.group(1), terms)))
    return found


def drop_order(bullets):
    """Bullets in the order they would be dropped; never takes an entry below one bullet."""
    by_entry = {}
    for bullet in bullets:
        by_entry.setdefault(bullet.entry, []).append(bullet)
    relevance = {e: sum(b.score for b in items) / len(items) for e, items in by_entry.items()}
    remaining = {e: len(items) for e, items in by_entry.items()}
    order = []
    for bullet in sorted(bullets, key=lambda b: (relevance[b.entry], b.score, -b.entry, -b.line)):
        if remaining[bullet.entry] > 1:
            remaining[bullet.entry] -= 1
            order.append(bullet)
    return order


def _without(lines, bullets):
    gone = {b.line for b in bullets}
    return '\n'.join(line for index, line in enumerate(lines) if index not in gone)


def fit_to_page_limit(content, job_description, limit, measure, max_renders=MAX_RENDERS):
    """Trim `content` to at most `limit` pages. `measure(text) -> int` renders and counts pages."""
    renders = 0

    def pages_for(text):
        nonlocal renders
        renders += 1
        return measure(text)

    try:
        base_pages = pages_for(content)
    except Exception:
        logger.exception('Page count unavailable; leaving the resume untrimmed')
        return FitResult(content, UNAVAILABLE, None, [], renders)
    if base_pages <= limit:
        return FitResult(content, FITS, base_pages, [], renders)

    lines = content.split('\n')
    order = drop_order(_bullets(lines, extract_jd_terms(job_description or '')))
    if not order:
        return FitResult(content, OVER, base_pages, [], renders)

    try:
        top_text = _without(lines, order)
        top_pages = pages_for(top_text)
        if top_pages > limit:
            return FitResult(top_text, OVER, top_pages, [b.text for b in order], renders)
        low, high, high_pages = 0, len(order), top_pages
        try:
            while high - low > 1 and renders < max_renders:
                mid = (low + high) // 2
                mid_pages = pages_for(_without(lines, order[:mid]))
                if mid_pages <= limit:
                    high, high_pages = mid, mid_pages
                else:
                    low = mid
        except Exception:
            logger.exception('Page-fit search stopped early; keeping the smallest fitting trim found')
        return FitResult(_without(lines, order[:high]), TRIMMED, high_pages,
                         [b.text for b in order[:high]], renders)
    except Exception:
        logger.exception('Page fit failed; leaving the resume untrimmed')
        return FitResult(content, UNAVAILABLE, None, [], renders)


def format_fit_note(result, limit):
    """Lines for a notes field describing what was cut and why."""
    if result.status == OVER:
        head = f'Still {result.pages} pages (limit {limit}) after cutting every entry to one bullet.'
    else:
        head = f'Over the {limit}-page limit; cut {len(result.dropped)} least-relevant bullet(s) to fit {result.pages} page(s).'
    return '\n'.join([head] + [f'- {text}' for text in result.dropped])
