import argparse

from django.core.management.base import BaseCommand, CommandError

from surveillance.models import CronJobRun
from surveillance.services.custom_scraper import ScrapeError, run_custom_scrape
from surveillance.services.company_intake import resolve_native_ats

from .sync_ashby_jobs import Command as AshbyCommand
from .sync_bamboohr_jobs import Command as BambooHRCommand
from .sync_greenhouse_jobs import Command as GreenhouseCommand
from .sync_lever_jobs import Command as LeverCommand
from .sync_rippling_jobs import Command as RipplingCommand
from .sync_smartrecruiters_jobs import Command as SmartRecruitersCommand
from .sync_workday_jobs import Command as WorkdayCommand

_NATIVE_COMMANDS = {
    'Greenhouse': GreenhouseCommand,
    'Lever': LeverCommand,
    'Ashby': AshbyCommand,
    'Workday': WorkdayCommand,
    'BambooHR': BambooHRCommand,
    'SmartRecruiters': SmartRecruitersCommand,
    'Rippling': RipplingCommand,
}


class Command(BaseCommand):
    help = (
        'Scrape the one company named by the CronJobRun\'s target_company — natively when its '
        'careers_url yields an ATS token, otherwise with the custom AI scraper. Spawned by the '
        'app when a company\'s careers URL is changed; not meant to be run by hand.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        job_run = CronJobRun.objects.select_related('target_company').filter(id=options['job_run_id']).first()
        company = job_run.target_company if job_run else None
        if company is None:
            raise CommandError('This run has no target company.')
        if not company.careers_url:
            raise CommandError(f'{company.name} has no careers URL.')

        ats_type, token, _board = resolve_native_ats(company.careers_url, company.ats_type)
        native = _NATIVE_COMMANDS.get(ats_type) if token else None

        if native is not None:
            command = native(stdout=self.stdout, stderr=self.stderr)
            command.skip_descriptions = False
            command._process(company)
            return

        if not company.scrape_instructions:
            raise CommandError(f'{company.name} has no scrape instructions for the custom scraper.')
        try:
            jobs = run_custom_scrape(company, user=job_run.triggered_by)
        except ScrapeError as exc:
            raise CommandError(f'{company.name}: {exc}') from exc
        self.stdout.write(self.style.SUCCESS(f'{company.name}: {len(jobs)} jobs found'))
