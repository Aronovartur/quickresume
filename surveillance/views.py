import io
import json

from django.db import transaction
from django.db.models import Q
from django.contrib import messages
from django.core.paginator import Paginator
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .forms import (
    JobSourceForm, CompanyForm, CompanyEditForm, BulkCompanyForm, CompanyCsvImportForm,
    CompanyJsonImportForm, CompanyDiscoveryPromptForm,
)
from .models import JobSource, Company, CompanyDiscoveryRequest, CronJobRun, Job
from .services.ats_detect import KNOWN_ATS_TYPES, detect_ats_from_url, extract_ashby_org, extract_bamboohr_org, extract_greenhouse_token, extract_lever_org, extract_rippling_org, extract_smartrecruiters_org
from .services.workday import parse_workday_company
from .services.company_import import CsvImportError, import_companies, parse_csv_rows
from .services.application_company_migration import (
    MigrationConfigError, companies_needing_llm_enrichment, enrich_existing_companies,
    find_missing_companies, migrate_application_companies,
)
from .services.company_export_import import JsonImportError, export_companies, import_companies_json, parse_json_rows
from .services.company_intake import apply_careers_url, extract_domain_hint, normalize_company_name
from .services.company_brave_lookup import (
    BraveQuotaExceededError, CompanyLookupError, enrich_company_via_brave,
)
from .services.enrichment import transition_status
from .services.job_filters import (
    MAX_AGE_CHOICES, STALE_AFTER_DAYS, apply_filters, newest_first, parse_filters,
)
from .services.job_ranking import pick_master_resume, rank as rank_jobs, score_jobs
from .services.semantic_ranking import EmbeddingError, rank_by_similarity
from .services.keys import get_brave_search_api_key
from .services.custom_scraper import ScrapeError, run_custom_scrape
from .services.job_runner import AVAILABLE_COMMANDS, EXCLUSIVE_COMMAND_NAMES, UnknownCommandError, launch_company_discovery, launch_company_scrape, launch_job
from workers.services.runner import JobAlreadyRunningError, stop_job

CUSTOM_SCRAPE_BATCH_SIZE = 15
LLM_ENRICH_BATCH_SIZE = 25
APPLICATION_MIGRATE_BATCH_SIZE = 25

# ---------------------------------------------------------------------------
# Job Sources — shared across all users, any authenticated user may manage them
# ---------------------------------------------------------------------------

def source_list(request):
    sources = JobSource.objects.all()
    return render(request, 'surveillance/source_list.html', {
        'sources': sources,
    })


def source_create(request):
    if request.method == 'POST':
        form = JobSourceForm(request.POST)
        if form.is_valid():
            source = form.save(commit=False)
            source.owner = request.user
            source.save()
            messages.success(request, f'Job source "{source.name}" added.')
            return redirect('surveillance_source_list')
    else:
        form = JobSourceForm()
    return render(request, 'surveillance/source_form.html', {
        'form': form,
        'action': 'Add',
        'title': 'Add Job Source',
    })


def source_edit(request, pk):
    source = get_object_or_404(JobSource, pk=pk)
    if request.method == 'POST':
        form = JobSourceForm(request.POST, instance=source)
        if form.is_valid():
            form.save()
            messages.success(request, f'Job source "{source.name}" updated.')
            return redirect('surveillance_source_list')
    else:
        form = JobSourceForm(instance=source)
    return render(request, 'surveillance/source_form.html', {
        'form': form,
        'action': 'Update',
        'title': f'Edit: {source.name}',
    })


def source_delete(request, pk):
    source = get_object_or_404(JobSource, pk=pk)
    name = str(source)
    source.delete()
    messages.success(request, f'Job source "{name}" deleted.')
    return redirect('surveillance_source_list')


# ---------------------------------------------------------------------------
# Companies — shared registry driving Greenhouse token discovery + scraping
# ---------------------------------------------------------------------------

def company_list(request):
    companies = Company.objects.all()
    return render(request, 'surveillance/company_list.html', {
        'companies': companies,
    })


DETAIL_JOBS_LIMIT = 25
DETAIL_LOG_LIMIT = 10


def company_detail(request, pk):
    company = get_object_or_404(Company, pk=pk)
    jobs = company.jobs.all()[:DETAIL_JOBS_LIMIT]
    total_job_count = company.jobs.count()
    enrichment_logs = company.enrichment_logs.all()[:DETAIL_LOG_LIMIT]
    hint_domain = extract_domain_hint(company.name) or extract_domain_hint(company.website_url)
    return render(request, 'surveillance/company_detail.html', {
        'company': company,
        'jobs': jobs,
        'total_job_count': total_job_count,
        'enrichment_logs': enrichment_logs,
        'hint_domain': hint_domain,
    })


