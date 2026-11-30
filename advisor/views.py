import json

from django.contrib import messages
from django.http import Http404, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from resume.models import Application, AppSettings
from .models import AdvisorSession
from .services.agent import run_turn


def session_list(request):
    sessions = AdvisorSession.objects.filter(owner=request.user)
    return render(request, 'advisor/session_list.html', {'sessions': sessions})


@require_POST
def session_new(request):
    linked_application = None
    application_id = request.POST.get('application_id')
    title = ''
    if application_id:
        linked_application = Application.objects.filter(
            pk=application_id, owner=request.user,
        ).select_related('job_description').first()
        if linked_application:
            jd = linked_application.job_description
            title = f"{jd.company} — {jd.title}" if jd.company else jd.title

    model_id = AppSettings.get('advisor_model', '', user=request.user) or AppSettings.get(
        'default_model', '', user=request.user,
    )
    session = AdvisorSession.objects.create(
        owner=request.user,
        model_id=model_id,
        linked_application=linked_application,
        title=title[:200],
    )
    return redirect('advisor_chat', pk=session.pk)


def chat(request, pk):
    session = get_object_or_404(
        AdvisorSession.objects.select_related('linked_application__job_description'),
        pk=pk, owner=request.user,
    )
    return render(request, 'advisor/chat.html', {
        'session': session,
        'chat_messages': session.messages.filter(role__in=['user', 'assistant']).exclude(content=''),
        'recommendations': session.recommendations.select_related('job', 'job__company'),
    })


@require_POST
def send_message(request, pk):
    session = get_object_or_404(
        AdvisorSession.objects.select_related('linked_application__job_description'),
        pk=pk, owner=request.user,
    )
    try:
        payload = json.loads(request.body)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid request body.'}, status=400)

    user_text = (payload.get('message') or '').strip()
    if not user_text:
        return JsonResponse({'error': 'Message cannot be empty.'}, status=400)

    if not session.title:
        session.title = user_text[:80]
        session.save(update_fields=['title'])

    def event_stream():
        # Streaming means headers (and the 200 status) go out before we know
        # whether the turn will succeed, so a failure — including the
        # ValueError/RuntimeError run_turn used to raise for the view to turn
        # into a 400/502 — has to be reported in-band as an 'error' event
        # instead of an HTTP status code.
        try:
            for event in run_turn(session, user_text):
                if event['type'] != 'result':
                    yield _ndjson(event)
                    continue
                new_recs = session.recommendations.filter(
                    job_id__in=event['new_recommendation_ids'],
                ).select_related('job', 'job__company')
                yield _ndjson({
                    'type': 'result',
                    'reply': event['reply'],
                    'title': session.title,
                    'recommendations': [
                        {
                            'id': rec.id,
                            'job_id': rec.job_id,
                            'title': rec.job.title,
                            'company': rec.job.company.name,
                            'url': rec.job.url,
                            'rationale': rec.rationale,
                        }
                        for rec in new_recs
                    ],
                })
        except (ValueError, RuntimeError) as e:
            yield _ndjson({'type': 'error', 'text': str(e)})

    response = StreamingHttpResponse(event_stream(), content_type='application/x-ndjson')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response


def _ndjson(obj):
    return (json.dumps(obj) + '\n').encode('utf-8')


@require_POST
def session_delete(request, pk):
    session = get_object_or_404(AdvisorSession, pk=pk, owner=request.user)
    session.delete()
    messages.success(request, 'Advisor session deleted.')
    return redirect('advisor_session_list')


# ---------------------------------------------------------------------------
# Agent: connections that let Claude Code / Codex CLI use the QuickResume MCP endpoint
# ---------------------------------------------------------------------------

def _agent_audit(request, detail):
    from resume.models import HarnessUsage
    HarnessUsage.objects.create(
        user=request.user, kind='override', method=request.method[:8], path=request.path[:200],
        status_code=200, detail=detail[:300],
    )


