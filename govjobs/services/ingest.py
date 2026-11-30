"""Shared write path and run accounting for both scrapers."""
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..models import GovJobPosting

logger = logging.getLogger('govjobs')


class RunStats:
    """Counters behind the end-of-run summary line.

    `new` counts postings whose (source, external_id) wasn't in the table when
    we looked; `inserted` counts rows that actually made it in. They diverge
    when a write fails, which is precisely the gap worth seeing in the log.
    """

    def __init__(self, source):
        self.source = source
        self.discovered = 0
        self.new = 0
        self.inserted = 0
        self.updated = 0
        self.failed = 0
        self.closed = 0

    def summary(self):
        return (
            f'{self.source}: {self.discovered} discovered, {self.new} new, '
            f'{self.inserted} inserted, {self.closed} closed, {self.failed} failed'
        )


def existing_ids(source):
    return set(
        GovJobPosting.objects.filter(source=source).values_list('external_id', flat=True)
    )


def upsert(source, fields, stats, known_ids=None):
    """Write one posting, counting the outcome. Never raises on a duplicate.

    A duplicate (source, external_id) is the normal result of two runs
    overlapping, so it is logged and counted rather than allowed to abort a run
    that still has hundreds of postings left to process.
    """
    external_id = fields.get('external_id')
    if not external_id:
        stats.failed += 1
        logger.error('%s: posting with no external_id, skipped', source)
        return None

    is_new = external_id not in known_ids if known_ids is not None else not (
        GovJobPosting.objects.filter(source=source, external_id=external_id).exists()
    )
    if is_new:
        stats.new += 1

    # Any sighting is proof the posting is on the board, so a row that was
    # closed and has come back is reopened here rather than needing a sweep of
    # its own. Both scrapers and the browser capture endpoint go through this.
    payload = {k: v for k, v in fields.items() if k != 'external_id'}
    payload['last_seen_at'] = timezone.now()
    payload['is_active'] = True
    try:
        with transaction.atomic():
            posting, created = GovJobPosting.objects.update_or_create(
                source=source, external_id=external_id, defaults=payload,
            )
    except IntegrityError as exc:
        # Another run inserted the same posting between the check and the write.
        stats.failed += 1
        logger.warning('%s: integrity error on %s (%s), continuing', source, external_id, exc)
        return None
    except Exception as exc:
        stats.failed += 1
        logger.error('%s: failed to write %s (%s), continuing', source, external_id, exc)
        return None

    if created:
        stats.inserted += 1
    else:
        stats.updated += 1
    if known_ids is not None:
        known_ids.add(external_id)
    return posting


def close_unseen(source, seen_ids, stats=None):
    """Mark postings a complete walk did not turn up as no longer open.

    Only safe to call after enumerating the *whole* source. A partial walk —
    a run that stopped on a maintenance window, an ID-window walk like the
    Ontario one, anything under --limit or --max-pages — would read every
    posting it never got to as closed and empty the board. The callers decide;
    this function only refuses the one case it can detect itself.

    Returns the number of postings closed.
    """
    if not seen_ids:
        # Discovering nothing is what a broken run looks like, not an empty
        # board, and the two are indistinguishable from here.
        logger.warning('%s: nothing discovered, skipping the expiry sweep', source)
        return 0

    closed = (
        GovJobPosting.objects
        .filter(source=source, is_active=True)
        .exclude(external_id__in=seen_ids)
        .update(is_active=False)
    )
    if stats is not None:
        stats.closed = closed
    if closed:
        logger.info('%s: %d posting(s) no longer on the board, marked closed', source, closed)
    return closed
