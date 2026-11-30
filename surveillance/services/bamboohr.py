import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 10
_HEADERS = {'Accept': 'application/json'}


class BambooHROrgInvalid(Exception):
    """Raised when {org}.bamboohr.com has no careers board (404, or a redirect off the tenant).

    Same non-retryable role as GreenhouseTokenInvalid / LeverOrgInvalid.
    """


def board_url(org):
    return f'https://{org}.bamboohr.com/careers'


def job_url(org, posting_id):
    return f'https://{org}.bamboohr.com/careers/{posting_id}'


def _get_json(org, path):
    url = f'https://{org}.bamboohr.com/careers/{path}'
    try:
        # No redirects: an unknown tenant bounces to www.bamboohr.com's marketing
        # site, which must read as "no board", not as a parseable response.
        response = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        raise TransientAPIError(f'BambooHR request failed: {exc}') from exc

    if response.status_code == 404 or 300 <= response.status_code < 400:
        raise BambooHROrgInvalid(org)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'BambooHR returned HTTP {response.status_code}')
    response.raise_for_status()

    try:
        return response.json()
    except ValueError as exc:
        raise BambooHROrgInvalid(org) from exc


@retry_with_backoff()
def fetch_bamboohr_jobs(org):
    """Open postings from https://{org}.bamboohr.com/careers/list, as a list of dicts."""
    data = _get_json(org, 'list')
    result = data.get('result') if isinstance(data, dict) else None
    return result if isinstance(result, list) else []


@retry_with_backoff()
def fetch_bamboohr_job_detail(org, posting_id):
    """The `jobOpening` object (description HTML, compensation, ...) for one posting."""
    data = _get_json(org, f'{posting_id}/detail')
    result = (data.get('result') or {}) if isinstance(data, dict) else {}
    return result.get('jobOpening') or {}
