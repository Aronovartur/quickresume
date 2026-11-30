"""
Migrates companies that a user's applications name but the shared Company
table doesn't have yet, enriching each one with the user's own OpenRouter
key and search model (Settings page; falls back to the utility model).

Applications don't carry a company of their own — the name lives on the
JobDescription each one points at. New job descriptions already land their
company on the watch list at save time (see views._watch_company_from_jd),
so what's missing here is mostly older applications, or ones whose save-time
write was lost. This is the per-user, LLM-filled twin of the
watch_companies_from_jds sweep: that one creates bare rows for every JD in
the system with no enrichment; this one is scoped to one user's applications
and asks their search model for website_url / careers_url / ats_type /
description as it goes.

Even a web-searching model can hand back a stale or wrong URL (and a
fallback utility model has no search at all and recalls from training data),
so its answer seeds the fields rather than being trusted: nothing here promotes a company to `enriched` on the model's say-so. Only a
URL the native-ATS rules can read a token out of (apply_ats_url) does that,
and everything else stays `pending` so the Brave sweep still verifies it
against real search results.
"""
import json
import logging
import re

from django.db.models import F
from django.utils import timezone

from .ats_detect import detect_ats_from_url
from .company_intake import (
    apply_ats_url, domain_matches_hint, extract_domain_hint, normalize_company_name,
    record_company_from_job_description, usable_url,
)
from ..models import Company

logger = logging.getLogger('surveillance')

LOOKUP_MAX_TOKENS = 400


class MigrationConfigError(Exception):
    """The user can't run this at all (no OpenRouter key or search/utility model)."""


def find_missing_companies(user):
    """
    Distinct companies named by `user`'s applications that have no Company
    row yet, as [{'name', 'job_url'}] in first-seen order. Matching goes
    through name_key, so "Acme Inc." on an application is satisfied by an
    existing "Acme" row. job_url is the first posting URL seen for that
    company, used as a free source of ATS identity.
    """
    from resume.models import Application

    applications = (
        Application.objects.filter(owner=user)
        .exclude(job_description__company='')
        .select_related('job_description')
        .order_by('created_at', 'pk')
    )

    candidates = {}
    for application in applications:
        jd = application.job_description
        key = normalize_company_name(jd.company)
        if not key:
            continue
        entry = candidates.setdefault(key, {'name': jd.company.strip(), 'job_url': ''})
        if not entry['job_url'] and jd.url:
            entry['job_url'] = jd.url

    if not candidates:
        return []
    existing = set(Company.objects.filter(name_key__in=candidates).values_list('name_key', flat=True))
    return [entry for key, entry in candidates.items() if key not in existing]


def _parse_json_object(text):
    text = (text or '').strip()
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


def _build_messages(name, job_url):
    hint_domain = extract_domain_hint(name)
    subject = f'The company "{name}"'
    if hint_domain:
        subject += f' (operating at the domain "{hint_domain}")'
    elif job_url:
        subject += f' posted a job at {job_url}'
    system = (
        'You identify companies. Use web search if you have it; otherwise rely on memory. '
        'Only state what you are confident is true and belongs to this specific company; return '
        'an empty string for any field you are unsure of rather than guessing a URL. Respond with ONLY a JSON object, no other text and no markdown '
        'fences, in exactly this shape: {"website_url": "", "careers_url": "", "ats_type": "", '
        '"description": ""}. website_url is the main corporate site. careers_url is the direct '
        'URL of its job listings page. ats_type is the applicant tracking system careers_url '
        'runs on, taken from the URL itself (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, '
        'BambooHR, Workable, iCIMS), else an empty string. description is a factual 1-2 '
        'sentence summary of what the company does.'
    )
    return hint_domain, [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': f'{subject}.'},
    ]


def get_search_model(user):
    """The user's Search Model setting, falling back to their Utility Model."""
    from resume.models import AppSettings
    return (
        AppSettings.get('search_model', '', user=user).strip()
        or AppSettings.get('utility_model', '', user=user).strip()
    )


def enrich_company_via_search_model(company, user, service, search_model, job_url=''):
    """
    Asks the search model for the company's website, careers page, ATS and
    description, and fills only the fields that are still blank — anything
    already on the row (from the posting URL, or a human) wins. Logs an
    APIUsage row. Returns the list of fields that were filled.

    Raises RuntimeError if the model call fails or its answer isn't JSON.
    """
    from resume.models import APIUsage

    hint_domain, messages = _build_messages(company.name, job_url)
    result = service.ask(messages, search_model, temperature=0.0, max_tokens=LOOKUP_MAX_TOKENS, timeout=90)
    APIUsage.objects.create(
        owner=user, model=search_model,
        prompt_tokens=result['prompt_tokens'], completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'], purpose='surveillance_company_migration',
    )

    data = _parse_json_object(result['content'])
    if data is None:
        raise RuntimeError(f'Search model did not return valid JSON: {result["content"][:200]!r}')

    website_url = usable_url(str(data.get('website_url') or ''), 'website_url')
    careers_url = usable_url(str(data.get('careers_url') or ''), 'careers_url')
    description = str(data.get('description') or '').strip()

    # Same off-domain rule as the Brave lookup: when the name itself is a
    # domain, a website that isn't on it is a different company.
    if hint_domain:
        if website_url and not domain_matches_hint(website_url, hint_domain):
            website_url = ''
        if careers_url and not domain_matches_hint(careers_url, hint_domain) and not detect_ats_from_url(careers_url):
            careers_url = ''
        website_url = website_url or f'https://{hint_domain}'

    fields = ['llm_enriched_at']
    company.llm_enriched_at = timezone.now()
    if website_url and not company.website_url:
        company.website_url = website_url
        fields.append('website_url')
    if careers_url and not company.careers_url:
        company.careers_url = careers_url
        fields.append('careers_url')
    if description and not company.description:
        company.description = description
        fields.append('description')
    # The URL's own domain beats the model's self-reported ATS.
    ats_type = detect_ats_from_url(company.careers_url) or str(data.get('ats_type') or '').strip()[:100]
    if ats_type and not company.ats_type:
        company.ats_type = ats_type
        fields.append('ats_type')
    company.save(update_fields=fields)

    # A careers URL that names a native ATS board promotes the company the
    # same way a pasted posting URL does; anything else stays pending.
    if company.careers_url:
        apply_ats_url(company, company.careers_url)
    return fields


