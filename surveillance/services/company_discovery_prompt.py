"""
The complete prompt-driven company discovery algorithm, end to end: turns a
user's free-text description of the companies they want into a handful of
search queries, runs them against Brave Search (default) or Perplexity
(opt-in), amalgamates the results, asks DeepSeek to identify genuine
matching companies from that pool, and creates Company rows for the
non-duplicates. run_discovery_pipeline() at the bottom is the orchestrator —
management/commands/discover_companies_from_prompt.py is only a thin Django
CLI wrapper around it (argument parsing + fetching the right DB rows).

See company_discovery.py for the raw-sweep discovery path this one
complements — extract_domain/is_duplicate/load_dedup_state are genuinely
shared dedup utilities imported from there, not duplicated here, so both
discovery paths keep agreeing on what counts as a duplicate. The
listicle/title-parsing helpers in that file aren't relevant here, since
DeepSeek's output is already a clean structured name rather than a raw,
untrusted search snippet.
"""

import json
import logging
import re
import time

from .company_discovery import extract_domain, is_duplicate, load_dedup_state
from .company_intake import normalize_company_name
from workers.services.runner import ProgressReporter
from ..models import Company

logger = logging.getLogger('surveillance')

# Cheap model for query generation (same cost reasoning as company_brave_lookup.py's
# DEFAULT_MODEL); DeepSeek is specifically what the discovery step uses, routed
# through the existing OpenRouter key — no separate API key needed.
QUERY_GEN_MODEL = 'meta-llama/llama-3.1-8b-instruct'
DISCOVERY_MODEL = 'deepseek/deepseek-chat'

MAX_GENERATED_QUERIES = 6
RESULTS_PER_QUERY = 10
SEARCH_DELAY_SECONDS = 2.0
MAX_AMALGAMATED_RESULTS = 150
_RESULT_DESCRIPTION_MAX_CHARS = 200


class CompanyDiscoveryError(Exception):
    """Raised when a step of the prompt-driven discovery pipeline fails outright."""


