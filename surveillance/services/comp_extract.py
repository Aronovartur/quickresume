"""
Best-effort compensation and work-mode extraction from free-text job
descriptions/locations. Ported from OpenPostings' server/ats/workday/service.js
compensation regex engine and server/helpers/description-filters.js's
classifyLocationWorkMode — that logic is generic plain-text parsing, not
Workday-specific, so it's lifted out here as one shared function rather than
copied into every adapter.

Treat results as best-effort, not verified data — free-text salary language
varies too much for any regex to catch everything, and false positives
(e.g. "401(k)") are guarded against but not impossible.
"""

import re

_MONEY_TOKEN = (
    r'(?:USD|CAD|AUD|EUR|GBP|JPY|NZD|CHF|SEK|NOK|DKK|INR)?'
    r'\s*(?:[$€£¥])?'
    # No whitespace before the k/m suffix, and it must not be immediately
    # followed by another letter — otherwise "2,455,000 Manager" (or any
    # number that happens to sit before a word starting with K/M) reads as
    # "2,455,000" times a million, which overflows the pay_min/pay_max
    # DecimalField (max_digits=12) and 500s the page on read.
    r'\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?(?:[kKmM](?![a-zA-Z]))?'
)
_RANGE_RE = re.compile(rf'({_MONEY_TOKEN})\s*(?:-|–|—|to)\s*({_MONEY_TOKEN})', re.I)
_MAX_ONLY_RE = re.compile(rf'(?:up\s*to|max(?:imum)?\s*(?:of)?|no\s*more\s*than)\s*({_MONEY_TOKEN})', re.I)
_MIN_ONLY_RE = re.compile(rf'(?:from|starting\s*at|minimum\s*(?:of)?|at\s*least)\s*({_MONEY_TOKEN})', re.I)
_EXACT_RE = re.compile(
    rf'\b(?:pay|salary|compensation|wage|rate)\b\s*(?:range)?\s*[:\-]?\s*({_MONEY_TOKEN})'
    rf'(?!\s*(?:-|–|—|to))',
    re.I,
)
_COMP_LINE_RE = re.compile(
    r'(\$|€|£|¥|usd|cad|aud|eur|gbp|jpy|salary|compensation|pay|wage|hourly|'
    r'annual|per\s+hour|per\s+year)',
    re.I,
)
_CURRENCY_CODE_RE = re.compile(r'\b(USD|CAD|AUD|EUR|GBP|JPY|NZD|CHF|SEK|NOK|DKK|INR)\b', re.I)
_CURRENCY_SIGNAL_RE = re.compile(r'[$€£¥]')
_SCALE_SUFFIX_RE = re.compile(r'[kKmM]\b')
_THOUSANDS_SEP_RE = re.compile(r'\d{1,3}(?:,\d{3})+')
_RETIREMENT_TOKEN_RE = re.compile(r'\b401\s*(?:\(\s*k\s*\)|k\b)', re.I)
_ALLOWED_CURRENCIES = {'USD', 'CAD', 'AUD', 'EUR', 'GBP', 'JPY', 'NZD', 'CHF', 'SEK', 'NOK', 'DKK', 'INR'}

_PERIOD_PATTERNS = [
    ('hour', re.compile(r'(per\s*hour|an?\s*hour|hourly|/\s*hr|/\s*hour)', re.I)),
    ('week', re.compile(r'(per\s*week|weekly|/\s*wk|/\s*week)', re.I)),
    ('month', re.compile(r'(per\s*month|monthly|/\s*mo|/\s*month)', re.I)),
    ('year', re.compile(r'(per\s*year|annually|annual|yearly|/\s*yr|/\s*year)', re.I)),
]

_EMPTY_RESULT = {'type': '', 'pay_min': None, 'pay_max': None, 'currency': '', 'period': '', 'raw': ''}


