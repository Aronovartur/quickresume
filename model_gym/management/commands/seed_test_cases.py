"""
Loads TestCase rows from a JSON file you supply.

This command intentionally does NOT ship fabricated job descriptions or
resume content — model_gym is evaluating truthfulness against real source
material, so fake fixtures would make every faithfulness score meaningless.
Supply your own real (job_description, source_material) pairs.
"is_government_job" is optional and defaults to false.

Expected file format — a JSON list of objects:
    [
      {
        "name": "Backend engineer at Acme",
        "job_description": "...",
        "source_material": "...",
        "is_government_job": false
      },
      ...
    ]

Usage:
    python manage.py seed_test_cases --file path/to/test_cases.json
"""
import json

from django.core.management.base import BaseCommand, CommandError

from model_gym.models import TestCase

REQUIRED_FIELDS = ('name', 'job_description', 'source_material')


class Command(BaseCommand):
    help = 'Loads TestCase rows from a JSON file of real (job_description, source_material) pairs you supply.'

    def add_arguments(self, parser):
        parser.add_argument('--file', type=str, required=False, help='Path to a JSON file (see this command\'s docstring for the format).')
        parser.add_argument('--skip-existing', action='store_true', help='Skip entries whose name already exists as a TestCase.')

    def handle(self, *args, **options):
        if not options['file']:
            self.stdout.write(self.__doc__)
            raise CommandError('--file is required. This command does not fabricate test data — point it at a JSON file of real JD/resume pairs (5-8 recommended).')

        with open(options['file'], encoding='utf-8') as f:
            entries = json.load(f)

        if not isinstance(entries, list):
            raise CommandError('JSON file must contain a list of test case objects.')

        created = 0
        for i, entry in enumerate(entries):
            missing = [f for f in REQUIRED_FIELDS if not entry.get(f)]
            if missing:
                raise CommandError(f'Entry {i} is missing required field(s): {missing}')

            if options['skip_existing'] and TestCase.objects.filter(name=entry['name']).exists():
                self.stdout.write(f'Skipping existing: {entry["name"]}')
                continue

            TestCase.objects.create(
                name=entry['name'],
                job_description=entry['job_description'],
                source_material=entry['source_material'],
                is_government_job=bool(entry.get('is_government_job', False)),
            )
            created += 1
            self.stdout.write(self.style.SUCCESS(f'Created: {entry["name"]}'))

        self.stdout.write(self.style.NOTICE(f'Done — {created} TestCase row(s) created.'))
