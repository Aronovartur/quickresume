from django.core.management.base import BaseCommand

from resume.models import Application

from ...models import AnalysisRun
from ...services.queue import queue_analysis_for_application


class Command(BaseCommand):
    help = (
        'Queues gap analysis for every already-rejected application that does not have one yet. '
        'Going forward, application_move_stage (resume/views.py) queues this automatically the '
        'moment an application is rejected (see analysis/services/queue.py:'
        'queue_analysis_for_application) - this command exists for applications that were '
        'already rejected before that hook existed. Idempotent: an application whose job '
        'description already has a completed, queued, or in-progress AnalysisRun is skipped, so '
        'it is safe to run more than once - a run that previously failed (e.g. no API key '
        'configured at the time) is retried.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be queued without actually queuing anything.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        rejected = Application.objects.filter(stage='rejected').select_related(
            'job_description', 'master_resume',
        )
        no_master_resume = 0
        already_covered_jd_ids = set(
            AnalysisRun.objects.exclude(status=AnalysisRun.STATUS_FAILED)
            .values_list('job_description_id', flat=True)
        )

        queued = 0
        skipped_already_analyzed = 0
        for application in rejected:
            if application.master_resume_id is None:
                no_master_resume += 1
                continue
            if application.job_description_id in already_covered_jd_ids:
                skipped_already_analyzed += 1
                continue

            if dry_run:
                self.stdout.write(f'Would queue: {application.job_description}')
            else:
                if queue_analysis_for_application(application) is None:
                    continue
            queued += 1

        verb = 'Would queue' if dry_run else 'Queued'
        self.stdout.write(self.style.SUCCESS(
            f'{verb} {queued} application(s). Skipped {skipped_already_analyzed} already '
            f'analyzed (or in progress), {no_master_resume} with no master resume assigned.'
        ))
