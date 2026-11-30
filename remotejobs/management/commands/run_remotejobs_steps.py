"""Run the steps of one queued Remote Jobs refresh. Internal: started by run_cron_job."""
import logging
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from remotejobs.models import RemoteJobsRunRequest
from remotejobs.services import pipeline
from surveillance.models import CronJobRun
from workers.services.lifecycle import WorkerInterrupted
from workers.services.runner import ProgressReporter

logger = logging.getLogger('remotejobs')


def _outcome(text):
    """The command's closing summary line (each prints one last), or '' when it printed nothing."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    return lines[-1][:300] if lines else ''


class Command(BaseCommand):
    help = (
        'Runs the steps chosen on the Background Work page, in pipeline order, recording each '
        "step's outcome. Not meant to be run by hand: it reads its request through the job run "
        'that run_cron_job created.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        job_run_id = options['job_run_id']
        try:
            run_request = RemoteJobsRunRequest.objects.select_related('owner').get(cron_job_run_id=job_run_id)
        except RemoteJobsRunRequest.DoesNotExist:
            raise CommandError(f'No Remote Jobs run is attached to job run {job_run_id}.')

        user = run_request.owner
        # Every call below uses this user's own settings and keys; a job started by anyone
        # else is refused rather than run against the owner's account.
        job = CronJobRun.objects.get(pk=job_run_id)
        if job.triggered_by_id != run_request.owner_id:
            raise CommandError('This run was not started by the user who queued it; refusing to use their credentials.')
        steps = [pipeline.BY_KEY[key] for key in pipeline.ordered(run_request.steps)]
        progress = ProgressReporter(job_run_id, len(steps))
        results, failures = [], []

        for index, step in enumerate(steps):
            # Raises WorkerInterrupted once the run has been stopped: between steps is the
            # only safe place to stop.
            progress.update(index, step.label)
            reason = pipeline.unavailable_reason(step, user)
            if reason:
                results.append({'step': step.key, 'status': 'skipped', 'detail': reason})
            else:
                out = StringIO()
                try:
                    call_command(step.command, *step.arguments(user), stdout=out, stderr=out)
                except WorkerInterrupted:
                    raise
                except Exception as exc:
                    logger.exception('run_remotejobs_steps: %s failed', step.command)
                    results.append({'step': step.key, 'status': 'failed', 'detail': str(exc)[:300] or type(exc).__name__})
                    failures.append(f'{step.label}: {exc}')
                else:
                    results.append({'step': step.key, 'status': 'done', 'detail': _outcome(out.getvalue())})
            RemoteJobsRunRequest.objects.filter(pk=run_request.pk).update(results=results)

        progress.update(len(steps), 'Finished')
        if failures:
            raise CommandError('; '.join(failures)[:1000])
