from django.contrib import messages
from django.http import Http404
from django.utils import timezone
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from resume.models import Application, ApplicationLogEntry, AppSettings, JobDescription, MasterResume
from .models import AnalysisRun, CandidateProfileRun, FollowUpDraft, Suggestion
from .services.candidate_profile import (
    MAX_JOB_DESCRIPTIONS, run_candidate_profile_analysis, select_job_descriptions,
)
from resume.services.gmail import GmailClient
from .services.apply import ApplyError, apply_suggestion
from .services.deletion_request import (
    MAX_RECIPIENTS, draft_deletion_reminder, draft_deletion_request, parse_addresses,
)
from .services.queue import queue_followup_for_application, queue_post_mortem_for_application
from .services.suggestions import gap_analysis_enabled, run_analysis


def run_list(request):
    runs = AnalysisRun.objects.filter(owner=request.user).select_related(
        'master_resume', 'job_description',
    )
    return render(request, 'analysis/run_list.html', {'runs': runs})


def run_new(request):
    master_resumes = MasterResume.objects.filter(owner=request.user, is_active=True)
    job_descriptions = JobDescription.objects.filter(owner=request.user)
    default_model = AppSettings.get('default_model', '', user=request.user)

    if request.method == 'POST':
        if not gap_analysis_enabled(request.user):
            messages.error(request, 'Gap analysis is turned off. Enable it under Settings > Optional features.')
            return redirect('analysis_run_list')
        master_resume = get_object_or_404(
            MasterResume, pk=request.POST.get('master_resume_id'), owner=request.user,
        )
        job_description = get_object_or_404(
            JobDescription, pk=request.POST.get('job_description_id'), owner=request.user,
        )
        model_id = (request.POST.get('model_id') or default_model or '').strip()
        if not model_id:
            messages.error(request, 'Choose a model (or set a default model in Settings).')
            return render(request, 'analysis/run_new.html', {
                'master_resumes': master_resumes, 'job_descriptions': job_descriptions,
                'default_model': default_model,
            })

        result = run_analysis(master_resume, job_description, model_id, user=request.user)

        run = AnalysisRun.objects.create(
            owner=request.user,
            master_resume=master_resume,
            job_description=job_description,
            status=result['status'],
            error=result['error'],
            model_id=result['model_id'],
            raw_response=result['raw_response'],
        )
        if result['status'] == AnalysisRun.STATUS_COMPLETED:
            Suggestion.objects.bulk_create([
                Suggestion(
                    run=run,
                    role_hint=s['role_hint'],
                    suggestion_type=s.get('suggestion_type', Suggestion.TYPE_ADDITION),
                    original_text=s.get('original_text', ''),
                    suggested_bullet=s['suggested_bullet'],
                    rationale=s['rationale'],
                    grounding=s['grounding'],
                )
                for s in result['suggestions']
            ])
        else:
            messages.error(request, f"Analysis failed: {result['error']}")
        return redirect('analysis_run_detail', pk=run.pk)

    return render(request, 'analysis/run_new.html', {
        'master_resumes': master_resumes, 'job_descriptions': job_descriptions,
        'default_model': default_model,
    })


def run_detail(request, pk):
    run = get_object_or_404(
        AnalysisRun.objects.select_related('master_resume', 'job_description'),
        pk=pk, owner=request.user,
    )
    return render(request, 'analysis/run_detail.html', {
        'run': run,
        'suggestions': run.suggestions.all(),
    })


@require_POST
def suggestion_accept(request, pk):
    # Suggestion has no direct owner FK — only via its parent run — so the
    # ownership check traverses run__owner. Precedented elsewhere in this
    # codebase, e.g. resume/views.py's
    # get_object_or_404(ApplicationLogEntry, pk=pk, application__owner=request.user).
    suggestion = get_object_or_404(Suggestion, pk=pk, run__owner=request.user)
    if suggestion.status != Suggestion.STATUS_ACCEPTED:
        try:
            apply_suggestion(suggestion.run.master_resume, suggestion)
        except ApplyError as e:
            messages.error(request, f'Could not apply suggestion: {e}')
            return redirect('analysis_run_detail', pk=suggestion.run_id)
        suggestion.status = Suggestion.STATUS_ACCEPTED
        suggestion.save(update_fields=['status'])
        messages.success(request, 'Suggestion applied to the master resume.')
    return redirect('analysis_run_detail', pk=suggestion.run_id)


