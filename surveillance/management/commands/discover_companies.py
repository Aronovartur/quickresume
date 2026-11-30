import argparse
import json
import logging
import time
from collections import Counter
from datetime import datetime, timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError

from surveillance.services.brave_search import brave_search
from surveillance.services.company_discovery import (
    EXCLUDED_DOMAINS,
    discover_company_from_result,
    load_dedup_state,
)
from workers.services.runner import ProgressReporter
from workers.services.runner import require_triggering_user
from surveillance.services.keys import get_brave_search_api_key
from surveillance.services.retry import TransientAPIError

logger = logging.getLogger('surveillance')

# Greater Toronto Area municipalities — broad enough to surface local
# company listings without being so granular the query yields nothing.
GTA_CITIES = [
    'Toronto', 'Mississauga', 'Brampton', 'Markham', 'Vaughan',
    'Richmond Hill', 'Oakville', 'Burlington', 'Oshawa', 'Whitby',
    'Ajax', 'Pickering', 'Milton', 'Newmarket', 'Aurora',
    'Caledon', 'Halton Hills', 'Georgina', 'Whitchurch-Stouffville',
    'East Gwillimbury', 'Uxbridge', 'King City', 'Bradford West Gwillimbury',
    'Innisfil', 'Barrie',
]

# Top SaaS / software industry keywords — horizontal categories (CRM, ERP, ...)
# plus vertical software (proptech, healthtech, ...).
SAAS_KEYWORDS = [
    'SaaS', 'B2B software', 'cloud platform', 'subscription software',
    'enterprise software', 'fintech platform', 'healthtech platform',
    'HR software', 'legal software', 'property management software',
    'cybersecurity platform', 'marketing automation', 'vertical software',
    'proptech software', 'insurtech platform', 'edtech platform',
    'martech platform', 'adtech platform', 'supply chain software',
    'logistics software', 'e-commerce platform', 'retail technology',
    'restaurant technology', 'construction software',
    'field service management software', 'workforce management software',
    'payroll software', 'accounting software', 'billing software',
    'CRM software', 'ERP software', 'project management software',
    'collaboration software', 'productivity software',
    'data analytics platform', 'business intelligence platform',
    'DevOps platform', 'API platform', 'IoT platform', 'AI platform',
    'machine learning platform', 'customer support software',
    'helpdesk software', 'contact center software',
    'sales enablement software', 'recruiting software',
    'applicant tracking software', 'compliance software',
    'risk management software', 'document management software',
]

DEFAULT_DELAY_SECONDS = 5.0
RESULTS_PER_QUERY = 20  # Brave Web Search API's max per-request count

# EXCLUDED_DOMAINS lives in company_discovery.py (also used there as a
# result-level filter, since Brave's 400-char/50-word query cap means not
# every domain fits into every query's -site: exclusions below).

MAX_QUERY_CHARS = 400
MAX_QUERY_WORDS = 50


def _build_query(keyword, city):
    """Base query plus as many -site: exclusions as fit within Brave's q limits."""
    query = f'{keyword} companies {city}'
    for domain in EXCLUDED_DOMAINS:
        candidate = f'{query} -site:{domain}'
        if len(candidate) <= MAX_QUERY_CHARS and len(candidate.split()) <= MAX_QUERY_WORDS:
            query = candidate
    return query


