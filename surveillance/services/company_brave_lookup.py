"""
The complete Brave-grounded company lookup algorithm, end to end: for a
given company, one call to Brave's Answers API (AI Grounding) asks for
website_url / careers_url / ats_type / description together — Brave does
its own web search and synthesizes the answer server-side, so there's no
separate search step and no separate LLM call the way earlier versions of
this pipeline needed. The result still gets ats_type corrected against the
URL's own domain pattern, then the company is promoted to
enrichment_status=enriched via transition_status — either onto the native
scrape pipeline (when the ATS yields a token: Greenhouse/Lever/Ashby/
Workday) or onto the custom AI scraper (any other careers page, with
starter scrape_instructions seeded). Only a company Brave can't find a
careers page for at all gets the three-attempt retry budget, escalating to
manual_review rather than being retried forever.

IMPORTANT: Brave's Answers API is a separate paid plan from the regular
Search API plan (https://brave.com/search/api/) - $4/1,000 requests + $5/
million tokens, capped at 2 requests/second, not something an existing
Search-only key can use. An unsubscribed key gets back HTTP 400
OPTION_NOT_IN_PLAN (confirmed by calling the endpoint directly), which
_call_brave_answers turns into a clear RuntimeError rather than a cryptic
one. Same API key field as Search (Settings page / BRAVE_SEARCH_API_KEY),
just needs that separate plan subscribed on Brave's side.

'careers url' and 'jobs url' are treated as the same question here — the
Company model only has one field (careers_url) for a company's job listings
page.

enrich_company_via_brave() is the per-company entry point (used by the
"Enrich via Brave" button in views.py for a quick synchronous top-up) and
run_bulk_enrichment() is the queryset-driven orchestrator the
enrich_companies_via_brave management command uses for unbounded
background runs.
"""
import json
import logging
import re
import time

import requests
from django.utils import timezone

from .ats_detect import detect_ats_from_url
from .company_intake import (
    default_scrape_instructions, domain_matches_hint, extract_domain_hint, resolve_native_ats,
    usable_url,
)
from .enrichment import transition_status
from workers.services.runner import ProgressReporter
from .keys import get_brave_search_api_key
from .retry import TransientAPIError, retry_with_backoff
from ..models import Company

logger = logging.getLogger('surveillance')

BRAVE_ANSWERS_URL = 'https://api.search.brave.com/res/v1/chat/completions'
DEFAULT_MODEL = 'brave'
MAX_ENRICHMENT_ATTEMPTS = 3
_ANSWERS_TIMEOUT = 30

# Brave's published Answers-plan pricing (brave.com/search/api, checked
# 2026-08-16): $4 per 1,000 requests + $5 per million tokens (prompt +
# completion combined). Used only to estimate cost_usd for the APIUsage log
# below — unlike OpenRouter, Brave's response here doesn't report its own
# per-call cost. Update these if Brave's pricing changes.
_ANSWERS_COST_PER_REQUEST = 4 / 1000
_ANSWERS_COST_PER_TOKEN = 5 / 1_000_000

# Answers plan is capped at 2 requests/second — proactively throttle rather
# than rely on the retry decorator's reactive 429 handling alone.
_MIN_SECONDS_BETWEEN_CALLS = 0.6
_last_call_at = 0.0


class CompanyLookupError(Exception):
    """Raised when the Brave Answers call fails or its response is unusable."""


class BraveQuotaExceededError(CompanyLookupError):
    """
    Raised on Brave's HTTP 402 USAGE_LIMIT_EXCEEDED — the account's spend
    cap for the billing period is used up, so every remaining call in a run
    will fail the same way. Distinct from a plain CompanyLookupError
    precisely so bulk callers can stop the run instead of marching the rest
    of the queryset through identical doomed requests; it is not something
    the next company will succeed at. The fix is on Brave's side (raise the
    usage limit in the API dashboard, or wait for the period to reset), not
    in this pipeline.
    """


