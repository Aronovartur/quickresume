"""
Deterministic chronology check of a tailored resume.

fidelity.py checks that names, skills and numbers trace to the master resume;
this module checks the dates the tailored draft *shows*, with no model call:

    experience_claim_exceeds_dates   "8+ years of experience" when the dated roles
                                     on the page span only ~5 years
    role_omission_gap                a gap of more than six months between roles
                                     that the master resume does not have, i.e. a
                                     role was cut and left a hole in the history
    employment_gap                   the same gap when no master text is available

Findings are review hints, not proof either way, and nothing here blocks or edits
a resume. The checks lean generous so a hint is worth reading: a year-only date
is read in the way that gives the longest span and the shortest gap, and a claim
is allowed half a year of rounding. Only ranges outside education, project,
volunteer and similar sections count as employment.

Idea from the tailor-resume skill (https://github.com/AndreaCadonna/skills):
reconcile every "N+ years" statement against the work dates visible in the
rendered resume, and keep the roles that stop a gap from appearing.
"""
import re
from dataclasses import dataclass
from datetime import date

from .fidelity import WARNING, FidelityIssue

GAP_MONTHS = 6          # a gap must be longer than this to be reported
CLAIM_SLACK_YEARS = 0.5  # "5+ years" is accepted against 4.5 years of visible dates
_MAX_EXAMPLES = 3

_MONTHS = (r'jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|'
           r'sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?')
_MONTH_NAMES = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
_MONTH_NUMBER = {name.lower(): i for i, name in enumerate(_MONTH_NAMES, 1)}


def _date_pattern(side):
    return (rf'(?:(?:(?P<mon{side}>{_MONTHS})\.?\s+|(?P<num{side}>\d{{1,2}})/)?'
            rf'(?P<year{side}>(?:19|20)\d{{2}}))')


_RANGE_RE = re.compile(
    rf'(?<![\w/]){_date_pattern("a")}(?:\s*[-–—]\s*|\s+to\s+)'
    rf'(?:{_date_pattern("b")}|(?P<open>present|current|now|ongoing|today))(?![\w/])', re.I)

_HEADING_RE = re.compile(r'^##\s+(.*\S)\s*$')
# Sections whose date ranges are not employment history.
_NON_EMPLOYMENT_RE = re.compile(
    r'educat|certif|licen|project|volunteer|award|publication|course|training|honou?r|skill|language|'
    r'reference|interest', re.I)
# Sections (and the header block above the first heading) where a duration claim lives.
_CLAIM_SECTION_RE = re.compile(r'summary|profile|objective|about|overview|headline|highlight|qualification', re.I)

_NUMBER_WORDS = {w: i for i, w in enumerate(
    'zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen '
    'sixteen seventeen eighteen nineteen twenty'.split())}
_NUMBER_WORDS.update({'twenty-five': 25, 'thirty': 30})
_CLAIM_RE = re.compile(
    r'(?P<lead>\b(?:over|more than|nearly|almost|approximately|about|around|close to)\s+)?'
    r'(?<![\w.])(?P<n>\d{1,2}(?:\.\d)?|' + '|'.join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r')'
    r'\s*(?P<plus>\+)?\s*[- ]?\s*(?:years?|yrs?)\b(?P<tail>[^.;\n]{0,60})', re.I)
_CLAIM_TAIL_RE = re.compile(r'experience|expertise|background', re.I)


@dataclass(frozen=True)
class _Span:
    """Month indexes (year * 12 + month - 1); the end is exclusive. min/max cover year-only dates."""
    start_min: int
    start_max: int
    end_min: int
    end_max: int


def _month_index(day):
    return day.year * 12 + day.month - 1


def _month_label(index):
    return f'{_MONTH_NAMES[index % 12]} {index // 12}'


def _span(match, today):
    year = int(match.group('yeara'))
    month = match.group('mona') and _MONTH_NUMBER[match.group('mona')[:3].lower()] or int(match.group('numa') or 0)
    if month and not 1 <= month <= 12:
        return None
    start_min, start_max = (year * 12 + month - 1,) * 2 if month else (year * 12, year * 12 + 11)

    if match.group('open'):
        end_min = end_max = _month_index(today) + 1
    else:
        end_year = int(match.group('yearb'))
        end_month = match.group('monb') and _MONTH_NUMBER[match.group('monb')[:3].lower()] or int(match.group('numb') or 0)
        if end_month and not 1 <= end_month <= 12:
            return None
        end_min, end_max = (end_year * 12 + end_month,) * 2 if end_month else (end_year * 12 + 1, end_year * 12 + 12)
    if end_max <= start_min:
        return None
    return _Span(start_min, start_max, end_min, end_max)


