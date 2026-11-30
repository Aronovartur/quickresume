"""
Views for the QuickResume application.
"""
import io
import json
import logging
import os
import datetime
import secrets
import zipfile
import uuid
import difflib

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from analysis.services.deletion_request import (
    draft_deletion_reminder, draft_deletion_request, reminder_due_on,
)
from analysis.views import DELETION_REMINDER_NOTE, DELETION_SENT_NOTE
from .services.application_flags import compute_application_flags
from .services.duplicates import duplicate_jds_to_delete
from .forms import (
    ApplicationLogEntryForm, GenerateResumeForm, JobDescriptionBulkImportForm, JobDescriptionForm,
    MasterResumeForm, PromptTemplateForm, ResumeLinkForm, SettingsForm, StyledPasswordChangeForm,
    TailoredResumeEditForm, UserStoryForm, SubmissionForm,
)
from .models import (
    APIUsage, AppSettings, Application, ApplicationEvent, ApplicationLogEntry, AtsReport,
    BatchResumeGenerationRequest, CoverLetter, DataExportRequest, GmailConnection, HarnessKey, HarnessUsage, JDPushToken,
    JobDescription, MasterResume, PromptAnalysisReport, PromptTemplate, ResumeLink, TailoredResume, Submission,
    ResumeRevision, ResumeArtifact,
)
from .services.ollama import is_ollama
from .services.openrouter import SYSTEM_PROMPT, OpenRouterService, group_models_by_price_tier
from .services.pdf_generator import generate_ats_resume_pdf, generate_cover_letter_pdf
from .services.generation import (
    QA_FALLBACK_MODEL, backfill_fit_assessments_for_user, infer_job_category, infer_job_role,
    poll_and_finalize_openrouter_batch, run_ats_report, run_fit_analysis, run_fit_assessment, run_pdf_qa,
)
from .services.duplicates import flag_possible_duplicate
from .services.export import build_export_bundle, bundle_as_text
from .services import gmail as gmail_service
from .services.ats import analyze_pdf_resume
from .services.ats.catalog import CATEGORY_ORDER
from .services.hybrid_fit import hybrid_fit_for
from .services.keyword_gaps import split_missing_terms
from .services.sankey import compute_sankey
from .services.insights import compute_delta, compute_insights, compute_timeline, sparkline_points
from .services.master_select import select_master_resume
from .services.queue import set_application_master_resume
from .services.stream_log import read_stream
from .services.applications import record_submission, transition_application
from .services.revisions import RevisionConflict, attach_pdf, ensure_revision, save_revision
from surveillance.services.job_runner import launch_batch_resume_generation, start_next_queued_batch, launch_data_export
from workers.services.runner import JobAlreadyRunningError, launch_gmail_sync
from factbase.services.method import get_generation_method, set_generation_method, uses_new_method
from surveillance.services.html_text import html_to_text


from .services.docx_parser import parse_docx
from .services.pdf_parser import parse_pdf
from .services.markdown_parser import parse_markdown
from .services.token_utils import compress_resume, compress_text, token_estimate

# Named 'surveillance' rather than 'resume': the only thing this module
# logs is company-watch-list bookkeeping (_watch_company_from_jd), which
# belongs in the same audit stream as the rest of that pipeline — and it's
# the one logger settings.LOGGING actually configures a handler for.
logger = logging.getLogger('surveillance')


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

def dashboard(request):
    from .services.onboarding import onboarding_summary, should_welcome
    if request.method == 'GET' and should_welcome(request.user):
        return redirect('setup_health')
    master_count = MasterResume.objects.filter(owner=request.user).count()
    jd_count = JobDescription.objects.filter(owner=request.user).count()
    tailored_count = TailoredResume.objects.filter(owner=request.user).count()
    recent_resumes = TailoredResume.objects.filter(owner=request.user).select_related(
        'application__job_description', 'master_resume'
    ).order_by('-created_at')[:10]

    total_spend_result = APIUsage.objects.filter(owner=request.user).aggregate(total=Sum('cost_usd'))
    total_spend = total_spend_result['total'] or 0

    context = {
        'master_count': master_count,
        'jd_count': jd_count,
        'tailored_count': tailored_count,
        'recent_resumes': recent_resumes,
        'total_spend': total_spend,
        'onboarding': onboarding_summary(request.user),
    }
    return render(request, 'resume/dashboard.html', context)


# ---------------------------------------------------------------------------
# Master Resume
# ---------------------------------------------------------------------------

def master_resume_list(request):
    role_filter = request.GET.get('role', '')
    resumes = MasterResume.objects.filter(owner=request.user)
    if role_filter:
        resumes = resumes.filter(target_role=role_filter)
    role_choices = MasterResume.ROLE_CHOICES
    return render(request, 'resume/master_resume_list.html', {
        'resumes': resumes,
        'role_choices': role_choices,
        'role_filter': role_filter,
    })


def master_resume_create(request):
    if request.method == 'POST':
        form = MasterResumeForm(request.POST)
        if form.is_valid():
            resume = form.save(commit=False)
            resume.owner = request.user
            resume.save()
            messages.success(request, f'Master resume "{resume.name}" created successfully.')
            return redirect('master_resume_list')
    else:
        form = MasterResumeForm()
    return render(request, 'resume/master_resume_form.html', {
        'form': form,
        'action': 'Create',
        'title': 'Create Master Resume',
    })


def _import_one_resume_file(owner, uploaded):
    """
    Parse one uploaded .docx/.pdf/.md into an inactive MasterResume named after the
    file. Returns (resume, ats_analysis); raises ValueError with a user-facing
    message when the file can't be imported.
    """
    file_name = uploaded.name.lower()
    ats_analysis = None

    if file_name.endswith('.docx'):
        try:
            from docx import Document as DocxDocument
            doc = DocxDocument(uploaded)
            content = parse_docx(doc)
        except Exception as exc:
            raise ValueError(f'Could not parse the .docx file: {exc}')
    elif file_name.endswith('.pdf'):
        try:
            content = parse_pdf(uploaded)
        except Exception as exc:
            raise ValueError(f'Could not parse the PDF: {exc}')
        # This is where a parse check earns its keep per file: the quality of
        # an uploaded PDF is not something QuickResume controls.
        ats_analysis = _analyze_uploaded_pdf(uploaded)
    elif file_name.endswith(('.md', '.markdown')):
        content = parse_markdown(uploaded)
    else:
        raise ValueError('Only .docx, .pdf and .md files are supported.')

    if not content.strip():
        raise ValueError('The file appears to be empty or unreadable.')

    name = os.path.splitext(os.path.basename(uploaded.name))[0].strip()
    name = (name or 'Imported resume')[:200]
    resume = MasterResume.objects.create(
        owner=owner,
        name=name,
        content=content,
        is_active=False,  # inactive until the user reviews and saves
    )
    if ats_analysis is not None:
        AtsReport.objects.create(
            master_resume=resume, source='pdf', **ats_analysis.as_model_kwargs()
        )
    return resume, ats_analysis


def import_master_resume_docx(request):
    """
    POST: accept one or more .docx/.pdf/.md uploads, parse each, and create a
    MasterResume per file named after the filename, in a draft state. A single
    file redirects to the edit form for review; several go back to the list.
    GET: renders a small upload form.
    """
    if request.method == 'POST':
        files = request.FILES.getlist('resume_file')
        if not files:
            messages.error(request, 'No file selected.')
            return redirect('master_resume_list')

        created = []
        for uploaded in files:
            try:
                resume, ats_analysis = _import_one_resume_file(request.user, uploaded)
            except ValueError as exc:
                messages.error(request, f'{uploaded.name}: {exc}')
                continue
            created.append(resume)
            if ats_analysis is not None:
                prefix = f'{uploaded.name}: ' if len(files) > 1 else ''
                messages.info(request, prefix + _ats_import_summary(ats_analysis))

        if not created:
            return redirect('master_resume_list')
        if len(files) == 1:
            messages.success(
                request,
                'Resume imported. Review the content below, set a role, then save.'
            )
            return redirect('master_resume_edit', pk=created[0].pk)
        messages.success(
            request,
            f'Imported {len(created)} of {len(files)} resumes. They are inactive '
            'until you review and save each one.'
        )
        return redirect('master_resume_list')

    # GET — simple upload form
    return render(request, 'resume/import_docx.html', {})


def _analyze_uploaded_pdf(uploaded):
    """Parse-check an uploaded PDF. Never blocks the import on its own failure."""
    try:
        uploaded.seek(0)
        return analyze_pdf_resume(
            uploaded, now=timezone.now(), file_name=uploaded.name,
            file_size=getattr(uploaded, 'size', 0),
        )
    except Exception:
        logger.exception('ATS parse check failed for uploaded file %s', uploaded.name)
        return None
    finally:
        try:
            uploaded.seek(0)
        except Exception:
            pass


def _ats_import_summary(analysis):
    """One honest sentence about the imported file.

    The denominator is applicable checks, not every check in the catalog: saying
    "38 of 52" when 11 could not run makes a good resume look mediocre.
    """
    blockers = [f['code'] for f in analysis.findings if f['severity'] == 'blocker']
    summary = (f'Parse check: {analysis.score}/100 — {analysis.passed_checks} of '
               f'{analysis.applicable_checks} applicable checks passed.')
    if blockers:
        summary += f' Blocking issues: {", ".join(blockers)}.'
    return summary


@require_POST
def duplicate_master_resume(request, pk):
    original = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    copy = MasterResume.objects.create(
        owner=request.user,
        name=f"{original.name} (copy)",
        target_role=original.target_role,
        content=original.content,
        is_active=original.is_active,
    )
    messages.success(request, f'Duplicated as "{copy.name}". Edit it to tailor for a new role.')
    return redirect('master_resume_edit', pk=copy.pk)


def master_resume_edit(request, pk):
    resume = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    if request.method == 'POST':
        form = MasterResumeForm(request.POST, instance=resume)
        if form.is_valid():
            form.save()
            messages.success(request, f'Master resume "{resume.name}" updated successfully.')
            return redirect('master_resume_list')
    else:
        form = MasterResumeForm(instance=resume)
    return render(request, 'resume/master_resume_form.html', {
        'form': form,
        'action': 'Update',
        'title': f'Edit: {resume.name}',
        'resume': resume,
    })


@require_POST
def master_resume_delete(request, pk):
    resume = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    name = resume.name
    resume.delete()
    messages.success(request, f'Master resume "{name}" deleted.')
    return redirect('master_resume_list')


@require_POST
def master_resume_set_default(request, pk):
    """Toggle this resume as the one auto-used for fit analysis on new JDs.

    Only one master resume per owner may be default (enforced by a partial
    unique constraint), so setting a new default clears any previous one in
    the same transaction rather than racing it.
    """
    resume = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    with transaction.atomic():
        if resume.is_default:
            resume.is_default = False
            resume.save(update_fields=['is_default'])
            messages.success(request, f'"{resume.name}" is no longer the default master resume.')
        else:
            MasterResume.objects.filter(
                owner=request.user, is_default=True,
            ).exclude(pk=resume.pk).update(is_default=False)
            resume.is_default = True
            resume.save(update_fields=['is_default'])
            messages.success(
                request,
                f'"{resume.name}" is now the default master resume — new job descriptions '
                'will get a fit analysis against it automatically.',
            )
    return redirect('master_resume_list')


