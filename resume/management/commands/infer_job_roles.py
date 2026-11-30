from django.core.management.base import BaseCommand

from ...models import JobDescription
from ...services.generation import infer_job_role


class Command(BaseCommand):
    help = (
        'Infers a normalized role/title family for every job description that does not have '
        'one yet. Going forward, this runs automatically when a job description is created, '
        'edited, or pushed via the browser extension (see resume/views.py and '
        'resume/services/generation.py:infer_job_role) - this command exists to backfill job '
        'descriptions that predate that hook, or that were skipped because no utility model '
        'was configured for their owner at the time. Idempotent: a job description that already '
        'has an inferred_role is skipped, so it is safe to run more than once. Requires each '
        "owner to have a utility model set in Settings; job descriptions whose owner hasn't are "
        'left blank and counted separately, same as infer_job_role() itself.'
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
            inferred_role='',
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

            role = infer_job_role(jd)
            jd.refresh_from_db(fields=['inferred_role'])
            if role is None and not jd.inferred_role:
                # infer_job_role() returns None for both "no utility model
                # configured" and "the LLM call failed" - distinguish them
                # here by re-checking the setting rather than complicate its
                # return value for a case only this bulk report cares about.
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
