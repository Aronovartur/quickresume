"""Fetch the Remotive remote-jobs listing into RemoteJobPosting. Run at most a few times a day."""
import logging

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Max
from django.utils import timezone

from remotejobs.models import RemoteJobPosting
from remotejobs.services import remotive
from remotejobs.services.ingest import RunStats, close_unseen, existing_ids, upsert

logger = logging.getLogger('remotejobs')

SOURCE = RemoteJobPosting.SOURCE_REMOTIVE


class Command(BaseCommand):
    help = (
        'Fetch active remote jobs from the Remotive public API (remotive.com/api/remote-jobs) '
        'into RemoteJobPosting with one request. Remotive asks for no more than 4 fetches a day, '
        'so a fetch is skipped when one succeeded within the last 6 hours unless --force is given. '
        'Postings missing from a complete (unfiltered) fetch are marked closed.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--category', default='', help='Only this Remotive category (name or slug).')
        parser.add_argument('--search', default='', help='Only jobs matching this text in title/description.')
        parser.add_argument('--company', default='', help='Only jobs whose company name contains this.')
        parser.add_argument('--limit', type=int, default=None, help='Ask for at most this many jobs (smoke tests).')
        parser.add_argument('--force', action='store_true', help='Fetch even if one ran in the last 6 hours.')
        parser.add_argument('--dry-run', action='store_true', help='Fetch and report, but write nothing.')

    def handle(self, *args, **options):
        if not options['force'] and not options['dry_run']:
            last = RemoteJobPosting.objects.filter(source=SOURCE).aggregate(m=Max('last_seen_at'))['m']
            if last and timezone.now() - last < remotive.MIN_FETCH_INTERVAL:
                self.stdout.write(self.style.WARNING(
                    f'Skipped: Remotive was last fetched {last:%Y-%m-%d %H:%M %Z}; it asks for at most '
                    f'4 fetches a day. Use --force to override.'
                ))
                return

        try:
            jobs = remotive.fetch_jobs(
                category=options['category'], search=options['search'],
                company_name=options['company'], limit=options['limit'],
            )
        except remotive.RemotiveError as exc:
            raise CommandError(str(exc))

        stats = RunStats(SOURCE)
        known = existing_ids(SOURCE)
        seen = set()
        for job in jobs:
            stats.discovered += 1
            try:
                fields = remotive.normalise(job)
            except remotive.PostingError as exc:
                stats.failed += 1
                logger.warning('fetch_remote_jobs: %s', exc)
                continue
            seen.add(fields['external_id'])
            if options['dry_run']:
                if fields['external_id'] not in known:
                    stats.new += 1
                continue
            upsert(SOURCE, fields, stats, known_ids=known)

        # Only a request for the whole board can say what has left it.
        filtered = any(options[k] for k in ('category', 'search', 'company', 'limit'))
        if not options['dry_run'] and not filtered:
            close_unseen(SOURCE, seen, stats)

        logger.info('fetch_remote_jobs: %s', stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))