def prompt_list(request):
    prompts = PromptTemplate.objects.filter(owner=request.user)
    return render(request, 'resume/prompt_list.html', {
        'master_prompt': SYSTEM_PROMPT,
        'prompts': prompts,
    })


@require_POST
def prompt_clone_master(request):
    clone = PromptTemplate.objects.create(
        owner=request.user,
        name='Master Prompt (copy)',
        target_model='',
        content=SYSTEM_PROMPT,
        is_active=False,
    )
    messages.success(request, 'Cloned the master prompt. Review it, then activate when ready.')
    return redirect('prompt_edit', pk=clone.pk)


@require_POST
def prompt_clone(request, pk):
    original = get_object_or_404(PromptTemplate, pk=pk, owner=request.user)
    clone = PromptTemplate.objects.create(
        owner=request.user,
        name=f"{original.name} (copy)",
        target_model=original.target_model,
        content=original.content,
        is_active=False,
    )
    messages.success(request, f'Cloned as "{clone.name}". Review it, then activate when ready.')
    return redirect('prompt_edit', pk=clone.pk)


def prompt_edit(request, pk):
    prompt = get_object_or_404(PromptTemplate, pk=pk, owner=request.user)
    if request.method == 'POST':
        form = PromptTemplateForm(request.POST, instance=prompt)
        if form.is_valid():
            # ModelForm's own unique-constraint check silently no-ops here:
            # `owner` isn't one of this form's fields, so Django excludes it
            # from validation, and unique_active_prompt_template_per_model
            # spans owner+target_model — a real collision only surfaces as
            # an IntegrityError at save time, not as a form error. Catch it
            # explicitly and report it the same way a caught one would look.
            try:
                with transaction.atomic():
                    form.save()
            except IntegrityError:
                form.add_error(
                    None,
                    'You already have an active prompt for this model (or a general-purpose '
                    'active prompt, if left blank). Deactivate it first, or edit that one directly.',
                )
            else:
                messages.success(request, f'Prompt "{prompt.name}" updated successfully.')
                return redirect('prompt_list')
    else:
        form = PromptTemplateForm(instance=prompt)
    return render(request, 'resume/prompt_form.html', {
        'form': form,
        'title': f'Edit: {prompt.name}',
        'prompt': prompt,
    })


@require_POST
def prompt_delete(request, pk):
    prompt = get_object_or_404(PromptTemplate, pk=pk, owner=request.user)
    name = prompt.name
    prompt.delete()
    messages.success(request, f'Prompt "{name}" deleted.')
    return redirect('prompt_list')


# ---------------------------------------------------------------------------
# Job Descriptions
# ---------------------------------------------------------------------------

def job_description_list(request):
    job_descriptions = (
        JobDescription.objects.filter(owner=request.user)
        .select_related('application', 'possible_duplicate_of')
        .prefetch_related(Prefetch('fit_analyses', to_attr='cached_fit_analyses'))
    )
    return render(request, 'resume/job_description_list.html', {
        'job_descriptions': job_descriptions,
        'ungenerated_saved_count': _ungenerated_saved_jds(request.user).count(),
        'duplicate_count': len(duplicate_jds_to_delete(request.user)[0]),
        'stage_choices': Application.STAGE_CHOICES,
    })


def _ungenerated_saved_jds(owner):
    """JDs still at the 'saved' stage with no tailored resume and nothing in
    flight. A queued/generating application is about to produce a resume, so
    it is not "not generated yet" for the purpose of a bulk delete."""
    return (
        JobDescription.objects.filter(
            owner=owner, application__stage='saved', application__tailored_resumes__isnull=True,
        )
        .exclude(application__generation_status__in=('queued', 'generating'))
    )


def _watch_company_from_jd(jd):
    """
    Step 1 of company discovery: every job description we see names a
    company worth watching, so add it to the shared Company list (and take
    the free ATS identity out of the JD's URL while we're here — see
    surveillance.services.company_intake).

    Best-effort by design. A JD is the user's data and saving it must
    never fail because the watch list had a problem, so anything that goes
    wrong here is logged and swallowed.
    """
    if not jd.company:
        return
    # Local import to avoid a module-level resume<->surveillance cycle
    # (surveillance already imports resume models the same way).
    from surveillance.services.company_intake import record_company_from_job_description

    try:
        record_company_from_job_description(jd.company, job_url=jd.url)
    except Exception:
        logger.exception('Could not record company %r from job description %s', jd.company, jd.pk)


def _find_duplicate_jds(owner, url, exclude_pk=None):
    """JDs for this owner whose URL matches — the signal a re-added posting.

    URL is the only field compared: titles/companies are free text and
    collide too often on their own (e.g. many "Software Engineer" postings),
    while the same posting URL showing up twice is a strong signal.
    """
    url = (url or '').strip()
    if not url:
        return JobDescription.objects.none()
    qs = JobDescription.objects.filter(owner=owner, url__iexact=url)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs


def job_description_create(request):
    duplicate_matches = JobDescription.objects.none()
    if request.method == 'POST':
        form = JobDescriptionForm(request.POST)
        if form.is_valid():
            confirmed = request.POST.get('confirm_duplicate') == '1'
            duplicate_matches = _find_duplicate_jds(request.user, form.cleaned_data.get('url'))
            if not duplicate_matches or confirmed:
                jd = form.save(commit=False)
                jd.owner = request.user
                jd.save()
                Application.objects.create(job_description=jd, owner=request.user)
                _watch_company_from_jd(jd)
                run_fit_analysis(jd)
                run_fit_assessment(jd)
                infer_job_role(jd)
                infer_job_category(jd)
                flag_possible_duplicate(jd)
                messages.success(request, f'Job description "{jd.title}" saved.')
                # Allow redirect to generate page from here
                if request.POST.get('generate_after'):
                    return redirect(f'/generate/?jd={jd.pk}')
                return redirect('job_description_list')
    else:
        form = JobDescriptionForm()
    return render(request, 'resume/job_description_form.html', {
        'form': form,
        'action': 'Create',
        'title': 'Add Job Description',
        'duplicate_matches': duplicate_matches,
    })


def job_description_bulk_import(request):
    from .services.jd_bulk_import import JdImportError, import_job_descriptions, parse_json_rows

    if request.method == 'POST':
        form = JobDescriptionBulkImportForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded = form.cleaned_data.get('json_file')
            try:
                text = uploaded.read().decode('utf-8-sig') if uploaded else form.cleaned_data['json_text']
                rows = parse_json_rows(text)
            except UnicodeDecodeError:
                messages.error(request, 'File is not valid UTF-8.')
            except JdImportError as exc:
                messages.error(request, str(exc))
            else:
                return render(request, 'resume/job_description_bulk_import_results.html', {
                    'stats': import_job_descriptions(request.user, rows),
                })
    else:
        form = JobDescriptionBulkImportForm()
    return render(request, 'resume/job_description_bulk_import.html', {'form': form})


