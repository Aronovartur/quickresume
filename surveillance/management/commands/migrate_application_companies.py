from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from surveillance.services.application_company_migration import (
    MigrationConfigError, migrate_application_companies,
)


class Command(BaseCommand):
    help = (
        'Adds every company a user\'s applications name but the Company list lacks, enriching '
        'each with that user\'s OpenRouter key and search model (website, careers URL, ATS, '
        'description). Uncapped twin of the "Migrate from Applications" button. Idempotent.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--user', required=True, help='Username whose applications to migrate.')
        parser.add_argument('--limit', type=int, default=None, help='Stop after N companies.')

    def handle(self, *args, **options):
        try:
            user = get_user_model().objects.get(username=options['user'])
        except get_user_model().DoesNotExist:
            raise CommandError(f'No user named {options["user"]!r}')

        def echo(message, level='info'):
            style = {'warning': self.style.WARNING}.get(level)
            self.stdout.write(style(message) if style else message)

        try:
            result = migrate_application_companies(user, limit=options['limit'], echo=echo)
        except MigrationConfigError as exc:
            raise CommandError(str(exc))
        self.stdout.write(self.style.SUCCESS(
            f'Done. {result["created"]} created, {result["enriched"]} enriched, {result["failed"]} failed.'
        ))