def agent_page(request):
    from resume.models import HarnessUsage
    from .models import AgentConnection

    connections = list(AgentConnection.objects.filter(owner=request.user, revoked_at__isnull=True))
    for connection in connections:
        connection.scope_labels = [
            label for value, label in AgentConnection.SCOPE_CHOICES if value in connection.scopes
        ]
    new_key = request.session.pop('new_agent_key', None)
    mcp_url = request.build_absolute_uri('/mcp/')
    host = request.get_host().split(':')[0]
    return render(request, 'advisor/agent.html', {
        'connections': connections,
        'new_key': new_key,
        'mcp_url': mcp_url,
        'scope_choices': [
            (value, label, AgentConnection.SCOPE_HELP[value], value in AgentConnection.DEFAULT_SCOPES)
            for value, label in AgentConnection.SCOPE_CHOICES
        ],
        'insecure': not request.is_secure() and host not in ('localhost', '127.0.0.1', '[::1]'),
        'at_limit': len(connections) >= AgentConnection.MAX_ACTIVE_PER_USER,
        'recent': HarnessUsage.objects.filter(user=request.user, path__startswith='mcp:')[:20],
    })


@require_POST
def agent_create(request):
    from .models import AgentConnection

    if AgentConnection.objects.filter(owner=request.user, revoked_at__isnull=True).count() >= AgentConnection.MAX_ACTIVE_PER_USER:
        messages.warning(request, f'You can have at most {AgentConnection.MAX_ACTIVE_PER_USER} active agent connections. Revoke one first.')
        return redirect('advisor_agent')
    name = (request.POST.get('name') or '').strip()
    if not name:
        messages.warning(request, 'Give the connection a name, e.g. "Claude Code on my laptop".')
        return redirect('advisor_agent')
    scopes = AgentConnection.clean_scopes(request.POST.getlist('scopes'))
    if not scopes:
        messages.warning(request, 'Choose at least one thing this agent may do.')
        return redirect('advisor_agent')
    connection, raw = AgentConnection.issue(request.user, name, scopes)
    _agent_audit(request, f'Agent connection "{connection.name}" created with scopes: {", ".join(connection.scopes)}.')
    request.session['new_agent_key'] = {'name': connection.name, 'key': raw}
    return redirect('advisor_agent')


@require_POST
def agent_revoke(request, pk):
    from .models import AgentConnection
    from django.utils import timezone

    connection = get_object_or_404(AgentConnection, pk=pk, owner=request.user, revoked_at__isnull=True)
    connection.revoked_at = timezone.now()
    connection.save(update_fields=['revoked_at'])
    _agent_audit(request, f'Agent connection "{connection.name}" revoked.')
    messages.success(request, f'Revoked "{connection.name}". Its key no longer works.')
    return redirect('advisor_agent')


@require_POST
def agent_reenable(request, pk):
    """Manual override after a suspension; session + CSRF only, never an agent key."""
    from .models import AgentConnection

    connection = get_object_or_404(AgentConnection, pk=pk, owner=request.user, revoked_at__isnull=True)
    if connection.suspended_at:
        connection.suspended_at = None
        connection.suspension_reason = ''
        connection.save(update_fields=['suspended_at', 'suspension_reason'])
        _agent_audit(request, f'Agent connection "{connection.name}" re-enabled.')
        messages.success(request, f'"{connection.name}" can use its tools again.')
    return redirect('advisor_agent')


def resume_edits_page(request):
    from . import models as advisor_models
    from .services import resume_edits

    proposals = list(
        advisor_models.MasterResumeEdit.objects.filter(owner=request.user)
        .select_related('master_resume')[:60]
    )
    for proposal in proposals:
        if proposal.status == proposal.STATUS_PENDING:
            proposal.check = resume_edits.preview(proposal)
    return render(request, 'advisor/resume_edits.html', {
        'pending': [p for p in proposals if p.status == p.STATUS_PENDING],
        'history': [p for p in proposals if p.status != p.STATUS_PENDING],
    })


@require_POST
def resume_edit_decide(request, pk, action):
    from . import models as advisor_models
    from .services import resume_edits

    if action not in ('approve', 'reject', 'undo'):
        raise Http404
    proposal = get_object_or_404(advisor_models.MasterResumeEdit, pk=pk, owner=request.user)
    try:
        if action == 'approve':
            _proposal, applied = resume_edits.approve(proposal)
            if applied:
                messages.success(request, f'Applied to "{proposal.master_resume.name}". You can undo it from the history.')
            else:
                messages.error(request, 'The resume has changed since this was proposed, so it no longer applies. Nothing was changed.')
        elif action == 'reject':
            resume_edits.reject(proposal)
            messages.success(request, 'Proposal rejected.')
        else:
            resume_edits.undo(proposal)
            messages.success(request, 'Edit undone.')
    except resume_edits.EditError as exc:
        messages.error(request, str(exc))
    return redirect('advisor_resume_edits')
