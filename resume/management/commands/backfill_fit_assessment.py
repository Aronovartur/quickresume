from django.core.management.base import BaseCommand

from ...services.generation import backfill_fit_assessments


class Command(BaseCommand):
    help = (
        'Runs the LLM fit assessment (Strong/Moderate/Weak + critical gap) for job '
        'descriptions that do not have one yet, scoped by default to applications still in '
        'the "saved" stage. Going forward this runs automatically when a job description is '
        'created, but only for owners who have opted in from Settings (see resume/views.py and '
        'resume/services/generation.py:run_fit_assessment). This command is a deliberate, '
        'explicit action instead, so it runs for any owner who has a default master resume '
        'set, regardless of that Settings opt-in - it backfills job descriptions that predate '
        'the feature, or whose owner has not (or not yet) opted in to the on-add behavior. '
        'Idempotent: a job description that already has a fit assessment is skipped, so it is '
        'safe to run more than once. Runs across every owner - see the "Backfill My Saved Job '
        'Descriptions" button on the Settings page for a single-user equivalent.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--stage', default='saved',
            help="Only back-fill applications in this stage (default: 'saved'). Pass an empty "
                 "string to back-fill regardless of stage.",
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be assessed without actually running anything.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        result = backfill_fit_assessments(stage=options['stage'], dry_run=dry_run)

        for jd in result['would_assess']:
            self.stdout.write(f'Would assess: {jd}')

        verb = 'Would assess' if dry_run else 'Assessed'
        self.stdout.write(self.style.SUCCESS(
            f"{verb} {result['assessed']} job description(s). Skipped "
            f"{result['no_default_resume']} with no default master resume set, "
            f"{result['failed']} failed."
        ))
