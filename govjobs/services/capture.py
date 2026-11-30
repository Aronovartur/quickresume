"""Validation for postings captured in the browser and POSTed to this app.

The gojobs.gov.on.ca board refuses automated HTTP clients, so postings from
that source arrive from the user's own browser via the QuickResume extension
rather than from a scraper. The extension parses the page deterministically
with DOM selectors — no LLM in the loop — and sends structured rows here.

This module is the trust boundary: everything arriving is treated as untrusted
input, coerced into the model's field shape, and clipped to fit its columns.
"""
from .parsing import (
    parse_date_only, deadline_fields, parse_salary, split_location, truncate,
)

# Only these keys are read off an incoming payload. Anything else is ignored,
# so a future extension version cannot write columns it was never meant to.
ALLOWED_SOURCES = ('gojobs_on',)

MAX_DESCRIPTION_CHARS = 200_000


class CaptureError(ValueError):
    """The payload is not a usable posting."""


def normalise(payload, source='gojobs_on'):
    """Turn one captured posting into GovJobPosting field kwargs.

    Raises CaptureError when the payload lacks the two things that make a row
    worth storing at all: an id to key on, and a title to show.
    """
    if source not in ALLOWED_SOURCES:
        raise CaptureError(f'unsupported source {source!r}')
    if not isinstance(payload, dict):
        raise CaptureError('posting must be an object')

    external_id = str(payload.get('external_id') or '').strip()
    if not external_id:
        raise CaptureError('external_id is required')
    if not external_id.isdigit():
        raise CaptureError(f'external_id must be numeric, got {external_id!r}')

    title = truncate(payload.get('title') or '', 500)
    if not title:
        raise CaptureError(f'title is required (posting {external_id})')

    city = truncate(payload.get('city') or '', 255)
    region = truncate(payload.get('region') or '', 255)
    if not city and payload.get('location'):
        city, region_guess = split_location(payload['location'])
        city, region = truncate(city, 255), region or truncate(region_guess, 255)

    salary_raw = truncate(payload.get('salary') or '', 255)
    salary_min, salary_max = parse_salary(salary_raw)

    source_url = truncate(payload.get('source_url') or '', 500)
    if not source_url:
        source_url = f'https://www.gojobs.gov.on.ca/Preview.aspx?JobID={external_id}'

    description = (payload.get('description') or '')[:MAX_DESCRIPTION_CHARS]

    return {
        'external_id': external_id,
        'title': title,
        'department_or_ministry': truncate(payload.get('organization') or '', 255),
        'division': truncate(payload.get('division') or '', 255),
        'city': city,
        'region': region,
        'job_term': truncate(payload.get('job_term') or '', 255),
        'salary_raw': salary_raw,
        'salary_min': salary_min,
        'salary_max': salary_max,
        'category': truncate(payload.get('category') or '', 255),
        'language_requirement': truncate(payload.get('language') or '', 100),
        **deadline_fields(payload.get('closing_date') or ''),
        'posted_on': parse_date_only(payload.get('posted_on') or ''),
        'status': truncate(payload.get('status') or '', 100),
        'description': description,
        'source_url': source_url,
    }
