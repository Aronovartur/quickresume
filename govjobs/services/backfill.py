"""Backfill the posting text for jobs GC Jobs only points at.

`external_jd.fetch_description` already turns one employer-hosted page into the
posting text; this decides which pages to ask for, in what order, and how
gently. It is the unattended counterpart of the fetch Import & Tailor does, so
the text is usually already there by the time a person opens a posting.

Manners, since nobody is watching a scheduled run:

- sequential, never concurrent;
- at least `host_delay` (jittered) between two requests to the same employer,
  and a short pause between any two requests;
- postings are interleaved across hosts, so one employer with a long backlog is
  not hit back to back while the others wait;
- a per-run limit overall and per host, so a backlog drains over several nights
  rather than in one burst;
- a bot challenge, 429 or 503 ends the run's dealings with that host. Nothing
  is retried or worked around;
- robots.txt is honoured by `fetch_description` itself;
- a page that fails is retried only after `RETRY_AFTER`, and given up on after
  `MAX_ATTEMPTS`, so a JS-only ATS is not asked for every night.

It never follows links out of the page it is given and never walks a listing.
Only open GC Jobs rows carrying an `external_url` are considered. Ontario rows
are excluded on purpose: that board sits behind bot protection and is only ever
read from the user's own browser.
"""
import logging
import random
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import urlparse

from django.db.models import Q
from django.utils import timezone

from ..models import GovJobPosting
from . import external_jd
from .http import build_session

logger = logging.getLogger('govjobs')

DEFAULT_LIMIT = 40
DEFAULT_PER_HOST = 5
DEFAULT_HOST_DELAY = (8.0, 15.0)   # seconds between two requests to one host
HOST_DELAY_FLOOR = 3.0             # the command refuses anything quicker
GLOBAL_DELAY = (1.0, 2.0)          # seconds between any two requests

MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(days=3)


@dataclass
class BackfillStats:
    eligible: int = 0
    attempted: int = 0
    fetched: int = 0
    failed: int = 0
    skipped: int = 0
    backed_off: set = field(default_factory=set)

    def summary(self):
        text = (
            f'external_jd backfill: {self.eligible} eligible, {self.attempted} attempted, '
            f'{self.fetched} fetched, {self.failed} failed, {self.skipped} skipped'
        )
        if self.backed_off:
            text += f'; backed off from {", ".join(sorted(self.backed_off))}'
        return text


def pending_postings(include_closed=False, now=None):
    """Postings that point at an employer page and have no fetched text yet.

    Never-tried rows come first, then the least-tried; newest first within
    each, since a fresh posting is the one likely to be imported soon.
    """
    now = now or timezone.now()
    postings = (
        GovJobPosting.objects
        .filter(source=GovJobPosting.SOURCE_GC_JOBS, external_description='',
                external_fetch_attempts__lt=MAX_ATTEMPTS)
        .exclude(external_url='')
        .filter(Q(external_fetch_attempted_at__isnull=True)
                | Q(external_fetch_attempted_at__lte=now - RETRY_AFTER))
    )
    if not include_closed:
        postings = postings.filter(is_active=True)
    return postings.order_by('external_fetch_attempts', '-scraped_at', '-id')


def host_of(url):
    return urlparse(url).netloc.lower()


def plan(postings, limit=DEFAULT_LIMIT, per_host=DEFAULT_PER_HOST):
    """Pick at most `limit` postings, `per_host` per employer, interleaved by host.

    Interleaving is what keeps the per-host delay cheap: consecutive requests
    go to different employers, so the delay only costs time once a single
    host is all that is left.
    """
    by_host = OrderedDict()
    for posting in postings:
        queue = by_host.setdefault(host_of(posting.external_url), [])
        if len(queue) < per_host:
            queue.append(posting)

    chosen = []
    while by_host and len(chosen) < limit:
        for host in list(by_host):
            chosen.append(by_host[host].pop(0))
            if not by_host[host]:
                del by_host[host]
            if len(chosen) >= limit:
                break
    return chosen


class HostThrottle:
    """Enforces the gap between requests to one host, and a smaller one overall."""

    def __init__(self, host_delay=DEFAULT_HOST_DELAY, global_delay=GLOBAL_DELAY,
                 sleep=time.sleep, clock=time.monotonic, uniform=random.uniform):
        self.host_delay, self.global_delay = host_delay, global_delay
        self._sleep, self._clock, self._uniform = sleep, clock, uniform
        self._last_by_host = {}
        self._last_any = None

    def wait(self, host):
        now = self._clock()
        due = now
        if host in self._last_by_host:
            due = max(due, self._last_by_host[host] + self._uniform(*self.host_delay))
        if self._last_any is not None:
            due = max(due, self._last_any + self._uniform(*self.global_delay))
        if due > now:
            self._sleep(due - now)

    def mark(self, host):
        self._last_by_host[host] = self._last_any = self._clock()


def _record(posting, **fields):
    # Guarded on external_description so a person importing the same posting
    # mid-run, which fetches it too, cannot be overwritten by a slower result.
    GovJobPosting.objects.filter(pk=posting.pk, external_description='').update(
        external_fetch_attempted_at=timezone.now(), **fields,
    )


def backfill(postings, throttle=None, fetch=None, session=None, stats=None, out=None):
    """Fetch each posting's employer page in order, recording what happened."""
    fetch = fetch or external_jd.fetch_description
    stats = stats or BackfillStats()
    throttle = throttle or HostThrottle()
    session = session or build_session()
    say = out or (lambda message: None)

    for posting in postings:
        host = host_of(posting.external_url)
        if host in stats.backed_off:
            stats.skipped += 1
            continue

        throttle.wait(host)
        stats.attempted += 1
        attempts = posting.external_fetch_attempts + 1
        try:
            text = fetch(posting.external_url, session=session)
        except external_jd.BackOff as exc:
            stats.backed_off.add(host)
            stats.failed += 1
            _record(posting, external_fetch_attempts=attempts, external_fetch_error=str(exc)[:300])
            logger.warning('external_jd backfill: backing off from %s (%s)', host, exc)
            say(f'  backing off from {host}: {exc}')
        except external_jd.RobotsDisallowed as exc:
            # robots.txt will not change in a few days; stop asking.
            stats.failed += 1
            _record(posting, external_fetch_attempts=MAX_ATTEMPTS, external_fetch_error=str(exc)[:300])
            say(f'  {posting.external_id}: {exc}')
        except Exception as exc:
            # ExternalFetchError is the expected shape; anything else (a parser
            # error on odd markup) still costs only this posting.
            stats.failed += 1
            _record(posting, external_fetch_attempts=attempts, external_fetch_error=str(exc)[:300])
            if not isinstance(exc, external_jd.ExternalFetchError):
                logger.exception('external_jd backfill: unexpected error for %s', posting.external_id)
            say(f'  {posting.external_id}: {exc}')
        else:
            stats.fetched += 1
            _record(posting, external_description=text, external_fetch_attempts=attempts,
                    external_fetch_error='')
            say(f'  {posting.external_id}: fetched {len(text)} characters from {host}')
        finally:
            throttle.mark(host)
    return stats
