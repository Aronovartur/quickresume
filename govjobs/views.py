"""HTTP surface for govjobs: the browser capture endpoint, and the
Government JDs pages that browse what both sources have collected."""
import json
import logging
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import localtime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit
from surveillance.services.semantic_ranking import EmbeddingError

from .models import GovJobPosting, GovJobsRunRequest
from .services import assessment, external_jd, fit, listing_type, pipeline
from .services.capture import CaptureError, normalise
from .services.handoff import mark_fed
from .services.ingest import RunStats, existing_ids, upsert

logger = logging.getLogger('govjobs')

MAX_POSTINGS_PER_REQUEST = 200


def _authenticate(request):
    """Same contract as resume.views.job_description_push.

    The extension's background worker has no Django session, so the user's own
    JDPushToken stands in for session/CSRF auth. Returning True/False rather
    than a user because GovJobPosting rows are not owned per-user — they are a
    shared pool that QuickResume draws from.
    """
    provided = request.headers.get('X-API-Key', '')
    if provided:
        from resume.models import JDPushToken
        if JDPushToken.objects.filter(token=provided).exists():
            return True
    return bool(getattr(settings, 'LOCAL_MODE', False))


@ratelimit(key='ip', rate='30/m', method='POST', block=True)
@csrf_exempt
@require_POST
def capture(request):
    """Accept postings captured from the user's browser on the OPS board.

    Body: {"source": "gojobs_on", "postings": [ {...}, ... ]} — or a single
    posting object, which is treated as a one-item batch.

    Rejecting the whole batch because one posting is malformed would lose the
    good ones, so each is validated independently and the response reports what
    happened to each.
    """
    if not _authenticate(request):
        return JsonResponse({'error': 'Unauthorized'}, status=401)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    if isinstance(data, dict) and 'postings' in data:
        postings, source = data.get('postings'), data.get('source', 'gojobs_on')
    elif isinstance(data, dict):
        postings, source = [data], data.get('source', 'gojobs_on')
    elif isinstance(data, list):
        postings, source = data, 'gojobs_on'
    else:
        return JsonResponse({'error': 'Expected an object or a list of postings'}, status=400)

    if not isinstance(postings, list):
        return JsonResponse({'error': '"postings" must be a list'}, status=400)
    if not postings:
        return JsonResponse({'error': 'No postings supplied'}, status=400)
    if len(postings) > MAX_POSTINGS_PER_REQUEST:
        return JsonResponse(
            {'error': f'Too many postings in one request (max {MAX_POSTINGS_PER_REQUEST})'}, status=400,
        )

    stats = RunStats(source)
    known = existing_ids(source)
    rejected = []

    for payload in postings:
        stats.discovered += 1
        try:
            fields = normalise(payload, source=source)
        except CaptureError as exc:
            rejected.append(str(exc))
            stats.failed += 1
            continue
        upsert(source, fields, stats, known_ids=known)

    logger.info('capture: %s (from browser)', stats.summary())
    return JsonResponse({
        'source': source,
        'received': stats.discovered,
        'created': stats.inserted,
        'updated': stats.updated,
        'failed': stats.failed,
        'rejected': rejected[:20],
    }, status=200)


# ---------------------------------------------------------------------------
# Government JDs — browsing what the scrapers and the browser capture collected
#
# Deliberately a separate page from resume.JobDescription. These are postings
# from public job boards, shared and unowned, and most of them will never be
# applied to. A user's own clipped JDs are private, owned, and each one is a
# real intent to apply. Mixing the two would bury the handful that matter under
# hundreds that don't — so they stay in their own table and their own view, and
# a posting only becomes a JobDescription when the user asks for it.
# ---------------------------------------------------------------------------

PAGE_SIZE = 50
MAX_RANKED = 1000


