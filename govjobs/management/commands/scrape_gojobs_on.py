"""Scrape Ontario Public Service postings into GovJobPosting. Run daily from cron.

Discovery is a sequential Job ID walk over Preview.aspx. robots.txt on this
domain disallows both /alljobs.aspx and /ReadPDF.aspx, so the PDF-based daily
discovery route is not available — see govjobs.services.gojobs_on for detail.
"""
import logging

from django.core.management.base import BaseCommand, CommandError
from django.db.models import BigIntegerField, Max
from django.db.models.functions import Cast

from govjobs.models import GovJobPosting
from govjobs.services import gojobs_on
from govjobs.services.http import BotChallengeBlocked, SiteUnavailable, build_session
from govjobs.services.ingest import RunStats, existing_ids, upsert

logger = logging.getLogger('govjobs')

SOURCE = GovJobPosting.SOURCE_GOJOBS_ON
DEFAULT_WINDOW = 200


class Command(BaseCommand):
    help = (
        'Scrape Ontario Public Service postings from gojobs.gov.on.ca into GovJobPosting '
        'by walking Job IDs upward from the highest one already stored. '
        'Note: this domain is behind Radware bot protection; if the site challenges the '
        'request the run stops and reports it rather than attempting to work around it.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--start-id', type=int, default=None,
            help='Job ID to start from. Defaults to one past the highest stored ID.',
        )
        parser.add_argument(
            '--count', type=int, default=DEFAULT_WINDOW,
            help=f'How many consecutive Job IDs to try (default {DEFAULT_WINDOW}).',
        )
        parser.add_argument(
            '--stop-after-misses', type=int, default=25,
            help='End the walk after this many consecutive non-current IDs.',
        )
        parser.add_argument('--dry-run', action='store_true', help='Scrape and report, but write nothing.')

    def handle(self, *args, **options):
        start_id = options['start_id'] or self._next_id()
        if start_id is None:
            raise CommandError(
                'No postings stored yet, so there is no ID to resume from. '
                'Pass --start-id with a known current Job ID to seed the walk.'
            )

        stats = RunStats(SOURCE)
        known = existing_ids(SOURCE)
        session = build_session()
        self.stdout.write(f'Walking Job IDs {start_id}..{start_id + options["count"] - 1}')

        try:
            for job_id, fields in gojobs_on.scrape_range(
                session, start_id, options['count'],
                stop_after_misses=options['stop_after_misses'],
            ):
                stats.discovered += 1
                if options['dry_run']:
                    if str(job_id) not in known:
                        stats.new += 1
                    self.stdout.write(f'  would write {job_id}: {fields["title"][:70]}')
                    continue
                upsert(SOURCE, fields, stats, known_ids=known)
        except BotChallengeBlocked as exc:
            # Deliberately a hard stop. Satisfying this challenge would mean
            # defeating an access control the OPS put in place on purpose;
            # the fix is legitimate access, not a cleverer client.
            logger.error('gojobs_on: blocked by bot protection (%s)', exc)
            self.stdout.write(self.style.ERROR(
                f'Blocked by bot protection: {exc}\n'
                'gojobs.gov.on.ca screens non-browser clients via Radware Bot Manager. '
                'This command will not attempt to bypass it. Arrange allowlisted access '
                'with the Ontario Public Service before scheduling this scraper.'
            ))
        except SiteUnavailable as exc:
            logger.warning('gojobs_on: site unavailable (%s); ending run early', exc)
            self.stdout.write(self.style.WARNING(f'gojobs.gov.on.ca unavailable: {exc}'))

        logger.info(stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))

    def _next_id(self):
        # external_id is a CharField, so Max() on it would order
        # lexicographically and rank "9999" above "10000". Cast first.
        highest = GovJobPosting.objects.filter(
            source=SOURCE, external_id__regex=r'^\d+$',
        ).aggregate(top=Max(Cast('external_id', BigIntegerField())))['top']
        return highest + 1 if highest is not None else None
