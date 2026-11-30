import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 10


class GreenhouseTokenInvalid(Exception):
    """Raised when boards-api.greenhouse.io returns 404 for a token.

    This is a genuine, non-transient signal that the board no longer
    exists at that token — not a network hiccup, so it is never retried.
    """


@retry_with_backoff()
def fetch_greenhouse_jobs(token):
    """
    Call boards-api.greenhouse.io for the given board token, with
    content=true so full job descriptions are included. Returns the
    parsed 'jobs' list on success.

    Raises GreenhouseTokenInvalid on a 404. Raises TransientAPIError on
    network failures, timeouts, rate limiting, or server errors, which
    the decorator retries with backoff.
    """
    url = f'https://boards-api.greenhouse.io/v1/boards/{token}/jobs'
    try:
        response = requests.get(url, params={'content': 'true'}, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise TransientAPIError(f'Greenhouse request failed: {exc}') from exc

    if response.status_code == 404:
        raise GreenhouseTokenInvalid(token)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Greenhouse returned HTTP {response.status_code}')
    response.raise_for_status()

    return response.json().get('jobs', [])