def company_create(request):
    if request.method == 'POST':
        form = CompanyForm(request.POST)
        if form.is_valid():
            company = form.save()
            messages.success(request, f'Company "{company.name}" added — pending token discovery.')
            return redirect('surveillance_company_list')
    else:
        form = CompanyForm()
    return render(request, 'surveillance/company_form.html', {
        'form': form,
        'action': 'Add',
        'title': 'Add Company',
    })


#: Fields a lock freezes — everything the enrichment pipelines write to.
#: Name/city/province stay editable even while locked; those aren't what a
#: lock is protecting.
LOCKED_FIELD_NAMES = ['website_url', 'careers_url', 'ats_type', 'greenhouse_token', 'scrape_instructions']


def _disable_locked_fields(form, company):
    """
    Marks the URL/ATS fields as Django-disabled on a bound or unbound
    CompanyEditForm when `company` is locked. A disabled form field always
    cleans to its initial value (the instance's current value) regardless
    of what's in the submitted POST data, so this is what actually enforces
    the lock server-side — the template's readonly styling is just the
    visual echo of this.
    """
    if company.is_locked:
        for field in LOCKED_FIELD_NAMES:
            form.fields[field].disabled = True


def company_edit(request, pk):
    company = get_object_or_404(Company, pk=pk)
    if request.method == 'POST':
        form = CompanyEditForm(request.POST, instance=company)
        _disable_locked_fields(form, company)
        if form.is_valid():
            company = form.save(commit=False)

            if company.is_locked:
                # Frozen: whatever else changed (name/city/province) is
                # already applied above; the locked fields cleaned to their
                # existing values, so there's nothing more to guard here.
                company.save()
                messages.success(
                    request,
                    f'Company "{company.name}" updated. It is locked, so its URL/ATS fields '
                    'were left unchanged — unlock it first to edit those.',
                )
                return redirect('surveillance_company_detail', pk=company.pk)

            # An explicit ats_type in the form is authoritative — this page
            # exists specifically so a wrong or missing value can be corrected
            # by hand. Auto-detection from the URL only fills the gap when
            # the field was left blank.
            if not company.ats_type:
                detected = detect_ats_from_url(company.careers_url)
                if detected:
                    company.ats_type = detected

            company.save()

            careers_url_changed = 'careers_url' in form.changed_data and bool(company.careers_url)
            if careers_url_changed:
                apply_careers_url(company, keep_ats='ats_type' in form.changed_data)

            # A manually-supplied token/URL is what actually makes a company
            # usable by the scrape pipeline — promote it the same way the
            # automated paths do, with a proper audit entry, but never
            # demote: leaving ATS/URL blank or changing them away from a
            # supported ATS here doesn't touch an already-enriched status.
            if company.enrichment_status != Company.STATUS_ENRICHED:
                token = ''
                if company.ats_type == 'Greenhouse':
                    token = company.greenhouse_token or extract_greenhouse_token(company.careers_url)
                    if token and not company.greenhouse_token:
                        company.greenhouse_token = token
                        company.save(update_fields=['greenhouse_token'])
                elif company.ats_type == 'Lever':
                    token = extract_lever_org(company.careers_url)
                elif company.ats_type == 'Ashby':
                    token = extract_ashby_org(company.careers_url)
                elif company.ats_type == 'Workday':
                    workday_config = parse_workday_company(company.careers_url)
                    token = workday_config['cxs_url'] if workday_config else ''
                elif company.ats_type == 'BambooHR':
                    token = extract_bamboohr_org(company.careers_url)
                elif company.ats_type == 'SmartRecruiters':
                    token = extract_smartrecruiters_org(company.careers_url)
                elif company.ats_type == 'Rippling':
                    token = extract_rippling_org(company.careers_url)

                if token:
                    transition_status(
                        company, Company.STATUS_ENRICHED,
                        reason=f'Manually set to {company.ats_type} with token "{token}" via the edit form',
                        extra_fields=[],
                    )
                elif company.careers_url and company.scrape_instructions:
                    # No native token, but a human has given the custom AI
                    # scraper everything it needs — that's just as scrapable,
                    # and marking it so keeps the Brave enrichment queryset
                    # (pending/flagged) from spending a paid lookup on a
                    # company that's already sorted.
                    transition_status(
                        company, Company.STATUS_ENRICHED,
                        reason='Careers URL and scrape instructions set by hand via the edit form',
                        extra_fields=[],
                    )

            messages.success(request, f'Company "{company.name}" updated.')
            if careers_url_changed:
                _start_careers_scrape(request, company)
            return redirect('surveillance_company_detail', pk=company.pk)
    else:
        form = CompanyEditForm(instance=company)
        _disable_locked_fields(form, company)
    return render(request, 'surveillance/company_edit_form.html', {
        'form': form,
        'company': company,
        'known_ats_types': KNOWN_ATS_TYPES,
    })


