import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 15
_HEADERS = {'Accept': 'application/json'}


class RipplingBoardInvalid(Exception):
    """Raised when Rippling's ATS API answers 404 for a board slug.

    Same non-retryable role as GreenhouseTokenInvalid / LeverOrgInvalid.
    """


def board_url(slug):
    return f'https://ats.rippling.com/{slug}/jobs'


def _get_json(slug, path=''):
    url = f'https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs{path}'
    try:
        response = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise TransientAPIError(f'Rippling request failed: {exc}') from exc

    if response.status_code == 404:
        raise RipplingBoardInvalid(slug)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Rippling returned HTTP {response.status_code}')
    response.raise_for_status()

    try:
        return response.json()
    except ValueError as exc:
        raise TransientAPIError('Rippling returned a non-JSON response') from exc


@retry_with_backoff()
def fetch_rippling_jobs(slug):
    """Open postings for a board slug (https://ats.rippling.com/{slug}/jobs), as a list of dicts."""
    data = _get_json(slug)
    return data if isinstance(data, list) else []


@retry_with_backoff()
def fetch_rippling_job_detail(slug, posting_id):
    """One posting's description (company/role HTML), creation time and pay ranges."""
    data = _get_json(slug, f'/{posting_id}')
    return data if isinstance(data, dict) else {}
