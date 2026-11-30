import argparse

from django.core.management.base import BaseCommand, CommandError

from surveillance.models import Company
from surveillance.services.company_brave_lookup import DEFAULT_MODEL, run_bulk_enrichment
from workers.services.runner import require_triggering_user
from surveillance.services.keys import get_brave_search_api_key


class Command(BaseCommand):
    help = (
        'Asks Brave Answers (AI Grounding) for website_url / careers_url / ats_type / '
        'description for every company in the pending or flagged enrichment states — one '
        'call per company, Brave does its own web search and synthesis. Requires the '
        'Answers plan specifically (brave.com/search/api) on top of the regular Search '
        'plan — see company_brave_lookup.py for the full algorithm and that requirement. '
        'Replaces the old enrich_company_info (LLM-memory-only, no real search), '
        'enrich_greenhouse_token, and discover_workday_urls commands with one grounded pass '
        'that covers every ATS. Intended to run on a schedule — each invocation processes '
        'the current queryset once and exits; the three-attempt retry budget is spent '
        'across separate scheduled runs, not looped internally.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--model', default=DEFAULT_MODEL,
            help=f'Brave Answers model id to use (default: {DEFAULT_MODEL!r}).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after N companies — for a quick dry run.',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        # Bills the starting user's own Brave key and refuses to run without
        # one: this is a manual action, never a scheduled one (see
        # job_runner.require_triggering_user).
        job_run_id = options['job_run_id']
        user = require_triggering_user(job_run_id, 'enrich_companies_via_brave')

        if not get_brave_search_api_key(user):
            raise CommandError('No Brave Search API key configured on your Settings page.')

        queryset = Company.objects.filter(
            enrichment_status__in=[Company.STATUS_PENDING, Company.STATUS_FLAGGED],
            is_locked=False,
        )
        if options['limit'] is not None:
            queryset = queryset[:options['limit']]

        def echo(message, level='info'):
            style = {'warning': self.style.WARNING, 'success': self.style.SUCCESS}.get(level)
            self.stdout.write(style(message) if style else message)

        run_bulk_enrichment(
            queryset,
            job_run_id=job_run_id,
            model_id=options['model'],
            user=user,
            echo=echo,
        )