def prepare_search_model(user):
    """
    (OpenRouterService, model id) for `user`, or MigrationConfigError up front
    if they have no search/utility model or no OpenRouter key — every call
    would fail the same way, so there's no point starting.
    """
    from resume.services.openrouter import OpenRouterService

    search_model = get_search_model(user)
    if not search_model:
        raise MigrationConfigError('No search model configured — set one (or a utility model) on the Settings page first.')
    service = OpenRouterService(user=user)
    if not service.api_key:
        raise MigrationConfigError('No OpenRouter API key configured — add one on the Settings page first.')
    return service, search_model


def companies_needing_llm_enrichment():
    """
    Pending/flagged, unlocked companies that still have no careers URL,
    least-recently-looked-up first (never-looked-up ones lead), so repeated
    clicks work through the list instead of re-asking the same companies.
    """
    return Company.objects.filter(
        enrichment_status__in=[Company.STATUS_PENDING, Company.STATUS_FLAGGED],
        is_locked=False, careers_url='',
    ).order_by(F('llm_enriched_at').asc(nulls_first=True), 'pk')


def enrich_existing_companies(user, companies, echo=None):
    """
    Runs the search-model lookup over already-listed `companies`, billed to
    `user`'s own key. Locked companies are skipped. Fills blank fields only
    (nothing a human or the posting URL already set is overwritten), and only
    a native-ATS careers URL promotes a company to enriched — see the module
    docstring. A failure on one company is reported and skipped.

    Raises MigrationConfigError up front (see prepare_search_model).
    Returns {'processed', 'filled', 'no_data', 'failed', 'skipped_locked'}.
    """
    def _echo(message, level='info'):
        if echo:
            echo(message, level)

    service, search_model = prepare_search_model(user)
    companies = list(companies)
    total = len(companies)
    processed = filled = no_data = failed = skipped_locked = 0
    for i, company in enumerate(companies, start=1):
        if company.is_locked:
            skipped_locked += 1
            continue
        processed += 1
        try:
            fields = enrich_company_via_search_model(company, user, service, search_model)
        except Exception as exc:
            failed += 1
            logger.warning('Search-model enrichment failed for %s: %s', company.name, exc)
            _echo(f'[{i}/{total}] {company.name}: failed ({exc})', 'warning')
            continue
        gained = [f for f in fields if f != 'llm_enriched_at']
        if gained:
            filled += 1
            _echo(f'[{i}/{total}] {company.name}: filled {", ".join(gained)}')
        else:
            no_data += 1
            _echo(f'[{i}/{total}] {company.name}: model had nothing new', 'warning')
    return {'processed': processed, 'filled': filled, 'no_data': no_data,
            'failed': failed, 'skipped_locked': skipped_locked}


def migrate_application_companies(user, limit=None, echo=None):
    """
    Creates and LLM-enriches every company `user`'s applications name that
    isn't on the Company list yet. A model failure on one company is
    reported and skipped — the row is still created (pending, for the Brave
    sweep to pick up) so the migration never leaves an application's company
    missing just because enrichment hiccuped.

    Raises MigrationConfigError up front if the user has no search/utility model or
    no OpenRouter key, since every call would fail the same way.

    Returns {'missing', 'created', 'enriched', 'failed'}.
    """
    def _echo(message, level='info'):
        if echo:
            echo(message, level)

    service, search_model = prepare_search_model(user)

    missing = find_missing_companies(user)
    if limit is not None:
        missing = missing[:limit]
    total = len(missing)
    _echo(f'{total} application compan{"y" if total == 1 else "ies"} not on the company list...')

    created = enriched = failed = 0
    for i, entry in enumerate(missing, start=1):
        company, was_created = record_company_from_job_description(entry['name'], job_url=entry['job_url'])
        if company is None:
            continue
        if was_created:
            created += 1
        try:
            fields = enrich_company_via_search_model(
                company, user, service, search_model, job_url=entry['job_url'],
            )
        except Exception as exc:
            failed += 1
            logger.warning('Search-model enrichment failed for %s: %s', company.name, exc)
            _echo(f'[{i}/{total}] {company.name}: created, enrichment failed ({exc})', 'warning')
            continue
        enriched += 1
        _echo(f'[{i}/{total}] {company.name}: filled {", ".join(f for f in fields if f != "llm_enriched_at") or "nothing"}')

    return {'missing': total, 'created': created, 'enriched': enriched, 'failed': failed}