def _start_careers_scrape(request, company):
    """Kick off the background scrape that follows a careers-URL change, and say so."""
    try:
        launch_company_scrape(company, user=request.user)
    except OSError:
        messages.warning(request, f'{company.name}: the background scrape could not start — use Scrape Now.')
    else:
        messages.info(request, f'Scraping {company.name}\'s careers page in the background — refresh in a moment for jobs.')


@require_POST
def company_set_careers_url(request, pk):
    """
    One-field quick edit for the careers URL, from the company page. Saves
    the URL, re-detects the ATS from it, marks the company scrapable and
    starts a background scrape — so fixing a wrong URL is one paste and one
    click, not a trip through the full edit form.
    """
    company = get_object_or_404(Company, pk=pk)
    if company.is_locked:
        messages.error(request, f'{company.name} is locked — unlock it before changing its careers URL.')
        return redirect('surveillance_company_detail', pk=company.pk)

    url = request.POST.get('careers_url', '').strip()
    if url and '://' not in url:
        url = f'https://{url}'
    try:
        URLValidator(schemes=['http', 'https'])(url) if url else None
    except ValidationError:
        messages.error(request, f'"{url}" is not a valid URL.')
        return redirect('surveillance_company_detail', pk=company.pk)

    if url == company.careers_url:
        messages.info(request, 'Careers URL is unchanged.')
        return redirect('surveillance_company_detail', pk=company.pk)

    company.careers_url = url
    company.save(update_fields=['careers_url'])
    if not url:
        messages.success(request, f'Careers URL cleared for {company.name}.')
        return redirect('surveillance_company_detail', pk=company.pk)

    apply_careers_url(company)
    messages.success(request, f'Careers URL updated — detected ATS: {company.ats_type or "none (custom scraper)"}.')
    _start_careers_scrape(request, company)
    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_lock_toggle(request, pk):
    """
    Flips Company.is_locked. While locked: enrich_company_via_brave refuses
    to run, apply_ats_url (the job-description intake path) leaves the
    company alone, the CSV importer skips it, and the edit form won't save
    changes to its URL/ATS fields — see LOCKED_FIELD_NAMES above and the
    corresponding checks in services/company_brave_lookup.py,
    services/company_intake.py, and services/company_import.py.
    """
    company = get_object_or_404(Company, pk=pk)
    company.is_locked = not company.is_locked
    company.locked_at = timezone.now() if company.is_locked else None
    company.save(update_fields=['is_locked', 'locked_at'])

    if company.is_locked:
        messages.success(request, f'{company.name} is now locked — enrichment and URL/ATS edits are blocked until unlocked.')
    else:
        messages.success(request, f'{company.name} is now unlocked.')
    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_delete(request, pk):
    """
    Removes a company from the shared list. Companies are shared across all
    users, and deleting one cascades to its scraped jobs, enrichment log and
    cron runs, so two cases are refused: a locked company (locked means "stop
    touching it" — unlock it first) and one with a scrape running right now
    (its CronJobRun would be deleted out from under the worker).

    Note a company named by a saved job description or application comes
    back on the watch list the next time one of those is saved or
    watch_companies_from_jds runs; this removes it from the list, it doesn't
    blocklist the name.
    """
    company = get_object_or_404(Company, pk=pk)
    if company.is_locked:
        messages.error(request, f'{company.name} is locked — unlock it before deleting.')
        return redirect('surveillance_company_detail', pk=company.pk)
    if company.cron_runs.filter(status=CronJobRun.STATUS_RUNNING).exists():
        messages.error(request, f'{company.name} is being scraped right now — try again once it finishes.')
        return redirect('surveillance_company_detail', pk=company.pk)

    name = company.name
    job_count = company.jobs.count()
    company.delete()
    messages.success(
        request,
        f'Deleted {name}' + (f' and its {job_count} scraped job{"" if job_count == 1 else "s"}.' if job_count else '.'),
    )
    return redirect('surveillance_company_list')


