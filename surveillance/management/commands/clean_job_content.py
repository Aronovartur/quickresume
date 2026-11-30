from django.core.management.base import BaseCommand

from surveillance.models import Job
from surveillance.services.html_text import html_to_text


class Command(BaseCommand):
    help = (
        'Re-run the HTML-to-markdown cleanup over already-scraped job descriptions '
        '(e.g. Greenhouse postings stored with literal HTML tags). Safe to re-run.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report what would change without saving.')

    def handle(self, *args, **options):
        changed = saved_chars = 0
        for job in Job.objects.exclude(content='').iterator():
            cleaned = html_to_text(job.content)
            if cleaned == job.content:
                continue
            changed += 1
            saved_chars += len(job.content) - len(cleaned)
            if not options['dry_run']:
                Job.objects.filter(pk=job.pk).update(content=cleaned)
        verb = 'Would clean' if options['dry_run'] else 'Cleaned'
        self.stdout.write(f'{verb} {changed} job description(s); {saved_chars:,} characters removed.')
