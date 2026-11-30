import argparse
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from surveillance.models import Company, Job
from surveillance.services.ats_detect import extract_rippling_org
from surveillance.services.comp_extract import classify_work_mode, extract_compensation
from surveillance.services.enrichment import transition_status
from surveillance.services.html_text import html_to_text
from workers.services.runner import ProgressReporter
from surveillance.services.job_lifecycle import close_missing_jobs, parse_posted_at, with_posted_at
from surveillance.services.retry import TransientAPIError
from surveillance.services.rippling import (
    RipplingBoardInvalid, fetch_rippling_job_detail, fetch_rippling_jobs,
)

logger = logging.getLogger('surveillance')

ZERO_SCRAPE_FLAG_THRESHOLD = 2

_CURRENCY_SYMBOLS = {'USD': '$', 'CAD': '$', 'AUD': '$', 'NZD': '$', 'EUR': '€', 'GBP': '£'}
_FREQUENCIES = {'YEAR': 'per year', 'MONTH': 'per month', 'WEEK': 'per week', 'HOUR': 'per hour'}


def _location_matches(company, location_name):
    """Tag a job against the company's target city/province by substring match."""
    if not location_name:
        return False
    location_lower = location_name.lower()
    city_match = bool(company.city) and company.city.lower() in location_lower
    province_match = bool(company.province) and company.province.lower() in location_lower
    return city_match or province_match


def _location_name(posting, detail):
    labels = [str(loc).strip() for loc in (detail.get('workLocations') or []) if str(loc).strip()]
    if labels:
        return ' / '.join(labels)
    return str((posting.get('workLocation') or {}).get('label') or '').strip()


def _description_text(detail):
    description = detail.get('description') or {}
    if isinstance(description, str):
        description = {'role': description}
    parts = [html_to_text(description.get('role') or '')]
    for block in detail.get('payRangeDetails') or []:
        start, end = block.get('rangeStart'), block.get('rangeEnd')
        if start is None or end is None:
            continue
        currency = str(block.get('currency') or '').upper()
        symbol = _CURRENCY_SYMBOLS.get(currency, '')
        prefix = '' if symbol else f'{currency} '
        period = _FREQUENCIES.get(str(block.get('frequency') or '').upper(), '')
        parts.append(f'Compensation: {prefix}{symbol}{start:,.0f} - {prefix}{symbol}{end:,.0f} {period}'.strip())
    return '\n\n'.join(part for part in parts if part)


class Command(BaseCommand):
    help = (
        'Scrape jobs from Rippling for every company with ats_type=Rippling and a confirmed '
        'board slug (enrichment_status=enriched). Fetches each posting\'s full description via '
        'one extra request per job — pass --skip-descriptions for a faster pass that leaves '
        'stored descriptions and compensation untouched. Each invocation processes the current '
        'queryset once and exits.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--skip-descriptions', action='store_true',
            help='Skip the per-job description fetch (faster, but new jobs get no description or compensation).',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        self.skip_descriptions = options['skip_descriptions']
        companies = list(Company.objects.filter(enrichment_status=Company.STATUS_ENRICHED, ats_type='Rippling'))
        total = len(companies)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'Scraping {total} companies...')

        for i, company in enumerate(companies, start=1):
            self._process(company)
            reporter.update(i, company.name)

    def _process(self, company):
        slug = extract_rippling_org(company.careers_url)
        if not slug:
            logger.error('Company %s (%s): could not derive a Rippling board slug from careers_url', company.id, company.name)
            self.stdout.write(self.style.WARNING(f'{company.name}: no Rippling board slug in careers_url, skipped'))
            return

        try:
            jobs = fetch_rippling_jobs(slug)
        except RipplingBoardInvalid:
            transition_status(
                company, Company.STATUS_FLAGGED,
                reason=f'Rippling board "{slug}" returned 404',
                extra_fields=[],
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: board no longer valid, flagged'))
            return
        except TransientAPIError as exc:
            logger.error(
                'Company %s (%s): scrape skipped after transient failure: %s',
                company.id, company.name, exc,
            )
            self.stdout.write(self.style.WARNING(f'{company.name}: transient failure, skipped'))
            return

        if jobs:
            self._handle_jobs(company, slug, jobs)
        else:
            self._handle_empty(company)

    def _handle_jobs(self, company, slug, jobs):
        company.last_job_count = len(jobs)
        company.last_scraped_at = timezone.now()
        company.consecutive_zero_scrapes = 0
        company.save(update_fields=['last_job_count', 'last_scraped_at', 'consecutive_zero_scrapes'])

        self._upsert_jobs(company, slug, jobs)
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

    def _upsert_jobs(self, company, slug, jobs):
        skip = getattr(self, 'skip_descriptions', False)
        seen = []
        for posting in jobs:
            posting_id = posting.get('uuid')
            if not posting_id:
                continue
            seen.append(posting_id)
            detail = {}

            if not skip:
                try:
                    detail = fetch_rippling_job_detail(slug, posting_id)
                except (TransientAPIError, RipplingBoardInvalid) as exc:
                    logger.warning(
                        'Company %s (%s): description fetch failed for job %s: %s',
                        company.id, company.name, posting_id, exc,
                    )

            location_name = _location_name(posting, detail)
            defaults = {
                'source': Job.SOURCE_RIPPLING,
                'title': str(posting.get('name') or '').strip(),
                'location': location_name,
                'location_matches_company': _location_matches(company, location_name),
                'url': posting.get('url') or '',
                'work_mode': classify_work_mode(location_name),
                'closed_at': None,
            }

            if detail:
                description = _description_text(detail)
                comp = extract_compensation(description)
                defaults.update({
                    'content': description,
                    'compensation_type': comp['type'],
                    'pay_min': comp['pay_min'],
                    'pay_max': comp['pay_max'],
                    'pay_currency': comp['currency'],
                    'pay_period': comp['period'],
                    'pay_raw': comp['raw'],
                })

            Job.objects.update_or_create(
                company=company,
                external_id=str(posting_id),
                defaults=with_posted_at(defaults, parse_posted_at(detail.get('createdOn'))),
            )
        close_missing_jobs(company, Job.SOURCE_RIPPLING, seen)