@require_POST
def company_set_status(request, pk):
    """
    Manually overrides enrichment_status from the company detail page — the
    escape hatch for a company stuck `flagged`/`manual_review` that a human
    has actually confirmed is scrapable (or wants to park), without needing
    to fake a token change through the edit form to trigger auto-promotion.
    Goes through transition_status so the change lands in EnrichmentLog like
    every automated transition does.
    """
    company = get_object_or_404(Company, pk=pk)
    valid_statuses = dict(Company.ENRICHMENT_STATUS_CHOICES)
    new_status = request.POST.get('enrichment_status', '')

    if new_status not in valid_statuses:
        messages.error(request, f'"{new_status}" is not a valid enrichment status.')
    elif new_status == company.enrichment_status:
        messages.info(request, f'{company.name} is already {valid_statuses[new_status]}.')
    else:
        transition_status(
            company, new_status,
            reason=f'Manually set to {valid_statuses[new_status]} from the company page',
            extra_fields=[],
        )
        messages.success(request, f'{company.name} is now {valid_statuses[new_status]}.')

    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_scrape_now(request, pk):
    company = get_object_or_404(Company, pk=pk)
    if not company.careers_url or not company.scrape_instructions:
        messages.error(request, f'{company.name} needs both a careers URL and scrape instructions set first.')
        return redirect('surveillance_company_detail', pk=company.pk)

    try:
        jobs = run_custom_scrape(company, user=request.user)
    except ScrapeError as exc:
        messages.error(request, f'{company.name}: {exc}')
    else:
        messages.success(request, f'{company.name}: found {len(jobs)} job(s).')

    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_enrich_now(request, pk):
    """Runs the Brave Answers company lookup for a single company, from its detail page."""
    company = get_object_or_404(Company, pk=pk)
    if not get_brave_search_api_key(request.user):
        messages.error(request, 'No Brave Search API key configured (Settings page or BRAVE_SEARCH_API_KEY env var).')
        return redirect('surveillance_company_detail', pk=company.pk)

    try:
        result = enrich_company_via_brave(company, user=request.user)
    except CompanyLookupError as exc:
        messages.error(request, f'{company.name}: {exc}')
    else:
        if result['website_url'] or result['careers_url'] or result['ats_type']:
            messages.success(request, f'{company.name}: enriched via Brave Answers.')
        else:
            messages.warning(request, f'{company.name}: Brave Answers returned no usable data.')

    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_enrich_llm_now(request, pk):
    """
    Search-model lookup for one company, from its detail page. Manual, billed
    to the clicking user's own OpenRouter key (Settings: Search Model).
    """
    company = get_object_or_404(Company, pk=pk)
    if company.is_locked:
        messages.error(request, f'{company.name} is locked — unlock it before enriching.')
        return redirect('surveillance_company_detail', pk=company.pk)
    try:
        result = enrich_existing_companies(request.user, [company])
    except MigrationConfigError as exc:
        messages.error(request, str(exc))
    else:
        if result['failed']:
            messages.error(request, f'{company.name}: the search model call failed — see the server log.')
        elif result['filled']:
            messages.success(request, f'{company.name}: filled in from the search model — verify the URLs before relying on them.')
        else:
            messages.warning(request, f'{company.name}: the search model had nothing new to add.')
    return redirect('surveillance_company_detail', pk=company.pk)


@require_POST
def company_enrich_llm_bulk(request):
    """
    Search-model lookup for up to LLM_ENRICH_BATCH_SIZE listed companies that
    still lack a careers URL. Manual and capped per click, billed to the
    clicking user's own key.
    """
    batch = list(companies_needing_llm_enrichment()[:LLM_ENRICH_BATCH_SIZE])
    if not batch:
        messages.info(request, 'No companies are missing a careers URL.')
        return redirect('surveillance_company_list')
    try:
        result = enrich_existing_companies(request.user, batch)
    except MigrationConfigError as exc:
        messages.error(request, str(exc))
        return redirect('surveillance_company_list')

    remaining = companies_needing_llm_enrichment().count()
    text = (
        f'Search model filled in {result["filled"]} of {result["processed"]} compan'
        f'{"y" if result["processed"] == 1 else "ies"}'
        + (f', {result["no_data"]} had nothing new' if result['no_data'] else '')
        + (f', {result["failed"]} failed' if result['failed'] else '')
        + f'. {remaining} still missing a careers URL. Verify the URLs before relying on them.'
    )
    (messages.warning if result['failed'] else messages.success)(request, text)
    return redirect('surveillance_company_list')