class Command(BaseCommand):
    help = (
        'Sweep GTA_CITIES x SAAS_KEYWORDS combinations through Brave Search, one query '
        'at a time with a fixed delay between requests. Manual only: every query is billed '
        "to the starting user's own Brave Search key (their Settings page), never to another "
        "account's or the server's, so it refuses to run from cron or a bare shell. A key "
        'that fails hard (invalid, revoked, no quota) ends the run. '
        'Each result is filtered for obvious non-company pages (listicles, blog/news '
        'posts), turned into a candidate company name, and — if not a duplicate of an '
        'existing or already-discovered-this-run company — saved as a new Company row '
        'with enrichment_status=pending, so it flows into the normal enrichment pipeline '
        'automatically. Raw per-query results are still appended as one JSON line to '
        '--output as an audit trail.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--output', default='surveillance_discovery_results.jsonl',
            help='Path to the JSONL file results are appended to (default: %(default)s).',
        )
        parser.add_argument(
            '--delay', type=float, default=DEFAULT_DELAY_SECONDS,
            help=f'Seconds between queries, floored at {DEFAULT_DELAY_SECONDS} (default: %(default)s).',
        )
        parser.add_argument(
            '--skip', type=int, default=0,
            help='Skip the first N combinations — for resuming an interrupted run.',
        )
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Stop after N combinations — for a quick dry run.',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Filter/extract/dedup normally but do not create Company rows.',
        )
        parser.add_argument('--job-run-id', type=int, default=None, help=argparse.SUPPRESS)

    def handle(self, *args, **options):
        output_path = options['output']
        delay = max(options['delay'], DEFAULT_DELAY_SECONDS)
        skip = options['skip']
        limit = options['limit']
        dry_run = options['dry_run']

        combinations = [(city, keyword) for city in GTA_CITIES for keyword in SAAS_KEYWORDS]
        total = len(combinations)
        selected = combinations[skip:]
        if limit is not None:
            selected = selected[:limit]

        if not selected:
            raise CommandError(f'Nothing to do: --skip {skip} is >= the {total} total combinations.')

        # Billed to the user who started the run, and only to them: no other account's key
        # and no server-wide key is ever used (see job_runner.require_triggering_user).
        user = require_triggering_user(options['job_run_id'], 'discover_companies')
        own_key = get_brave_search_api_key(user)
        if not own_key:
            raise CommandError('No Brave Search API key configured on your Settings page.')
        brave_keys = [(user.get_username(), own_key)]
        dead_labels = set()

        reporter = ProgressReporter(options['job_run_id'], len(selected))
        self.stdout.write(
            f'{total} total combinations ({len(GTA_CITIES)} cities x {len(SAAS_KEYWORDS)} keywords). '
            f'Running {len(selected)} of them, {delay}s apart -> '
            f'~{(len(selected) * delay) / 60:.1f} minutes. Appending to {output_path}'
            + (' [dry run — no Company rows will be created]' if dry_run else '')
        )
        self.stdout.write(
            f'Using the Brave Search key of {brave_keys[0][0]} only.'
        )

        seen_names, seen_domains = load_dedup_state()
        totals = Counter()

        with open(output_path, 'a', encoding='utf-8') as f:
            for i, (city, keyword) in enumerate(selected, start=skip + 1):
                live_keys = [(label, key) for label, key in brave_keys if label not in dead_labels]
                if not live_keys:
                    raise CommandError('All configured Brave Search keys failed — see the warnings above.')
                label, api_key = live_keys[(i - 1) % len(live_keys)]

                record = self._run_query(i, total, city, keyword, api_key, label)
                f.write(json.dumps(record) + '\n')
                f.flush()

                if record.get('key_dead'):
                    dead_labels.add(label)

                query_counts = self._process_results(
                    record.get('results', []), city, seen_names, seen_domains, dry_run,
                )
                totals.update(query_counts)
                self.stdout.write(
                    f'  -> {query_counts["created"]} created, {query_counts["duplicate"]} dup, '
                    f'{query_counts["filtered"]} filtered'
                )

                reporter.update(i - skip, f'{city} / {keyword}')
                time.sleep(delay)

        self.stdout.write(self.style.SUCCESS(
            f'Done. {totals["created"]} companies created, {totals["duplicate"]} duplicates skipped, '
            f'{totals["filtered"]} filtered, {totals["error"]} errors, across {len(selected)} queries. '
            f'Raw results appended to {output_path}'
        ))

    def _process_results(self, results, city, seen_names, seen_domains, dry_run):
        """
        Runs every result from one query through company_discovery, creating
        Company rows for genuine candidates. Returns a Counter with keys
        'created'/'duplicate'/'filtered'/'error'. Mutates seen_names/
        seen_domains in place. A single bad result is caught, logged, and
        counted as 'error' rather than aborting the query.
        """
        counts = Counter()
        for result in results:
            try:
                outcome, _company, detail = discover_company_from_result(
                    result, city, seen_names, seen_domains, dry_run=dry_run,
                )
            except Exception as exc:
                logger.error('Failed to process result %r: %s', result.get('url'), exc)
                counts['error'] += 1
                continue
            counts[outcome] += 1
            if outcome == 'created':
                self.stdout.write(f'    + {detail}')
        return counts

    def _run_query(self, index, total, city, keyword, api_key, label):
        query = _build_query(keyword, city)
        timestamp = datetime.now(dt_timezone.utc).isoformat()
        self.stdout.write(f'[{index}/{total}] (key: {label}) {query}')

        try:
            results = brave_search(query, count=RESULTS_PER_QUERY, api_key=api_key)
        except TransientAPIError as exc:
            # Retries with backoff already happened inside brave_search(); this is a
            # persistent failure. Log it and move on rather than losing the whole run.
            logger.error('Query failed after retries: %s (%s)', query, exc)
            self.stdout.write(self.style.WARNING(f'  failed after retries: {exc}'))
            return {
                'city': city, 'keyword': keyword, 'query': query,
                'timestamp': timestamp, 'error': str(exc), 'results': [],
            }
        except RuntimeError as exc:
            # This one key is bad (invalid, revoked, out of quota) — drop it from
            # rotation and let the rest of the pool carry the remaining queries.
            # The run only aborts once every key has failed (checked in handle()).
            logger.error('Brave key %r failed hard, dropping from rotation: %s', label, exc)
            self.stdout.write(self.style.WARNING(f'  key "{label}" failed hard, dropping from rotation: {exc}'))
            return {
                'city': city, 'keyword': keyword, 'query': query,
                'timestamp': timestamp, 'error': str(exc), 'results': [], 'key_dead': True,
            }

        return {
            'city': city, 'keyword': keyword, 'query': query,
            'timestamp': timestamp, 'result_count': len(results), 'results': results,
        }
