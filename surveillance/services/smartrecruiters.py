import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 10
_HEADERS = {'Accept': 'application/json'}
_PAGE_SIZE = 100
# SmartRecruiters caps `limit` at 100; this bounds a runaway board (the biggest
# real ones carry a few thousand postings) rather than looping on a bad offset.
_MAX_POSTINGS = 10000


class SmartRecruitersCompanyInvalid(Exception):
    """Raised when api.smartrecruiters.com answers 404 for a company identifier.

    Same non-retryable role as GreenhouseTokenInvalid / LeverOrgInvalid. Note
    that an *unknown* identifier usually comes back as HTTP 200 with zero
    postings instead, so a wrong slug mostly surfaces through the empty-scrape
    strike rule, not through this exception.
    """


def board_url(company_id):
    return f'https://jobs.smartrecruiters.com/{company_id}'


def job_url(company_id, posting_id):
    # Redirects to the canonical ".../{id}-{title-slug}" page.
    return f'https://jobs.smartrecruiters.com/{company_id}/{posting_id}'


def _get_json(url, params=None):
    try:
        response = requests.get(url, params=params, headers=_HEADERS, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise TransientAPIError(f'SmartRecruiters request failed: {exc}') from exc

    if response.status_code == 404:
        raise SmartRecruitersCompanyInvalid(url)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'SmartRecruiters returned HTTP {response.status_code}')
    response.raise_for_status()

    try:
        return response.json()
    except ValueError as exc:
        raise TransientAPIError('SmartRecruiters returned a non-JSON response') from exc


@retry_with_backoff()
def _fetch_page(company_id, offset):
    data = _get_json(
        f'https://api.smartrecruiters.com/v1/companies/{company_id}/postings',
        params={'limit': _PAGE_SIZE, 'offset': offset},
    )
    return data if isinstance(data, dict) else {}


def fetch_smartrecruiters_jobs(company_id):
    """
    Every public posting for the given company identifier (the path segment in
    https://jobs.smartrecruiters.com/{company_id}; case-sensitive), as a list
    of dicts. Pages are fetched until the board's reported total is reached.

    Raises SmartRecruitersCompanyInvalid on a 404. Raises TransientAPIError
    when a page keeps failing after retries — a partial board is never
    returned, since the caller treats the result as the full set of open jobs.
    """
    postings = []
    offset = 0
    while offset < _MAX_POSTINGS:
        data = _fetch_page(company_id, offset)
        content = data.get('content')
        if not isinstance(content, list) or not content:
            break
        postings.extend(content)
        offset += len(content)
        if offset >= (data.get('totalFound') or 0):
            break
    return postings


@retry_with_backoff()
def fetch_smartrecruiters_job_detail(company_id, posting_id):
    """The full posting (ad sections as HTML, canonical URL, ...) for one id."""
    data = _get_json(f'https://api.smartrecruiters.com/v1/companies/{company_id}/postings/{posting_id}')
    return data if isinstance(data, dict) else {}
