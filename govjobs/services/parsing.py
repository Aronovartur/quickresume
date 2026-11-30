"""Normalisation helpers shared by both scrapers.

Both sites hand out the same facts in different prose, so the per-site parsers
extract raw strings and everything that turns a string into a typed column
lives here, where it can be tested without touching the network.
"""
import re
from datetime import datetime, time as dt_time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.utils import timezone

# Salary ranges: "$81,970 to $95,295", "$19.92 to $19.93 per hour",
# "$1,376.86 - $1,687.87 Per Week". The trailing qualifier ("(Collective
# agreement under negotiation)") is left in salary_raw and ignored here.
_MONEY = r'\$\s*([\d,]+(?:\.\d{1,2})?)'
_SALARY_RANGE = re.compile(_MONEY + r'\s*(?:to|-|–|—)\s*' + _MONEY, re.I)
_SALARY_SINGLE = re.compile(_MONEY)

# "Ottawa (Ontario)", "Montréal Island (Québec)", "Banff National Park of Canada (Alberta)"
_PLACE = re.compile(r'^\s*(.+?)\s*\(([^)]+)\)\s*$')

_GC_TIMEZONES = {
    'pacific': ZoneInfo('America/Vancouver'),
    'mountain': ZoneInfo('America/Edmonton'),
    'central': ZoneInfo('America/Winnipeg'),
    'eastern': ZoneInfo('America/Toronto'),
    'atlantic': ZoneInfo('America/Halifax'),
    'newfoundland': ZoneInfo('America/St_Johns'),
}
_DEFAULT_TZ = ZoneInfo('America/Toronto')


def clean_text(value):
    """Collapse the whitespace these JSP/ASPX templates emit by the screenful.

    Newlines included: this is the helper for values that belong on one line,
    and the templates wrap them across several. clean_block is the one that
    preserves paragraph structure.
    """
    if not value:
        return ''
    return re.sub(r'\s+', ' ', value.replace('\xa0', ' ')).strip()

def clean_block(value):
    """Same, but preserves paragraph breaks for description bodies."""
    if not value:
        return ''
    value = value.replace(' ', ' ')
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in value.splitlines()]
    out, blank = [], False
    for line in lines:
        if line:
            out.append(line)
            blank = False
        elif not blank and out:
            out.append('')
            blank = True
    return '\n'.join(out).strip()


def _to_decimal(raw):
    try:
        return Decimal(raw.replace(',', ''))
    except (InvalidOperation, AttributeError):
        return None


def parse_salary(raw):
    """Return (min, max) Decimals from a salary string, or (None, None).

    A single figure is treated as both ends of the range — "$95,295" is a
    salary of exactly that, not an open-ended one.
    """
    text = clean_text(raw)
    if not text:
        return None, None

    match = _SALARY_RANGE.search(text)
    if match:
        low, high = _to_decimal(match.group(1)), _to_decimal(match.group(2))
        if low is not None and high is not None and low > high:
            low, high = high, low
        return low, high

    match = _SALARY_SINGLE.search(text)
    if match:
        value = _to_decimal(match.group(1))
        return value, value
    return None, None


def split_location(raw):
    """Return (city, region) from the first place in a location string.

    Multi-location postings ("Ottawa (Ontario), Montréal Island (Québec)") keep
    only the first place in the typed columns; the full string survives in the
    description, so nothing is lost.
    """
    text = clean_text(raw)
    if not text:
        return '', ''

    # Split on commas that separate places, not commas inside parentheses.
    first = re.split(r'\)\s*,', text)[0]
    if not first.endswith(')') and '(' in first:
        first += ')'

    match = _PLACE.match(first)
    if match:
        return clean_text(match.group(1)), clean_text(match.group(2))
    return first.strip(' ,'), ''