@require_POST
def company_scrape_bulk(request):
    """
    Runs the custom AI scraper for up to CUSTOM_SCRAPE_BATCH_SIZE companies
    that have both careers_url and scrape_instructions set. Unlike the LLM
    enrich button, this re-runs every eligible company each click (no "already
    done" gate) since the point is catching new postings, not a one-time fill.
    """
    queryset = Company.objects.exclude(careers_url='').exclude(scrape_instructions='')
    remaining_before = queryset.count()
    batch = list(queryset[:CUSTOM_SCRAPE_BATCH_SIZE])

    succeeded = 0
    failed = 0
    total_jobs = 0
    for company in batch:
        try:
            jobs = run_custom_scrape(company, user=request.user)
        except ScrapeError as exc:
            failed += 1
            messages.warning(request, f'{company.name}: {exc}')
        else:
            succeeded += 1
            total_jobs += len(jobs)

    if succeeded or failed:
        remainder = remaining_before - len(batch)
        messages.success(
            request,
            f'Scraped {succeeded} compan{"y" if succeeded == 1 else "ies"} '
            f'({total_jobs} jobs found)' + (f', {failed} failed' if failed else '')
            + (f'. {remainder} more not yet run this batch — click again.' if remainder > 0 else '.'),
        )
    else:
        messages.info(request, 'No companies have both a careers URL and scrape instructions set.')

    return redirect('surveillance_company_list')


def company_bulk_create(request):
    if request.method == 'POST':
        form = BulkCompanyForm(request.POST)
        if form.is_valid():
            names = [n.strip() for n in form.cleaned_data['names'].split(',') if n.strip()]

            # Dedup on the normalized identity key, not the raw name, so
            # pasting "Acme Corp, Acme Inc." adds one company rather than
            # two — and matches an existing "ACME" if we already track it.
            seen_keys = set()
            deduped_names = []
            for name in names:
                key = normalize_company_name(name)
                if key not in seen_keys:
                    seen_keys.add(key)
                    deduped_names.append(name)

            existing_keys = set(Company.objects.values_list('name_key', flat=True))

            to_create = [
                Company(name=name, name_key=normalize_company_name(name))
                for name in deduped_names
                if normalize_company_name(name) not in existing_keys
            ]
            skipped_count = len(deduped_names) - len(to_create)

            # bulk_create bypasses Company.save(), so name_key is set above
            # by hand — it must never be left blank or the row becomes
            # invisible to every lookup that goes through name_key.
            Company.objects.bulk_create(to_create)

            if to_create:
                messages.success(request, f'Added {len(to_create)} companies as pending.')
            if skipped_count:
                messages.info(request, f'Skipped {skipped_count} that already existed.')
            if not deduped_names:
                messages.warning(request, 'No company names found in the input.')

            return redirect('surveillance_company_list')
    else:
        form = BulkCompanyForm()
    return render(request, 'surveillance/company_bulk_form.html', {
        'form': form,
    })


def company_import_csv(request):
    if request.method == 'POST':
        form = CompanyCsvImportForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded = form.cleaned_data['csv_file']

            try:
                decoded = uploaded.read().decode('utf-8-sig')
            except UnicodeDecodeError:
                messages.error(
                    request,
                    'File is not valid UTF-8. Re-save it as UTF-8 (e.g. Excel: '
                    'Save As > CSV UTF-8) and try again.',
                )
                return redirect('surveillance_company_import_csv')

            try:
                rows = parse_csv_rows(io.StringIO(decoded))
            except CsvImportError as exc:
                messages.error(request, str(exc))
                return redirect('surveillance_company_import_csv')

            stats = import_companies(rows)
            return render(request, 'surveillance/company_import_results.html', {
                'stats': stats,
                'by_ats_sorted': stats['by_ats'].most_common(),
            })
    else:
        form = CompanyCsvImportForm()
    return render(request, 'surveillance/company_import_form.html', {
        'form': form,
    })


