from django.core.management.base import BaseCommand

from ...models import JobDescription
from ...services.generation import infer_job_category


class Command(BaseCommand):
    help = (
        'Classifies every job description that does not have a category yet into one of '
        'JobDescription.category\'s fixed choices (csm, implementation, consulting, etc). Going '
        'forward, this runs automatically when a job description is created, edited, or pushed '
        'via the browser extension (see resume/views.py and '
        'resume/services/generation.py:infer_job_category) - this command exists to backfill job '
        'descriptions that predate that hook, or that were skipped because no utility model was '
        'configured for their owner at the time. Idempotent: a job description that already has '
        "a category is skipped, so it is safe to run more than once. Requires each owner to have "
        'a utility model set in Settings; job descriptions whose owner hasn\'t are left blank and '
        'counted separately, same as infer_job_category() itself.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be classified without actually calling the LLM.',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Classify at most this many job descriptions (oldest-missing first).',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        limit = options['limit']

        job_descriptions = JobDescription.objects.filter(
            category='',
        ).select_related('owner').order_by('created_at')
        if limit:
            job_descriptions = job_descriptions[:limit]

        classified = 0
        skipped_no_utility_model = 0
        failed = 0
        for jd in job_descriptions:
            if dry_run:
                self.stdout.write(f'Would classify: {jd}')
                classified += 1
                continue

            category = infer_job_category(jd)
            jd.refresh_from_db(fields=['category'])
            if category is None and not jd.category:
                # infer_job_category() returns None for both "no utility
                # model configured" and "the LLM call failed" - distinguish
                # them here by re-checking the setting rather than
                # complicate its return value for a case only this bulk
                # report cares about.
                from ...models import AppSettings
                if not AppSettings.get('utility_model', '', user=jd.owner).strip():
                    skipped_no_utility_model += 1
                else:
                    failed += 1
            else:
                classified += 1

        verb = 'Would classify' if dry_run else 'Classified'
        self.stdout.write(self.style.SUCCESS(
            f'{verb} {classified} job description(s). Skipped {skipped_no_utility_model} with no '
            f'utility model configured, {failed} failed.'
        ))
