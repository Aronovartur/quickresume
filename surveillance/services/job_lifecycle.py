"""
When a job was posted, and whether it is still open.

Posted dates come straight from each ATS's own API where it publishes one
(Greenhouse first_published, Lever createdAt, Ashby publishedAt, Workday
startDate, BambooHR datePosted if the detail payload carries it). They are
stored on Job.posted_at, and left untouched whenever a later sync doesn't
supply one — a missing value never overwrites a known date.

Closed-ness is inferred, not reported: a native sync that returned a non-empty
board marks every job of that company and source it did NOT see as closed
(Job.closed_at), and a job that reappears is reopened. An empty board is never
treated as "everything closed" — a glitchy empty response would otherwise wipe
a company's jobs — and closed jobs are kept, not deleted, so they can be shown
or hidden. Custom (LLM) scrapes are excluded: a model that misses one posting
on a page would falsely close it.
"""
import re
from datetime import date, datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from ..models import Job

_RELATIVE_DAYS = re.compile(r'(\d+)\+?\s*days?\s+ago', re.I)


def parse_posted_at(value):
    """
    An aware datetime from whatever an ATS hands back: an ISO-8601 string
    (with or without a time or offset), an epoch in milliseconds or seconds,
    or a date object. Returns None for anything unusable.
    """
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value if timezone.is_aware(value) else value.replace(tzinfo=dt_timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=dt_timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if text.isdigit():
        return parse_posted_at(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if timezone.is_aware(parsed) else parsed.replace(tzinfo=dt_timezone.utc)


def parse_relative_posted(text, now=None):
    """
    Workday's list endpoint only says "Posted Today" / "Posted 3 Days Ago" /
    "Posted 30+ Days Ago". Turns that into an approximate datetime — for
    "30+" it is the *latest* the job could have been posted, so a stale job
    never looks fresher than it is. Used only when the exact startDate is
    missing.
    """
    now = now or timezone.now()
    lowered = (text or '').strip().lower()
    if not lowered:
        return None
    if 'today' in lowered:
        return now
    if 'yesterday' in lowered:
        return now - timedelta(days=1)
    match = _RELATIVE_DAYS.search(lowered)
    return now - timedelta(days=int(match.group(1))) if match else None


def with_posted_at(defaults, posted_at):
    """Add posted_at to an update_or_create `defaults` dict only when known."""
    if posted_at is not None:
        defaults['posted_at'] = posted_at
    return defaults


def close_missing_jobs(company, source, seen_external_ids):
    """
    Mark this company's still-open jobs from `source` that a successful, non-empty
    sync did not return as closed. Returns how many were newly closed. Uses
    queryset.update so Job.last_seen_at (auto_now) keeps meaning "last time the
    ATS actually listed it".
    """
    seen = {str(i) for i in seen_external_ids if i not in (None, '')}
    if not seen:
        return 0
    return (
        Job.objects.filter(company=company, source=source, closed_at__isnull=True)
        .exclude(external_id__in=seen)
        .update(closed_at=timezone.now())
    )