def company_export_json(request):
    """Downloads every company and every field it carries as a JSON array — a backup/clone source for company_import_json."""
    payload = json.dumps(export_companies(), indent=2)
    filename = f'companies-{timezone.now():%Y%m%d-%H%M%S}.json'
    response = HttpResponse(payload, content_type='application/json')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def company_import_json(request):
    if request.method == 'POST':
        form = CompanyJsonImportForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded = form.cleaned_data['json_file']
            mode = form.cleaned_data['mode']

            try:
                decoded = uploaded.read().decode('utf-8-sig')
            except UnicodeDecodeError:
                messages.error(request, 'File is not valid UTF-8.')
                return redirect('surveillance_company_import_json')

            try:
                rows = parse_json_rows(decoded)
            except JsonImportError as exc:
                messages.error(request, str(exc))
                return redirect('surveillance_company_import_json')

            stats = import_companies_json(rows, mode=mode)
            return render(request, 'surveillance/company_import_json_results.html', {
                'stats': stats,
                'mode': mode,
            })
    else:
        form = CompanyJsonImportForm()
    return render(request, 'surveillance/company_import_json_form.html', {
        'form': form,
    })


@require_POST
def company_migrate_from_applications(request):
    """
    Adds every company the user's applications name but the Company list
    lacks, each enriched with the user's own OpenRouter key and search
    model (see services/application_company_migration.py). Capped per click
    for the same reason as company_llm_enrich_bulk: one live model call per
    company inside the request. The migrate_application_companies management
    command is the uncapped path.
    """
    try:
        result = migrate_application_companies(request.user, limit=APPLICATION_MIGRATE_BATCH_SIZE)
    except MigrationConfigError as exc:
        messages.error(request, str(exc))
        return redirect('surveillance_company_list')

    if not result['missing']:
        messages.info(request, 'Every company on your applications is already on the list.')
        return redirect('surveillance_company_list')

    remaining = len(find_missing_companies(request.user))
    text = f'Added {result["created"]} compan{"y" if result["created"] == 1 else "ies"} from your applications'
    if result['failed']:
        text += f' ({result["failed"]} could not be enriched and are left pending for the Brave sweep)'
    text += f'. {remaining} left — click again to continue.' if remaining else '. All caught up.'
    (messages.warning if result['failed'] else messages.success)(request, text)
    return redirect('surveillance_company_list')


@require_POST
def company_llm_enrich_bulk(request):
    """
    Runs the Brave Answers company lookup (company_brave_lookup.py) for up
    to LLM_ENRICH_BATCH_SIZE pending/flagged companies. Capped per click,
    same reasoning as company_scrape_bulk below: each company costs a live
    Brave Answers call and there's no background task queue here, so an
    unbounded batch risks running past the server's request timeout. This
    button is for a quick manual top-up — the `enrich_companies_via_brave`
    management command (no cap, meant to run on a schedule outside the
    request cycle) is the real path for working through a large backlog.
    """
    if not get_brave_search_api_key(request.user):
        messages.error(request, 'No Brave Search API key configured (Settings page or BRAVE_SEARCH_API_KEY env var).')
        return redirect('surveillance_company_list')

    queryset = Company.objects.filter(
        enrichment_status__in=[Company.STATUS_PENDING, Company.STATUS_FLAGGED],
        is_locked=False,
    )
    remaining_before = queryset.count()
    batch = list(queryset[:LLM_ENRICH_BATCH_SIZE])

    succeeded = 0
    no_data = 0
    failed = 0
    for company in batch:
        try:
            result = enrich_company_via_brave(company, user=request.user)
        except BraveQuotaExceededError as exc:
            # Every remaining company in the batch would fail identically —
            # stop rather than spending the rest of the click on doomed calls.
            messages.error(request, str(exc))
            break
        except CompanyLookupError as exc:
            failed += 1
            messages.warning(request, f'{company.name}: {exc}')
        else:
            if result['website_url'] or result['careers_url'] or result['ats_type']:
                succeeded += 1
            else:
                no_data += 1

    remaining_after = remaining_before - succeeded - no_data - failed
    if succeeded or no_data or failed:
        messages.success(
            request,
            f'Enriched {succeeded} compan{"y" if succeeded == 1 else "ies"}'
            + (f', {no_data} returned no usable data (Brave Search found nothing usable)' if no_data else '')
            + (f', {failed} failed' if failed else '')
            + (f'. {remaining_after} left — click again to continue.' if remaining_after > 0 else '. All caught up.'),
        )
    else:
        messages.info(request, 'No companies needed enrichment.')

    return redirect('surveillance_company_list')


