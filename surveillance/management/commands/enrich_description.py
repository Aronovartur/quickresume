import os

from django.core.management.base import BaseCommand, CommandError

from surveillance.models import Company
from surveillance.services.perplexity import fetch_company_description
from surveillance.services.retry import TransientAPIError


class Command(BaseCommand):
    help = (
        'Fetch a short, factual description for one company via Perplexity and save it '
        'to Company.description. Manually triggered only — never called by '
        'enrich_companies_via_brave or sync_greenhouse_jobs, and never touches '
        'enrichment_status, enrichment_attempts, or any scrape-tracking field. '
        'enrich_companies_via_brave also fills in description as part of its normal run, '
        'so this is mainly for topping up one company on demand.'
    )

    def add_arguments(self, parser):
        parser.add_argument('company', help='Company id (numeric) or exact name to look up.')

    def handle(self, *args, **options):
        company = self._resolve_company(options['company'])

        # Bare admin CLI, run by hand with no per-user context — reads the
        # operator's own env-configured key explicitly rather than relying
        # on any implicit fallback (there is none: fetch_company_description
        # resolves a specific user's own key or nothing).
        try:
            description, citations = fetch_company_description(
                company.name, company.website_url, api_key=os.environ.get('PERPLEXITY_API_KEY', ''),
            )
        except TransientAPIError as exc:
            raise CommandError(f'Perplexity request failed after retries: {exc}')
        except RuntimeError as exc:
            raise CommandError(str(exc))

        if citations:
            description = description.rstrip() + '\n\nSources: ' + ', '.join(citations)

        company.description = description
        company.save(update_fields=['description'])
        self.stdout.write(self.style.SUCCESS(f'{company.name}: description updated'))

    def _resolve_company(self, identifier):
        if identifier.isdigit():
            try:
                return Company.objects.get(pk=int(identifier))
            except Company.DoesNotExist:
                raise CommandError(f'No company with id={identifier}')
        try:
            return Company.objects.get(name__iexact=identifier)
        except Company.DoesNotExist:
            raise CommandError(f'No company found matching "{identifier}"')
        except Company.MultipleObjectsReturned:
            raise CommandError(f'Multiple companies match "{identifier}"; use the numeric id instead.')