def posting_list(request):
    postings = GovJobPosting.objects.all()

    source = request.GET.get('source', '')
    if source in dict(GovJobPosting.SOURCE_CHOICES):
        postings = postings.filter(source=source)

    query = (request.GET.get('q') or '').strip()
    if query:
        postings = postings.filter(
            Q(title__icontains=query)
            | Q(department_or_ministry__icontains=query)
            | Q(division__icontains=query)
            | Q(city__icontains=query)
        )

    # An inventory or a standing programme is not a vacancy, so being able to
    # set them aside (or look at only them) is the point of storing the kind.
    kind = request.GET.get('kind', '')
    if kind in dict(listing_type.CHOICES):
        postings = postings.filter(listing_type=kind)

    # Once the table accumulates, most of it is history. Which rows are still
    # on the board is the question a ranking pass actually needs answered.
    state = request.GET.get('state', '')
    if state == 'open':
        postings = postings.filter(is_active=True)
    elif state == 'closed':
        postings = postings.filter(is_active=False)

    status = request.GET.get('status', '')
    if status == 'imported':
        postings = postings.filter(fed_to_quickresume=True)
    elif status == 'new':
        postings = postings.filter(fed_to_quickresume=False)

    postings = postings.order_by('-scraped_at', '-id')

    # Fit against one of the user's master resumes (services/fit.py): free keyword
    # coverage by default, or ranked by it / by local-Ollama similarity on request.
    master, masters, ranked = None, [], None
    unscored, semantic, semantic_error, ranked_capped = 0, False, '', False
    sort = request.GET.get('sort', '')
    if request.user.is_authenticated:
        from resume.models import MasterResume
        masters = list(MasterResume.objects.filter(owner=request.user, is_active=True)
                       .order_by('-is_default', '-updated_at'))
        master = fit.pick_master_resume(request.user, request.GET.get('resume', ''))

    if master and sort in ('fit', 'meaning'):
        candidates = list(postings[:MAX_RANKED])
        ranked_capped = postings.count() > MAX_RANKED
        if sort == 'meaning':
            try:
                ranked, unscored = fit.rank_by_similarity(request.user, master, candidates)
                semantic = True
            except EmbeddingError as exc:
                semantic_error = str(exc)
        else:
            ranked, unscored = fit.rank_by_fit(candidates, master)

    if ranked is not None:
        page = Paginator(ranked, PAGE_SIZE).get_page(request.GET.get('page'))
    else:
        sort = ''
        page = Paginator(postings, PAGE_SIZE).get_page(request.GET.get('page'))
        if master:
            unscored = fit.score_postings(list(page.object_list), master)
    for posting in page.object_list:
        posting.text_pending = not fit.posting_text(posting)
        if master and not hasattr(posting, 'match'):
            posting.match = None
    # The model's read is shown only when a Govt Fit Scoring Model is set; it never runs from here.
    govt_model = assessment.get_model(request.user) if request.user.is_authenticated else ''
    if govt_model and master:
        assessment.attach_assessments(page.object_list, request.user)

    params = request.GET.copy()
    params.pop('page', None)

    # Counts come off the unfiltered table so the tabs keep showing the whole
    # picture while a filter is applied.
    everything = GovJobPosting.objects.all()
    return render(request, 'govjobs/posting_list.html', {
        'page_obj': page,
        'postings': page.object_list,
        'source': source,
        'query': query,
        'status': status,
        'kind': kind,
        'state': state,
        'source_choices': GovJobPosting.SOURCE_CHOICES,
        'listing_type_choices': listing_type.CHOICES,
        'master': master,
        'masters': masters,
        'govt_model': govt_model,
        'govt_model_missing': request.user.is_authenticated and not govt_model,
        'sort': sort,
        'semantic': semantic,
        'semantic_error': semantic_error,
        'unscored': unscored,
        'ranked_capped': ranked_capped,
        'max_ranked': MAX_RANKED,
        'query_string': params.urlencode(),
        'total_count': everything.count(),
        'ontario_count': everything.filter(source=GovJobPosting.SOURCE_GOJOBS_ON).count(),
        'federal_count': everything.filter(source=GovJobPosting.SOURCE_GC_JOBS).count(),
        'new_count': everything.filter(fed_to_quickresume=False).count(),
        'open_count': everything.filter(is_active=True).count(),
        'closed_count': everything.filter(is_active=False).count(),
    })


