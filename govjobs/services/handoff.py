"""The QuickResume handoff (integration Option A: shared database, separate app).

govjobs and QuickResume live in the same Django project and the same Postgres
instance, so the handoff is a plain ORM query rather than an HTTP hop. Option B
(a DRF endpoint) buys decoupling that is only worth paying for once the two are
deployed to separate hosts — at that point this module is the seam to put the
client behind, and nothing else in QuickResume has to change.

The contract is deliberately narrow: QuickResume reads postings where
fed_to_quickresume is False, processes them, and calls mark_fed(). It never
writes any other column, and govjobs never reads QuickResume's tables.

Re-scraping an already-fed posting refreshes its content but leaves the flag
alone (see ingest.upsert), so a posting is handed over once unless someone
explicitly requeues it.
"""
import logging

from ..models import GovJobPosting

logger = logging.getLogger('govjobs')


def unfed_postings(source=None, limit=None, include_closed=False):
    """Postings waiting to be picked up by QuickResume, oldest first.

    Ordered by id so a crashed consumer resumes in a stable order instead of
    re-reading whatever the planner happened to return first.

    Closed postings are withheld by default: tailoring a resume against a
    posting that has left the board spends a generation on something nobody
    can apply to. `include_closed=True` is there for a consumer that wants the
    history rather than the queue.
    """
    queryset = GovJobPosting.objects.filter(fed_to_quickresume=False).order_by('id')
    if not include_closed:
        queryset = queryset.filter(is_active=True)
    if source:
        queryset = queryset.filter(source=source)
    if limit:
        queryset = queryset[:limit]
    return queryset


def mark_fed(postings):
    """Flip the handoff flag for postings QuickResume has finished processing.

    Accepts a queryset or any iterable of postings/ids, and returns how many
    rows changed. Call it after the work is durably recorded on QuickResume's
    side — anything marked here will not be offered again.
    """
    if isinstance(postings, str) or isinstance(postings, int):
        ids = [postings]
    elif hasattr(postings, 'values_list'):
        ids = list(postings.values_list('id', flat=True))
    else:
        ids = [p.id if isinstance(p, GovJobPosting) else p for p in postings]

    if not ids:
        return 0
    updated = GovJobPosting.objects.filter(id__in=ids).update(fed_to_quickresume=True)
    logger.info('handoff: marked %d posting(s) as fed to QuickResume', updated)
    return updated


def requeue(postings):
    """Undo mark_fed, so a posting is offered to QuickResume again."""
    if hasattr(postings, 'values_list'):
        ids = list(postings.values_list('id', flat=True))
    else:
        ids = [p.id if isinstance(p, GovJobPosting) else p for p in postings]
    if not ids:
        return 0
    return GovJobPosting.objects.filter(id__in=ids).update(fed_to_quickresume=False)
