import logging

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from surveillance.models import CronJobRun
from surveillance.services.job_runner import (
    AVAILABLE_COMMANDS, start_next_queued_batch, start_next_queued_govjobs, start_next_queued_remotejobs,
)
from workers.services.lifecycle import worker_lease, assert_worker_active, mark_interrupted_items

logger = logging.getLogger('surveillance')

# discover_companies_from_prompt, batch_generate_resumes, process_resume_queue,
# process_analysis_queue, process_interview_queue, sync_gmail, and export_user_data are deliberately
# excluded from AVAILABLE_COMMANDS (they're not offered on the generic Cron
# Jobs dropdown — see job_runner.py's launch_company_discovery /
# launch_batch_resume_generation / launch_resume_queue_worker /
# launch_analysis_queue_worker / launch_gmail_sync / launch_data_export
# docstrings) but their launch_* functions still spawn them through this
# same runner, so they have to be allowed here explicitly.
_VALID_TARGET_COMMANDS = sorted(
    {name for name, _label, _help in AVAILABLE_COMMANDS}
    | {
        'discover_companies_from_prompt', 'batch_generate_resumes',
        'process_resume_queue', 'process_analysis_queue', 'process_interview_queue', 'sync_gmail',
        'export_user_data', 'generate_section_suggestion', 'scrape_company', 'run_govjobs_steps',
        'run_remotejobs_steps', 'run_factbase_generation',
    }
)


class Command(BaseCommand):
    """
    Internal wrapper, not meant to be run by hand — the Cron Jobs page
    (surveillance/services/job_runner.py:launch_job) spawns this as the
    actual OS subprocess. It runs the real target command via
    call_command() and is the single place that decides the CronJobRun's
    final status, so individual pipeline commands don't need their own
    completion-tracking logic.
    """

    help = 'Runs a whitelisted surveillance management command and records its outcome on a CronJobRun row.'

    def add_arguments(self, parser):
        parser.add_argument('target_command', choices=_VALID_TARGET_COMMANDS)
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        target_command = options['target_command']
        job_run_id = options['job_run_id']

        try:
            job_run = CronJobRun.objects.get(id=job_run_id)
        except CronJobRun.DoesNotExist:
            raise CommandError(f'No CronJobRun with id={job_run_id}')

        try:
            self._run(target_command, job_run_id)
        finally:
            # Hand the slot to this user's next waiting generation request.
            if target_command == 'batch_generate_resumes' and job_run.triggered_by_id:
                try:
                    start_next_queued_batch(job_run.triggered_by)
                except Exception:
                    logger.exception('Could not start the next queued generation request')
            if target_command == 'run_govjobs_steps':
                try:
                    start_next_queued_govjobs()
                except Exception:
                    logger.exception('Could not start the next queued Government JDs run')
            if target_command == 'run_remotejobs_steps':
                try:
                    start_next_queued_remotejobs()
                except Exception:
                    logger.exception('Could not start the next queued Remote Jobs run')

    def _run(self, target_command, job_run_id):
        with worker_lease(job_run_id, target_command) as token:
            try:
                call_command(target_command, job_run_id=job_run_id)
                assert_worker_active()
            except Exception as exc:
                logger.error('run_cron_job: %s (run %s) failed: %s', target_command, job_run_id, exc)
                CronJobRun.objects.filter(pk=job_run_id, status='running', worker_token=token).update(
                    status='failed', error_message=str(exc)[:4000], finished_at=timezone.now(),
                )
                mark_interrupted_items(job_run_id)
                raise
            else:
                CronJobRun.objects.filter(pk=job_run_id, status='running', worker_token=token).update(
                    status='succeeded', finished_at=timezone.now(),
                )