def company_discover_prompt(request):
    if request.method == 'POST':
        form = CompanyDiscoveryPromptForm(request.POST)
        if form.is_valid():
            discovery_request = CompanyDiscoveryRequest.objects.create(
                owner=request.user if request.user.is_authenticated else None,
                prompt=form.cleaned_data['prompt'],
                use_perplexity=form.cleaned_data['use_perplexity'],
            )
            try:
                launch_company_discovery(discovery_request, user=request.user)
            except JobAlreadyRunningError as exc:
                # Nothing has actually run yet — drop the empty request rather
                # than leaving an orphan row with no results in the history list.
                discovery_request.delete()
                messages.error(request, str(exc))
            else:
                return redirect('surveillance_company_discovery_detail', pk=discovery_request.pk)
    else:
        form = CompanyDiscoveryPromptForm()
    return render(request, 'surveillance/company_discover_form.html', {
        'form': form,
    })


def company_discovery_detail(request, pk):
    discovery_request = get_object_or_404(
        CompanyDiscoveryRequest.objects.select_related('cron_job_run'), pk=pk,
    )
    created_names_lower = {
        name.lower() for name in discovery_request.created_companies.values_list('name', flat=True)
    }
    discovered_items = [
        {**item, 'was_created': (item.get('name') or '').strip().lower() in created_names_lower}
        for item in discovery_request.discovered_payload
    ]
    # Queries the model generated but hasn't been searched yet (run is still
    # in progress) — search_log only has an entry for each query already run.
    pending_queries = discovery_request.generated_queries[len(discovery_request.search_log):]
    return render(request, 'surveillance/company_discovery_detail.html', {
        'discovery_request': discovery_request,
        'discovered_items': discovered_items,
        'pending_queries': pending_queries,
    })


def company_discovery_list(request):
    discovery_requests = (
        CompanyDiscoveryRequest.objects
        .select_related('cron_job_run', 'owner')
        .prefetch_related('created_companies')
    )
    return render(request, 'surveillance/company_discovery_list.html', {
        'discovery_requests': discovery_requests,
    })


# ---------------------------------------------------------------------------
# Jobs — sourced from Greenhouse, shared across all users
# ---------------------------------------------------------------------------

JOBS_PER_PAGE = 50
MAX_RANKED_JOBS = 1000


def job_list(request):
    """
    Sourced jobs, filtered (location defaults to Canada — see
    services/job_filters.py) and optionally ranked against one of the user's
    master resumes by free keyword coverage (services/job_ranking.py; no
    model is called).
    """
    filters = parse_filters(request.GET)
    jobs = newest_first(apply_filters(Job.objects.select_related('company'), filters))
    total = jobs.count()

    master = None
    masters = []
    unscored = 0
    ranked_capped = False
    if request.user.is_authenticated:
        from resume.models import MasterResume
        masters = list(MasterResume.objects.filter(owner=request.user, is_active=True).order_by('-is_default', '-updated_at'))
        master = pick_master_resume(request.user, filters['resume'])

    semantic = False
    semantic_error = ''
    ordered = None
    if filters['sort'] == 'semantic' and master:
        candidates = list(jobs[:MAX_RANKED_JOBS])
        ranked_capped = total > MAX_RANKED_JOBS
        try:
            ordered, unscored = rank_by_similarity(request.user, master, candidates)
            semantic = True
        except EmbeddingError as exc:
            semantic_error = str(exc)
    elif filters['sort'] == 'match' and master:
        candidates = list(jobs[:MAX_RANKED_JOBS])
        ranked_capped = total > MAX_RANKED_JOBS
        ordered, unscored = rank_jobs(candidates, master)

    if ordered is not None:
        page = Paginator(ordered, JOBS_PER_PAGE).get_page(request.GET.get('page'))
    else:
        filters['sort'] = 'newest'
        page = Paginator(jobs, JOBS_PER_PAGE).get_page(request.GET.get('page'))
        if master:
            unscored = score_jobs(list(page.object_list), master)

    query = request.GET.copy()
    query.pop('page', None)
    return render(request, 'surveillance/job_list.html', {
        'page': page,
        'total': total,
        'filters': filters,
        'master': master,
        'masters': masters,
        'unscored': unscored,
        'semantic': semantic,
        'semantic_error': semantic_error,
        'ranked_capped': ranked_capped,
        'max_ranked': MAX_RANKED_JOBS,
        'query': query.urlencode(),
        'max_age_choices': MAX_AGE_CHOICES,
        'stale_after_days': STALE_AFTER_DAYS,
        'work_mode_choices': Job.WORK_MODE_CHOICES,
        'source_choices': Job.SOURCE_CHOICES,
    })


def job_detail(request, pk):
    """Show a shared sourced job before a user imports a private copy."""
    job = get_object_or_404(Job.objects.select_related('company'), pk=pk)
    return render(request, 'surveillance/job_detail.html', {'job': job})


