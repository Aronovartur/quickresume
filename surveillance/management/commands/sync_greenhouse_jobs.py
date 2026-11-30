import argparse
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from surveillance.models import Company, Job
from surveillance.services.comp_extract import classify_work_mode, extract_compensation
from surveillance.services.enrichment import transition_status
from surveillance.services.greenhouse import fetch_greenhouse_jobs, GreenhouseTokenInvalid
from surveillance.services.html_text import html_to_text
from workers.services.runner import ProgressReporter
from surveillance.services.job_lifecycle import close_missing_jobs, parse_posted_at, with_posted_at
from surveillance.services.retry import TransientAPIError

logger = logging.getLogger('surveillance')

ZERO_SCRAPE_FLAG_THRESHOLD = 2


def _location_matches(company, location_name):
    """Tag a job against the company's target city/province by substring match."""
    if not location_name:
        return False
    location_lower = location_name.lower()
    city_match = bool(company.city) and company.city.lower() in location_lower
    province_match = bool(company.province) and company.province.lower() in location_lower
    return city_match or province_match


class Command(BaseCommand):
    help = (
        'Scrape jobs from Greenhouse for every company with a confirmed working token '
        '(enrichment_status=enriched). Intended to run on a schedule — each invocation '
        'processes the current queryset once and exits; the two-strike empty-scrape rule '
        'is spent across separate scheduled runs, not looped internally.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        # ats_type must be filtered on, not just enrichment_status: `enriched`
        # means "we know how to scrape this company", which now includes
        # Lever/Ashby/Workday companies and custom-scraper ones. Without the
        # ats_type filter this command called boards-api.greenhouse.io with
        # their empty greenhouse_token, took the 404 as a dead board, and
        # flagged companies the other sync commands had just enriched — an
        # oscillation that kept non-Greenhouse companies from ever settling.
        companies = list(Company.objects.filter(
            enrichment_status=Company.STATUS_ENRICHED, ats_type='Greenhouse',
        ).exclude(greenhouse_token=''))
        total = len(companies)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'Scraping {total} companies...')

        for i, company in enumerate(companies, start=1):
            self._process(company)
            reporter.update(i, company.name)

    def _process(self, company):
        try:
            jobs = fetch_greenhouse_jobs(company.greenhouse_token)
        except GreenhouseTokenInvalid:
            # Token is dead — flag it and leave scrape-tracking fields alone.
            # enrich_companies_via_brave will pick this company up again since
            # it's now in the flagged state.
            transition_status(
                company, Company.STATUS_FLAGGED,
                reason=f'Greenhouse board "{company.greenhouse_token}" returned 404',
                extra_fields=[],
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: token no longer valid, flagged'))
            return
        except TransientAPIError as exc:
            # Infrastructure hiccup — don't touch scrape-tracking fields or status.
            logger.error(
                'Company %s (%s): scrape skipped after transient failure: %s',
                company.id, company.name, exc,
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: transient failure, skipped'))
            return

        if jobs:
            self._handle_jobs(company, jobs)
        else:
            self._handle_empty(company)

    def _handle_jobs(self, company, jobs):
        company.last_job_count = len(jobs)
        company.last_scraped_at = timezone.now()
        company.consecutive_zero_scrapes = 0
        company.save(update_fields=['last_job_count', 'last_scraped_at', 'consecutive_zero_scrapes'])

        self._upsert_jobs(company, jobs)
        self.stdout.write(self.style.SUCCESS(f'{company.name}: {len(jobs)} jobs synced'))

    def _handle_empty(self, company):
        company.last_job_count = 0
        company.last_scraped_at = timezone.now()
        company.consecutive_zero_scrapes += 1
        company.save(update_fields=['last_job_count', 'last_scraped_at', 'consecutive_zero_scrapes'])

        if company.consecutive_zero_scrapes >= ZERO_SCRAPE_FLAG_THRESHOLD:
            transition_status(
                company, Company.STATUS_FLAGGED,
                reason=f'{company.consecutive_zero_scrapes} consecutive empty scrapes',
                extra_fields=[],
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: flagged after repeated empty scrapes'))
        else:
            self.stdout.write(f'{company.name}: 0 jobs (strike {company.consecutive_zero_scrapes})')

    def _upsert_jobs(self, company, jobs):
        seen = []
        for job in jobs:
            job_id = job.get('id')
            if job_id is None:
                continue
            seen.append(job_id)
            location_name = (job.get('location') or {}).get('name', '')
            content = html_to_text(job.get('content', ''))
            comp = extract_compensation(content)
            Job.objects.update_or_create(
                company=company,
                external_id=str(job_id),
                defaults=with_posted_at({
                    'greenhouse_job_id': job_id,
                    'source': Job.SOURCE_GREENHOUSE,
                    'title': job.get('title', ''),
                    'location': location_name,
                    'location_matches_company': _location_matches(company, location_name),
                    'url': job.get('absolute_url', ''),
                    'content': content,
                    'compensation_type': comp['type'],
                    'pay_min': comp['pay_min'],
                    'pay_max': comp['pay_max'],
                    'pay_currency': comp['currency'],
                    'pay_period': comp['period'],
                    'pay_raw': comp['raw'],
                    'work_mode': classify_work_mode(location_name),
                    'closed_at': None,
                }, parse_posted_at(job.get('first_published'))),
            )
        close_missing_jobs(company, Job.SOURCE_GREENHOUSE, seen)
