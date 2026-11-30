import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 10


class LeverOrgInvalid(Exception):
    """Raised when api.lever.co returns 404 for an organization slug.

    Same role as GreenhouseTokenInvalid: a genuine, non-transient signal
    that the board doesn't exist at that slug, never retried.
    """


@retry_with_backoff()
def fetch_lever_jobs(org):
    """
    Call api.lever.co for the given organization slug (the path segment in
    e.g. https://jobs.lever.co/{org}). Returns the parsed list of postings
    on success.

    Raises LeverOrgInvalid on a 404. Raises TransientAPIError on network
    failures, timeouts, rate limiting, or server errors, which the
    decorator retries with backoff.
    """
    url = f'https://api.lever.co/v0/postings/{org}'
    try:
        response = requests.get(url, params={'mode': 'json'}, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise TransientAPIError(f'Lever request failed: {exc}') from exc

    if response.status_code == 404:
        raise LeverOrgInvalid(org)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Lever returned HTTP {response.status_code}')
    response.raise_for_status()

    data = response.json()
    return data if isinstance(data, list) else []
