"""Delete closed, never-imported remote postings. Run nightly after fetch_remote_jobs."""
import logging

from django.core.management.base import BaseCommand

from remotejobs.models import RemoteJobPosting

logger = logging.getLogger('remotejobs')


class Command(BaseCommand):
    help = (
        'Delete RemoteJobPosting rows that are both closed (is_active=False) and were never imported '
        '(fed_to_quickresume=False). Open and imported postings are never touched, regardless of age.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report how many rows would be deleted, but delete nothing.')

    def handle(self, *args, **options):
        queryset = RemoteJobPosting.objects.filter(is_active=False, fed_to_quickresume=False)
        if options['dry_run']:
            self.stdout.write(f'Would delete {queryset.count()} closed, unimported posting(s)')
            return
        count, _ = queryset.delete()
        logger.info('purge_stale_remote_jobs: deleted %d closed, unimported posting(s)', count)
        self.stdout.write(self.style.SUCCESS(f'Deleted {count} closed, unimported posting(s)'))
