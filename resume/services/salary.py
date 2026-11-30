"""
Pay range for a job description, filled during resume generation.

Deterministic first: if the posting states a range, comp_extract (the same
parser the scrapers use) reads it and it is stored as 'posted'. Only when the
posting says nothing does a model estimate a fair market range, stored as
'estimated' so it is never mistaken for a number the employer published.
"""
import json
import logging
import re
from decimal import Decimal, InvalidOperation

from surveillance.services.comp_extract import extract_compensation

from ..models import APIUsage, AppSettings

logger = logging.getLogger(__name__)

# Last resort when no utility model is configured and the generation model is
# batch-only (OpenRouter refuses those on the synchronous endpoint).
FALLBACK_MODEL = 'meta-llama/llama-3.2-3b-instruct:free'
_PERIODS = {'year', 'hour', 'month', 'week'}
_CURRENCIES = {'USD', 'CAD', 'AUD', 'EUR', 'GBP', 'JPY', 'NZD', 'CHF', 'SEK', 'NOK', 'DKK', 'INR'}
# Plausible bounds per period; anything outside is a parse/hallucination error.
_BOUNDS = {'year': (10_000, 2_000_000), 'hour': (5, 1_000), 'month': (800, 170_000), 'week': (200, 40_000)}


def _store(jd, *, low, high, currency, period, source):
    jd.salary_min, jd.salary_max = low, high
    jd.salary_currency, jd.salary_period, jd.salary_source = currency, period, source
    jd.save(update_fields=['salary_min', 'salary_max', 'salary_currency', 'salary_period', 'salary_source'])


def _plausible(period, *values):
    lo, hi = _BOUNDS[period]
    return all(v is None or lo <= v <= hi for v in values)


def _from_posting(jd):
    comp = extract_compensation(jd.content)
    low, high = comp['pay_min'], comp['pay_max']
    if low is None and high is None:
        return None
    period = comp['period'] or ('year' if max(v for v in (low, high) if v is not None) >= 1000 else 'hour')
    if period not in _PERIODS or not _plausible(period, low, high):
        return None
    return {'low': low, 'high': high, 'currency': comp['currency'], 'period': period}


def _estimate_messages(jd):
    system = (
        "You estimate fair market pay for a job posting that does not state its pay. Use the "
        "role, seniority, industry, company size/type, and location (infer from the text; if "
        "unclear assume Canada, in CAD) to give a realistic base-pay range an employer would "
        "pay today - not an aspirational one. Respond with ONLY a JSON object: "
        '{"min": <number>, "max": <number>, "currency": "<ISO code>", "period": "year" or "hour"}. '
        "Use whole numbers, no commas or symbols. Use period \"hour\" only for hourly roles."
    )
    user = f"Job title: {jd.title}\nCompany: {jd.company or 'unknown'}\n\nJob posting:\n{jd.content[:4000]}"
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]


def _parse_estimate(text):
    match = re.search(r'\{.*?\}', text or '', re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        low, high = Decimal(str(data['min'])), Decimal(str(data['max']))
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return None
    period = str(data.get('period', 'year')).lower()
    currency = str(data.get('currency', '')).upper()
    if low > high:
        low, high = high, low
    if period not in _PERIODS or not _plausible(period, low, high):
        return None
    return {'low': low, 'high': high, 'currency': currency if currency in _CURRENCIES else '', 'period': period}


def fill_salary_range(job_description, service, *, generation_model='', force=False):
    """
    Populate the JD's salary fields; returns the source ('posted',
    'estimated') or None if nothing could be determined. Idempotent: a posted
    range is final and an estimate is only redone with force=True. Raises
    nothing the caller must handle beyond model/API errors, which it logs.
    """
    jd = job_description
    if jd.salary_source == 'posted' and not force:
        return 'posted'

    posted = _from_posting(jd)
    if posted:
        _store(jd, source='posted', **posted)
        return 'posted'
    if jd.salary_source == 'estimated' and not force:
        return 'estimated'

    user = jd.owner
    utility_model = AppSettings.get('utility_model', '', user=user).strip()
    model = utility_model or (generation_model if generation_model and not generation_model.endswith(':batch') else '') or FALLBACK_MODEL
    try:
        result = service._call_model(_estimate_messages(jd), model, temperature=0.0, max_tokens=120, timeout=120)
        APIUsage.objects.create(
            owner=user, model=model, prompt_tokens=result['prompt_tokens'],
            completion_tokens=result['completion_tokens'], cost_usd=result['cost_usd'],
            purpose='salary_estimate',
        )
    except Exception:
        logger.exception('Salary estimate failed for JobDescription %s', jd.pk)
        return None
    estimate = _parse_estimate(result['content'])
    if not estimate:
        logger.warning('Unparseable salary estimate for JobDescription %s: %r', jd.pk, result['content'][:200])
        return None
    _store(jd, source='estimated', **estimate)
    return 'estimated'
