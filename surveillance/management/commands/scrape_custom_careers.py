import argparse

from django.core.management.base import BaseCommand

from surveillance.models import Company
from surveillance.services.custom_scraper import DEFAULT_MODEL, ScrapeError, run_custom_scrape
from workers.services.runner import ProgressReporter, require_triggering_user


class Command(BaseCommand):
    help = (
        'Runs the AI-driven custom scraper for every company that has both careers_url and '
        'scrape_instructions set — independent of the Greenhouse pipeline, for companies on '
        'an ATS (or no ATS at all) that sync_greenhouse_jobs can\'t handle. Fetches the page, '
        'reduces it to text, and asks an LLM to extract job postings per the company\'s '
        'natural-language instructions. Manual only: it bills the starting user\'s own '
        'OpenRouter key, so it refuses to run from cron or a bare shell. Re-runs against every eligible company each time '
        '(there\'s no "already scraped" gate, same as sync_greenhouse_jobs), so new postings '
        'are picked up on a schedule.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--model', default=DEFAULT_MODEL,
            help=f'OpenRouter model id to use (default: {DEFAULT_MODEL}).',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after N companies — for a quick dry run.',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        model_id = options['model']
        limit = options['limit']
        user = require_triggering_user(options['job_run_id'], 'scrape_custom_careers')

        companies = Company.objects.exclude(careers_url='').exclude(scrape_instructions='')
        if limit is not None:
            companies = companies[:limit]

        total = len(companies)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'{total} companies to scrape via {model_id}...')

        succeeded = 0
        failed = 0

        for i, company in enumerate(companies, start=1):
            try:
                jobs = run_custom_scrape(company, model_id=model_id, user=user)
            except ScrapeError as exc:
                failed += 1
                self.stdout.write(self.style.WARNING(f'[{i}/{total}] {company.name}: {exc}'))
                reporter.update(i, company.name)
                continue

            succeeded += 1
            self.stdout.write(f'[{i}/{total}] {company.name}: {len(jobs)} jobs found')
            reporter.update(i, company.name)

        self.stdout.write(self.style.SUCCESS(
            f'Done. {succeeded} succeeded, {failed} failed out of {total}.'
        ))
