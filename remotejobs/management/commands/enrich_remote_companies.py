"""Run the Brave Answers company lookup on companies that came from Remotive. Spends the account's Brave credits."""
import logging

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from remotejobs.services import companies
from surveillance.services.company_brave_lookup import DEFAULT_MODEL, run_bulk_enrichment
from surveillance.services.keys import get_brave_search_api_key

logger = logging.getLogger('remotejobs')

DEFAULT_LIMIT = 25


class Command(BaseCommand):
    help = (
        'Ask Brave Answers (the account\'s own Brave key) for website, careers page, ATS and description '
        'of companies that have an open Remotive posting and are still pending/flagged and unlocked. '
        'Costs credits, so it is never scheduled and each run is capped by --limit. Run '
        'sync_remote_companies first: it adds the companies and takes the free ATS matches.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--username', help='Account whose Brave key to use (default: the only account).')
        parser.add_argument('--limit', type=int, default=DEFAULT_LIMIT,
                            help=f'Most companies to look up in one run (default {DEFAULT_LIMIT}).')
        parser.add_argument('--model', default=DEFAULT_MODEL, help=f'Brave Answers model id (default {DEFAULT_MODEL!r}).')
        parser.add_argument('--dry-run', action='store_true', help='List the companies that would be looked up.')

    def handle(self, *args, **options):
        if options['limit'] < 1:
            raise CommandError('--limit must be at least 1.')
        User = get_user_model()
        if options['username']:
            user = User.objects.filter(username=options['username']).first()
            if user is None:
                raise CommandError(f'No user named "{options["username"]}".')
        else:
            users = list(User.objects.all()[:2])
            if len(users) != 1:
                raise CommandError('Pass --username: there is not exactly one account.')
            user = users[0]

        chosen = list(companies.enrichment_candidates(limit=options['limit']))
        self.stdout.write(f'{len(chosen)} Remotive compan{"y" if len(chosen) == 1 else "ies"} to look up.')
        if options['dry_run']:
            for company in chosen:
                self.stdout.write(f'  would look up: {company.name}')
            return
        if not get_brave_search_api_key(user):
            raise CommandError('No Brave Search API key configured on your Settings page.')
        if not chosen:
            return

        def echo(message, level='info'):
            style = {'warning': self.style.WARNING, 'success': self.style.SUCCESS}.get(level)
            self.stdout.write(style(message) if style else message)

        result = run_bulk_enrichment(chosen, model_id=options['model'], user=user, echo=echo)
        logger.info('enrich_remote_companies: %s', result)
        self.stdout.write(self.style.SUCCESS(
            f"remotive company lookup: {result['processed']} attempted, {result['enriched']} enriched, "
            f"{result['no_data']} no data, {result['failed']} failed"
        ))