@require_POST
def post_mortem_run(request, pk):
    """
    Manual (re-)trigger for the rejection post mortem, from the application
    detail page — for applications rejected before this feature existed, or
    to redo one after adding log entries. The automatic path is
    resume/views.py:application_move_stage.
    """
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    if queue_post_mortem_for_application(application) is None:
        messages.error(request, 'Post mortems are off. Turn them on in Settings.')
    else:
        messages.success(request, 'Post mortem queued — it will appear here shortly.')
    return redirect('application_detail', pk=application.pk)


@require_POST
def followup_run(request, pk):
    """Queue a fresh follow-up draft (the first one is queued automatically on 'applied')."""
    application = get_object_or_404(Application, pk=pk, owner=request.user)
    if queue_followup_for_application(application) is None:
        messages.error(request, 'Follow-up drafts are off. Turn them on in Settings, and make sure the job has a company name.')
    else:
        messages.success(request, 'Follow-up draft queued. It will appear here shortly.')
    return redirect('application_detail', pk=application.pk)


@require_POST
def followup_mark_sent(request, pk):
    """The candidate sent it from their own mail client; keep a dated note on the application."""
    draft = get_object_or_404(FollowUpDraft, pk=pk, owner=request.user)
    if draft.sent_at is None:
        draft.sent_at = timezone.now()
        draft.save(update_fields=['sent_at'])
        to = draft.recipient_email or draft.recipient_name or 'the company'
        ApplicationLogEntry.objects.create(
            application=draft.application, content=f'Sent follow-up email to {to}.',
        )
    return redirect('application_detail', pk=draft.application_id)


@require_POST
def followup_dismiss(request, pk):
    draft = get_object_or_404(FollowUpDraft, pk=pk, owner=request.user)
    draft.dismissed = True
    draft.save(update_fields=['dismissed'])
    return redirect('application_detail', pk=draft.application_id)


DELETION_SENT_NOTE = 'Sent data deletion request'
DELETION_REMINDER_NOTE = 'Sent data deletion reminder'
_DELETION_NOTES = {'request': DELETION_SENT_NOTE, 'reminder': DELETION_REMINDER_NOTE}


def _deletion_application(request, pk, kind):
    """The owner's rejected application for a deletion mail of this kind, or a 404."""
    if kind not in _DELETION_NOTES:
        raise Http404
    application = get_object_or_404(Application, pk=pk, owner=request.user, stage='rejected')
    return application


def _already_logged(application, kind):
    return application.log_entries.filter(content__startswith=_DELETION_NOTES[kind]).exists()


def _log_deletion(application, kind, detail):
    ApplicationLogEntry.objects.create(application=application, content=f'{_DELETION_NOTES[kind]} {detail}')


@require_POST
def deletion_request_sent(request, pk):
    """The candidate sent the mail from their own mail client; keep a dated note."""
    kind = 'reminder' if request.POST.get('kind') == 'reminder' else 'request'
    application = _deletion_application(request, pk, kind)
    if not _already_logged(application, kind):
        _log_deletion(application, kind, f'to {application.job_description.company}.')
    return redirect('application_detail', pk=application.pk)


