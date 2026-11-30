import logging

from django.core.management.base import BaseCommand, CommandError
from django.db.models import F

from resume.models import AppSettings, Application
from resume.services.generation import generate_tailored_resume_for_jd
from resume.services.openrouter import OpenRouterService
from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter
from workers.services.queue_policy import oldest_first
from workers.services.lifecycle import assert_worker_active, resume_item

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — '
        'surveillance/services/job_runner.py:launch_resume_queue_worker spawns this as the '
        'actual OS subprocess whenever an application gets a master resume assigned (see '
        'resume/services/queue.py:set_application_master_resume). Drains Application rows '
        "with generation_status='queued' in oldest-first order, one at a time, "
        "generating each one's tailored resume, until none are left — then exits. A later "
        'assignment spawns a fresh worker rather than this one waiting around idle.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        job_run_id = options['job_run_id']
        try:
            CronJobRun.objects.get(id=job_run_id)
        except CronJobRun.DoesNotExist:
            raise CommandError(f'No CronJobRun with id={job_run_id}')

        progress = ProgressReporter(job_run_id, total=None)
        processed = 0

        while True:
            assert_worker_active(job_run_id)
            candidate = (
                oldest_first(Application.objects.filter(generation_status='queued'))
                .first()
            )
            if candidate is None:
                break

            # Atomic claim: an UPDATE ... WHERE generation_status='queued'
            # only succeeds for whichever process gets there first, so two
            # workers racing to spawn (see launch_resume_queue_worker) can't
            # both generate the same item.
            claimed = Application.objects.filter(
                pk=candidate.pk, generation_status='queued',
            ).update(generation_status='generating', generation_worker_id=job_run_id,
                     generation_attempts=F('generation_attempts') + 1)
            if not claimed:
                continue

            application = Application.objects.select_related(
                'job_description', 'master_resume',
            ).get(pk=candidate.pk)
            with resume_item(application.pk, job_run_id):
                self._process(application)
            processed += 1
            progress.update(processed, label=str(application.job_description))

    def _process(self, application):
        jd = application.job_description
        master_resume = application.master_resume
        owner = application.owner

        if master_resume is None:
            self._fail(application, 'Master resume was cleared before generation started.')
            return

        model_id = (
            AppSettings.get('batch_model', '', user=owner).strip()
            or AppSettings.get('default_model', '', user=owner).strip()
        )
        if not model_id:
            self._fail(application, 'No Batch Model or Primary Model configured in Settings.')
            return

        try:
            service = OpenRouterService(owner)
            generate_tailored_resume_for_jd(
                owner, master_resume, jd, model_id, service=service,
                notes='Queued automatically when the master resume was assigned.',
            )
        except Exception as exc:
            logger.exception(
                'Auto-generation failed for application %s (jd %s)', application.pk, jd.pk,
            )
            self._fail(application, str(exc)[:2000])
        else:
            Application.objects.filter(pk=application.pk, generation_status='generating',
                                       generation_worker_id=application.generation_worker_id).update(
                generation_status='', generation_error='',
            )

    def _fail(self, application, message):
        Application.objects.filter(pk=application.pk, generation_status='generating',
                                   generation_worker_id=application.generation_worker_id).update(
            generation_status='failed', generation_error=message,
        )
