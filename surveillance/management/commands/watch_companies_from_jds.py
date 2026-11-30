import argparse

from django.core.management.base import BaseCommand

from surveillance.services.company_intake import record_company_from_job_description
from workers.services.runner import ProgressReporter


class Command(BaseCommand):
    help = (
        'Sweeps every saved job description and makes sure the company it names is on the '
        'watch list, reading the ATS token straight out of the JD\'s URL where there is one. '
        'New job descriptions do this on save; this command exists for the ones saved before '
        'that hook existed, and as a safety net if a save-time write was ever lost. Idempotent '
        '— a company already on the list is matched, not duplicated — so it is safe to run on '
        'a schedule or by hand as often as you like.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after N job descriptions — for a quick dry run.',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        from resume.models import JobDescription

        job_descriptions = JobDescription.objects.exclude(company='').order_by('pk')
        if options['limit'] is not None:
            job_descriptions = job_descriptions[:options['limit']]

        job_descriptions = list(job_descriptions)
        total = len(job_descriptions)
        reporter = ProgressReporter(options['job_run_id'], total)
        self.stdout.write(f'{total} job description(s) naming a company...')

        created = 0
        matched = 0
        enriched = 0
        for i, jd in enumerate(job_descriptions, start=1):
            company, was_created = record_company_from_job_description(jd.company, job_url=jd.url)
            if company is None:
                reporter.update(i, jd.company)
                continue

            if was_created:
                created += 1
                self.stdout.write(f'[{i}/{total}] created {company.name}')
            else:
                matched += 1
            if company.enrichment_status == company.STATUS_ENRICHED:
                enriched += 1
            reporter.update(i, company.name)

        self.stdout.write(self.style.SUCCESS(
            f'Done. {created} companies created, {matched} already on the list; '
            f'{enriched} of the {created + matched} are enriched and ready to scrape.'
        ))
