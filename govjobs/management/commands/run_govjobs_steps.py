"""Run the steps of one queued Government JDs refresh. Internal: started by run_cron_job."""
import logging
from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from govjobs.models import GovJobsRunRequest
from govjobs.services import assessment, pipeline
from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter
from workers.services.lifecycle import WorkerInterrupted

logger = logging.getLogger('govjobs')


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
            run_request = GovJobsRunRequest.objects.select_related('owner').get(cron_job_run_id=job_run_id)
        except GovJobsRunRequest.DoesNotExist:
            raise CommandError(f'No Government JDs run is attached to job run {job_run_id}.')

        user = run_request.owner
        # Every call below is made with this user's own settings and keys. A job that was
        # started by anyone else is refused rather than run against the owner's account.
        job = CronJobRun.objects.get(pk=job_run_id)
        if job.triggered_by_id != run_request.owner_id:
            raise CommandError('This run was not started by the user who queued it; refusing to use their credentials.')
        steps = [pipeline.BY_KEY[key] for key in pipeline.ordered(run_request.steps)]
        progress = ProgressReporter(job_run_id, len(steps))
        results, failures = [], []

        for index, step in enumerate(steps):
            # Raises WorkerInterrupted once the run has been stopped: between steps is the
            # only safe place to stop, and the one place that makes "Stop worker" take effect.
            progress.update(index, step.label)
            if step.key == 'assess' and not assessment.get_model(user):
                results.append({'step': step.key, 'status': 'skipped', 'detail': 'No Govt Fit Scoring Model is set.'})
            else:
                out = StringIO()
                try:
                    call_command(step.command, *step.arguments(user), stdout=out, stderr=out)
                except WorkerInterrupted:
                    raise
                except Exception as exc:
                    logger.exception('run_govjobs_steps: %s failed', step.command)
                    results.append({'step': step.key, 'status': 'failed', 'detail': str(exc)[:300] or type(exc).__name__})
                    failures.append(f'{step.label}: {exc}')
                else:
                    results.append({'step': step.key, 'status': 'done', 'detail': _outcome(out.getvalue())})
            GovJobsRunRequest.objects.filter(pk=run_request.pk).update(results=results)

        progress.update(len(steps), 'Finished')
        if failures:
            # A failed step does not stop the later ones (a scrape that hit maintenance still
            # leaves postings worth scoring), but the run as a whole is reported as failed.
            raise CommandError('; '.join(failures)[:1000])