def _employment_spans(text, today):
    """Date ranges that sit outside education, projects and similar sections."""
    spans, skipping = [], False
    for line in (text or '').splitlines():
        heading = _HEADING_RE.match(line.strip())
        if heading:
            skipping = bool(_NON_EMPLOYMENT_RE.search(heading.group(1)))
            continue
        if skipping:
            continue
        for match in _RANGE_RE.finditer(line):
            span = _span(match, today)
            if span:
                spans.append(span)
    return spans


def _gaps(spans):
    """(first_empty_month, first_month_of_next_role) for every hole between roles, shortest reading."""
    gaps, covered_to = [], None
    for span in sorted(spans, key=lambda s: s.start_min):
        if covered_to is not None and span.start_min - covered_to > GAP_MONTHS:
            gaps.append((covered_to, span.start_min))
        covered_to = span.end_max if covered_to is None else max(covered_to, span.end_max)
    return gaps


def _is_known_gap(gap, master_gaps):
    start, end = gap
    return any(m_start < end and start < m_end and (m_end - m_start) >= (end - start) - 3
               for m_start, m_end in master_gaps)


def _claim_years(match):
    raw = match.group('n').lower()
    return float(_NUMBER_WORDS[raw]) if raw in _NUMBER_WORDS else float(raw)


def _claim_text(tailored):
    """Lines that may carry a duration claim: the header block and summary-like sections."""
    lines, in_scope, has_headings = [], True, False
    for line in (tailored or '').splitlines():
        heading = _HEADING_RE.match(line.strip())
        if heading:
            has_headings = True
            in_scope = bool(_CLAIM_SECTION_RE.search(heading.group(1)))
            continue
        if in_scope:
            lines.append(line)
    return lines if has_headings else []


def _experience_claims(tailored):
    """(snippet, years) for each 'N+ years of experience' style claim, de-duplicated."""
    found = {}
    for line in _claim_text(tailored):
        for match in _CLAIM_RE.finditer(line):
            if not (match.group('plus') or match.group('lead') or _CLAIM_TAIL_RE.search(match.group('tail'))):
                continue
            snippet = ' '.join(match.group(0).split()).strip(' ,-')
            found.setdefault(_claim_years(match), snippet[:60])
    return sorted(found.items(), reverse=True)


def _years(months):
    return f'{months / 12:.1f}'


def _examples(items):
    shown = ', '.join(f'"{i}"' for i in items[:_MAX_EXAMPLES])
    more = len(items) - _MAX_EXAMPLES
    return shown + (f' (+{more} more)' if more > 0 else '')


def check_chronology(tailored_text, master_text=None, today=None):
    """Return a list of FidelityIssue about the dates the tailored resume shows (empty means consistent)."""
    today = today or date.today()
    spans = _employment_spans(tailored_text, today)
    if not spans:
        return []
    issues = []

    visible_months = max(s.end_max for s in spans) - min(s.start_min for s in spans)
    master_spans = _employment_spans(master_text, today)
    master_months = (max(s.end_max for s in master_spans) - min(s.start_min for s in master_spans)
                     if master_spans else 0)

    over = [(snippet, years) for years, snippet in _experience_claims(tailored_text)
            if years > visible_months / 12 + CLAIM_SLACK_YEARS]
    if over:
        message = (f'Experience claim longer than the dated roles shown ({_years(visible_months)} years '
                   f'from {_month_label(min(s.start_min for s in spans))}): {_examples([s for s, _ in over])}')
        if master_months / 12 + CLAIM_SLACK_YEARS >= max(years for _, years in over) > visible_months / 12:
            message += (f'. The master resume\'s dates span {_years(master_months)} years, '
                        f'so an older role may have been cut')
        issues.append(FidelityIssue(WARNING, 'experience_claim_exceeds_dates', message))

    master_gaps = _gaps(master_spans)
    for gap in _gaps(spans):
        if master_spans and _is_known_gap(gap, master_gaps):
            continue
        period = f'{_month_label(gap[0])} to {_month_label(gap[1])}'
        issues.append(FidelityIssue(
            WARNING, 'role_omission_gap' if master_spans else 'employment_gap',
            f'{gap[1] - gap[0]} months with no role listed ({period})'
            + ('; a role from the master resume was probably cut' if master_spans else '')))
    return issues
