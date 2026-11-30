"""Scrape public GC Jobs postings into GovJobPosting. Run daily from cron."""
import logging

from django.core.management.base import BaseCommand

from govjobs.models import GovJobPosting
from govjobs.services import gc_jobs
from govjobs.services.gc_jobs import ExternallyHostedPosting
from govjobs.services.http import BotChallengeBlocked, SiteUnavailable, polite_sleep
from govjobs.services.ingest import RunStats, close_unseen, existing_ids, upsert

logger = logging.getLogger('govjobs')

SOURCE = GovJobPosting.SOURCE_GC_JOBS


class Command(BaseCommand):
    help = (
        'Scrape jobs open to the public from GC Jobs (emploisfp-psjobs.cfp-psc.gc.ca) '
        'into GovJobPosting. Only external postings are reachable in an anonymous '
        'session, so no internal-posting filter is needed. Each invocation walks the '
        'current result set once and exits.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--max-pages', type=int, default=None,
            help='Stop after this many results pages (for smoke tests).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after this many postings (for smoke tests).',
        )
        parser.add_argument(
            '--skip-details', action='store_true',
            help='Insert from listing rows only, without fetching each detail page.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Scrape and report, but write nothing.',
        )

    def handle(self, *args, **options):
        stats = RunStats(SOURCE)
        known = existing_ids(SOURCE)
        client = gc_jobs.GCJobsClient()
        limit = options['limit']
        seen = set()
        walked_everything = False

        try:
            for row in gc_jobs.iter_listings(client, max_pages=options['max_pages']):
                if limit is not None and stats.discovered >= limit:
                    break
                stats.discovered += 1
                seen.add(row['external_id'])
                self._process(row, client, stats, known, options)
            else:
                # Only a loop that ran to exhaustion saw the whole board. A
                # `break` on --limit did not, and neither did either except
                # branch below.
                walked_everything = True
        except SiteUnavailable as exc:
            # The known maintenance window. Not a failure worth alerting on —
            # the next scheduled run picks up where this one stopped.
            logger.warning('gc_jobs: site unavailable (%s); ending run early', exc)
            self.stdout.write(self.style.WARNING(f'GC Jobs unavailable: {exc}'))
        except BotChallengeBlocked as exc:
            logger.error('gc_jobs: blocked by bot protection (%s)', exc)
            self.stdout.write(self.style.ERROR(f'Blocked by bot protection: {exc}'))

        self._expire(client, stats, seen, walked_everything, options)

        logger.info(stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))

    def _expire(self, client, stats, seen, walked_everything, options):
        """Close the postings this walk did not find — but only if it can be
        trusted to have seen everything.

        Getting this wrong in the permissive direction empties the board, so
        every condition below fails closed. The board states its own count in
        the results fragment, and comparing it against what we discovered is
        the only check that catches the dangerous case: a walk that ended
        early and *looked* successful, which is exactly what happens if the
        posting count ever outgrows the page window the paginator renders.
        """
        stated = client.public_count

        if stated is not None and stats.discovered < stated:
            # Worth saying out loud whether or not expiry was going to run.
            logger.warning(
                'gc_jobs: discovered %d of the %d postings the board reports',
                stats.discovered, stated,
            )
            self.stdout.write(self.style.WARNING(
                f'Only {stats.discovered} of the {stated} postings GC Jobs reports were '
                f'discovered — not closing anything on an incomplete walk.'
            ))
            return

        if options['dry_run'] or not walked_everything:
            return
        if options['max_pages'] or options['limit']:
            # A deliberately partial run. It may still have matched the stated
            # count by coincidence on a small board; do not let it sweep.
            return
        if stated is None:
            logger.warning(
                'gc_jobs: could not read the board\'s posting count, skipping the expiry sweep',
            )
            return

        close_unseen(SOURCE, seen, stats)

    def _process(self, row, client, stats, known, options):
        detail = None
        externally_hosted = False
        external_url = ''
        # Student-programme rows link to the student recruitment site, not to a
        # page1800 detail page, so there is no detail to fetch — asking for one
        # would build a page1800 URL out of an id that does not belong to it.
        has_detail = row.get('has_detail', True)
        if not options['skip_details'] and has_detail:
            polite_sleep()
            try:
                detail = gc_jobs.parse_detail(client.detail(row['external_id']), row['external_id'])
            except ExternallyHostedPosting as exc:
                # Expected for postings advertised through GC Jobs but hosted
                # on the employer's own site — not a failure. The hand-off page
                # names the destination, so the row keeps a link worth
                # following rather than a dead end.
                externally_hosted = True
                external_url = exc.url
                logger.info(
                    'gc_jobs: %s is hosted off-site at %s, keeping the listing row',
                    row['external_id'], external_url or 'an unstated address',
                )
            except (SiteUnavailable, BotChallengeBlocked):
                raise
            except Exception as exc:
                # The listing row alone still carries title, org, location,
                # language and salary, so a bad detail page costs detail, not
                # the posting.
                logger.warning(
                    'gc_jobs: detail fetch failed for %s (%s), using listing row only',
                    row['external_id'], exc,
                )

        fields = gc_jobs.to_posting_fields(row, detail)
        if not has_detail:
            fields['description'] = (
                'This posting is advertised through GC Jobs but described on the '
                f'student recruitment site. Open {fields["source_url"]} to read it '
                'and apply.'
            )
        if externally_hosted:
            fields['external_url'] = external_url
            destination = external_url or fields['source_url']
            fields['description'] = (
                'This posting is hosted on the employing organisation\'s own site. '
                f'Open {destination} to read it and apply. The full text is fetched '
                'on import.'
            )
        if options['dry_run']:
            if row['external_id'] not in known:
                stats.new += 1
            self.stdout.write(f'  would write {fields["external_id"]}: {fields["title"][:70]}')
            return
        upsert(SOURCE, fields, stats, known_ids=known)