@require_POST
def deletion_request_send(request, pk, kind):
    """
    Send the deletion request (or its 30-day reminder) from the user's linked Gmail.

    Only ever on this explicit POST. The subject and body are rebuilt here from the template, never
    taken from the form, and only the To/Cc fields are user-editable and validated. A send that
    fails leaves no log entry, so the card still offers it; a send that succeeds is logged, and a
    second one for the same kind is refused so a double click cannot email a company twice.
    """
    application = _deletion_application(request, pk, kind)
    back = redirect('application_detail', pk=application.pk)

    connection = getattr(request.user, 'gmail_connection', None)
    if connection is None or not connection.refresh_token:
        messages.error(request, 'Connect Gmail in Settings to send from here, or use Open in mail app.')
        return back
    if _already_logged(application, kind):
        messages.info(request, 'That email was already sent.')
        return back
    if kind == 'reminder' and not _already_logged(application, 'request'):
        messages.error(request, 'Send the deletion request before the reminder.')
        return back

    try:
        to = parse_addresses(request.POST.get('to'))
        cc = [a for a in parse_addresses(request.POST.get('cc')) if a not in to]
    except ValueError as exc:
        messages.error(request, str(exc))
        return back
    if not to:
        messages.error(request, 'Add at least one recipient in To.')
        return back
    if len(to) + len(cc) > MAX_RECIPIENTS:
        messages.error(request, f'At most {MAX_RECIPIENTS} recipients, so it does not look like spam.')
        return back

    if kind == 'request':
        draft = draft_deletion_request(application, request.user)
    else:
        sent_entry = application.log_entries.filter(content__startswith=DELETION_SENT_NOTE).first()
        sent_on = timezone.localtime(sent_entry.created_at).date()
        draft = draft_deletion_reminder(application, request.user, sent_on)

    try:
        GmailClient(connection).send_message(to, cc, draft['subject'], draft['body'])
    except RuntimeError as exc:
        messages.error(request, f'Not sent: {exc}')
        return back

    detail = f'to {", ".join(to)}' + (f' (cc: {", ".join(cc)})' if cc else '') + ' via Gmail.'
    _log_deletion(application, kind, detail)
    messages.success(request, f'Sent to {", ".join(to + cc)}.')
    return back


@require_POST
def suggestion_reject(request, pk):
    suggestion = get_object_or_404(Suggestion, pk=pk, run__owner=request.user)
    suggestion.status = Suggestion.STATUS_REJECTED
    suggestion.save(update_fields=['status'])
    return redirect('analysis_run_detail', pk=suggestion.run_id)


def _category_rows(user):
    """Distinct category values for this user's JDs with counts, for the
    category-filter checklist on the candidate-profile page. '' (not yet
    classified) sorts last so real categories lead.
    """
    labels = dict(JobDescription._meta.get_field('category').choices)
    rows = list(
        JobDescription.objects.filter(owner=user)
        .values('category').annotate(count=Count('id')).order_by('category')
    )
    rows.sort(key=lambda r: (r['category'] == '', r['category']))
    return [
        {
            'value': r['category'],
            'label': labels.get(r['category'], r['category']) if r['category'] else 'Unclassified',
            'count': r['count'],
        }
        for r in rows
    ]


def candidate_profile_list(request):
    runs = CandidateProfileRun.objects.filter(owner=request.user)
    jd_count = JobDescription.objects.filter(owner=request.user).count()
    default_model = AppSettings.get('default_model', '', user=request.user)
    return render(request, 'analysis/candidate_profile_list.html', {
        'runs': runs, 'jd_count': jd_count, 'included_jd_count': min(jd_count, MAX_JOB_DESCRIPTIONS),
        'default_model': default_model, 'category_rows': _category_rows(request.user),
    })


@require_POST
def candidate_profile_new(request):
    categories = request.POST.getlist('category')
    if not categories:
        messages.error(request, 'Select at least one category to include.')
        return redirect('analysis_candidate_profile_list')

    job_descriptions = select_job_descriptions(request.user, categories=categories)
    default_model = AppSettings.get('default_model', '', user=request.user)
    model_id = (request.POST.get('model_id') or default_model or '').strip()

    if not job_descriptions:
        messages.error(request, 'No job descriptions match the categories you selected.')
        return redirect('analysis_candidate_profile_list')
    if not model_id:
        messages.error(request, 'Choose a model (or set a default model in Settings).')
        return redirect('analysis_candidate_profile_list')

    result = run_candidate_profile_analysis(job_descriptions, model_id, user=request.user)

    run = CandidateProfileRun.objects.create(
        owner=request.user,
        status=result['status'],
        error=result['error'],
        model_id=result['model_id'],
        job_description_count=len(job_descriptions),
        raw_response=result['raw_response'],
        **result['sections'],
    )
    if result['status'] != CandidateProfileRun.STATUS_COMPLETED:
        messages.error(request, f"Analysis failed: {result['error']}")
    return redirect('analysis_candidate_profile_detail', pk=run.pk)


def candidate_profile_detail(request, pk):
    run = get_object_or_404(CandidateProfileRun, pk=pk, owner=request.user)
    return render(request, 'analysis/candidate_profile_detail.html', {'run': run})