def _parse_json_array(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return None


def generate_search_queries(prompt_text, user=None, model_id=QUERY_GEN_MODEL, max_queries=MAX_GENERATED_QUERIES):
    """
    Ask an LLM to turn a user's free-text description of the companies they
    want into up to `max_queries` diverse web search queries. Returns a
    deduped list of non-empty query strings.

    Raises CompanyDiscoveryError if the model call fails or returns no
    usable queries.
    """
    from resume.services.openrouter import OpenRouterService

    service = OpenRouterService(user)
    messages = [
        {
            'role': 'system',
            'content': (
                'You turn a description of companies someone wants to find into effective web '
                'search queries. Respond with ONLY a JSON array of strings, no other text, no '
                f'markdown fences, with {max_queries} or fewer diverse search queries likely to '
                "surface real companies' own websites (not directories, listicles, or news "
                'articles) matching the description. Vary angle, phrasing, and any locations or '
                'sub-industries implied by the description rather than repeating near-identical '
                'queries.'
            ),
        },
        {'role': 'user', 'content': prompt_text},
    ]

    try:
        result = service.ask(messages, model_id, temperature=0.3, max_tokens=400, timeout=30)
    except (RuntimeError, ValueError) as exc:
        raise CompanyDiscoveryError(str(exc)) from exc

    data = _parse_json_array(result['content'])
    if not isinstance(data, list):
        raise CompanyDiscoveryError(f'Model did not return a JSON array: {result["content"][:200]!r}')

    queries = []
    seen = set()
    for item in data:
        query = str(item).strip() if item is not None else ''
        key = query.lower()
        if query and key not in seen:
            seen.add(key)
            queries.append(query)
        if len(queries) >= max_queries:
            break

    if not queries:
        raise CompanyDiscoveryError('Model returned no usable search queries.')

    return queries


def run_single_search_query(query, use_perplexity=False, user=None):
    """
    Runs one query through Brave Search (default) or Perplexity (if
    use_perplexity). Returns a record dict: {query, source, result_count,
    results} — or, if the query fails after retries, {query, source, error,
    result_count: 0, results: []} rather than raising, so one bad query in a
    batch doesn't need special-casing by the caller.

    `results` is trimmed to title/url/description — the only fields
    amalgamate_search_results() or the detail-page template ever read —
    rather than persisting each provider's full raw result payload. Brave's
    raw results carry extra metadata (e.g. a breadcrumb-style meta_url.path)
    that can contain characters a misconfigured DB encoding chokes on; there's
    no reason to store fields nothing downstream uses.
    """
    from .brave_search import brave_search
    from .perplexity import perplexity_search
    from .retry import TransientAPIError

    source = 'perplexity' if use_perplexity else 'brave'
    search_fn = perplexity_search if use_perplexity else brave_search

    try:
        raw_results = search_fn(query, count=RESULTS_PER_QUERY, user=user)
    except TransientAPIError as exc:
        logger.error('Discovery query failed after retries: %s (%s)', query, exc)
        return {'query': query, 'source': source, 'error': str(exc), 'result_count': 0, 'results': []}

    results = [
        {
            'title': (r.get('title') or '').strip(),
            'url': (r.get('url') or '').strip(),
            'description': (r.get('description') or '').strip(),
        }
        for r in raw_results
    ]
    return {'query': query, 'source': source, 'result_count': len(results), 'results': results}


def amalgamate_search_results(search_log, max_results=MAX_AMALGAMATED_RESULTS):
    """
    Flattens every query's results across `search_log`, deduping by URL
    (first occurrence wins) and capping at `max_results` with descriptions
    truncated, to bound the size/cost of the DeepSeek prompt built from this.
    """
    seen_urls = set()
    amalgamated = []
    for record in search_log:
        for result in record.get('results', []):
            url = (result.get('url') or '').strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            amalgamated.append({
                'title': (result.get('title') or '').strip(),
                'url': url,
                'description': (result.get('description') or '')[:_RESULT_DESCRIPTION_MAX_CHARS],
            })
            if len(amalgamated) >= max_results:
                return amalgamated
    return amalgamated


def discover_companies_via_deepseek(prompt_text, amalgamated_results, user=None, model_id=DISCOVERY_MODEL):
    """
    Sends the user's original description plus the amalgamated search
    result pool to DeepSeek, asking it to identify genuine companies (not
    directories/listicles/news/job boards) matching the description.
    Returns a list of dicts: {name, website_url, city, reason}. Returns []
    (not an error) if the model legitimately finds no matches in the pool.

    Raises CompanyDiscoveryError if the model call fails or its response
    isn't a usable JSON array.
    """
    from resume.services.openrouter import OpenRouterService

    if not amalgamated_results:
        return []

    candidates_block = '\n'.join(
        f'- {r["title"] or "(no title)"} | {r["url"]} | {r["description"]}'
        for r in amalgamated_results
    )

    service = OpenRouterService(user)
    messages = [
        {
            'role': 'system',
            'content': (
                'You identify real companies from a pool of web search results. Respond with '
                'ONLY a JSON array, no other text, no markdown fences, in exactly this shape: '
                '[{"name": "...", "website_url": "...", "city": "...", "reason": "..."}, ...]. '
                'Only include results that are a specific company\'s own website (not a '
                'directory, listicle, news article, job board, or social media profile), and '
                'that genuinely match the user\'s description below. name is the company\'s '
                "brand name. website_url is its main site. city is the city it's based in if "
                'stated or clearly implied, else an empty string. reason is a short (under 15 '
                "word) note on why it matches. Do not invent companies that aren't present in "
                'the results below. If none match, return an empty array [].'
            ),
        },
        {
            'role': 'user',
            'content': (
                f"User's description of what they want:\n{prompt_text}\n\n"
                f'Search results:\n{candidates_block}'
            ),
        },
    ]

    try:
        result = service.ask(messages, model_id, temperature=0.0, max_tokens=2000, timeout=60)
    except (RuntimeError, ValueError) as exc:
        raise CompanyDiscoveryError(str(exc)) from exc

    data = _parse_json_array(result['content'])
    if data is None or not isinstance(data, list):
        raise CompanyDiscoveryError(f'Model did not return a JSON array: {result["content"][:200]!r}')

    discovered = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = (item.get('name') or '').strip()
        if not name:
            continue
        discovered.append({
            'name': name[:200],
            'website_url': (item.get('website_url') or '').strip()[:200],
            'city': (item.get('city') or '').strip()[:100],
            'reason': (item.get('reason') or '').strip(),
        })

    return discovered


def create_company_from_discovery(item, seen_names, seen_domains, dry_run=False):
    """
    Evaluate one DeepSeek-identified company dict ({name, website_url, city,
    reason}) and, if it's not a duplicate of an existing or
    already-created-this-run company, create a Company row.

    Returns (outcome, company, detail): outcome is 'created' or 'duplicate'
    — the same vocabulary as company_discovery.discover_company_from_result,
    for a consistent summary between the two discovery paths. There's no
    'filtered' outcome here since DeepSeek's output is already a clean
    structured name rather than a raw search snippet — dedup is the only
    gate.
    """
    name = item['name']
    website_url = item.get('website_url', '')
    domain = extract_domain(website_url)

    if is_duplicate(name, domain, seen_names, seen_domains):
        return 'duplicate', None, f'duplicate: {name}'

    seen_names.add(normalize_company_name(name))
    if domain:
        seen_domains.add(domain)

    if dry_run:
        return 'created', None, f'[dry-run] would create: {name} ({domain or "no domain"})'

    company = Company.objects.create(
        name=name,
        city=item.get('city', ''),
        website_url=website_url if len(website_url) <= 200 else '',
        description=item.get('reason', ''),
    )
    return 'created', company, f'created: {name} ({domain or "no domain"})'


def run_discovery_pipeline(request_obj, job_run_id=None, user=None, echo=None):
    """
    Runs one CompanyDiscoveryRequest end to end: generates search queries
    from its prompt, searches Brave/Perplexity, amalgamates the results,
    asks DeepSeek to identify genuine companies, and creates Company rows
    for the non-duplicates. This is the whole prompt-driven discovery
    algorithm in one place — the management command is just a thin wrapper
    around this one call.

    job_run_id: optional CronJobRun id, forwarded to ProgressReporter for
    progress-bar updates on the Cron Jobs page. ProgressReporter already
    no-ops when this is None (e.g. calling this directly, outside the
    job-runner subprocess).
    echo: optional callable(message, level='info') for CLI-style progress
    output; level is one of 'info', 'warning', 'success'. No-ops when None.

    Returns {queries, created, duplicate_count}. Raises CompanyDiscoveryError
    if query generation or the DeepSeek matching step fails outright — a
    single failed search query does not raise (see run_single_search_query).
    """
    def _echo(message, level='info'):
        if echo:
            echo(message, level)

    reporter = ProgressReporter(job_run_id, total=1)
    reporter.update(0, 'Generating search queries...')

    queries = generate_search_queries(request_obj.prompt, user=user)
    request_obj.generated_queries = queries
    request_obj.save(update_fields=['generated_queries'])
    _echo(f'Generated {len(queries)} quer{"y" if len(queries) == 1 else "ies"}.')

    # Real step count is only known once we have the query list, so the
    # reporter is re-created with the accurate total (harmless — it's
    # just another CronJobRun update).
    reporter = ProgressReporter(job_run_id, total=len(queries) + 1)

    search_log = []
    for i, query in enumerate(queries, start=1):
        record = run_single_search_query(query, use_perplexity=request_obj.use_perplexity, user=user)
        search_log.append(record)
        # Saved after every query (not just at the end) so a mid-run
        # failure still leaves partial results visible on the detail page.
        # Non-fatal: search_log is still complete in memory for the
        # amalgamation step below even if a particular save fails (e.g. a
        # DB-encoding hiccup on an unusual character), so one bad save
        # shouldn't abort the rest of the run the way an uncaught
        # exception here would.
        request_obj.search_log = search_log
        try:
            request_obj.save(update_fields=['search_log'])
        except Exception as exc:
            logger.error('Failed to save search_log after query %r: %s', query, exc)

        if record.get('error'):
            _echo(f'  [{i}/{len(queries)}] {query}: failed ({record["error"]})', 'warning')
        else:
            _echo(f'  [{i}/{len(queries)}] {query}: {record["result_count"]} result(s)')
        reporter.update(i, query)

        if i < len(queries):
            time.sleep(SEARCH_DELAY_SECONDS)

    amalgamated = amalgamate_search_results(search_log)
    _echo(f'Amalgamated {len(amalgamated)} unique result(s) across all queries.')

    reporter.update(len(queries), 'Asking DeepSeek to identify companies...')
    discovered = discover_companies_via_deepseek(request_obj.prompt, amalgamated, user=user)

    request_obj.discovered_payload = discovered
    request_obj.save(update_fields=['discovered_payload'])
    _echo(f'DeepSeek identified {len(discovered)} candidate compan{"y" if len(discovered) == 1 else "ies"}.')

    seen_names, seen_domains = load_dedup_state()
    created = []
    duplicate_count = 0
    for item in discovered:
        outcome, company, detail = create_company_from_discovery(item, seen_names, seen_domains)
        if outcome == 'created':
            created.append(company)
            _echo(f'    + {detail}')
        else:
            duplicate_count += 1

    if created:
        request_obj.created_companies.set(created)

    reporter.update(len(queries) + 1, 'Done')
    _echo(
        f'Done. {len(created)} compan{"y" if len(created) == 1 else "ies"} created, '
        f'{duplicate_count} duplicate(s) skipped.',
        'success',
    )

    return {'queries': queries, 'created': created, 'duplicate_count': duplicate_count}
