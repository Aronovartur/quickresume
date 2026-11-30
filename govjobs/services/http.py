"""Shared HTTP plumbing for the government job scrapers.

Kept local to this app rather than reusing surveillance.services.retry so
govjobs stays deployable on its own, and because these sites need failure
modes that ATS APIs don't have: scheduled maintenance windows that take the
whole domain down for hours, and bot-protection interstitials.
"""
import logging
import random
import time
from functools import wraps
from urllib.parse import urlparse

import requests

logger = logging.getLogger('govjobs')

DEFAULT_TIMEOUT = 30

# A plain, honest identifier. These are public-sector sites and the point is to
# be identifiable and rate-limited, not to look like something we aren't.
USER_AGENT = 'QuickResumeGovJobs/1.0 (+job posting aggregation; contact: site administrator)'


class TransientHTTPError(Exception):
    """A retryable failure: network error, timeout, rate limit, or 5xx."""


class SiteUnavailable(Exception):
    """The whole site is down or in a scheduled maintenance window.

    Distinct from TransientHTTPError because the correct response is to end the
    run cleanly and try again on the next cron tick, not to keep hammering.
    """


class BotChallengeBlocked(Exception):
    """The request was diverted to a bot-detection or CAPTCHA interstitial.

    This is a hard stop, never retried and never worked around. Getting past
    such a challenge would mean defeating an access control the site operator
    deliberately put in place. The run reports the block and exits so a human
    can decide how to obtain legitimate access.
    """


# Hosts that serve bot-detection interstitials. A redirect onto one of these
# means we were challenged, whatever the status code says.
_CHALLENGE_HOSTS = (
    'validate.perfdrive.com',
    'geo.captcha-delivery.com',
    'challenges.cloudflare.com',
)

_CHALLENGE_MARKERS = (
    'radware captcha',
    'why did this happen',
    'please enable javascript and cookies to continue',
)


def retry_with_backoff(max_attempts=4, base_delay=2.0, max_delay=60.0):
    """Retry TransientHTTPError with exponential backoff and jitter.

    SiteUnavailable and BotChallengeBlocked deliberately pass straight through:
    neither gets better by being asked again in a few seconds.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            delay = base_delay
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except TransientHTTPError as exc:
                    if attempt >= max_attempts:
                        logger.error('%s: giving up after %d attempts (%s)', func.__name__, attempt, exc)
                        raise
                    sleep_for = delay + random.uniform(0, delay * 0.25)
                    logger.warning(
                        '%s: transient failure (%s), retrying in %.1fs (attempt %d/%d)',
                        func.__name__, exc, sleep_for, attempt, max_attempts,
                    )
                    time.sleep(sleep_for)
                    delay = min(delay * 2, max_delay)
        return wrapper
    return decorator


def build_session():
    session = requests.Session()
    session.headers.update({
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-CA,en;q=0.9',
    })
    return session


def check_not_challenged(response):
    """Raise BotChallengeBlocked if the response is a bot-detection interstitial.

    Checked on every fetch: these systems can start challenging mid-run, and a
    challenge page returns HTTP 200, so without this the parser would happily
    read the interstitial as if it were a job posting.
    """
    for hop in list(response.history) + [response]:
        host = (urlparse(hop.url).hostname or '').lower()
        if any(host == h or host.endswith('.' + h) for h in _CHALLENGE_HOSTS):
            raise BotChallengeBlocked(f'redirected to bot-detection host {host}')

    head = (response.text[:4000] or '').lower()
    if any(marker in head for marker in _CHALLENGE_MARKERS):
        raise BotChallengeBlocked(f'bot-detection interstitial served for {response.url}')


@retry_with_backoff()
def fetch(session, url, params=None, referer=None, timeout=DEFAULT_TIMEOUT, allow_redirects=True):
    """GET a page, classifying failures into the three exception types above."""
    headers = {'Referer': referer} if referer else None
    try:
        response = session.get(
            url, params=params, headers=headers, timeout=timeout, allow_redirects=allow_redirects,
        )
    except requests.Timeout as exc:
        raise TransientHTTPError(f'timeout fetching {url}: {exc}') from exc
    except requests.RequestException as exc:
        # DNS failure or refused connection on these hosts usually means the
        # scheduled outage rather than a blip worth retrying tightly.
        raise TransientHTTPError(f'request failed for {url}: {exc}') from exc

    if response.status_code in (502, 503, 504):
        raise SiteUnavailable(f'{url} returned HTTP {response.status_code} (likely maintenance)')
    if response.status_code == 429:
        raise TransientHTTPError(f'{url} returned HTTP 429 (rate limited)')
    if response.status_code >= 500:
        raise TransientHTTPError(f'{url} returned HTTP {response.status_code}')

    check_not_challenged(response)
    return response


def polite_sleep(min_seconds=0.5, max_seconds=1.0):
    """The inter-request delay. Jittered so the traffic isn't a metronome."""
    time.sleep(random.uniform(min_seconds, max_seconds))