def _quota_message(error):
    """
    Turns Brave's 402 error body into a message that says what to actually
    do about it. The body carries the numbers under error.meta, e.g.
    {"detail": "Usage limit exceeded.", "meta": {"current_spend": 1.51,
    "usage_limit": 1.0, "usage_limit_type": "monthly"}} — worth surfacing,
    since the limit is the account's own configured cap rather than
    anything this pipeline can retry past.
    """
    meta = error.get('meta') or {}
    spend = meta.get('current_spend')
    limit = meta.get('usage_limit')
    period = meta.get('usage_limit_type') or 'configured'
    if spend is not None and limit is not None:
        detail = f'${spend:.2f} spent against a ${limit:.2f} {period} limit'
    else:
        detail = error.get('detail') or 'usage limit exceeded'
    return (
        f'Brave Answers usage limit exceeded ({detail}) — raise the limit in the Brave API '
        'dashboard (api-dashboard.search.brave.com) or wait for the billing period to reset.'
    )


@retry_with_backoff()
def _call_brave_answers(question, user=None, api_key=None):
    """
    POSTs one question to Brave's Answers (AI Grounding) endpoint — an
    OpenAI-chat-completions-compatible service, distinct from the plain Web
    Search endpoint in brave_search.py. Returns (answer_text, prompt_tokens,
    completion_tokens).

    `user`: whose Settings-page key to resolve — must be threaded through
    from the caller; get_brave_search_api_key resolves that specific
    account's own key or nothing, with no fallback of its own.
    `api_key`: use this exact key instead, bypassing `user` resolution
    entirely — for a caller with no per-user context at all that
    deliberately wants the operator's own env-configured key (see
    enrich_companies_via_brave.py's unattended-cron path).

    Raises TransientAPIError on network failures, timeouts, rate limiting,
    or server errors (retried with backoff by the decorator). Raises
    RuntimeError for anything else, including a clear message for the
    specific "key isn't on the Answers plan" case.
    """
    global _last_call_at

    api_key = api_key or get_brave_search_api_key(user)
    if not api_key:
        raise RuntimeError('No Brave Search API key configured (Settings page or BRAVE_SEARCH_API_KEY env var).')

    elapsed = time.monotonic() - _last_call_at
    remaining = _MIN_SECONDS_BETWEEN_CALLS - elapsed
    if remaining > 0:
        time.sleep(remaining)
    _last_call_at = time.monotonic()

    try:
        response = requests.post(
            BRAVE_ANSWERS_URL,
            headers={
                'X-Subscription-Token': api_key,
                'Content-Type': 'application/json',
            },
            json={
                'model': DEFAULT_MODEL,
                'messages': [{'role': 'user', 'content': question}],
                'stream': False,
            },
            timeout=_ANSWERS_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Brave Answers request failed: {exc}') from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Brave Answers returned HTTP {response.status_code}')
    if response.status_code >= 400:
        try:
            error = response.json().get('error', {})
        except ValueError:
            error = {}
        error_code = error.get('code', '') if isinstance(error, dict) else ''
        if response.status_code == 402 or error_code == 'USAGE_LIMIT_EXCEEDED':
            raise BraveQuotaExceededError(_quota_message(error))
        if error_code == 'OPTION_NOT_IN_PLAN':
            raise RuntimeError(
                "Brave Answers isn't enabled for this API key — it needs its own separate plan "
                "subscription (brave.com/search/api), not just the regular Search plan."
            )
        raise RuntimeError(f'Brave Answers returned HTTP {response.status_code}: {response.text[:500]}')

    data = response.json()
    try:
        content = data['choices'][0]['message']['content']
    except (KeyError, IndexError):
        raise RuntimeError(f'Unexpected Brave Answers response shape: {data}')

    usage = data.get('usage', {})
    return content, usage.get('prompt_tokens', 0), usage.get('completion_tokens', 0)


# Brave's Answers model sometimes declines the question outright instead of
# searching ("I cannot provide real-time web research...", "I do not have
# access to real-time web search capabilities..."), returning that refusal
# as the answer content. It bills like any other call and never parses as
# JSON, so it is worth naming in the error rather than reporting it as
# malformed JSON — the retry is a fresh call on the next scheduled run, not
# a fix to the parsing.
_REFUSAL_MARKERS = (
    'i cannot',
    "i can't",
    'i am unable',
    "i'm unable",
    'i do not have access',
    "i don't have access",
    'i am not able',
)


def _looks_like_refusal(text):
    head = text.strip()[:300].lower()
    return any(marker in head for marker in _REFUSAL_MARKERS)


