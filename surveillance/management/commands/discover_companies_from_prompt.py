import argparse

from django.core.management.base import BaseCommand, CommandError

from surveillance.models import CompanyDiscoveryRequest, CronJobRun
from surveillance.services.company_discovery_prompt import CompanyDiscoveryError, run_discovery_pipeline


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — the "Discover via AI" page '
        '(surveillance/services/job_runner.py:launch_company_discovery) spawns this as the '
        'actual OS subprocess. Fetches the CompanyDiscoveryRequest attached to the given '
        'CronJobRun and runs it through company_discovery_prompt.run_discovery_pipeline() — '
        'see that function for the full algorithm (query generation, search, amalgamation, '
        'DeepSeek matching, company creation); this file is just argument parsing and DB lookup. '
        'Reads the request via job_run.discovery_request, not a CLI argument, so it fits the '
        'same run_cron_job.py invocation as every other pipeline command.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        job_run_id = options['job_run_id']
        if job_run_id is None:
            raise CommandError('This command must be triggered from the "Discover via AI" page, not run by hand.')

        try:
            job_run = CronJobRun.objects.get(id=job_run_id)
        except CronJobRun.DoesNotExist:
            raise CommandError(f'No CronJobRun with id={job_run_id}')

        try:
            request_obj = job_run.discovery_request
        except CompanyDiscoveryRequest.DoesNotExist:
            raise CommandError(f'CronJobRun {job_run_id} has no attached CompanyDiscoveryRequest.')

        def echo(message, level='info'):
            style = {'warning': self.style.WARNING, 'success': self.style.SUCCESS}.get(level)
            self.stdout.write(style(message) if style else message)

        try:
            run_discovery_pipeline(request_obj, job_run_id=job_run_id, user=job_run.triggered_by, echo=echo)
        except CompanyDiscoveryError as exc:
            raise CommandError(str(exc))