def _strip_html(value):
    text = re.sub(r'(?i)</(p|div|li|h[1-6]|ul|ol)>', '\n', value or '')
    text = re.sub(r'(?i)<br\s*/?>', '\n', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = text.replace('&nbsp;', ' ').replace('&#39;', "'").replace('&amp;', '&')
    text = re.sub(r'\r', '', text)
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n[ \t]+', '\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text.strip()


def _detect_period(text):
    for period, pattern in _PERIOD_PATTERNS:
        if pattern.search(text):
            return period
    return ''


def _detect_currency(text):
    match = _CURRENCY_CODE_RE.search(text)
    if match:
        return match.group(1).upper()
    if '€' in text:
        return 'EUR'
    if '£' in text:
        return 'GBP'
    if '¥' in text:
        return 'JPY'
    if '$' in text:
        return 'USD'
    return ''


def _parse_amount(raw_token):
    token = (raw_token or '').strip()
    if not token:
        return None
    without_currency = _CURRENCY_CODE_RE.sub('', token)
    without_currency = _CURRENCY_SIGNAL_RE.sub('', without_currency)
    without_currency = re.sub(r'\s+', '', without_currency).replace(',', '')
    if not without_currency:
        return None

    suffix_match = re.search(r'[kKmM]$', without_currency)
    suffix = suffix_match.group(0).lower() if suffix_match else ''
    numeric_part = without_currency[:-1] if suffix else without_currency
    try:
        parsed = float(numeric_part)
    except ValueError:
        return None
    if parsed <= 0:
        return None

    if suffix == 'k':
        return round(parsed * 1000)
    if suffix == 'm':
        return round(parsed * 1000000)
    return parsed


def _is_retirement_plan_reference(raw_token, segment_text, numeric_value):
    if _RETIREMENT_TOKEN_RE.search(raw_token or ''):
        return True
    if numeric_value == 401 and _RETIREMENT_TOKEN_RE.search(segment_text or ''):
        return True
    return False


def _is_likely_amount(value, raw_token, segment_text, period, currency):
    # No real job's pay is nine figures — this is a hard ceiling well under
    # what pay_min/pay_max (DecimalField max_digits=12) can even store, so a
    # regex false-positive can never reach the DB and blow up on read.
    if value is None or value <= 0 or value > 100_000_000:
        return False
    if _is_retirement_plan_reference(raw_token, segment_text, value):
        return False

    has_currency_signal = bool(currency) or bool(_CURRENCY_SIGNAL_RE.search(raw_token or '')) or bool(
        _CURRENCY_CODE_RE.search(raw_token or '')
    )
    has_period_signal = bool(period)
    has_scale_signal = bool(_SCALE_SUFFIX_RE.search(raw_token or '')) or bool(
        _THOUSANDS_SEP_RE.search(raw_token or '')
    ) or value >= 1000

    return has_currency_signal or has_period_signal or has_scale_signal


def _parse_segment(segment):
    text = (segment or '').strip()
    if not text:
        return None

    period = _detect_period(text)

    range_match = _RANGE_RE.search(text)
    if range_match:
        currency = _detect_currency(range_match.group(0))
        min_raw, max_raw = range_match.group(1), range_match.group(2)
        min_value = _parse_amount(min_raw)
        max_value = _parse_amount(max_raw)
        min_value = min_value if _is_likely_amount(min_value, min_raw, text, period, currency) else None
        max_value = max_value if _is_likely_amount(max_value, max_raw, text, period, currency) else None
        if min_value is not None or max_value is not None:
            pay_min = min(min_value, max_value) if min_value is not None and max_value is not None else min_value
            pay_max = max(min_value, max_value) if min_value is not None and max_value is not None else max_value
            return {
                'type': '', 'pay_min': pay_min, 'pay_max': pay_max,
                'currency': currency, 'period': period, 'raw': range_match.group(0).strip(),
            }

    max_only_match = _MAX_ONLY_RE.search(text)
    if max_only_match:
        currency = _detect_currency(max_only_match.group(0))
        raw_amount = max_only_match.group(1)
        value = _parse_amount(raw_amount)
        if _is_likely_amount(value, raw_amount, text, period, currency):
            return {
                'type': '', 'pay_min': None, 'pay_max': value,
                'currency': currency, 'period': period, 'raw': max_only_match.group(0).strip(),
            }

    min_only_match = _MIN_ONLY_RE.search(text)
    if min_only_match:
        currency = _detect_currency(min_only_match.group(0))
        raw_amount = min_only_match.group(1)
        value = _parse_amount(raw_amount)
        if _is_likely_amount(value, raw_amount, text, period, currency):
            return {
                'type': '', 'pay_min': value, 'pay_max': None,
                'currency': currency, 'period': period, 'raw': min_only_match.group(0).strip(),
            }

    exact_match = _EXACT_RE.search(text)
    if exact_match:
        currency = _detect_currency(exact_match.group(0))
        raw_amount = exact_match.group(1)
        value = _parse_amount(raw_amount)
        if _is_likely_amount(value, raw_amount, text, period, currency):
            return {
                'type': '', 'pay_min': value, 'pay_max': value,
                'currency': currency, 'period': period, 'raw': exact_match.group(0).strip(),
            }

    return None


def _classify_type(plain_text, period):
    lowered = plain_text.lower()
    has_hourly = bool(re.search(r'\bhourly\b|\bper\s*hour\b|/\s*hr\b', lowered))
    has_salary = bool(re.search(r'\bsalary\b|\bannual(?:ly)?\b|\bper\s*year\b|/\s*year\b|\byearly\b', lowered))

    if has_hourly and has_salary:
        return 'both'
    if has_hourly:
        return 'hourly'
    if has_salary:
        return 'salary'
    if period == 'hour':
        return 'hourly'
    if period == 'year':
        return 'salary'
    return ''


def extract_compensation(text):
    """
    Best-effort pay range/type extraction from a job description (HTML or
    plain text). Returns a dict: {type, pay_min, pay_max, currency, period,
    raw} — all empty/None when nothing found. type is one of
    '', 'hourly', 'salary', 'both'. period is one of '', 'hour', 'week',
    'month', 'year'.
    """
    plain_text = _strip_html(text)
    if not plain_text:
        return dict(_EMPTY_RESULT)

    candidate_lines = [line.strip() for line in plain_text.split('\n') if line.strip()]
    candidate_lines = [line for line in candidate_lines if _COMP_LINE_RE.search(line)]

    parsed = None
    for line in candidate_lines:
        parsed = _parse_segment(line)
        if parsed:
            break
    if parsed is None:
        parsed = _parse_segment(plain_text)
    if parsed is None:
        return dict(_EMPTY_RESULT)

    parsed['type'] = _classify_type(plain_text, parsed['period'])
    if parsed['currency'] and parsed['currency'] not in _ALLOWED_CURRENCIES:
        parsed['currency'] = ''
    return parsed


def classify_work_mode(location_text):
    """'remote' / 'hybrid' / 'onsite' from freeform location text. '' if empty."""
    normalized = (location_text or '').strip().lower()
    if not normalized:
        return ''
    if 'hybrid' in normalized:
        return 'hybrid'
    if 'remote' in normalized or 'work from home' in normalized or 'wfh' in normalized:
        return 'remote'
    return 'onsite'