@require_POST
def create_job_description_from_job(request, pk):
    """Spin a sourced Job into a resume.JobDescription owned by the current user."""
    job = get_object_or_404(Job, pk=pk)
    from resume.models import Application, JobDescription

    jd = JobDescription.objects.create(
        owner=request.user,
        title=job.title,
        company=job.company.name,
        content=job.content or job.title,
        url=job.url,
    )
    Application.objects.create(job_description=jd, owner=request.user)
    messages.success(request, f'Created job description "{jd.title}" — ready to tailor a resume.')
    return redirect(f'/generate/?jd={jd.pk}')


# ---------------------------------------------------------------------------
# Cron Jobs — trigger/monitor/stop surveillance pipeline commands. Each is a
# real OS subprocess (see services/job_runner.py) — only one runs at a time,
# system-wide, since SQLite is a single-writer database.
# ---------------------------------------------------------------------------

CRON_HISTORY_LIMIT = 20


def cron_dashboard(request):
    commands = []
    for name, label, help_text in AVAILABLE_COMMANDS:
        commands.append({
            'name': name,
            'label': label,
            'help_text': help_text,
            'latest': CronJobRun.objects.filter(command_name=name).first(),
        })

    # Scoped to EXCLUSIVE_COMMAND_NAMES (pipeline commands) rather than every
    # CronJobRun: batch_generate_resumes runs are per-user LLM calls, not
    # shared pipeline maintenance, so they don't belong on this shared ops
    # dashboard's "what's running" banner or history.
    return render(request, 'surveillance/cron_dashboard.html', {
        'commands': commands,
        'running_job': CronJobRun.objects.filter(
            status=CronJobRun.STATUS_RUNNING, command_name__in=EXCLUSIVE_COMMAND_NAMES,
        ).first(),
        'recent_runs': CronJobRun.objects.filter(
            command_name__in=EXCLUSIVE_COMMAND_NAMES,
        )[:CRON_HISTORY_LIMIT],
    })


def cron_status(request):
    """JSON polling endpoint the dashboard's live progress bar reads from."""
    running_job = CronJobRun.objects.filter(
        status=CronJobRun.STATUS_RUNNING, command_name__in=EXCLUSIVE_COMMAND_NAMES,
    ).first()
    if running_job is None:
        return JsonResponse({'running': False})
    return JsonResponse({
        'running': True,
        'id': running_job.id,
        'command_name': running_job.command_name,
        'current': running_job.current,
        'total': running_job.total,
        'current_label': running_job.current_label,
        'started_at': running_job.started_at.isoformat(),
    })


@require_POST
def cron_trigger(request, command_name):
    try:
        launch_job(command_name, user=request.user)
    except UnknownCommandError:
        messages.error(request, f'Unknown command "{command_name}".')
    except JobAlreadyRunningError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'Started {command_name}.')
    return redirect('surveillance_cron_dashboard')


@require_POST
def cron_stop(request, pk):
    job_run = get_object_or_404(CronJobRun.objects.filter(
        Q(command_name__in=[name for name, _, _ in AVAILABLE_COMMANDS]) | Q(triggered_by=request.user)), pk=pk)
    if job_run.status != CronJobRun.STATUS_RUNNING:
        messages.info(request, f'{job_run.command_name} is not running.')
    else:
        stop_job(job_run)
        messages.success(request, f'Stopped {job_run.command_name}.')
    return redirect('surveillance_cron_dashboard')


@require_POST
@transaction.atomic
def cron_force_reset(request, pk):
    """Manual recovery for a worker known to be stopped, including pre-lease runs."""
    job_run = get_object_or_404(CronJobRun.objects.select_for_update().filter(
        Q(command_name__in=[name for name, _, _ in AVAILABLE_COMMANDS]) | Q(triggered_by=request.user)), pk=pk)
    if job_run.status == CronJobRun.STATUS_RUNNING:
        job_run.status = CronJobRun.STATUS_FAILED
        job_run.error_message = 'Manually force-reset from the Cron Jobs page.'
        job_run.finished_at = timezone.now()
        job_run.save(update_fields=['status', 'error_message', 'finished_at'])
        from workers.services.lifecycle import mark_interrupted_items
        mark_interrupted_items(job_run.pk)
        messages.success(request, f'Force-reset {job_run.command_name}.')
    else:
        messages.info(request, f'{job_run.command_name} is not stuck running.')
    return redirect('surveillance_cron_dashboard')
