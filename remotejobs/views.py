"""HTTP surface for remotejobs: the Remote Jobs pages that browse what the Remotive fetch collected.

Deliberately a separate page from resume.JobDescription and from Government JDs. These are
postings from someone else's public board, shared and unowned, and most will never be applied
to; a posting only becomes a JobDescription when the user asks for it. Remotive's terms require
every posting to link back to its Remotive listing and name Remotive as the source.
"""
import logging

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from surveillance.services.semantic_ranking import EmbeddingError

from .models import RemoteJobPosting, RemoteJobsRunRequest
from .services import assessment, fit, pipeline
from .services.ingest import mark_fed

logger = logging.getLogger('remotejobs')

PAGE_SIZE = 50
MAX_RANKED = 1000


def posting_list(request):
    postings = RemoteJobPosting.objects.all()

    query = (request.GET.get('q') or '').strip()
    if query:
        postings = postings.filter(
            Q(title__icontains=query)
            | Q(company_name__icontains=query)
            | Q(category__icontains=query)
            | Q(candidate_required_location__icontains=query)
        )

    category = request.GET.get('category', '')
    if category:
        postings = postings.filter(category=category)

    job_type = request.GET.get('job_type', '')
    if job_type:
        postings = postings.filter(job_type=job_type)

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

    postings = postings.order_by('-published_at', '-id')

    # Fit against one of the user's master resumes: free keyword coverage by default, or
    # ranked by it / by local-Ollama similarity on request.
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
        if master and not hasattr(posting, 'match'):
            posting.match = None
    # The model's read is shown only when a fit scoring model is set; it never runs from here.
    fit_model = assessment.get_model(request.user) if request.user.is_authenticated else ''
    if fit_model and master:
        assessment.attach_assessments(page.object_list, request.user)

    params = request.GET.copy()
    params.pop('page', None)

    # Counts come off the unfiltered table so the filters keep showing the whole picture.
    everything = RemoteJobPosting.objects.all()
    return render(request, 'remotejobs/posting_list.html', {
        'page_obj': page,
        'postings': page.object_list,
        'query': query,
        'category': category,
        'job_type': job_type,
        'status': status,
        'state': state,
        'category_choices': list(everything.exclude(category='').order_by('category')
                                 .values_list('category', flat=True).distinct()),
        'job_type_choices': list(everything.exclude(job_type='').order_by('job_type')
                                 .values_list('job_type', flat=True).distinct()),
        'master': master,
        'masters': masters,
        'fit_model': fit_model,
        'fit_model_missing': request.user.is_authenticated and not fit_model,
        'sort': sort,
        'semantic': semantic,
        'semantic_error': semantic_error,
        'unscored': unscored,
        'ranked_capped': ranked_capped,
        'max_ranked': MAX_RANKED,
        'query_string': params.urlencode(),
        'total_count': everything.count(),
        'new_count': everything.filter(fed_to_quickresume=False).count(),
        'open_count': everything.filter(is_active=True).count(),
        'closed_count': everything.filter(is_active=False).count(),
    })


def posting_detail(request, pk):
    posting = get_object_or_404(RemoteJobPosting, pk=pk)
    master = fit.pick_master_resume(request.user, request.GET.get('resume', '')) if request.user.is_authenticated else None
    fit_model = ''
    if master:
        fit.score_postings([posting], master)
        fit_model = assessment.get_model(request.user)
        if fit_model:
            assessment.attach_assessments([posting], request.user)
    return render(request, 'remotejobs/posting_detail.html', {
        'posting': posting,
        'master': master,
        'fit_model': fit_model,
    })


@require_POST
def assess_posting(request, pk):
    """Ask the fit scoring model for a read on one posting. The only paid call a page can make."""
    posting = get_object_or_404(RemoteJobPosting, pk=pk)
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
            logger.exception('remote fit scoring failed for posting %s', pk)
            messages.error(request, f'The model call failed: {exc}')

    destination = request.POST.get('next', '')
    if not url_has_allowed_host_and_scheme(destination, allowed_hosts={request.get_host()}):
        destination = redirect('remotejobs_posting_detail', pk=pk).url
    return redirect(destination)


def _job_description_body(posting):
    """Flatten a posting into the plain-text blob a JobDescription holds.

    The typed columns carry facts the description body often does not repeat (pay, where
    candidates may be located, job type), so they lead the text rather than being dropped.
    """
    header = [
        ('Company', posting.company_name),
        ('Category', posting.category),
        ('Job type', posting.job_type.replace('_', ' ')),
        ('Candidate location', posting.candidate_required_location),
        ('Salary', posting.salary_raw),
        ('Tags', ', '.join(posting.tags)),
        ('Published', posting.published_at.strftime('%Y-%m-%d') if posting.published_at else ''),
        ('Source', 'Remotive'),
        ('Posting URL', posting.source_url),
    ]
    lines = [f'{label}: {value}' for label, value in header if value]
    if posting.description:
        lines.extend(['', posting.description])
    return '\n'.join(lines)


@require_POST
def create_job_description_from_posting(request, pk):
    """Turn a remote posting into the user's own JobDescription.

    The shared posting stays put, and the user gets a private copy they can tailor against.
    """
    posting = get_object_or_404(RemoteJobPosting, pk=pk)
    from resume.models import Application, JobDescription

    with transaction.atomic():
        jd = JobDescription.objects.create(
            owner=request.user,
            title=posting.title,
            company=posting.company_name or 'Remotive',
            content=_job_description_body(posting),
            url=posting.source_url,
        )
        application = Application.objects.create(job_description=jd, owner=request.user)
        # No posting passed: the workspace snapshot records government-specific fields
        # (listing type, closing date) that a remote posting does not have.
        from resume.services.screening import ensure_workspace
        ensure_workspace(request.user, application.pk)

    mark_fed([posting])

    messages.success(request, f'Imported "{jd.title}" — ready to tailor a resume.')
    return redirect(f'/generate/?jd={jd.pk}')


@require_POST
def queue_run(request):
    """Queue a refresh of the chosen steps: start it now, or behind the one already running."""
    chosen = pipeline.ordered(request.POST.getlist('steps'))
    for key in list(chosen):
        reason = pipeline.unavailable_reason(pipeline.BY_KEY[key], request.user)
        if reason:
            chosen.remove(key)
            messages.warning(request, f'"{pipeline.BY_KEY[key].label}" was left out. {reason}')
    if not chosen:
        messages.warning(request, 'Switch on at least one step to queue a run.')
        return redirect('background_work')

    pipeline.remember_steps(request.user, chosen)
    waiting = RemoteJobsRunRequest.objects.filter(owner=request.user, queued=True)
    if any(run.steps == chosen for run in waiting):
        messages.info(request, 'A run with exactly these steps is already waiting in the queue.')
        return redirect('background_work')
    if waiting.count() >= pipeline.MAX_WAITING:
        messages.warning(request, f'{pipeline.MAX_WAITING} runs are already waiting; let some finish first.')
        return redirect('background_work')

    from surveillance.services.job_runner import launch_remotejobs_run
    run_request = RemoteJobsRunRequest.objects.create(owner=request.user, steps=chosen)
    try:
        job = launch_remotejobs_run(run_request, user=request.user)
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
    run_request = get_object_or_404(RemoteJobsRunRequest, pk=pk, owner=request.user)
    if run_request.queued and not run_request.cron_job_run_id:
        run_request.delete()
        messages.success(request, 'Removed from the queue.')
    else:
        messages.info(request, 'That run has already started. Use "Stop worker" in the list below.')
    return redirect('background_work')
