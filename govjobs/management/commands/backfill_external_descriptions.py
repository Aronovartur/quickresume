"""Fetch the posting text for employer-hosted GC Jobs postings. Run nightly after scrape_gc_jobs."""
import logging

from django.core.management.base import BaseCommand, CommandError

from govjobs.services import backfill

logger = logging.getLogger('govjobs')


class Command(BaseCommand):
    help = (
        'Fetch the employer-hosted posting text for GC Jobs rows that only link to it, '
        'so it is already there when you import. One page per posting, sequential, with '
        'a jittered delay per employer; honours robots.txt and stops talking to a host '
        'that challenges or rate-limits it. Each invocation handles a bounded batch.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=backfill.DEFAULT_LIMIT,
            help=f'Most postings to fetch in one run (default {backfill.DEFAULT_LIMIT}).',
        )
        parser.add_argument(
            '--per-host', type=int, default=backfill.DEFAULT_PER_HOST,
            help=f'Most postings to fetch from one employer in one run (default {backfill.DEFAULT_PER_HOST}).',
        )
        low, high = backfill.DEFAULT_HOST_DELAY
        parser.add_argument(
            '--min-delay', type=float, default=low,
            help=f'Shortest pause in seconds between two requests to one employer (default {low:g}).',
        )
        parser.add_argument(
            '--max-delay', type=float, default=high,
            help=f'Longest pause in seconds between two requests to one employer (default {high:g}).',
        )
        parser.add_argument(
            '--include-closed', action='store_true',
            help='Also fetch postings that have left the board.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='List what would be fetched, without any request.',
        )

    def handle(self, *args, **options):
        low, high = options['min_delay'], options['max_delay']
        if low < backfill.HOST_DELAY_FLOOR:
            raise CommandError(
                f'--min-delay must be at least {backfill.HOST_DELAY_FLOOR:g} seconds, to stay polite.'
            )
        if high < low:
            raise CommandError('--max-delay must not be smaller than --min-delay.')
        if options['limit'] < 1 or options['per_host'] < 1:
            raise CommandError('--limit and --per-host must be at least 1.')

        pending = list(backfill.pending_postings(include_closed=options['include_closed']))
        chosen = backfill.plan(pending, limit=options['limit'], per_host=options['per_host'])
        stats = backfill.BackfillStats(eligible=len(pending))

        if options['dry_run']:
            for posting in chosen:
                self.stdout.write(f'  would fetch {posting.external_id}: {posting.external_url}')
            self.stdout.write(f'{len(chosen)} of {len(pending)} eligible postings would be fetched.')
            return

        throttle = backfill.HostThrottle(host_delay=(low, high))
        backfill.backfill(chosen, throttle=throttle, stats=stats, out=self.stdout.write)

        logger.info(stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))