def posting_detail(request, pk):
    posting = get_object_or_404(GovJobPosting, pk=pk)
    master = fit.pick_master_resume(request.user, request.GET.get('resume', '')) if request.user.is_authenticated else None
    govt_model = ''
    if master:
        fit.score_postings([posting], master)
        govt_model = assessment.get_model(request.user)
        if govt_model:
            assessment.attach_assessments([posting], request.user)
    posting.text_pending = not fit.posting_text(posting)
    return render(request, 'govjobs/posting_detail.html', {
        'posting': posting,
        'master': master,
        'govt_model': govt_model,
    })


@require_POST
def assess_posting(request, pk):
    """Ask the Govt Fit Scoring Model for a read on one posting. The only paid call a page can make."""
    posting = get_object_or_404(GovJobPosting, pk=pk)
    master = fit.pick_master_resume(request.user, request.POST.get('resume', ''))
    if master is None:
        messages.warning(request, 'Add a master resume to read postings against.')
    else:
        try:
            result = assessment.assess(request.user, master, posting)
            messages.success(request, f'{result.get_fit_level_display()} fit for "{posting.title}".')
        except assessment.AlreadyAssessed as exc:
            messages.info(request, f'Already read: {exc.assessment.get_fit_level_display()} fit. Each posting is read once.')
        except (assessment.NotConfigured, assessment.AssessmentError) as exc:
            messages.warning(request, str(exc))
        except Exception as exc:
            logger.exception('govt fit scoring failed for posting %s', pk)
            messages.error(request, f'The model call failed: {exc}')

    destination = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(destination, allowed_hosts={request.get_host()}):
        destination = redirect('govjobs_posting_detail', pk=pk).url
    return redirect(destination)


def _job_description_body(posting):
    """Flatten a posting into the plain-text blob a JobDescription holds.

    The typed columns carry facts the description body often does not repeat
    (salary band, closing date, language requirement), and those are exactly
    what a tailored resume needs to reflect — so they lead the text rather than
    being dropped on import.
    """
    header = [
        ('Organization', posting.department_or_ministry),
        ('Division', posting.division),
        ('Location', ', '.join(part for part in (posting.city, posting.region) if part)),
        ('Job term', posting.job_term),
        ('Salary', posting.salary_raw),
        ('Category', posting.category),
        ('Language requirement', posting.language_requirement),
        # Keep the source's calendar day, including Pacific deadlines.
        ('Source closing text', posting.deadline_metadata.get('raw_text', '')),
        ('Deadline assumptions', posting.deadline_metadata.get('assumptions', '')),
        ('Closing date', localtime(posting.apply_by, ZoneInfo(posting.deadline_metadata.get('normalized_timezone') or 'America/Toronto')).strftime('%Y-%m-%d %H:%M %Z') if posting.apply_by else ''),
        ('Posting URL', posting.source_url),
    ]
    lines = [f'{label}: {value}' for label, value in header if value]
    if posting.external_url:
        lines.append(f'Employer posting: {posting.external_url}')
    # The fetched text is the posting itself; `description` in that case is
    # only the hand-off note, which is worth nothing to a tailored resume.
    body = posting.external_description or posting.description
    if body:
        lines.extend(['', body])
    return '\n'.join(lines)


