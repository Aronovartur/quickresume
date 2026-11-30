from django.core.management.base import BaseCommand

from ...models import JobDescription, MasterResume
from ...services.generation import run_fit_analysis


class Command(BaseCommand):
    help = (
        'Runs fit analysis for every job description that does not have one yet. '
        'Going forward, this runs automatically when a job description is created '
        '(see resume/views.py and resume/services/generation.py:run_fit_analysis) - this '
        'command exists to backfill job descriptions that predate that hook, or whose owner '
        'set a default master resume only after adding them. Deterministic and synchronous '
        '(no LLM call), so safe to run inline. Idempotent: a job description that already has '
        'a fit analysis is skipped, so it is safe to run more than once.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be analyzed without actually running anything.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        job_descriptions = JobDescription.objects.filter(
            fit_analyses__isnull=True,
        ).select_related('owner')

        default_master_resumes = {
            mr.owner_id: mr
            for mr in MasterResume.objects.filter(is_default=True)
        }

        analyzed = 0
        failed = 0
        no_default_resume = 0
        for jd in job_descriptions:
            master_resume = default_master_resumes.get(jd.owner_id)
            if master_resume is None:
                no_default_resume += 1
                continue

            if dry_run:
                self.stdout.write(f'Would analyze: {jd}')
                analyzed += 1
                continue

            report = run_fit_analysis(jd, master_resume=master_resume)
            if report is None:
                failed += 1
            else:
                analyzed += 1

        verb = 'Would analyze' if dry_run else 'Analyzed'
        self.stdout.write(self.style.SUCCESS(
            f'{verb} {analyzed} job description(s). Skipped {no_default_resume} with no default '
            f'master resume set, {failed} failed.'
        ))
