"""Shared write path and run accounting for the Remotive fetch."""
import logging

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..models import RemoteJobPosting

logger = logging.getLogger('remotejobs')


class RunStats:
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
            f'{self.source}: {self.discovered} discovered, {self.new} new, {self.inserted} inserted, '
            f'{self.updated} updated, {self.closed} closed, {self.failed} failed'
        )


def existing_ids(source):
    return set(RemoteJobPosting.objects.filter(source=source).values_list('external_id', flat=True))


def upsert(source, fields, stats, known_ids=None):
    """Write one posting, counting the outcome. Never raises on a duplicate.

    Any sighting proves the posting is still listed, so a row that was closed and
    came back is reopened here. `fed_to_quickresume` is never touched by a refresh.
    """
    external_id = fields.get('external_id')
    if not external_id:
        stats.failed += 1
        logger.error('%s: posting with no external_id, skipped', source)
        return None

    is_new = external_id not in known_ids if known_ids is not None else not (
        RemoteJobPosting.objects.filter(source=source, external_id=external_id).exists()
    )
    if is_new:
        stats.new += 1

    payload = {k: v for k, v in fields.items() if k != 'external_id'}
    payload['last_seen_at'] = timezone.now()
    payload['is_active'] = True
    try:
        with transaction.atomic():
            posting, created = RemoteJobPosting.objects.update_or_create(
                source=source, external_id=external_id, defaults=payload,
            )
    except IntegrityError as exc:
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
    """Mark postings a complete fetch did not return as no longer listed.

    Only safe after an unfiltered, unlimited fetch: a --category/--search/--limit run
    would read everything it did not ask for as closed. The caller decides; this only
    refuses the one case it can detect itself (an empty result, which looks like a
    broken run rather than an empty board).
    """
    if not seen_ids:
        logger.warning('%s: nothing discovered, skipping the expiry sweep', source)
        return 0
    closed = (
        RemoteJobPosting.objects.filter(source=source, is_active=True)
        .exclude(external_id__in=seen_ids)
        .update(is_active=False)
    )
    if stats is not None:
        stats.closed = closed
    if closed:
        logger.info('%s: %d posting(s) no longer listed, marked closed', source, closed)
    return closed


def mark_fed(postings):
    """Flip the handoff flag for postings the user has imported. Returns how many rows changed."""
    ids = [p.id if isinstance(p, RemoteJobPosting) else p for p in postings]
    if not ids:
        return 0
    return RemoteJobPosting.objects.filter(id__in=ids).update(fed_to_quickresume=True)