def _parse_json_object(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def lookup_company_via_brave(company_name, model_id=DEFAULT_MODEL, user=None, hint_domain='', api_key=None):
    """
    Asks Brave's Answers API directly for website_url / careers_url /
    ats_type / description — one call, Brave does its own web search and
    synthesis. Returns a dict: {website_url, careers_url, ats_type,
    description, prompt_tokens, completion_tokens, cost_usd}.

    `hint_domain`, when given (see company_intake.extract_domain_hint), is a
    known domain for this exact company — either the company's name was
    itself a bare domain ("ada.cx"), or it already had a website_url on
    file. A plain name search has no way to prefer the specific company at
    that domain over a more prominent, unrelated company with a similar or
    identical name (this is exactly how "ada.cx" used to resolve to the
    wrong "about.ada.com") — grounding the question on the domain, and then
    discarding any website_url/careers_url Brave returns that isn't on that
    domain (or a recognized ATS board), closes that hole.

    Raises CompanyLookupError if the call fails or its answer isn't usable
    JSON.
    """
    if hint_domain:
        question = (
            f'The company "{company_name}" operates at the domain "{hint_domain}". Research '
            'it using current, real web sources, and be careful to describe that specific '
            'company — not a different company that happens to have a similar or identical '
            'name. Respond with ONLY a JSON object, no other text, no markdown fences, in '
            'exactly this shape: {"website_url": "...", "careers_url": "...", "ats_type": '
            '"...", "description": "..."}. '
            f'website_url must be on the "{hint_domain}" domain (or a subdomain of it) — '
            "leave it as an empty string rather than guessing if you can't confirm this. "
            f'careers_url is the direct URL to its job listings page: on the "{hint_domain}" '
            'domain, a subdomain of it, or a well-known ATS board (Greenhouse, Lever, Ashby, '
            'Workday, SmartRecruiters, BambooHR, Workable, iCIMS) confirmed to belong to this '
            'specific company. ats_type is the applicant tracking system careers_url runs on '
            "if identifiable from its domain, else empty string. description is a factual 2-3 "
            f'sentence summary of what the company at "{hint_domain}" does. '
            "If you can't confirm a field from real sources, return an empty string for it "
            'rather than guessing or describing a different company.'
        )
    else:
        question = (
            f'Research the company "{company_name}" using current, real web sources. '
            'Respond with ONLY a JSON object, no other text, no markdown fences, in exactly '
            'this shape: {"website_url": "...", "careers_url": "...", "ats_type": "...", '
            '"description": "..."}. '
            "website_url is the company's main corporate site. careers_url is the direct URL "
            "to its job listings/careers page. ats_type is the applicant tracking system "
            "careers_url runs on if identifiable from its domain (Greenhouse, Lever, Ashby, "
            "Workday, SmartRecruiters, BambooHR, Workable, iCIMS), else empty string. "
            "description is a factual 2-3 sentence summary of what the company does. "
            "If you can't find a field from real sources, return an empty string for it rather "
            "than guessing."
        )

    try:
        content, prompt_tokens, completion_tokens = _call_brave_answers(question, user=user, api_key=api_key)
    except (TransientAPIError, RuntimeError) as exc:
        raise CompanyLookupError(str(exc)) from exc

    data = _parse_json_object(content)
    if data is None:
        if _looks_like_refusal(content):
            raise CompanyLookupError(
                f'Brave Answers declined to research this company rather than searching: {content[:200]!r}'
            )
        raise CompanyLookupError(f'Brave Answers did not return valid JSON: {content[:200]!r}')

    website_url = (data.get('website_url') or '').strip()
    careers_url = (data.get('careers_url') or '').strip()
    ats_type = (data.get('ats_type') or '').strip()
    description = (data.get('description') or '').strip()

    if hint_domain:
        if website_url and not domain_matches_hint(website_url, hint_domain):
            logger.warning(
                'Brave Answers returned website_url %r for %r, off the expected domain %r — discarding it.',
                website_url, company_name, hint_domain,
            )
            website_url = ''
        # A careers page legitimately lives off-domain when the company is on
        # a third-party ATS (jobs.lever.co/acme) — only reject it when it's
        # neither on the expected domain nor a recognized ATS board.
        if careers_url and not domain_matches_hint(careers_url, hint_domain) and not detect_ats_from_url(careers_url):
            logger.warning(
                'Brave Answers returned careers_url %r for %r, off the expected domain %r and not a '
                'recognized ATS board — discarding it.',
                careers_url, company_name, hint_domain,
            )
            careers_url = ''
            ats_type = ''
        # The hint domain is itself a confirmed fact (the name was typed as a
        # domain, or a human already set this website_url) — fall back to it
        # rather than leaving website_url blank just because Brave couldn't
        # (or wouldn't) confirm one.
        if not website_url:
            website_url = f'https://{hint_domain}'

    # Trust the URL's own domain pattern over Brave's self-reported ats_type.
    detected = detect_ats_from_url(careers_url)
    if detected:
        ats_type = detected

    cost_usd = round(
        _ANSWERS_COST_PER_REQUEST + (prompt_tokens + completion_tokens) * _ANSWERS_COST_PER_TOKEN, 8,
    )

    return {
        'website_url': website_url,
        'careers_url': careers_url,
        'ats_type': ats_type,
        'description': description,
        'prompt_tokens': prompt_tokens,
        'completion_tokens': completion_tokens,
        'cost_usd': cost_usd,
    }


def _mark_enriched(company, fields, reason):
    """
    Promote a company to `enriched` and reset the counters that only make
    sense for a company we couldn't reach — shared by both success paths
    (a native ATS token, and a careers page handed to the custom scraper)
    so they can't drift apart.
    """
    company.enrichment_attempts = 0
    company.consecutive_zero_scrapes = 0
    company.last_enriched_at = timezone.now()
    fields += ['enrichment_attempts', 'consecutive_zero_scrapes', 'last_enriched_at']
    transition_status(company, Company.STATUS_ENRICHED, reason=reason, extra_fields=fields)


def enrich_company_via_brave(company, model_id=DEFAULT_MODEL, user=None, api_key=None):
    """
    Runs one company end to end: ask Brave Answers, apply whatever fields
    it found, and promote it to enrichment_status=enriched via
    transition_status. Fields Brave didn't find are left untouched, never
    blanked out.

    "Enriched" means "we now know how to scrape this company", which
    happens two ways:

      * the resolved ATS yields a parseable token/org (Greenhouse, Lever,
        Ashby, Workday) — the native sync commands take it from here;
      * or Brave found a careers page on some other ATS (or none at all),
        in which case scrape_instructions are seeded and the custom AI
        scraper takes it instead.

    Only a lookup that turns up no careers page at all counts as a
    failure: enrichment_attempts is incremented and the company escalates
    to manual_review after MAX_ENRICHMENT_ATTEMPTS rather than being
    retried by the bulk queryset forever.

    llm_enriched_at is always stamped. Logs an APIUsage row.

    Raises CompanyLookupError if the Brave Answers call itself fails, or if
    the company is locked (see Company.is_locked) — callers should catch
    this, report it, and move on without stamping llm_enriched_at (so a
    transient failure doesn't get silently skipped forever).
    """
    if company.is_locked:
        raise CompanyLookupError(f'{company.name} is locked — unlock it before re-enriching.')

    from resume.models import APIUsage

    hint_domain = extract_domain_hint(company.name) or extract_domain_hint(company.website_url)
    result = lookup_company_via_brave(
        company.name, model_id=model_id, user=user, hint_domain=hint_domain, api_key=api_key,
    )

    fields = ['llm_enriched_at']
    company.llm_enriched_at = timezone.now()

    # Brave's answers are LLM-generated, so a "URL" here can be "N/A" or a
    # 400-character tracking link. usable_url() drops both rather than
    # letting them reach a URLField and fail the write mid-batch.
    website_url = usable_url(result['website_url'], 'website_url')
    careers_url = usable_url(result['careers_url'], 'careers_url')

    if website_url:
        company.website_url = website_url
        fields.append('website_url')
    if careers_url:
        company.careers_url = careers_url
        fields.append('careers_url')
    if result['ats_type']:
        company.ats_type = result['ats_type']
        fields.append('ats_type')
    if result['description']:
        company.description = result['description']
        fields.append('description')

    ats_type = result['ats_type']
    _resolved_ats, token, _board_url = resolve_native_ats(careers_url, ats_type)
    if token and ats_type == 'Greenhouse':
        company.greenhouse_token = token
        fields.append('greenhouse_token')

    if token:
        _mark_enriched(
            company, fields,
            reason=f'Brave Answers identified {ats_type} token "{token}"',
        )
    elif careers_url:
        # A real careers page on an ATS this project has no native adapter
        # for (SmartRecruiters, Workable, iCIMS, ...) — or on no ATS at all.
        # That is a successful lookup, not a failed one: the custom AI
        # scraper can read any careers page, it just needs instructions, so
        # seed them and let the company through. Counting this as a failure
        # is what used to march correctly-identified companies to
        # manual_review and leave them permanently unscraped.
        if not company.scrape_instructions:
            company.scrape_instructions = default_scrape_instructions(ats_type)
            fields.append('scrape_instructions')
        _mark_enriched(
            company, fields,
            reason=(
                f'Brave Answers found a careers page on '
                f'{ats_type or "no recognized ATS"} — queued for the custom AI scraper'
            ),
        )
    else:
        company.enrichment_attempts += 1
        fields.append('enrichment_attempts')
        if company.enrichment_attempts >= MAX_ENRICHMENT_ATTEMPTS:
            new_status = Company.STATUS_MANUAL_REVIEW
            reason = f'No careers page found via Brave Answers after {company.enrichment_attempts} attempts'
        else:
            new_status = Company.STATUS_FLAGGED
            reason = (
                f'Brave Answers found no careers page '
                f'(attempt {company.enrichment_attempts}/{MAX_ENRICHMENT_ATTEMPTS})'
            )
        transition_status(company, new_status, reason=reason, extra_fields=fields)

    APIUsage.objects.create(
        owner=user,
        model=f'brave-answers/{model_id}',
        prompt_tokens=result['prompt_tokens'],
        completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'],
        purpose='surveillance_company_lookup',
    )

    return result


def run_bulk_enrichment(queryset, job_run_id=None, model_id=DEFAULT_MODEL, user=None, echo=None, api_key=None):
    """
    Runs enrich_company_via_brave() over every company in `queryset`,
    reporting progress via ProgressReporter and CLI-style messages via
    `echo(message, level='info')` — both no-op when None. A company whose
    lookup fails outright (CompanyLookupError) is logged and skipped rather
    than aborting the rest of the batch, the same non-fatal-per-item
    contract as the rest of this app's bulk pipelines.

    The one exception is BraveQuotaExceededError: the account's spend cap is
    gone for the period, so every company left in the queryset would make
    the same doomed (and rate-limited) request. That stops the run — the
    untouched companies keep their status and get picked up by the next
    scheduled run once the limit is raised or resets.

    Returns {'processed', 'enriched', 'no_data', 'failed', 'stopped_early'},
    where 'processed' counts the companies actually attempted (below `total`
    when the run stopped early).
    """
    def _echo(message, level='info'):
        if echo:
            echo(message, level)

    companies = list(queryset)
    total = len(companies)
    reporter = ProgressReporter(job_run_id, total)
    _echo(f'Processing {total} companies via Brave Answers...')

    enriched = 0
    no_data = 0
    failed = 0
    processed = 0
    stopped_early = False
    for i, company in enumerate(companies, start=1):
        try:
            result = enrich_company_via_brave(company, model_id=model_id, user=user, api_key=api_key)
        except BraveQuotaExceededError as exc:
            stopped_early = True
            _echo(f'[{i}/{total}] {company.name}: {exc}', 'warning')
            _echo(f'Stopping — {total - processed} companies left untouched for the next run.', 'warning')
            break
        except CompanyLookupError as exc:
            processed += 1
            failed += 1
            _echo(f'[{i}/{total}] {company.name}: failed ({exc})', 'warning')
        else:
            processed += 1
            if result['website_url'] or result['careers_url'] or result['ats_type']:
                enriched += 1
                summary = result['ats_type'] or 'ATS unknown'
                _echo(f"[{i}/{total}] {company.name}: {summary} — {result['careers_url'] or 'no careers URL'}")
            else:
                no_data += 1
                _echo(f'[{i}/{total}] {company.name}: no usable data found', 'warning')
        reporter.update(i, company.name)

    _echo(
        f'Done. {enriched} enriched, {no_data} returned no usable data, '
        f'{failed} failed out of {processed} attempted.',
        'warning' if stopped_early else 'success',
    )
    return {
        'processed': processed,
        'enriched': enriched,
        'no_data': no_data,
        'failed': failed,
        'stopped_early': stopped_early,
    }
