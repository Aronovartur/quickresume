from django.core.management.base import BaseCommand, CommandError
from resume.models import SectionGenerationRequest
from resume.services.section_generation import run_section_request


class Command(BaseCommand):
    help = 'Internal worker for a single section suggestion; never automatically repeats model calls.'

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        request = SectionGenerationRequest.objects.select_related('revision__tailored_resume', 'worker').get(worker_id=options['job_run_id'])
        if request.worker.triggered_by_id != request.revision.tailored_resume.owner_id:
            raise CommandError('Worker owner does not match the suggestion owner.')
        try:
            run_section_request(request.pk)
        except Exception as exc:
            SectionGenerationRequest.objects.filter(pk=request.pk).update(error=str(exc))
            raise CommandError(str(exc)) from exc
