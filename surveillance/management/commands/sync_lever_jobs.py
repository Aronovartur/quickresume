import argparse
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from surveillance.models import Company, Job
from surveillance.services.ats_detect import extract_lever_org
from surveillance.services.comp_extract import classify_work_mode, extract_compensation
from surveillance.services.enrichment import transition_status
from workers.services.runner import ProgressReporter
from surveillance.services.job_lifecycle import close_missing_jobs, parse_posted_at, with_posted_at
from surveillance.services.lever import fetch_lever_jobs, LeverOrgInvalid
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


def _location_name(posting):
    categories = posting.get('categories') or {}
    all_locations = [str(loc).strip() for loc in (categories.get('allLocations') or []) if str(loc).strip()]
    if all_locations:
        return ' / '.join(all_locations)
    return str(categories.get('location') or '').strip()


def _description_text(posting):
    """Plain-text description for compensation extraction — descriptionPlain plus the list sections."""
    parts = [posting.get('descriptionPlain') or '', posting.get('additionalPlain') or '']
    for item in posting.get('lists') or []:
        parts.append(item.get('text') or '')
        parts.append(item.get('content') or '')
    return '\n'.join(part for part in parts if part)


def _work_mode(posting, location_name):
    # Lever exposes this directly on some boards — trust it over the regex
    # fallback when present.
    native = str(posting.get('workplaceType') or '').strip().lower()
    if native in ('remote', 'hybrid', 'onsite'):
        return native
    return classify_work_mode(location_name)


class Command(BaseCommand):
    help = (
        'Scrape jobs from Lever for every company with ats_type=Lever and a confirmed working '
        'org slug (enrichment_status=enriched). Intended to run on a schedule — each invocation '
        'processes the current queryset once and exits; the two-strike empty-scrape rule is '
        'spent across separate scheduled runs, not looped internally.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        companies = list(Company.objects.filter(enrichment_status=Company.STATUS_ENRICHED, ats_type='Lever'))
        total = len(companies)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'Scraping {total} companies...')

        for i, company in enumerate(companies, start=1):
            self._process(company)
            reporter.update(i, company.name)

    def _process(self, company):
        org = extract_lever_org(company.careers_url)
        if not org:
            logger.error('Company %s (%s): could not derive a Lever org slug from careers_url', company.id, company.name)
            self.stdout.write(self.style.WARNING(f'{company.name}: no Lever org slug in careers_url, skipped'))
            return

        try:
            jobs = fetch_lever_jobs(org)
        except LeverOrgInvalid:
            transition_status(
                company, Company.STATUS_FLAGGED,
                reason=f'Lever org "{org}" returned 404',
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
        for posting in jobs:
            posting_id = posting.get('id')
            if not posting_id:
                continue
            seen.append(posting_id)

            location_name = _location_name(posting)
            description = _description_text(posting)
            comp = extract_compensation(description)

            Job.objects.update_or_create(
                company=company,
                external_id=str(posting_id),
                defaults=with_posted_at({
                    'source': Job.SOURCE_LEVER,
                    'title': posting.get('text', ''),
                    'location': location_name,
                    'location_matches_company': _location_matches(company, location_name),
                    'url': posting.get('hostedUrl', ''),
                    'content': description,
                    'compensation_type': comp['type'],
                    'pay_min': comp['pay_min'],
                    'pay_max': comp['pay_max'],
                    'pay_currency': comp['currency'],
                    'pay_period': comp['period'],
                    'pay_raw': comp['raw'],
                    'work_mode': _work_mode(posting, location_name),
                    'closed_at': None,
                }, parse_posted_at(posting.get('createdAt'))),
            )
        close_missing_jobs(company, Job.SOURCE_LEVER, seen)