def _ensure_external_description(request, posting):
    """Fetch the employer-hosted posting text at import time, if it is not there yet.

    Normally it already is: backfill_external_descriptions fetches these pages
    ahead of time, one at a time under a per-host rate limit. This covers a
    posting that command has not reached (or gave up on), because a person has
    now asked for it specifically.

    A failure is reported and then ignored — the import still produces a JD
    carrying the listing facts and the employer's link, which is what the user
    had before this existed.
    """
    if not posting.external_url or posting.external_description:
        return

    try:
        text = external_jd.fetch_description(posting.external_url)
    except external_jd.RobotsDisallowed as exc:
        messages.info(request, f'Left the employer\'s posting alone: {exc}')
        return
    except external_jd.ExternalFetchError as exc:
        messages.warning(request, f'Could not read the employer\'s posting: {exc}')
        return

    posting.external_description = text
    posting.save(update_fields=['external_description'])
    messages.success(
        request, f'Fetched the full posting from {urlparse(posting.external_url).netloc}.',
    )


@require_POST
def create_job_description_from_posting(request, pk):
    """Turn a government posting into the user's own JobDescription.

    Mirrors surveillance.views.create_job_description_from_job: the shared
    posting stays put, and the user gets a private copy they can tailor against.
    """
    posting = get_object_or_404(GovJobPosting, pk=pk)
    from resume.models import Application, JobDescription

    _ensure_external_description(request, posting)

    from django.db import transaction
    with transaction.atomic():
        jd = JobDescription.objects.create(
            owner=request.user,
            title=posting.title,
            company=posting.department_or_ministry or posting.get_source_display(),
            content=_job_description_body(posting),
            url=posting.source_url,
        )
        application = Application.objects.create(job_description=jd, owner=request.user)
        from resume.services.screening import ensure_workspace
        ensure_workspace(request.user, application.pk, posting=posting)

    # This is what the handoff flag means: QuickResume has taken the posting in.
    mark_fed([posting])

    messages.success(request, f'Imported "{jd.title}" — ready to tailor a resume.')
    return redirect(f'/generate/?jd={jd.pk}')


@require_POST
def queue_run(request):
    """Queue a refresh of the chosen steps: start it now, or behind the one already running."""
    chosen = pipeline.ordered(request.POST.getlist('steps'))
    if 'assess' in chosen and not assessment.get_model(request.user):
        chosen.remove('assess')
        messages.warning(request, 'Set a Govt Fit Scoring Model in Settings to include the model read; it was left out.')
    if not chosen:
        messages.warning(request, 'Switch on at least one step to queue a run.')
        return redirect('background_work')

    pipeline.remember_steps(request.user, chosen)
    waiting = GovJobsRunRequest.objects.filter(owner=request.user, queued=True)
    if any(run.steps == chosen for run in waiting):
        messages.info(request, 'A run with exactly these steps is already waiting in the queue.')
        return redirect('background_work')
    if waiting.count() >= pipeline.MAX_WAITING:
        messages.warning(request, f'{pipeline.MAX_WAITING} runs are already waiting; let some finish first.')
        return redirect('background_work')

    from surveillance.services.job_runner import launch_govjobs_run
    run_request = GovJobsRunRequest.objects.create(owner=request.user, steps=chosen)
    try:
        job = launch_govjobs_run(run_request, user=request.user)
    except OSError as exc:
        messages.error(request, f'The background worker could not start: {exc}')
        return redirect('background_work')
    if job is None:
        messages.success(request, 'Queued: it will start when the run in progress finishes.')
    else:
        messages.success(request, 'Started in the background.')
    return redirect('background_work')


@require_POST
def cancel_queued_run(request, pk):
    """Take a waiting run out of the queue. A run that has started is stopped from the job list instead."""
    run_request = get_object_or_404(GovJobsRunRequest, pk=pk, owner=request.user)
    if run_request.queued and not run_request.cron_job_run_id:
        run_request.delete()
        messages.success(request, 'Removed from the queue.')
    else:
        messages.info(request, 'That run has already started. Use "Stop worker" in the list below.')
    return redirect('background_work')
