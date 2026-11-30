"""Add companies found on Remotive to the Companies list, reading ATS identity from posting links. Free."""
import logging

from django.core.management.base import BaseCommand

from remotejobs.services import companies

logger = logging.getLogger('remotejobs')


class Command(BaseCommand):
    help = (
        'For every company with an open Remotive posting: add it to surveillance Companies if it is '
        'not tracked yet (matched by normalised name, so legal-suffix variants do not duplicate), and '
        'promote it when one of its postings links to an ATS board we can scrape natively. Free: no '
        'network and no model or search call. The paid lookup for website/careers/description is '
        'enrich_remote_companies.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Report what would be added, but write nothing.')

    def handle(self, *args, **options):
        if options['dry_run']:
            from surveillance.models import Company
            keys = companies.remote_company_keys()
            known = set(Company.objects.filter(name_key__in=keys).values_list('name_key', flat=True))
            self.stdout.write(f'Would add {len(keys - known)} of {len(keys)} Remotive companies.')
            return
        stats = companies.sync_companies()
        for name in stats.created_names[:20]:
            self.stdout.write(f'  new: {name}')
        logger.info(stats.summary())
        self.stdout.write(self.style.SUCCESS(stats.summary()))