def job_description_edit(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    duplicate_matches = JobDescription.objects.none()
    if request.method == 'POST':
        form = JobDescriptionForm(request.POST, instance=jd)
        if form.is_valid():
            confirmed = request.POST.get('confirm_duplicate') == '1'
            duplicate_matches = _find_duplicate_jds(
                request.user, form.cleaned_data.get('url'), exclude_pk=jd.pk,
            )
            if not duplicate_matches or confirmed:
                form.save()
                # Editing is how a company name gets filled in on a JD that was
                # captured without one, so this path has to watch too.
                _watch_company_from_jd(jd)
                infer_job_role(jd)
                infer_job_category(jd)
                flag_possible_duplicate(jd)
                messages.success(request, f'Job description "{jd.title}" updated.')
                if request.POST.get('generate_after'):
                    return redirect(f'/generate/?jd={jd.pk}')
                return redirect('job_description_list')
    else:
        form = JobDescriptionForm(instance=jd)
    return render(request, 'resume/job_description_form.html', {
        'form': form,
        'action': 'Update',
        'title': f'Edit: {jd.title}',
        'jd': jd,
        'duplicate_matches': duplicate_matches,
    })


@require_POST
def job_description_clean_markup(request):
    """Strip HTML noise/whitespace from pasted text using the same
    deterministic cleanup the ATS scrapers run on scraped descriptions
    (see surveillance.services.html_text) - no LLM involved.

    Takes the content currently in the editor (not a saved JD - the button
    is used before saving too) and returns the cleaned text so the caller
    can drop it back into the textarea.
    """
    return JsonResponse({'content': html_to_text(request.POST.get('content', ''))})


@require_POST
@ratelimit(key='user', rate='20/h', block=True)
def job_description_from_images(request):
    """Read a job posting out of uploaded photos/screenshots for the add-JD form.

    Returns {title, company, content} as JSON for the caller to drop into the
    form; nothing is saved here.
    """
    from .services.jd_image import JdImageError, extract_job_posting

    images = [(f.content_type, f.read()) for f in request.FILES.getlist('images')]
    try:
        return JsonResponse(extract_job_posting(request.user, images, check=request.POST.get('check', '1') == '1'))
    except JdImageError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


def fit_analysis_view(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    report = jd.fit_analyses.select_related('master_resume').first()
    hybrid = hybrid_fit_for(jd)
    default_master_resume = MasterResume.objects.filter(owner=request.user, is_default=True).first()
    return render(request, 'resume/fit_analysis.html', {
        'job_description': jd,
        'report': report,
        'jd_coverage': report.jd_coverage if report else None,
        'hybrid': hybrid,
        'default_master_resume': default_master_resume,
    })


@require_POST
def fit_analysis_run(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    analysis = run_fit_analysis(jd)
    if analysis is None:
        messages.error(
            request,
            'No fit analysis could be run — set a default master resume first '
            '(from the Master Resumes list).',
        )
    else:
        messages.success(request, 'Fit analysis updated.')
    return redirect('fit_analysis', pk=jd.pk)


@require_POST
def fit_assessment_backfill(request):
    # backfill_fit_assessments_for_user requires and validates a concrete,
    # authenticated user itself (see resume/services/generation.py) rather
    # than trusting this view to have passed the right thing - this call can
    # never run for anyone but request.user.
    result = backfill_fit_assessments_for_user(request.user)
    if result['assessed']:
        messages.success(request, f"Assessed {result['assessed']} job description(s).")
    elif result['no_default_resume']:
        messages.error(
            request,
            'No fit assessments could be run — set a default master resume first '
            '(from the Master Resumes list).',
        )
    else:
        messages.info(request, 'Nothing to backfill — every saved job description already has a fit assessment.')
    return redirect('settings')


def application_board(request):
    applications = (
        Application.objects.filter(owner=request.user)
        .select_related('job_description', 'job_description__fit_assessment')
        .annotate(resume_count=Count('tailored_resumes'))
        .prefetch_related(
            Prefetch('job_description__fit_analyses', to_attr='cached_fit_analyses'),
            Prefetch(
                'tailored_resumes',
                queryset=TailoredResume.objects.exclude(pdf_file='').order_by('-created_at'),
                to_attr='resumes_with_pdf',
            ),
        )
        .order_by('-stage_changed_at')
    )
    applications = list(applications)
    flags_by_app = compute_application_flags(applications)
    for application in applications:
        application.latest_resume = (
            application.resumes_with_pdf[0] if application.resumes_with_pdf else None
        )
        application.flags = flags_by_app.get(application.pk, [])
    columns = {value: [] for value, _ in Application.STAGE_CHOICES}
    for application in applications:
        columns[application.stage].append(application)
    board_columns = [
        {'value': value, 'label': label, 'items': columns[value]}
        for value, label in Application.STAGE_CHOICES
    ]

    by_stage = (
        Application.objects.filter(owner=request.user)
        .values('stage').annotate(count=Count('id'))
    )
    insights = compute_insights(by_stage)
    timeline = compute_timeline(
        Application.objects.filter(owner=request.user).values_list('created_at', flat=True)
    )
    insights['timeline'] = timeline
    insights['sparkline'] = sparkline_points(timeline['counts'], 280, 40)
    insights['delta'] = compute_delta(timeline['counts'], 4)

    flow_filter = request.GET.get('tailoring', 'all')
    if flow_filter not in ('all', 'manual', 'ai'):
        flow_filter = 'all'
    flow_apps = [
        a for a in applications
        if flow_filter == 'all' or a.manually_tailored == (flow_filter == 'manual')
    ]
    sankey = compute_sankey(
        [(a.pk, a.stage) for a in flow_apps],
        ApplicationEvent.objects.filter(application__owner=request.user)
        .values_list('application_id', 'from_stage', 'to_stage'),
    )

    return render(request, 'resume/application_board.html', {
        'sankey': sankey,
        'flow_filter': flow_filter,
        'flow_count': len(flow_apps),
        'duplicate_count': len(duplicate_jds_to_delete(request.user)[0]),
        'board_columns': board_columns,
        'insights': insights,
        'stage_choices': Application.STAGE_CHOICES,
    })


@require_POST
def application_move_stage(request, pk):
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    new_stage = request.POST.get('stage', '')
    if new_stage not in {value for value, _ in Application.STAGE_CHOICES}:
        return JsonResponse({'error': 'Invalid stage.'}, status=400)
    transition_application(application, new_stage, source='manual', actor=request.user)
    if request.POST.get('return_to_detail'):
        return redirect('application_detail', pk=application.pk)
    return JsonResponse({
        'ok': True,
        'stage': application.stage,
        'stage_display': application.get_stage_display(),
        'stage_color': application.stage_color,
    })


def export_applications_json(request):
    """
    Export every application as a JSON list: the job description, the
    tailored resume actually used to apply, and the current pipeline status.
    "Used to apply" mirrors the board's download button (see
    application_board.resumes_with_pdf) — the most recent tailored resume
    with a generated PDF, falling back to the most recent tailored resume of
    any kind if none has a PDF yet, or null if no resume was ever generated.
    """
    applications = (
        Application.objects.filter(owner=request.user)
        .select_related('job_description')
        .prefetch_related(
            Prefetch(
                'tailored_resumes',
                queryset=TailoredResume.objects.order_by('-created_at'),
                to_attr='resumes_by_recency',
            ),
        )
        .order_by('-created_at')
    )

    data = []
    for application in applications:
        resumes = application.resumes_by_recency
        resume = next((r for r in resumes if r.pdf_file), resumes[0] if resumes else None)
        jd = application.job_description
        data.append({
            'application_id': application.pk,
            'status': application.stage,
            'status_display': application.get_stage_display(),
            'manually_tailored': application.manually_tailored,
            'job_description': {
                'id': jd.pk,
                'title': jd.title,
                'company': jd.company,
                'url': jd.url,
                'content': jd.content,
            },
            'resume': {
                'id': resume.pk,
                'content': resume.content,
                'pdf_url': resume.pdf_file.url if resume.pdf_file else None,
                'created_at': resume.created_at.isoformat(),
            } if resume else None,
        })

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    response = JsonResponse(data, safe=False, json_dumps_params={'indent': 2})
    response['Content-Disposition'] = (
        f'attachment; filename="quickresume_applications_{timestamp}.json"'
    )
    return response


def application_detail(request, pk):
    application = get_object_or_404(
        Application.objects.select_related('job_description', 'master_resume'),
        pk=pk, owner=request.user,
    )
    resumes = application.tailored_resumes.select_related('master_resume')
    log_entries = application.log_entries.all()
    log_form = ApplicationLogEntryForm()
    master_resumes = MasterResume.objects.filter(owner=request.user, is_active=True)
    fit_analysis = application.job_description.fit_analyses.first()
    post_mortem = application.post_mortems.first()
    followup = application.followup_drafts.filter(dismissed=False).first()
    followup_enabled = AppSettings.get('followup_drafts_enabled', '', user=request.user) == '1'
    postmortem_on = AppSettings.get('postmortem_enabled', '', user=request.user) == '1'
    deletion_request = deletion_sent = deletion_reminder = deletion_reminder_on = None
    deletion_reminder_sent = None
    gmail_connection = getattr(request.user, 'gmail_connection', None)
    gmail_can_send = bool(gmail_connection and gmail_connection.refresh_token)
    if application.stage == 'rejected':
        deletion_request = draft_deletion_request(application, request.user)
        deletion_sent = application.log_entries.filter(content__startswith=DELETION_SENT_NOTE).first()
        deletion_reminder_sent = application.log_entries.filter(
            content__startswith=DELETION_REMINDER_NOTE,
        ).first()
        if deletion_sent:
            sent_on = timezone.localtime(deletion_sent.created_at).date()
            deletion_reminder_on = reminder_due_on(sent_on)
            if deletion_reminder_on <= timezone.localdate():
                deletion_reminder = draft_deletion_reminder(application, request.user, sent_on)
    return render(request, 'resume/application_detail.html', {
        'deletion_request': deletion_request,
        'deletion_sent': deletion_sent,
        'deletion_reminder': deletion_reminder,
        'deletion_reminder_sent': deletion_reminder_sent,
        'gmail_can_send': gmail_can_send,
        'deletion_reminder_on': deletion_reminder_on,
        'application': application,
        'resumes': resumes,
        'log_entries': log_entries,
        'log_form': log_form,
        'master_resumes': master_resumes,
        'fit_analysis': fit_analysis,
        'post_mortem': post_mortem,
        'followup': followup,
        'followup_enabled': followup_enabled,
        'postmortem_enabled': postmortem_on,
        'followup_due': bool(followup and followup.status == 'completed' and followup.sent_at is None
                             and followup.send_after and followup.send_after <= timezone.localdate()),
        'events': application.events.select_related('actor'),
        'submissions': application.submissions.all(),
        'stage_choices': Application.STAGE_CHOICES,
    })


def application_submit(request, pk):
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    form = SubmissionForm(
        request.POST if request.method == 'POST' else None,
        application=application,
        initial={'confirmation_id': uuid.uuid4(), 'destination': application.job_description.url},
    )
    if request.method == 'POST' and form.is_valid():
        try:
            record_submission(application, actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Submission recorded. Your selected documents have been preserved.')
            return redirect('application_detail', pk=application.pk)
    return render(request, 'resume/application_submit.html', {'application': application, 'form': form})


@require_POST
def application_quick_submit(request, pk):
    """One-click submission: record the newest resume, advance the stage, and
    hand back the preserved PDF and the posting URL for the browser to open."""
    application = get_object_or_404(
        Application.objects.select_related('job_description'), pk=pk, owner=request.user,
    )
    resume = application.tailored_resumes.order_by('-created_at', '-pk').first()
    if resume is None:
        return JsonResponse({'error': 'No generated resume to submit yet.'}, status=400)
    if resume.pdf_is_stale or not resume.pdf_file:
        return JsonResponse({'error': 'The newest resume has no up-to-date PDF. Open it and regenerate the PDF first.'}, status=400)
    letter = CoverLetter.objects.filter(tailored_resume=resume).first()
    if letter and letter.pdf_file and letter.pdf_revision_number not in (None, letter.revision_number):
        letter = None
    job_url = application.job_description.url
    try:
        submission = record_submission(
            application, actor=request.user, submitted_on=timezone.localdate(),
            destination=(job_url or 'Employer portal')[:500], confirmation_id=uuid.uuid4(),
            resume=resume, cover_letter=letter,
        )
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    return JsonResponse({
        'download_url': reverse('submission_download', args=[submission.pk, 'resume']),
        'job_url': job_url,
        'stage': Application.objects.values_list('stage', flat=True).get(pk=application.pk),
    })


def submission_download(request, pk, document):
    submission = get_object_or_404(Submission, pk=pk, application__owner=request.user)
    if document not in ('resume', 'cover_letter'):
        raise Http404('Unknown document.')
    field = getattr(submission, document + '_pdf')
    if not field:
        raise Http404('No PDF was recorded for this document.')
    try:
        stream = field.open('rb')
    except OSError:
        raise Http404('Recorded PDF is missing.')
    return FileResponse(stream, as_attachment=True,
                        filename=f'submission_{pk}_{document}.pdf', content_type='application/pdf')


@require_POST
@transaction.atomic
def application_generation_retry(request, pk):
    application = get_object_or_404(Application.objects.select_for_update(), pk=pk, owner=request.user)
    if application.generation_status not in ('failed', 'cancelled'):
        return HttpResponse('Only failed or cancelled generation can be retried.', status=409)
    if not application.master_resume_id:
        messages.error(request, 'Assign a master resume before retrying.')
        return redirect('application_detail', pk=pk)
    application.generation_status = 'queued'
    application.generation_error = ''
    application.generation_worker = None
    application.queued_at = timezone.now()
    application.save(update_fields=['generation_status', 'generation_error', 'generation_worker', 'queued_at'])
    from workers.services.runner import launch_resume_queue_worker
    transaction.on_commit(launch_resume_queue_worker, robust=True)
    messages.success(request, 'Retry queued. Existing resumes remain available.')
    return redirect('application_detail', pk=pk)


@require_POST
@transaction.atomic
def application_generation_cancel(request, pk):
    application = get_object_or_404(Application.objects.select_for_update(), pk=pk, owner=request.user)
    if application.generation_status not in ('queued', 'generating'):
        return HttpResponse('No queued or active generation to cancel.', status=409)
    application.generation_status = 'cancelled'
    application.generation_error = 'Cancelled. Requests already sent to a provider may still be charged. Existing results are retained.'
    application.save(update_fields=['generation_status', 'generation_error'])
    messages.success(request, 'Generation cancelled. Other applications continue normally.')
    return redirect('application_detail', pk=pk)


@require_POST
def application_set_manual_tailoring(request, pk):
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    application.manually_tailored = request.POST.get('manually_tailored') in ('1', 'on', 'true')
    application.save(update_fields=['manually_tailored'])
    if request.POST.get('return_to_detail'):
        return redirect('application_detail', pk=application.pk)
    return JsonResponse({'ok': True, 'manually_tailored': application.manually_tailored})


@require_POST
def application_set_master_resume(request, pk):
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    master_resume_id = request.POST.get('master_resume', '').strip()
    master_resume = None
    if master_resume_id:
        master_resume = get_object_or_404(MasterResume, pk=master_resume_id, owner=request.user)

    set_application_master_resume(application, master_resume)

    if master_resume:
        messages.success(
            request,
            f'"{master_resume.name}" set as the master resume — generation queued.',
        )
    else:
        messages.success(request, 'Master resume cleared.')
    return redirect('application_detail', pk=application.pk)


@require_POST
def application_log_add(request, pk):
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    form = ApplicationLogEntryForm(request.POST)
    if form.is_valid():
        entry = form.save(commit=False)
        entry.application = application
        entry.save()
        messages.success(request, 'Log entry added.')
    else:
        messages.error(request, 'Log entry cannot be empty.')
    return redirect('application_detail', pk=application.pk)


@require_POST
def application_log_delete(request, pk):
    entry = get_object_or_404(ApplicationLogEntry, pk=pk, application__owner=request.user)
    application_pk = entry.application_id
    entry.delete()
    messages.success(request, 'Log entry deleted.')
    return redirect('application_detail', pk=application_pk)


@require_POST
def job_description_delete(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    title = str(jd)
    jd.delete()
    messages.success(request, f'Job description "{title}" deleted.')
    return redirect('job_description_list')


@require_POST
def job_description_delete_ungenerated(request):
    # Materialise the pks first: a queryset delete over a join filter is
    # not allowed, and the pks pin down exactly what the user is told about.
    pks = list(_ungenerated_saved_jds(request.user).values_list('pk', flat=True))
    JobDescription.objects.filter(owner=request.user, pk__in=pks).delete()
    if pks:
        messages.success(request, f'Deleted {len(pks)} saved job description(s) with no generated resume.')
    else:
        messages.info(request, 'No saved job descriptions without a generated resume.')
    return redirect('job_description_list')


@require_POST
def job_description_delete_duplicates(request):
    pks, protected = duplicate_jds_to_delete(request.user)
    JobDescription.objects.filter(owner=request.user, pk__in=pks).delete()
    if pks:
        messages.success(request, f'Deleted {len(pks)} duplicate job description(s), keeping the oldest of each.')
    else:
        messages.info(request, 'No duplicates to delete.')
    if protected:
        messages.warning(
            request,
            f'Kept {protected} duplicate(s) that are already applied/in progress or generating.',
        )
    return redirect(request.POST.get('next') == 'board' and 'application_board' or 'job_description_list')


@require_POST
def job_description_dismiss_duplicate(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    jd.possible_duplicate_of = None
    jd.save(update_fields=['possible_duplicate_of'])
    return redirect('job_description_list')


# ---------------------------------------------------------------------------
# Generate Resume
# ---------------------------------------------------------------------------

def generate_resume(request):
    # Settings > Resume generation method = New hands the single Generate page to the fact-base
    # pipeline. ?method=current forces this page for one visit; batch and queue paths never come here.
    if uses_new_method(request.user) and request.GET.get('method') != 'current':
        target = reverse('factbase:generate')
        if request.GET.get('jd', '').isdigit():
            target += f"?jd={request.GET['jd']}"
        return redirect(target)
    # Pre-fetch models for the dropdown
    model_choices = []
    models_list = []
    fetch_error = None

    try:
        service = OpenRouterService(request.user)
        raw_models = service.get_models()
        fetch_error = getattr(service, 'model_fetch_warning', None)
        ranked = service.rank_models_for_resume(raw_models)
        models_list = ranked
        for m in ranked:
            label = f"{m['name']} | ctx:{m['context_length']:,} | {m['cost_tier']} cost"
            model_choices.append((m['id'], label))
    except Exception as e:
        fetch_error = str(e)

    initial_jd = request.GET.get('jd')
    initial_mr = request.GET.get('mr')
    default_model = AppSettings.get('default_model', '', user=request.user)

    # Arriving from a JD page (?jd=) without an explicit master: suggest one
    # by matching the JD against master-resume names, as an editable pre-fill
    # rather than a silent choice. Short timeout - this blocks a page load.
    if request.method == 'GET' and initial_jd and not initial_mr and str(initial_jd).isdigit():
        jd_obj = JobDescription.objects.filter(owner=request.user, pk=int(initial_jd)).first()
        if jd_obj:
            try:
                selection_options = {'utility_model_override': default_model} if is_ollama(default_model) else {}
                suggested, how = select_master_resume(request.user, jd_obj, timeout=20, **selection_options)
            except Exception:
                suggested, how = None, ''
            if suggested:
                initial_mr = str(suggested.pk)
                messages.info(
                    request,
                    f'Auto-selected master resume "{suggested.name}" ({how}) — '
                    f'override below if it looks wrong.'
                )

    if request.method == 'POST':
        form = GenerateResumeForm(
            request.POST,
            model_choices=model_choices if model_choices else None,
            initial_jd=initial_jd,
            initial_mr=initial_mr,
            user=request.user,
        )
        if form.is_valid():
            master_resume = form.cleaned_data['master_resume']
            job_description = form.cleaned_data['job_description']
            model_id = form.cleaned_data['model_id']
            notes = form.cleaned_data.get('notes', '')
            is_government_job = form.cleaned_data.get('is_government_job', False)

            # Generating inline can block this request for minutes (JD/keyword
            # preprocessing + the main generation call + the QA check, each a
            # separate sequential LLM round-trip - see the OPENROUTER_RESPONSE_
            # TIMEOUT discussion), comfortably capable of tripping the gunicorn/
            # nginx timeout on a slow model. Hand off to the same background
            # job Batch Generate uses instead of running it in-request.
            generation_item = {
                'job_description_id': job_description.pk,
                'master_resume_id': master_resume.pk,
            }
            selected_evidence = [item.pk for item in form.cleaned_data['evidence']]
            if selected_evidence:
                generation_item['evidence_ids'] = selected_evidence
            batch_request = BatchResumeGenerationRequest.objects.create(
                owner=request.user,
                model_id=model_id,
                is_government_job=is_government_job,
                notes=notes,
                items=[generation_item],
            )
            try:
                launched = launch_batch_resume_generation(batch_request, user=request.user)
            except JobAlreadyRunningError as exc:
                batch_request.delete()
                messages.error(request, str(exc))
            else:
                if launched is None:
                    messages.info(request, 'Another generation is running — this one is queued and will start when it finishes.')
                return redirect('batch_generate_detail', pk=batch_request.pk)
    else:
        form = GenerateResumeForm(
            model_choices=model_choices if model_choices else None,
            initial_jd=initial_jd,
            initial_mr=initial_mr,
            user=request.user,
        )
        if default_model and model_choices:
            # Pre-select default model if available
            form.fields['model_id'].initial = default_model

    utility_model = AppSettings.get('utility_model', '', user=request.user).strip()
    return render(request, 'resume/generate_resume.html', {
        'form': form,
        'models_list': models_list,
        'fetch_error': fetch_error,
        'default_model': default_model,
        'utility_model': utility_model,
    })


def batch_generate_resume(request):
    # Batch runs always use the dedicated Batch Model setting (falling back to
    # Primary Model if unset) rather than a per-submission picker, so large
    # batches can be pointed at a cheaper/faster model without touching the
    # single-resume default.
    batch_model = AppSettings.get('batch_model', '', user=request.user).strip()
    if not batch_model:
        batch_model = AppSettings.get('default_model', '', user=request.user).strip()

    master_resumes = MasterResume.objects.filter(is_active=True, owner=request.user)

    job_descriptions = (
        JobDescription.objects.filter(owner=request.user)
        .select_related('application')
        .annotate(resume_count=Count('application__tailored_resumes'))
        .order_by('-created_at')
    )

    if request.method == 'POST':
        is_government_job = bool(request.POST.get('is_government_job'))
        shared_notes = request.POST.get('notes', '').strip()
        selected_ids = request.POST.getlist('include')

        if not batch_model:
            messages.error(request, 'Set a Batch Model (or Primary Model) in Settings before generating.')
        elif not selected_ids:
            messages.error(request, 'Select at least one job description to generate for.')
        else:
            jd_map = {
                str(jd.pk): jd
                for jd in job_descriptions.filter(pk__in=selected_ids)
            }

            items = []
            for jd_id in selected_ids:
                jd = jd_map.get(jd_id)
                if not jd:
                    continue
                master_resume_id = request.POST.get(f'master_resume_{jd_id}', '').strip()
                items.append({
                    'job_description_id': jd.pk,
                    'master_resume_id': int(master_resume_id) if master_resume_id.isdigit() else None,
                })

            if not items:
                messages.error(request, 'None of the selected job descriptions could be found.')
            else:
                # Generating N resumes inline would block this request for up to
                # N * OPENROUTER_RESPONSE_TIMEOUT seconds — comfortably past the
                # gunicorn/nginx timeout for anything but a single item. Instead
                # hand the batch to a detached subprocess (same mechanism as
                # surveillance's Cron Jobs / company discovery) and let the
                # detail page poll for progress.
                batch_request = BatchResumeGenerationRequest.objects.create(
                    owner=request.user,
                    model_id=batch_model,
                    is_government_job=is_government_job,
                    notes=shared_notes,
                    items=items,
                )
                try:
                    launched = launch_batch_resume_generation(batch_request, user=request.user)
                except JobAlreadyRunningError as exc:
                    batch_request.delete()
                    messages.error(request, str(exc))
                else:
                    if launched is None:
                        messages.info(request, 'Another generation is running — this batch is queued and will start when it finishes.')
                    return redirect('batch_generate_detail', pk=batch_request.pk)

    return render(request, 'resume/batch_generate.html', {
        'job_descriptions': job_descriptions,
        'master_resumes': master_resumes,
        'batch_model': batch_model,
    })


def batch_generate_detail(request, pk):
    batch_request = get_object_or_404(
        BatchResumeGenerationRequest.objects.select_related('cron_job_run'),
        pk=pk, owner=request.user,
    )
    # Safety net for a queued request whose predecessor died without
    # handing over (no-op unless this one is queued and nothing is running).
    if batch_request.queued:
        start_next_queued_batch(request.user)
        batch_request.refresh_from_db()
    # Cheap on every load: no-ops unless this batch used a ":batch"-only
    # model id and is still waiting on OpenRouter's async Batch API.
    poll_and_finalize_openrouter_batch(batch_request)

    jd_map = {
        jd.pk: jd for jd in
        JobDescription.objects.filter(pk__in=[item['job_description_id'] for item in batch_request.items])
    }
    tailored_map = {
        tr.pk: tr for tr in
        TailoredResume.objects.filter(pk__in=[
            r['tailored_resume_id'] for r in batch_request.results if r.get('tailored_resume_id')
        ])
    }

    results = [
        {**r, 'job_description': jd_map.get(r['job_description_id']), 'tailored_resume': tailored_map.get(r.get('tailored_resume_id'))}
        for r in batch_request.results
    ]
    # Items not yet reflected in `results` — the run is still in progress.
    pending_jds = [
        jd_map[item['job_description_id']]
        for item in batch_request.items[len(batch_request.results):]
        if item['job_description_id'] in jd_map
    ]

    return render(request, 'resume/batch_generate_detail.html', {
        'batch_request': batch_request,
        'results': results,
        'pending_jds': pending_jds,
    })


def batch_generate_status(request, pk):
    """
    JSON polling endpoint for one batch_request's progress. Deliberately
    separate from surveillance_cron_status: that endpoint reports whatever
    single pipeline job happens to be running system-wide, which no longer
    identifies *this* job now that resume-generation jobs run independently
    of (and concurrently with) pipeline jobs and each other — see
    launch_batch_resume_generation's docstring.
    """
    batch_request = get_object_or_404(
        BatchResumeGenerationRequest.objects.select_related('cron_job_run'),
        pk=pk, owner=request.user,
    )
    job_run = batch_request.cron_job_run

    # Everything the worker has written to this job's transcript since the
    # byte offset the client last saw (see resume/services/stream_log.py).
    # Served on the same poll as the progress numbers so the live view needs
    # exactly one request loop, and served whether or not the job is still
    # running — a client that polls right as the job finishes still has to
    # be able to drain the tail of the last resume.
    try:
        offset = max(0, int(request.GET.get('offset', 0)))
    except (TypeError, ValueError):
        offset = 0
    stream_text, stream_offset = read_stream(job_run.id if job_run else None, offset)

    return JsonResponse({
        'queued': batch_request.queued,
        'running': bool(job_run) and job_run.status == job_run.STATUS_RUNNING,
        'current': job_run.current if job_run else 0,
        'total': job_run.total if job_run else None,
        'current_label': job_run.current_label if job_run else '',
        'stream': stream_text,
        'stream_offset': stream_offset,
    })


# ---------------------------------------------------------------------------
# Tailored Resumes
# ---------------------------------------------------------------------------

def tailored_resume_list(request):
    resumes = TailoredResume.objects.filter(owner=request.user).select_related(
        'application__job_description', 'master_resume'
    )
    return render(request, 'resume/tailored_resume_list.html', {'resumes': resumes})


def export_resume_jd_pairs(request):
    """
    Export every (master resume, job description, tailored resume) triple as a
    zip of three CSVs (masters.csv, prompts.csv, pairs.csv), shaped to
    minimize tokens for later LLM analysis. See build_export_bundle for the
    dedup/diffing scheme — the same bundle also backs analyze_prompt_performance.
    """
    bundle = build_export_bundle(request.user)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('masters.csv', bundle['masters_csv'])
        zf.writestr('prompts.csv', bundle['prompts_csv'])
        zf.writestr('pairs.csv', bundle['pairs_csv'])

    timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="quickresume_export_{timestamp}.zip"'
    return response


def analyze_prompt_performance_view(request):
    model_choices = []
    fetch_error = None
    try:
        service = OpenRouterService(request.user)
        raw_models = service.get_models()
        fetch_error = getattr(service, 'model_fetch_warning', None)
        ranked = service.rank_models_for_resume(raw_models)
        for m in ranked:
            label = f"{m['name']} | ctx:{m['context_length']:,} | {m['cost_tier']} cost"
            model_choices.append((m['id'], label))
    except Exception as e:
        fetch_error = str(e)

    bundle = build_export_bundle(request.user)
    bundle_text = bundle_as_text(bundle)
    estimated_tokens = token_estimate(bundle_text)

    if request.method == 'POST':
        model_id = request.POST.get('model_id', '').strip()
        if not model_id:
            messages.error(request, 'Select a model before running the analysis.')
        elif bundle['resume_count'] == 0:
            messages.error(request, 'No generated resumes to analyze yet.')
        else:
            service = OpenRouterService(request.user)
            try:
                result = service.analyze_prompt_performance(bundle_text, model_id)
            except Exception as e:
                messages.error(request, f'Analysis failed: {e}')
                return redirect('analyze_prompt_performance')

            report = PromptAnalysisReport.objects.create(
                owner=request.user,
                model_used=model_id,
                resume_count=bundle['resume_count'],
                content=result['content'],
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
            )
            APIUsage.objects.create(
                owner=request.user,
                model=model_id,
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
                purpose='prompt_analysis',
            )
            messages.success(request, 'Analysis complete.')
            return redirect('prompt_analysis_detail', pk=report.pk)

    return render(request, 'resume/analyze_prompt.html', {
        'model_choices': model_choices,
        'fetch_error': fetch_error,
        'resume_count': bundle['resume_count'],
        'estimated_tokens': estimated_tokens,
    })


def prompt_analysis_list(request):
    reports = PromptAnalysisReport.objects.filter(owner=request.user)
    return render(request, 'resume/prompt_analysis_list.html', {'reports': reports})


def prompt_analysis_detail(request, pk):
    report = get_object_or_404(PromptAnalysisReport, pk=pk, owner=request.user)
    return render(request, 'resume/prompt_analysis_detail.html', {'report': report})


@require_POST
def prompt_analysis_delete(request, pk):
    report = get_object_or_404(PromptAnalysisReport, pk=pk, owner=request.user)
    report.delete()
    messages.success(request, 'Analysis report deleted.')
    return redirect('prompt_analysis_list')


def tailored_resume_detail(request, pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('application__job_description', 'master_resume'),
        pk=pk, owner=request.user,
    )
    links = resume.links.all()
    link_form = ResumeLinkForm()
    cover_letter = getattr(resume, 'cover_letter', None)
    primary_model = AppSettings.get('default_model', '', user=request.user)

    ats = _latest_ats_report(resume)
    master_text = ((resume.generation_inputs or {}).get('master_resume', {}).get('content')
                   or (resume.master_resume.content if resume.master_resume else ''))
    return render(request, 'resume/tailored_resume_detail.html', {
        'resume': resume,
        'ats': ats,
        'jd_coverage': ats.jd_coverage if ats else None,
        'keyword_gaps': split_missing_terms(ats.jd_coverage if ats else None, master_text),
        'claims_approved': resume.revisions.filter(number=resume.revision_number, claim_approval__isnull=False).exists(),
        'links': links,
        'link_form': link_form,
        'cover_letter': cover_letter,
        'primary_model': primary_model,
    })


def tailored_resume_edit(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    if request.method == 'POST':
        form = TailoredResumeEditForm(request.POST, instance=resume)
        if form.is_valid():
            try:
                save_revision(resume, content=form.cleaned_data['content'], notes=form.cleaned_data['notes'],
                              expected_version=form.cleaned_data['expected_version'])
            except RevisionConflict as exc:
                form.add_error(None, exc)
            else:
                messages.success(request, 'Revision saved. Regenerate the PDF to include content changes.')
                return redirect('tailored_resume_detail', pk=pk)
    else:
        form = TailoredResumeEditForm(instance=resume)
    return render(request, 'resume/tailored_resume_edit.html', {
        'form': form,
        'resume': resume,
    })


@require_POST
def quick_save_resume_content(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    data = request.POST.copy()
    data['notes'] = resume.notes
    form = TailoredResumeEditForm(data, instance=resume)
    if form.is_valid():
        try:
            save_revision(resume, content=form.cleaned_data['content'], notes=form.cleaned_data['notes'],
                          expected_version=form.cleaned_data['expected_version'])
        except RevisionConflict as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Revision saved. Regenerate the PDF to include content changes.')
            return redirect('tailored_resume_detail', pk=pk)
    return render(request, 'resume/tailored_resume_edit.html', {'resume': resume, 'form': form}, status=409)


def resume_history(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    # Old and newly imported rows acquire a labeled baseline, never fabricated inputs.
    ensure_revision(resume)
    revisions = resume.revisions.prefetch_related('artifacts__ats_reports')
    try:
        version = int(request.GET.get('version', resume.revision_number))
    except ValueError:
        raise Http404('Invalid revision.')
    selected = get_object_or_404(revisions, number=version)
    diff = '\n'.join(difflib.unified_diff(
        selected.content.splitlines(), resume.content.splitlines(),
        fromfile=f'Revision {selected.number}', tofile=f'Current revision {resume.revision_number}', lineterm='',
    ))
    return render(request, 'resume/resume_history.html', {
        'resume': resume, 'revisions': revisions, 'selected': selected, 'diff': diff,
        'generation_inputs': json.dumps(resume.generation_inputs, ensure_ascii=False, indent=2) if resume.generation_inputs else '',
    })


@require_POST
def resume_restore(request, pk, version):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    revision = get_object_or_404(ResumeRevision, tailored_resume=resume, number=version)
    try:
        expected = int(request.POST.get('expected_version', ''))
        save_revision(resume, content=revision.content, notes=resume.notes,
                      expected_version=expected, origin='restore')
    except (ValueError, RevisionConflict) as exc:
        return HttpResponse(str(exc), status=409, content_type='text/plain')
    messages.success(request, 'Earlier text restored as a new revision. Regenerate the PDF before using it.')
    return redirect('resume_history', pk=pk)


def resume_artifact_download(request, pk):
    artifact = get_object_or_404(ResumeArtifact, pk=pk, revision__tailored_resume__owner=request.user)
    try:
        file = artifact.pdf_file.open('rb')
    except OSError:
        raise Http404('PDF not found.')
    return FileResponse(file, as_attachment=True, filename=f'resume_revision_{artifact.revision.number}_{pk}.pdf')


@require_POST
def tailored_resume_delete(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    resume.delete()
    messages.success(request, 'Resume deleted.')
    return redirect('tailored_resume_list')


def download_pdf(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    if resume.pdf_is_stale:
        return HttpResponse('This PDF belongs to an earlier revision. Regenerate it or download it from revision history.', status=409)
    if not resume.pdf_file:
        raise Http404("No PDF available for this resume.")
    pdf_path = os.path.join(settings.MEDIA_ROOT, str(resume.pdf_file))
    if not os.path.exists(pdf_path):
        raise Http404("PDF file not found on disk.")
    response = FileResponse(
        open(pdf_path, 'rb'),
        content_type='application/pdf',
    )
    safe_title = ''.join(
        c if c.isalnum() or c in '-_ ' else '_'
        for c in str(resume.application.job_description)
    ).strip()
    response['Content-Disposition'] = f'attachment; filename="resume_{safe_title}.pdf"'
    return response


@require_POST
def regenerate_pdf(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    try:
        revision = ensure_revision(resume)
        pdf_filename = f'resume_{resume.pk}_{uuid.uuid4().hex}.pdf'
        pdf_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, pdf_filename)

        generate_ats_resume_pdf(revision.content, pdf_path, resume.template_settings)
        artifact = attach_pdf(resume, revision, f'resumes/{pdf_filename}')

        # The parse check describes the bytes on disk, so a new PDF needs a new
        # report — a stale score sitting beside fresh output is worse than none.
        run_ats_report(resume, pdf_path, resume.application.job_description.content, artifact=artifact)

        # QA check after regeneration
        qa_model = AppSettings.get('utility_model', '', user=request.user).strip() or QA_FALLBACK_MODEL
        if is_ollama(resume.model_used):
            qa_model = resume.model_used
        run_pdf_qa(resume, revision.content, OpenRouterService(request.user), qa_model, artifact=artifact)

        messages.success(request, 'PDF regenerated successfully.')
    except Exception as e:
        messages.error(request, f'PDF regeneration failed: {e}')
    return redirect('tailored_resume_detail', pk=pk)



# ---------------------------------------------------------------------------
# ATS parse check
# ---------------------------------------------------------------------------

def _latest_ats_report(resume):
    if resume.pdf_is_stale:
        return None
    if resume.pdf_revision_number is None:
        return resume.ats_reports.filter(artifact__isnull=True).first()
    return resume.ats_reports.filter(artifact__revision__number=resume.revision_number,
                                     artifact__pdf_file=resume.pdf_file.name).first()


def ats_report(request, pk):
    """The deterministic parse-check + JD-coverage report for one resume."""
    resume = get_object_or_404(
        TailoredResume.objects.select_related('application__job_description'),
        pk=pk, owner=request.user,
    )
    report = _latest_ats_report(resume)
    return render(request, 'resume/ats_report.html', {
        'resume': resume,
        'report': report,
        'jd_coverage': (report.jd_coverage if report else None),
        'category_order': CATEGORY_ORDER,
    })


@require_POST
def ats_run(request, pk):
    """Recompute the report against the current PDF. Costs no tokens."""
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    if not resume.pdf_file or resume.pdf_is_stale:
        messages.error(request, 'There is no PDF to check yet — regenerate it first.')
        return redirect('tailored_resume_detail', pk=pk)

    job_description = resume.application.job_description
    artifact = ResumeArtifact.objects.filter(revision__tailored_resume=resume, pdf_file=resume.pdf_file.name).first()
    analysis = run_ats_report(resume, resume.pdf_file.path, job_description.content, artifact=artifact)
    if analysis is None:
        messages.error(request, 'The parse check could not read that PDF.')
    else:
        messages.success(
            request,
            f'Parse check complete — {analysis.passed_checks} of '
            f'{analysis.applicable_checks} applicable checks passed.',
        )
    return redirect('ats_report', pk=pk)


# ---------------------------------------------------------------------------
# Cover Letter
# ---------------------------------------------------------------------------

def generate_cover_letter_view(request, resume_pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('application__job_description', 'master_resume'),
        pk=resume_pk, owner=request.user,
    )

    if request.method != 'POST':
        return redirect('tailored_resume_detail', pk=resume_pk)

    # Cover letters are written by the primary model only — never the utility
    # model, and there is deliberately no fallback to it when no primary model
    # is set (that is an error, below).
    primary_model = AppSettings.get('default_model', '', user=request.user).strip()
    # Allow overriding model via form
    form_model = request.POST.get('model_id', '').strip()
    model_id = form_model or primary_model

    if not model_id:
        messages.error(request, 'No model configured. Set a primary model in Settings.')
        return redirect('tailored_resume_detail', pk=resume_pk)

    service = OpenRouterService(request.user)
    jd = resume.application.job_description
    compressed_jd = compress_text(jd.content)

    from resume.services.cover_letters import letter_state, save_letter, render_letter_pdf
    resume, existing_letter, _, source_revision = letter_state(request.user, resume_pk)
    expected_letter_id = existing_letter.pk if existing_letter else None
    expected_version = existing_letter.revision_number if existing_letter else 0
    compressed_resume = compress_resume(resume.content)

    user_story = AppSettings.get('user_story', '', user=request.user)

    # --- Primary model: write cover letter ---
    try:
        result = service.generate_cover_letter(
            resume_content=compressed_resume,
            jd_content=compressed_jd,
            model_id=model_id,
            company_name=jd.company or None,
            job_title=jd.title or None,
            user_story=user_story,
        )
    except Exception as e:
        messages.error(request, f'Cover letter generation failed: {e}')
        return redirect('tailored_resume_detail', pk=resume_pk)

    APIUsage.objects.create(
        owner=request.user,
        model=model_id,
        prompt_tokens=result['prompt_tokens'],
        completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'],
        purpose='cover_letter',
    )

    try:
        revision = save_letter(request.user, resume_pk, content=result['content'],
            expected_letter_id=expected_letter_id, expected_version=expected_version,
            resume_version=source_revision.number, origin='generation',
            generation_inputs={'resume_revision_id': source_revision.pk,
                'resume_content': source_revision.content, 'resume_sent': compressed_resume,
                'job_description': jd.content, 'job_sent': compressed_jd,
                'company': jd.company, 'title': jd.title, 'model': model_id, 'user_story': user_story},
            usage={'model_used': model_id, 'prompt_tokens': result['prompt_tokens'],
                   'completion_tokens': result['completion_tokens'], 'cost_usd': result['cost_usd']})
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
        # Preserve a paid result for manual recovery without overwriting newer edits.
        return render(request, 'resume/cover_letter_conflict.html', {'resume': resume, 'generated_content': result['content']}, status=409)
    try:
        render_letter_pdf(request.user, resume_pk, letter_id=revision.cover_letter_id, version=revision.number)
    except Exception as e:
        messages.warning(request, f'Cover letter saved but PDF failed: {e}')

    messages.success(request, 'Cover letter generated.')
    return redirect('tailored_resume_detail', pk=resume_pk)


def download_cover_letter_pdf(request, resume_pk):
    cl = get_object_or_404(
        CoverLetter, tailored_resume__pk=resume_pk, tailored_resume__owner=request.user,
    )
    if cl.pdf_file and cl.pdf_revision_number is not None and cl.pdf_revision_number != cl.revision_number:
        raise Http404("The PDF describes an earlier cover-letter revision. Render the current letter first.")
    if not cl.pdf_file:
        raise Http404("No PDF available.")
    pdf_path = os.path.join(settings.MEDIA_ROOT, str(cl.pdf_file))
    if not os.path.exists(pdf_path):
        raise Http404("PDF file not found on disk.")
    response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
    safe_title = ''.join(
        c if c.isalnum() or c in '-_ ' else '_'
        for c in str(cl.tailored_resume.application.job_description)
    ).strip()
    response['Content-Disposition'] = f'attachment; filename="cover_letter_{safe_title}.pdf"'
    return response


# ---------------------------------------------------------------------------
# Resume Links
# ---------------------------------------------------------------------------

@require_POST
def add_resume_link(request, resume_pk):
    resume = get_object_or_404(TailoredResume, pk=resume_pk, owner=request.user)
    form = ResumeLinkForm(request.POST)
    if form.is_valid():
        link = form.save(commit=False)
        link.tailored_resume = resume
        link.save()
        messages.success(request, f'Link "{link.label}" added.')
    else:
        messages.error(request, 'Invalid link data. Please check the fields.')
    return redirect('tailored_resume_detail', pk=resume_pk)


def edit_resume_link(request, pk):
    link = get_object_or_404(ResumeLink, pk=pk, tailored_resume__owner=request.user)
    resume_pk = link.tailored_resume.pk
    if request.method == 'POST':
        form = ResumeLinkForm(request.POST, instance=link)
        if form.is_valid():
            form.save()
            messages.success(request, f'Link "{link.label}" updated.')
            return redirect('tailored_resume_detail', pk=resume_pk)
    else:
        form = ResumeLinkForm(instance=link)
    return render(request, 'resume/resume_link_edit.html', {
        'form': form,
        'link': link,
        'resume_pk': resume_pk,
    })


@require_POST
def delete_resume_link(request, pk):
    link = get_object_or_404(ResumeLink, pk=pk, tailored_resume__owner=request.user)
    resume_pk = link.tailored_resume.pk
    link.delete()
    messages.success(request, 'Link deleted.')
    return redirect('tailored_resume_detail', pk=resume_pk)


@require_POST
def delete_cover_letter(request, resume_pk):
    with transaction.atomic():
        get_object_or_404(TailoredResume.objects.select_for_update(), pk=resume_pk, owner=request.user)
        cl = get_object_or_404(CoverLetter, tailored_resume__pk=resume_pk, tailored_resume__owner=request.user)
        cl.delete()
    messages.success(request, 'Cover letter deleted.')
    return redirect('tailored_resume_detail', pk=resume_pk)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def settings_view(request):
    models_list = []
    model_tabs = []
    fetch_error = None
    account_info = None

    service = OpenRouterService(request.user)

    def _fresh_settings_form():
        return SettingsForm(initial={
            'ollama_base_url': AppSettings.get('ollama_base_url', '', user=request.user),
            'openrouter_api_key': AppSettings.get('openrouter_api_key', '', user=request.user),
            'brave_search_api_key': AppSettings.get('brave_search_api_key', '', user=request.user),
            'perplexity_api_key': AppSettings.get('perplexity_api_key', '', user=request.user),
            'default_model': AppSettings.get('default_model', '', user=request.user),
            'batch_model': AppSettings.get('batch_model', '', user=request.user),
            'utility_model': AppSettings.get('utility_model', '', user=request.user),
            'vision_model': AppSettings.get('vision_model', '', user=request.user),
            'gmail_auto_accept': AppSettings.get('gmail_auto_accept', '1', user=request.user) != '0',
            'gmail_label_rejections': AppSettings.get('gmail_label_rejections', '', user=request.user) == '1',
            'gmail_archive_rejections': AppSettings.get('gmail_archive_rejections', '', user=request.user) == '1',
            'fit_assessment_enabled': AppSettings.get('fit_assessment_enabled', '', user=request.user) == '1',
            'followup_drafts_enabled': AppSettings.get('followup_drafts_enabled', '', user=request.user) == '1',
            'gap_analysis_enabled': AppSettings.get('gap_analysis_enabled', '', user=request.user) == '1',
            'postmortem_enabled': AppSettings.get('postmortem_enabled', '', user=request.user) == '1',
            'gmail_sync_model': AppSettings.get('gmail_sync_model', '', user=request.user),
            'advisor_model': AppSettings.get('advisor_model', '', user=request.user),
            'search_model': AppSettings.get('search_model', '', user=request.user),
            'govt_fit_model': AppSettings.get('govt_fit_model', '', user=request.user),
            'generation_method': get_generation_method(request.user),
        })

    # Two independent forms share this one page/URL — a hidden 'form_type'
    # field on each <form> says which one was submitted, since only one is
    # ever posted at a time. The one NOT submitted still needs a bound-to-
    # nothing instance below so the template can render it either way.
    if request.method == 'POST' and request.POST.get('form_type') == 'password':
        password_form = StyledPasswordChangeForm(request.user, request.POST)
        if password_form.is_valid():
            user = password_form.save()
            # PasswordChangeForm rotates the session auth hash; without this
            # the current session's hash no longer matches and the user who
            # just changed their own password gets logged out by it.
            update_session_auth_hash(request, user)
            messages.success(request, 'Password changed.')
            return redirect('settings')
        form = _fresh_settings_form()
    elif request.method == 'POST':
        form = SettingsForm(request.POST)
        password_form = StyledPasswordChangeForm(request.user)
        if form.is_valid():
            AppSettings.set('gmail_auto_accept', '1' if form.cleaned_data['gmail_auto_accept'] else '0', user=request.user)
            for preference in (
                'gmail_label_rejections', 'gmail_archive_rejections', 'fit_assessment_enabled',
                'followup_drafts_enabled', 'postmortem_enabled', 'gap_analysis_enabled',
            ):
                AppSettings.set(preference, '1' if form.cleaned_data[preference] else '', user=request.user)
            AppSettings.set('ollama_base_url', form.cleaned_data['ollama_base_url'], user=request.user)
            set_generation_method(request.user, form.cleaned_data.get('generation_method') or 'current')
            api_key = form.cleaned_data.get('openrouter_api_key', '').strip()
            brave_api_key = form.cleaned_data.get('brave_search_api_key', '').strip()
            perplexity_api_key = form.cleaned_data.get('perplexity_api_key', '').strip()
            default_model = form.cleaned_data.get('default_model', '').strip()

            if api_key:
                AppSettings.set('openrouter_api_key', api_key, user=request.user)
            if brave_api_key:
                AppSettings.set('brave_search_api_key', brave_api_key, user=request.user)
            if perplexity_api_key:
                AppSettings.set('perplexity_api_key', perplexity_api_key, user=request.user)
            if default_model is not None:
                AppSettings.set('default_model', default_model, user=request.user)
            batch_model_val = form.cleaned_data.get('batch_model', '').strip()
            AppSettings.set('batch_model', batch_model_val, user=request.user)
            utility_model_val = form.cleaned_data.get('utility_model', '').strip()
            AppSettings.set('utility_model', utility_model_val, user=request.user)
            AppSettings.set('vision_model', form.cleaned_data.get('vision_model', '').strip(), user=request.user)
            gmail_sync_model_val = form.cleaned_data.get('gmail_sync_model', '').strip()
            AppSettings.set('gmail_sync_model', gmail_sync_model_val, user=request.user)
            advisor_model_val = form.cleaned_data.get('advisor_model', '').strip()
            AppSettings.set('advisor_model', advisor_model_val, user=request.user)
            search_model_val = form.cleaned_data.get('search_model', '').strip()
            AppSettings.set('search_model', search_model_val, user=request.user)
            AppSettings.set('govt_fit_model', form.cleaned_data.get('govt_fit_model', '').strip(), user=request.user)

            messages.success(request, 'Settings saved.')
            return redirect('settings')
    else:
        form = _fresh_settings_form()
        password_form = StyledPasswordChangeForm(request.user)

    # Try to fetch models
    try:
        raw_models = service.get_models()
        fetch_error = getattr(service, 'model_fetch_warning', None)
        models_list = service.rank_models_for_resume(raw_models)
        model_tabs = group_models_by_price_tier(models_list)
    except Exception as e:
        # Some exceptions (StopIteration, KeyError) print as '' or just a key; the type name is the clue.
        fetch_error = f'{type(e).__name__}: {e}' if str(e) else type(e).__name__

    # Try to fetch account info
    try:
        account_info = service.get_account_credits()
    except Exception as e:
        account_info = {'error': str(e)}

    # API usage from DB
    usage_records = APIUsage.objects.filter(owner=request.user).order_by('-created_at')[:50]
    total_spend_result = APIUsage.objects.filter(owner=request.user).aggregate(total=Sum('cost_usd'))
    total_spend = total_spend_result['total'] or 0

    jd_push_token, _ = JDPushToken.objects.get_or_create(
        user=request.user, defaults={'token': secrets.token_urlsafe(32)}
    )

    gmail_connection = GmailConnection.objects.filter(user=request.user).first()
    gmail_configured = bool(settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET)
    gmail_redirect_uri = request.build_absolute_uri(reverse('gmail_oauth_callback'))

    latest_export = DataExportRequest.objects.filter(owner=request.user).select_related('cron_job_run').first()

    return render(request, 'resume/settings.html', {
        'form': form,
        'password_form': password_form,
        'jd_push_token': jd_push_token.token,
        'harness_key': HarnessKey.objects.filter(user=request.user).first(),
        'new_harness_key': request.session.pop('new_harness_key', None),
        'harness_usage': HarnessUsage.objects.filter(user=request.user)[:15],
        'latest_export': latest_export,
        'models_list': models_list,
        'model_tabs': model_tabs,
        'fetch_error': fetch_error,
        'account_info': account_info,
        'usage_records': usage_records,
        'total_spend': total_spend,
        'gmail_connection': gmail_connection,
        'gmail_configured': gmail_configured,
        'gmail_redirect_uri': gmail_redirect_uri,
        'gmail_rejected_label': gmail_service.REJECTED_LABEL_NAME,
    })


@require_POST
def regenerate_jd_push_token(request):
    JDPushToken.objects.update_or_create(
        user=request.user, defaults={'token': secrets.token_urlsafe(32)}
    )
    messages.success(request, 'JD push token regenerated. Update the extension with the new value.')
    return redirect('settings')


@require_POST
def harness_key_issue(request):
    """Create or rotate the agent key. Session + CSRF only; the raw key is shown once."""
    _, raw = HarnessKey.issue(request.user)
    HarnessUsage.objects.create(
        user=request.user, kind='override', method='POST', path=request.path,
        status_code=200, detail='Agent key issued or rotated from Settings.',
    )
    request.session['new_harness_key'] = raw
    return redirect('settings')


@require_POST
def harness_key_revoke(request):
    if HarnessKey.objects.filter(user=request.user).delete()[0]:
        HarnessUsage.objects.create(
            user=request.user, kind='override', method='POST', path=request.path,
            status_code=200, detail='Agent key revoked from Settings.',
        )
        messages.success(request, 'Agent key revoked.')
    return redirect('settings')


@require_POST
def harness_reenable(request):
    """Manual override after a harness suspension; session + CSRF only, never an API key."""
    key = HarnessKey.objects.filter(user=request.user, suspended_at__isnull=False).first()
    if key is not None:
        key.suspended_at = None
        key.suspension_reason = ''
        key.save(update_fields=['suspended_at', 'suspension_reason'])
        HarnessUsage.objects.create(
            user=request.user, kind='override', method='POST', path=request.path,
            status_code=200, detail='Agent access re-enabled from Settings.',
        )
        messages.success(request, 'Agent (API) access re-enabled.')
    return redirect('settings')


# ---------------------------------------------------------------------------
# Data export ("Export My Data")
# ---------------------------------------------------------------------------

@require_POST
def data_export_start(request):
    export_request = DataExportRequest.objects.create(owner=request.user)
    launch_data_export(export_request, user=request.user)
    messages.success(request, 'Export started — this page will show progress and a download link when it’s ready.')
    return redirect('settings')


def data_export_status(request, pk):
    """JSON polling endpoint for one export's progress, mirroring
    batch_generate_status's shape (see that view for why this is separate
    from surveillance_cron_status)."""
    export_request = get_object_or_404(
        DataExportRequest.objects.select_related('cron_job_run'), pk=pk, owner=request.user,
    )
    job_run = export_request.cron_job_run
    return JsonResponse({
        'running': bool(job_run) and job_run.status == job_run.STATUS_RUNNING,
        'failed': bool(job_run) and job_run.status == job_run.STATUS_FAILED,
        'error_message': job_run.error_message if job_run else '',
        'current': job_run.current if job_run else 0,
        'total': job_run.total if job_run else None,
        'current_label': job_run.current_label if job_run else '',
        'ready': bool(export_request.export_file),
        'download_url': reverse('data_export_download', args=[export_request.pk]) if export_request.export_file else '',
        'file_size': export_request.file_size,
    })


def data_export_download(request, pk):
    export_request = get_object_or_404(DataExportRequest, pk=pk, owner=request.user)
    if not export_request.export_file:
        raise Http404("This export isn't ready yet.")
    file_path = os.path.join(settings.MEDIA_ROOT, str(export_request.export_file))
    if not os.path.exists(file_path):
        raise Http404("Export file not found on disk.")
    response = FileResponse(open(file_path, 'rb'), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{os.path.basename(file_path)}"'
    return response


# ---------------------------------------------------------------------------
# Gmail connector
# ---------------------------------------------------------------------------

def gmail_connect(request):
    if not (settings.GOOGLE_OAUTH_CLIENT_ID and settings.GOOGLE_OAUTH_CLIENT_SECRET):
        messages.error(
            request,
            'Gmail is not configured — set GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET '
            'in the server environment first.',
        )
        return redirect('settings')

    state = secrets.token_urlsafe(24)
    request.session['gmail_oauth_state'] = state
    redirect_uri = request.build_absolute_uri(reverse('gmail_oauth_callback'))
    return redirect(gmail_service.get_authorization_url(redirect_uri, state))


def gmail_oauth_callback(request):
    error = request.GET.get('error')
    if error:
        messages.error(request, f'Gmail connection cancelled: {error}')
        return redirect('settings')

    state = request.GET.get('state', '')
    expected_state = request.session.pop('gmail_oauth_state', None)
    if not expected_state or state != expected_state:
        messages.error(request, 'Gmail connection failed — invalid OAuth state, please try again.')
        return redirect('settings')

    code = request.GET.get('code')
    if not code:
        messages.error(request, 'Gmail connection failed — no authorization code returned.')
        return redirect('settings')

    redirect_uri = request.build_absolute_uri(reverse('gmail_oauth_callback'))
    try:
        tokens = gmail_service.exchange_code_for_tokens(code, redirect_uri)
        email_address = gmail_service.get_profile_email(tokens['access_token'])
    except Exception as e:
        messages.error(request, f'Gmail connection failed: {e}')
        return redirect('settings')

    field_values = {
        'email_address': email_address,
        'access_token': tokens.get('access_token', ''),
        'token_expires_at': timezone.now() + datetime.timedelta(seconds=tokens.get('expires_in', 3600)),
    }
    # Google only returns refresh_token on first consent — since get_authorization_url
    # always passes prompt=consent this normally arrives every time, but keep the
    # existing one on the off chance a response omits it.
    if tokens.get('refresh_token'):
        field_values['refresh_token'] = tokens['refresh_token']

    connection, created = GmailConnection.objects.get_or_create(user=request.user, defaults=field_values)
    if not created:
        for field, value in field_values.items():
            setattr(connection, field, value)
        connection.save()

    if not connection.refresh_token:
        messages.error(
            request,
            'Gmail connected but Google did not return a refresh token — disconnect, revoke access at '
            'https://myaccount.google.com/permissions, and reconnect.',
        )
    else:
        messages.success(request, f'Gmail connected: {email_address}')
    return redirect('settings')


@require_POST
def gmail_disconnect(request):
    GmailConnection.objects.filter(user=request.user).delete()
    messages.success(request, 'Gmail disconnected.')
    return redirect('settings')


@require_POST
def gmail_sync(request):
    # Runs as a detached subprocess (see launch_gmail_sync) rather than
    # inline here — a real inbox means enough sequential Gmail/OpenRouter
    # calls to exceed a reverse proxy's response timeout (e.g. Cloudflare's
    # 524) if run synchronously in this request.
    try:
        launch_gmail_sync(request.user)
    except JobAlreadyRunningError:
        messages.info(request, 'Gmail sync is already running — check back shortly.')
    except Exception as e:
        messages.error(request, f'Gmail sync failed to start: {e}')
    else:
        messages.success(request, 'Gmail sync started in the background — refresh in a bit to see the results.')
    return redirect('settings')


# ---------------------------------------------------------------------------
# Extension API
# ---------------------------------------------------------------------------

@ratelimit(key='ip', rate='30/m', method='POST', block=True)
@csrf_exempt
@require_POST
def job_description_push(request):
    # Called from the Brave/Chrome extension background worker, which has no
    # Django session to authenticate with — each user's own JDPushToken
    # (issued from the Settings page) substitutes for session/CSRF auth and
    # tells us which account the pushed JD belongs to.
    provided_key = request.headers.get('X-API-Key', '')
    push_token = JDPushToken.objects.filter(token=provided_key).select_related('user').first() if provided_key else None
    if push_token is not None:
        owner = push_token.user
    elif settings.LOCAL_MODE:
        # Single-user local instance — no key needed, everything belongs to
        # the one auto-authenticated account.
        from .middleware import _get_local_user
        owner = _get_local_user()
    else:
        return JsonResponse({'error': 'Unauthorized'}, status=401)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    title_max = JobDescription._meta.get_field('title').max_length
    company_max = JobDescription._meta.get_field('company').max_length
    url_max = JobDescription._meta.get_field('url').max_length

    title = data.get('title', '').strip()[:title_max]
    company = data.get('company', '').strip()[:company_max]
    content = data.get('content', '').strip()
    url = data.get('url', '').strip()[:url_max]

    if not title and not content:
        return JsonResponse({'error': 'title or content is required'}, status=400)

    jd = JobDescription.objects.create(
        owner=owner,
        title=title or 'Untitled',
        company=company,
        content=content,
        url=url,
    )
    Application.objects.create(job_description=jd, owner=owner)

    _watch_company_from_jd(jd)
    run_fit_analysis(jd)
    run_fit_assessment(jd)
    infer_job_role(jd)
    infer_job_category(jd)

    display_title = f"{jd.title} at {jd.company}" if jd.company else jd.title
    return JsonResponse({'id': jd.id, 'title': display_title, 'created': True}, status=201)


def user_story_view(request):
    story_key = 'user_story'
    if request.method == 'POST':
        form = UserStoryForm(request.POST)
        if form.is_valid():
            AppSettings.set(story_key, form.cleaned_data.get('content', '').strip(), user=request.user)
            messages.success(request, 'User story saved.')
            return redirect('user_story')
    else:
        form = UserStoryForm(initial={'content': AppSettings.get(story_key, '', user=request.user)})

    return render(request, 'resume/user_story.html', {'form': form})


def background_work(request):
    from django.core.paginator import Paginator
    from .services.background_work import background_work_for
    from workers.services.queue_policy import queue_retry_at
    from workers.services.health import watchdog_health

    page = Paginator(background_work_for(request.user), 25).get_page(request.GET.get('page'))
    labels = {'resume': 'Resume generation', 'analysis': 'Gap analysis',
              'retrospective': 'Rejection retrospective', 'worker': 'Background job'}
    now = timezone.now()
    for row in page.object_list:
        row['kind_label'] = labels[row['kind']]
        row['is_active'] = row['work_status'] in ('queued', 'generating', 'running')
        row['lease_expired'] = row['work_status'] in ('generating', 'running') and row['lease_end'] and row['lease_end'] <= now
        if row['kind'] == 'worker':
            row['title'] = row['title'].replace('_', ' ').capitalize()
            row['url'] = reverse('batch_generate_detail', args=[row['target_id']]) if row['target_id'] else None
        else:
            route = 'analysis_run_detail' if row['kind'] == 'analysis' else 'application_detail'
            row['url'] = reverse(route, args=[row['target_id']])
    from govjobs.services.pipeline import card_context as govjobs_card
    from remotejobs.services.pipeline import card_context as remotejobs_card
    return render(request, 'resume/background_work.html', {
        'govjobs': govjobs_card(request.user),
        'remotejobs': remotejobs_card(request.user),
        'page': page,
        'resume_retry_at': queue_retry_at('process_resume_queue'),
        'analysis_retry_at': queue_retry_at('process_analysis_queue'),
        'watchdog': watchdog_health(),
    })


@require_POST
def background_worker_cancel(request, pk):
    from surveillance.models import CronJobRun
    from workers.services.runner import stop_job
    from workers.services.queue_policy import QUEUE_COMMANDS
    run = get_object_or_404(CronJobRun.objects.exclude(command_name__in=QUEUE_COMMANDS),
                           pk=pk, triggered_by=request.user)
    stop_job(run)
    messages.success(request, 'Worker stopped. Requests already sent may still complete or incur a charge.')
    return redirect('background_work')


def generation_checkpoints(request):
    from django.core.paginator import Paginator
    from .models import GenerationCheckpoint
    checkpoints = GenerationCheckpoint.objects.filter(owner=request.user).select_related(
        'worker', 'application__job_description', 'output', 'artifact')
    if request.GET.get('application'):
        if not request.GET['application'].isdigit():
            raise Http404('Invalid application.')
        application = get_object_or_404(Application, owner=request.user, pk=request.GET['application'])
        checkpoints = checkpoints.filter(application=application)
    return render(request, 'resume/generation_checkpoints.html', {
        'page': Paginator(checkpoints, 25).get_page(request.GET.get('page')),
        'application_filter': request.GET.get('application', ''),
    })


def generation_checkpoint_download(request, pk):
    from .models import GenerationCheckpoint
    checkpoint = get_object_or_404(GenerationCheckpoint, owner=request.user, pk=pk)
    response = JsonResponse({'id': str(checkpoint.pk), 'model': checkpoint.model_id,
                             'inputs': checkpoint.inputs, 'response': checkpoint.response,
                             'system_prompt': checkpoint.system_prompt, 'notes': checkpoint.notes})
    response['Content-Disposition'] = f'attachment; filename="generation_{checkpoint.pk}.json"'
    return response


@require_POST
def generation_checkpoint_finish(request, pk):
    from .models import GenerationCheckpoint
    from .services.checkpoints import job_from_checkpoint
    from .services.generation import finalize_tailored_resume_job
    checkpoint = get_object_or_404(GenerationCheckpoint.objects.select_related('worker'), owner=request.user, pk=pk)
    if not checkpoint.can_finish:
        return HttpResponse('A saved response and a stopped or expired worker are required.', status=409)
    try:
        resume, pdf_error = finalize_tailored_resume_job(
            job_from_checkpoint(checkpoint, OpenRouterService(request.user)), checkpoint.response, run_qa=False, recovering=True,
        )
    except Exception as exc:
        messages.error(request, f'Could not finish the saved result: {exc}')
        return redirect('generation_checkpoints')
    if pdf_error:
        messages.warning(request, f'Resume text is saved; PDF processing failed: {pdf_error}')
    else:
        messages.success(request, 'Saved result finalized without another model request. Model QA was not rerun.')
    return redirect('tailored_resume_detail', pk=resume.pk)


def gmail_reviews(request):
    from django.core.paginator import Paginator
    from .models import GmailUpdateProposal
    proposals = GmailUpdateProposal.objects.filter(owner=request.user).select_related('application__job_description')
    selected_status = request.GET.get('status', 'pending')
    if selected_status in ('pending', 'accepted', 'dismissed', 'undone'):
        proposals = proposals.filter(status=selected_status)
    return render(request, 'resume/gmail_reviews.html', {
        'page': Paginator(proposals, 25).get_page(request.GET.get('page')), 'selected_status': selected_status,
    })


def gmail_review_detail(request, pk):
    from .models import GmailUpdateProposal
    from .forms import GmailReviewForm
    from .services.gmail_review import accept_proposal
    proposal = get_object_or_404(GmailUpdateProposal, pk=pk, owner=request.user)
    form = GmailReviewForm(request.POST if request.method == 'POST' else None, user=request.user, proposal=proposal)
    if request.method == 'POST' and form.is_valid():
        try:
            accept_proposal(proposal.pk, request.user, form.cleaned_data['application'].pk,
                            form.cleaned_data['stage'], form.cleaned_data['expected_state'], form.cleaned_data['allow_regression'])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Gmail review accepted.')
            return redirect('gmail_review_detail', pk=pk)
    return render(request, 'resume/gmail_review_detail.html', {'proposal': proposal, 'form': form})


@require_POST
def gmail_review_decision(request, pk, action):
    from .models import GmailUpdateProposal
    from .services.gmail_review import dismiss_proposal, undo_proposal
    proposal = get_object_or_404(GmailUpdateProposal, pk=pk, owner=request.user)
    if action not in ('dismiss', 'undo'):
        raise Http404()
    try:
        (dismiss_proposal if action == 'dismiss' else undo_proposal)(proposal.pk, request.user)
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    else:
        messages.success(request, 'Review dismissed.' if action == 'dismiss' else 'Review undone. Gmail filing and previously started analyses are unchanged.')
    return redirect('gmail_review_detail', pk=pk)


def setup_health(request):
    from .services.onboarding import setup_steps, check_provider, set_dismissed
    from workers.services.health import watchdog_health
    result = None
    if request.method == 'POST' and request.POST.get('action') in ('dismiss', 'restore'):
        set_dismissed(request.user, request.POST['action'] == 'dismiss')
        messages.success(request, 'Dashboard guide hidden. It stays available here.' if request.POST['action'] == 'dismiss' else 'Dashboard guide restored.')
        return redirect('setup_health')
    if request.method == 'POST':
        target = request.POST.get('target', 'primary')
        if target not in ('primary', 'batch'):
            return HttpResponse('Choose Primary or Batch.', status=400)
        result = check_provider(request.user, target)
        result['target'] = target.capitalize()
    steps, configuration = setup_steps(request.user)
    return render(request, 'resume/setup_health.html', {
        'steps': steps, 'configuration': configuration,
        'completed': sum(step['done'] for step in steps),
        'dismissed': AppSettings.get('onboarding_dismissed', '', user=request.user) == '1',
        'provider_result': result, 'watchdog': watchdog_health(),
    })
