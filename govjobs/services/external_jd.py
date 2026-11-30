"""Fetch the posting text for a job GC Jobs only points at.

A handful of employers in the wider public service — the Bank of Canada, the
museums, the National Arts Centre, NRC, CFMWS — advertise through GC Jobs but
host the posting on their own site. `page1800` serves a hand-off notice, so
those rows arrive with everything except the one thing a resume is tailored
against.

This is deliberately **not** a crawler. It fetches the one page a posting
points at. It never follows links out of that page and never walks a listing.
That is the whole reason it can be generic: at one page per posting there is no
per-employer engine to maintain, so a single readability-style extraction
covers every destination.

It runs when a person imports a posting, and also from the
`backfill_external_descriptions` command (services/backfill.py), which fetches
those same pages ahead of time under a strict per-host rate limit.

Extraction is deterministic — a densest-text-block heuristic, no model call.
"""
import logging
from urllib.parse import urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import lxml.html

import requests

from .http import BotChallengeBlocked, USER_AGENT, build_session, check_not_challenged
from .parsing import block_text

logger = logging.getLogger('govjobs')

# Enough for the longest public-sector posting; past this we are storing a
# website rather than a job.
MAX_DESCRIPTION_CHARS = 40_000

# A person is waiting on this, so it fails fast and does not retry. The
# scrapers' backoff is right for a cron job with hundreds of pages to get
# through and nobody watching; here a slow failure is worse than a quick one,
# and the row still carries the link either way.
TIMEOUT = 12

# Below this, whatever was extracted is a cookie banner or an error page, not
# a posting. Better to keep the hand-off note than to replace it with noise.
MIN_DESCRIPTION_CHARS = 200

# A posting is prose; navigation is a list of short labels. Requiring a few
# sentence-length lines is what separates them, and it is the check that
# catches a JS-rendered ATS page — those serve a real page of chrome to a
# client that does not run scripts, which passes a length test easily.
MIN_PROSE_LINES = 3
PROSE_LINE_CHARS = 60

# Chrome, footers, and navigation. Removed before scoring so a page's menus
# cannot out-score its content.
_STRIP_TAGS = (
    'script', 'style', 'noscript', 'nav', 'header', 'footer', 'aside',
    'form', 'iframe', 'svg', 'button', 'select', 'template',
)


class ExternalFetchError(Exception):
    """The employer's posting could not be retrieved or read."""


class RobotsDisallowed(ExternalFetchError):
    """The destination's robots.txt asks automated clients not to fetch this.

    Honoured even though the fetch is user-initiated and one page deep. The
    project already declines to work around the Ontario board's bot
    protection; this is the same principle, and the user still has the link.
    """


class BackOff(ExternalFetchError):
    """The destination asked us to slow down or stop (bot challenge, 429, 503).

    Not worth retrying within the same run. A bulk caller stops talking to that
    host until its next run; a person importing one posting just sees the message.
    """


_robots_cache = {}


def _robots_allows(url, session):
    """Whether the destination's robots.txt permits fetching `url`.

    Cached per host: a person importing three postings from one employer
    should not send three robots.txt requests. A missing or unreadable
    robots.txt is treated as permission, which is the convention.
    """
    parts = urlparse(url)
    origin = (parts.scheme, parts.netloc)
    if origin not in _robots_cache:
        robots_url = urlunparse((*origin, '/robots.txt', '', '', ''))
        parser = RobotFileParser()
        try:
            response = session.get(robots_url, timeout=10)
            if response.status_code >= 400:
                parser = None          # nothing served: no restriction stated
            else:
                parser.parse(response.text.splitlines())
        except Exception as exc:
            logger.info('external_jd: no readable robots.txt at %s (%s)', robots_url, exc)
            parser = None
        _robots_cache[origin] = parser

    parser = _robots_cache[origin]
    return parser is None or parser.can_fetch(USER_AGENT, url)


def _densest_block(doc):
    """The element holding the page's actual prose.

    Scored as text length minus twice the length of its link text: navigation
    and "related jobs" rails are mostly anchors, while a posting body is
    mostly not. Ties go to the deeper element, so an inner content div beats
    the wrapper that merely contains it.
    """
    best, best_score, best_depth = None, 0, -1
    for element in doc.xpath('//main | //article | //*[@role="main"] | //div | //section'):
        text = len(element.text_content())
        if text < MIN_DESCRIPTION_CHARS:
            continue
        links = sum(len(a.text_content()) for a in element.xpath('.//a'))
        score = text - 2 * links
        depth = len(list(element.iterancestors()))
        if score > best_score or (score == best_score and depth > best_depth):
            best, best_score, best_depth = element, score, depth
    return best


def extract_description(html):
    """Readable posting text from an arbitrary employer page.

    Returns '' when nothing on the page looks like a posting, which the caller
    treats as "keep what we already had" rather than as an error.
    """
    if not html:
        return ''
    doc = lxml.html.fromstring(html)
    for element in doc.xpath('|'.join(f'//{tag}' for tag in _STRIP_TAGS)):
        element.getparent().remove(element)

    body = _densest_block(doc)
    if body is None:
        # No block on the page reads as prose. Falling back to the whole
        # document here would return the navigation chrome and call it a
        # posting — which is exactly what a JS-rendered ATS page (Workday,
        # SuccessFactors) serves to a client that does not run scripts.
        return ''

    text = block_text(body)
    # Accessibility skip links sit outside <nav> by design, so tag-stripping
    # never catches them.
    text = '\n'.join(
        line for line in text.splitlines()
        if not line.lower().startswith(('skip to ', 'skip navigation'))
    ).strip()
    if len(text) < MIN_DESCRIPTION_CHARS or not _reads_as_prose(text):
        return ''
    return text[:MAX_DESCRIPTION_CHARS]


def _reads_as_prose(text):
    """Whether this looks like a posting rather than a page of menu labels."""
    long_lines = sum(1 for line in text.splitlines() if len(line) >= PROSE_LINE_CHARS)
    return long_lines >= MIN_PROSE_LINES


def fetch_description(url, session=None):
    """Fetch one employer-hosted posting and return its text.

    Raises ExternalFetchError (or RobotsDisallowed) on anything that goes
    wrong. Callers are expected to carry on with the posting they already have
    rather than failing the import — the link is still in the row either way.
    """
    if not url:
        raise ExternalFetchError('no external URL recorded for this posting')

    session = session or build_session()

    if not _robots_allows(url, session):
        raise RobotsDisallowed(f'robots.txt at {urlparse(url).netloc} disallows fetching this page')

    try:
        response = session.get(url, timeout=TIMEOUT, allow_redirects=True)
    except requests.RequestException as exc:
        raise ExternalFetchError(f'could not reach {urlparse(url).netloc}: {exc}') from exc

    try:
        # Same stance as the Ontario board: a challenge is an access control,
        # not an obstacle to route around.
        check_not_challenged(response)
    except BotChallengeBlocked as exc:
        raise BackOff(f'destination served a bot challenge: {exc}') from exc

    if response.status_code in (429, 503):
        raise BackOff(f'{url} returned HTTP {response.status_code}')
    if response.status_code >= 400:
        # 404 is the ordinary outcome for a Njoyn link whose session token has
        # expired, which is why these URLs are never treated as durable.
        raise ExternalFetchError(f'{url} returned HTTP {response.status_code}')

    text = extract_description(response.text)
    if not text:
        raise ExternalFetchError(f'nothing that reads as a posting was found at {url}')
    return text