def deadline_fields(raw):
    """Keep source wording and record every fallback used to normalize it."""
    raw = raw or ''
    text = clean_text(raw)
    zone_match = re.search(r'\b(' + '|'.join(_GC_TIMEZONES) + r')\s+Time\b', text, re.I)
    zone = _GC_TIMEZONES[zone_match.group(1).lower()] if zone_match else _DEFAULT_TZ
    time_match = re.search(r'\b(\d{1,2}):(\d{2})\b(?:\s*(AM|PM)\b)?', text, re.I)
    parsed = None
    try:
        day = parse_date_only(text)
        at = dt_time(int(time_match.group(1)), int(time_match.group(2))) if time_match else dt_time(23, 59)
        if time_match and time_match.group(3):
            if not 1 <= at.hour <= 12:
                raise ValueError('Invalid twelve-hour time')
            at = at.replace(hour=at.hour % 12 + (12 if time_match.group(3).lower() == 'pm' else 0))
        if day:
            parsed = datetime.combine(day, at, tzinfo=zone)
    except ValueError:
        pass
    assumptions = []
    if parsed:
        if not zone_match:
            assumptions.append('Timezone not supplied or recognized; assumed America/Toronto.')
        if not time_match:
            assumptions.append('Time not supplied; assumed 23:59.')
    return {'apply_by': parsed, 'deadline_metadata': {
        'raw_text': raw,
        'source_timezone': zone_match.group(0) if zone_match else '',
        'normalized_timezone': str(zone) if parsed else '',
        'assumptions': ' '.join(assumptions),
        'status': 'parsed' if parsed else ('unparsed' if text else 'missing'),
    }}


def parse_gc_closing_date(raw):
    """Parse GC Jobs' "August 30, 2026 - 23:59, Pacific Time" into an aware datetime."""
    return deadline_fields(raw)['apply_by']


def parse_iso_date(raw):
    """Parse a bare "2026-08-30" (the listing rows' format) as end of day."""
    text = clean_text(raw)
    match = re.search(r'(\d{4})-(\d{2})-(\d{2})', text)
    if not match:
        return None
    parsed = datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), 23, 59)
    return timezone.make_aware(parsed, _DEFAULT_TZ)


def parse_date_only(raw):
    """Parse a date for posted_on, which is a DateField."""
    text = clean_text(raw)
    match = re.search(r'(\d{4})-(\d{2})-(\d{2})', text)
    if match:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3))).date()

    match = re.search(r'([A-Z][a-z]+)\s+(\d{1,2}),\s*(\d{4})', text)
    if match:
        try:
            return datetime.strptime(
                f'{match.group(1)} {match.group(2)} {match.group(3)}', '%B %d %Y',
            ).date()
        except ValueError:
            return None
    return None


def truncate(value, limit):
    """Fit a scraped string into its column without raising at insert time."""
    text = clean_text(value)
    return text[:limit]


# Tags whose boundaries a reader sees as a line break. text_content() alone
# glues a label onto its body ("DutiesAs an Audit Professional in IT audit"),
# which a tokenizer then reads as a single unmatchable word.
_BLOCK_TAGS = frozenset({
    'div', 'p', 'li', 'ul', 'ol', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'tr', 'td', 'b', 'strong', 'section', 'article', 'header', 'footer',
})


def block_text(element, skip_tags=()):
    """An element's text, with a line break wherever the markup implies one.

    These pages mark their structure with tags rather than whitespace, so a
    break at each block boundary is what recovers the lines a reader sees.
    `skip_tags` drops subtrees entirely — a section's own heading, say, when
    the caller is supplying its own.
    """
    parts = []

    def walk(node):
        if node.tag in skip_tags:
            return
        block = node.tag in _BLOCK_TAGS
        if block:
            parts.append('\n')
        if node.text:
            parts.append(node.text)
        for child in node:
            if isinstance(child.tag, str):
                walk(child)
            if child.tail:
                parts.append(child.tail)
        if block:
            parts.append('\n')

    for child in element:
        if isinstance(child.tag, str):
            walk(child)
        if child.tail:
            parts.append(child.tail)
    return clean_block(''.join(parts))
