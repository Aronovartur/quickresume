"""Delete closed, never-imported postings. Run nightly from cron, after scrape_gc_jobs.

Only postings that are BOTH closed (is_active=False) and never imported
(fed_to_quickresume=False) are deleted. A posting stays no matter how old it
is as long as either condition doesn't hold — still open (someone could still
apply), or already imported (the user's Application/JobDescription may still
reference the source posting for context).

is_active only ever goes False through scrape_gc_jobs's expiry sweep
(services/ingest.close_unseen), and that sweep already refuses to run on an
incomplete walk (see govjobs/README.md, "The sweep is deliberately hard to
trigger") - so this command doesn't need its own freshness check on top of
that guarantee.
"""
import logging

from django.core.management.base import BaseCommand

from govjobs.models import GovJobPosting

logger = logging.getLogger('govjobs')


class Command(BaseCommand):
    help = (
        'Delete GovJobPosting rows that are both closed (is_active=False) and were '
        'never imported (fed_to_quickresume=False). Open postings and imported '
        'postings are never touched, regardless of age.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report how many rows would be deleted, but delete nothing.',
        )

    def handle(self, *args, **options):
        queryset = GovJobPosting.objects.filter(is_active=False, fed_to_quickresume=False)

        if options['dry_run']:
            count = queryset.count()
            self.stdout.write(f'Would delete {count} closed, unimported posting(s)')
            return

        count, _ = queryset.delete()
        logger.info('purge_stale_postings: deleted %d closed, unimported posting(s)', count)
        self.stdout.write(self.style.SUCCESS(f'Deleted {count} closed, unimported posting(s)'))
