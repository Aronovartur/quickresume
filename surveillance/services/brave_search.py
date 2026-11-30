import requests

from .keys import get_brave_search_api_key
from .retry import retry_with_backoff, TransientAPIError

BRAVE_SEARCH_URL = 'https://api.search.brave.com/res/v1/web/search'
_TIMEOUT = 10


@retry_with_backoff()
def brave_search(query, count=10, api_key=None, user=None):
    """
    Query the Brave Web Search API. Returns the list of result dicts
    (each with 'title', 'url', 'description') from the 'web.results' path.

    api_key: use this exact key instead of the normal Settings/env
    resolution — for callers (the discover_companies sweep) rotating across
    several users' own keys rather than resolving a single caller's key.
    user: whose Settings-page key to resolve when api_key isn't given
    explicitly — must be threaded through from the real calling user so a
    user with their own key configured doesn't get quietly billed to the
    operator's shared env key (see get_brave_search_api_key).

    Raises TransientAPIError on network failures, timeouts, rate limiting
    (429), or server errors (5xx) — these are retried with backoff by the
    decorator and should never be mistaken for a genuine "no results" outcome.
    """
    api_key = api_key or get_brave_search_api_key(user)
    if not api_key:
        raise RuntimeError('No Brave Search API key configured (Settings page or BRAVE_SEARCH_API_KEY env var).')

    try:
        response = requests.get(
            BRAVE_SEARCH_URL,
            params={'q': query, 'count': count},
            headers={
                'Accept': 'application/json',
                'Accept-Encoding': 'gzip',
                'Cache-Control': 'no-cache',
                'X-Subscription-Token': api_key,
            },
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Brave Search request failed: {exc}') from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Brave Search returned HTTP {response.status_code}')
    if response.status_code >= 400:
        raise RuntimeError(f'Brave Search returned HTTP {response.status_code}: {response.text[:500]}')

    data = response.json()
    return data.get('web', {}).get('results', [])
