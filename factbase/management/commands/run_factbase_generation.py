from django.core.management.base import BaseCommand, CommandError

from factbase.models import FactGenerationRun
from factbase.services.pipeline import run_stage


class Command(BaseCommand):
    help = 'Internal worker for one stage of a new-method (fact base) resume run; never repeats a model call.'

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        run = FactGenerationRun.objects.select_related('worker').get(worker_id=options['job_run_id'])
        if run.worker.triggered_by_id != run.owner_id:
            raise CommandError('Worker owner does not match the run owner.')
        try:
            run_stage(run.pk)
        except Exception as exc:
            FactGenerationRun.objects.filter(pk=run.pk).update(status='failed', error=str(exc)[:2000])
            raise CommandError(str(exc)) from exc
