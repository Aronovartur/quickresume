import argparse
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from surveillance.models import Company, Job
from surveillance.services.ashby import (
    AshbyOrgInvalid, fetch_ashby_job_description, fetch_ashby_jobs, fetch_ashby_published_dates,
)
from surveillance.services.ats_detect import extract_ashby_org
from surveillance.services.comp_extract import classify_work_mode, extract_compensation
from surveillance.services.enrichment import transition_status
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


def _work_mode(posting, location_name):
    # Ashby exposes this directly — trust it over the regex fallback when present.
    native = str(posting.get('workplaceType') or '').strip().lower()
    if native in ('remote', 'hybrid', 'onsite'):
        return native
    return classify_work_mode(location_name)


def _job_url(org, posting_id):
    return f'https://jobs.ashbyhq.com/{org}/{posting_id}'


class Command(BaseCommand):
    help = (
        'Scrape jobs from Ashby for every company with ats_type=Ashby and a confirmed working '
        'org slug (enrichment_status=enriched). Fetches each job\'s full description via a '
        'second GraphQL call per posting — pass --skip-descriptions for a faster pass without '
        'compensation/work-mode extraction. Intended to run on a schedule — each invocation '
        'processes the current queryset once and exits; the two-strike empty-scrape rule is '
        'spent across separate scheduled runs, not looped internally.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--skip-descriptions', action='store_true',
            help='Skip the per-job description fetch (faster, but no compensation/work-mode extraction).',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        self.skip_descriptions = options['skip_descriptions']
        companies = list(Company.objects.filter(enrichment_status=Company.STATUS_ENRICHED, ats_type='Ashby'))
        total = len(companies)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'Scraping {total} companies...')

        for i, company in enumerate(companies, start=1):
            self._process(company)
            reporter.update(i, company.name)

    def _process(self, company):
        org = extract_ashby_org(company.careers_url)
        if not org:
            logger.error('Company %s (%s): could not derive an Ashby org slug from careers_url', company.id, company.name)
            self.stdout.write(self.style.WARNING(f'{company.name}: no Ashby org slug in careers_url, skipped'))
            return

        try:
            jobs = fetch_ashby_jobs(org)
        except AshbyOrgInvalid:
            transition_status(
                company, Company.STATUS_FLAGGED,
                reason=f'Ashby org "{org}" has no job board',
                extra_fields=[],
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: org no longer valid, flagged'))
            return
        except TransientAPIError as exc:
            logger.error(
                'Company %s (%s): scrape skipped after transient failure: %s',
                company.id, company.name, exc,
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: transient failure, skipped'))
            return

        if jobs:
            self._handle_jobs(company, org, jobs)
        else:
            self._handle_empty(company)

    def _handle_jobs(self, company, org, jobs):
        company.last_job_count = len(jobs)
        company.last_scraped_at = timezone.now()
        company.consecutive_zero_scrapes = 0
        company.save(update_fields=['last_job_count', 'last_scraped_at', 'consecutive_zero_scrapes'])

        self._upsert_jobs(company, org, jobs)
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

    def _upsert_jobs(self, company, org, jobs):
        published = fetch_ashby_published_dates(org)
        seen = []
        for posting in jobs:
            posting_id = posting.get('id')
            if not posting_id:
                continue
            seen.append(posting_id)

            location_name = str(posting.get('locationName') or '').strip()
            description = ''
            if not self.skip_descriptions:
                try:
                    description = html_to_text(fetch_ashby_job_description(org, posting_id))
                except TransientAPIError as exc:
                    logger.warning(
                        'Company %s (%s): description fetch failed for job %s: %s',
                        company.id, company.name, posting_id, exc,
                    )

            comp = extract_compensation(description)

            Job.objects.update_or_create(
                company=company,
                external_id=str(posting_id),
                defaults=with_posted_at({
                    'source': Job.SOURCE_ASHBY,
                    'title': posting.get('title', ''),
                    'location': location_name,
                    'location_matches_company': _location_matches(company, location_name),
                    'url': _job_url(org, posting_id),
                    'content': description,
                    'compensation_type': comp['type'],
                    'pay_min': comp['pay_min'],
                    'pay_max': comp['pay_max'],
                    'pay_currency': comp['currency'],
                    'pay_period': comp['period'],
                    'pay_raw': comp['raw'],
                    'work_mode': _work_mode(posting, location_name),
                    'closed_at': None,
                }, parse_posted_at(published.get(str(posting_id)))),
            )
        close_missing_jobs(company, Job.SOURCE_ASHBY, seen)
