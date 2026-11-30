"""
Harness API (/api/v1/) for external agents such as a ChatGPT custom GPT Action.

Authenticated with the user's HarnessKey (hashed at rest, separate from the
extension's JDPushToken, which does not work here) sent as X-API-Key. There is
no LOCAL_MODE fallback and no user creation: an unknown or missing key is
always a 401, so the harness can only act on an account that already exists.
"""
import json
from datetime import timedelta
from functools import wraps

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit

from .models import (
    Application, ApplicationLogEntry, HarnessKey, HarnessUsage, JobDescription, MasterResume,
    TailoredResume,
)
from .services.applications import transition_application
from .services.queue import set_application_master_resume

MAX_JD_CONTENT = 100_000
# More than one generation inside this window suspends the key for harness use.
GENERATION_WINDOW = timedelta(minutes=5)
# Creating an application runs LLM analysis even without a resume; cap it too.
CREATE_LIMIT_PER_HOUR = 20


def _error(message, status=400, **extra):
    return JsonResponse({'error': message, **extra}, status=status)


def _client_ip(request):
    return request.META.get('HTTP_CF_CONNECTING_IP') or request.META.get('REMOTE_ADDR') or None


def _log(user, request, kind='request', status=None, detail=''):
    HarnessUsage.objects.create(
        user=user, kind=kind, method=request.method, path=request.path[:200],
        status_code=status, ip=_client_ip(request), detail=detail[:300],
    )


def _suspended_response(token):
    return _error(
        'This API key is suspended for agent use. The extension is unaffected. '
        'The account owner must re-enable agent access in QuickResume Settings.',
        403, code='harness_suspended', suspended_at=token.suspended_at.isoformat(),
    )


def api_auth(view):
    """Resolve the key to its owner and pass it as `user`; CSRF/session are not used.

    A suspended key is refused here for every harness endpoint, and every
    authenticated call is written to HarnessUsage.
    """
    @csrf_exempt
    @ratelimit(key='ip', rate='120/m', block=True)
    @ratelimit(key='header:x-api-key', rate='60/m', block=True)
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        provided = request.headers.get('X-API-Key', '')
        token = HarnessKey.lookup(provided)
        if token is None or not token.user.is_active:
            return _error('Unauthorized', 401)
        request.harness_token = token
        HarnessKey.objects.filter(pk=token.pk).update(last_used_at=timezone.now())
        if token.suspended_at:
            response = _suspended_response(token)
        else:
            response = view(request, token.user, *args, **kwargs)
        _log(token.user, request, status=response.status_code)
        return response
    return wrapper


def reserve_generation(request, user):
    """Claim the one allowed generation per window; None means go ahead.

    Serialised on the token row so concurrent requests cannot both pass. A
    second generation inside GENERATION_WINDOW is refused and suspends the key
    for harness use until the owner re-enables it.
    """
    now = timezone.now()
    with transaction.atomic():
        token = HarnessKey.objects.select_for_update().get(pk=request.harness_token.pk)
        if token.suspended_at:
            return _suspended_response(token)
        recent = HarnessUsage.objects.filter(
            user=user, kind='generation', created_at__gte=now - GENERATION_WINDOW,
        ).exists()
        if recent:
            token.suspended_at = now
            token.suspension_reason = (
                'More than 1 resume generation within 5 minutes via the agent API.'
            )
            token.save(update_fields=['suspended_at', 'suspension_reason'])
            _log(user, request, kind='suspension', status=403, detail=token.suspension_reason)
            request.harness_token = token
            return _suspended_response(token)
        _log(user, request, kind='generation', status=202)
    return None


def _json_body(request):
    try:
        data = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _latest_resume(application):
    resumes = list(application.tailored_resumes.all())
    with_pdf = [r for r in resumes if r.pdf_file]
    pool = with_pdf or resumes
    return max(pool, key=lambda r: (r.created_at, r.pk)) if pool else None


def _resume_payload(request, resume, include_content=True):
    if resume is None:
        return None
    payload = {
        'id': resume.pk,
        'revision': resume.revision_number,
        'model_used': resume.model_used,
        'ats_score': resume.ats_score,
        'qa_status': resume.qa_status,
        'has_pdf': bool(resume.pdf_file) and not resume.pdf_is_stale,
        'pdf_url': request.build_absolute_uri(f'/api/v1/resumes/{resume.pk}/pdf/')
        if resume.pdf_file and not resume.pdf_is_stale else None,
    }
    if include_content:
        payload['content'] = resume.content
    return payload


def _application_payload(request, application, detail=False):
    jd = application.job_description
    payload = {
        'id': application.pk,
        'title': jd.title,
        'company': jd.company,
        'url': jd.url,
        'stage': application.stage,
        'stage_display': application.get_stage_display(),
        'stage_changed_at': application.stage_changed_at.isoformat(),
        'master_resume_id': application.master_resume_id,
        'generation_status': application.generation_status or 'idle',
        'generation_error': application.generation_error,
        'resume': _resume_payload(request, _latest_resume(application), include_content=detail),
    }
    if detail:
        payload['job_description'] = jd.content
        payload['notes'] = [
            {'id': e.pk, 'content': e.content, 'created_at': e.created_at.isoformat()}
            for e in application.log_entries.all()
        ]
    return payload


def _applications_for(user):
    return (
        Application.objects.filter(owner=user)
        .select_related('job_description')
        .prefetch_related('tailored_resumes', 'log_entries')
    )


def _resolve_master_resume(user, master_resume_id):
    if master_resume_id in (None, ''):
        return (
            MasterResume.objects.filter(owner=user, is_active=True, is_default=True).first()
            or MasterResume.objects.filter(owner=user, is_active=True).order_by('pk').first()
        )
    return MasterResume.objects.filter(owner=user, pk=master_resume_id).first()


@api_auth
@require_GET
def api_me(request, user):
    return JsonResponse({
        'username': user.get_username(),
        'stages': [{'value': v, 'label': label} for v, label in Application.STAGE_CHOICES],
    })


@api_auth
@require_GET
def api_master_resumes(request, user):
    masters = MasterResume.objects.filter(owner=user, is_active=True).order_by('pk')
    return JsonResponse({'master_resumes': [
        {'id': m.pk, 'name': m.name, 'is_default': m.is_default} for m in masters
    ]})


@api_auth
@require_http_methods(['GET', 'POST'])
def api_applications(request, user):
    if request.method == 'GET':
        qs = _applications_for(user).order_by('-created_at')
        stage = request.GET.get('stage')
        if stage:
            qs = qs.filter(stage=stage)
        return JsonResponse({'applications': [_application_payload(request, a) for a in qs[:200]]})
    return _create_application(request, user)


def _create_application(request, user):
    data = _json_body(request)
    if data is None:
        return _error('Invalid JSON')

    jd_field = JobDescription._meta.get_field
    title = str(data.get('title') or '').strip()[:jd_field('title').max_length]
    company = str(data.get('company') or '').strip()[:jd_field('company').max_length]
    url = str(data.get('url') or '').strip()[:jd_field('url').max_length]
    content = str(data.get('job_description') or data.get('content') or '').strip()
    if not content:
        return _error('job_description is required')
    if len(content) > MAX_JD_CONTENT:
        return _error('job_description is too long')

    stage = data.get('stage') or 'saved'
    if stage not in dict(Application.STAGE_CHOICES):
        return _error('Invalid stage')

    # The same posting re-sent (agents retry) must not create a second application.
    if url:
        existing = _applications_for(user).filter(job_description__url=url).first()
        if existing:
            body = _application_payload(request, existing, detail=True)
            body['created'] = False
            return JsonResponse(body)

    created_last_hour = HarnessUsage.objects.filter(
        user=user, method='POST', path='/api/v1/applications', status_code=201,
        created_at__gte=timezone.now() - timedelta(hours=1),
    ).count()
    if created_last_hour >= CREATE_LIMIT_PER_HOUR:
        return _error('Too many applications created in the last hour.', 429)

    master_resume = None
    if data.get('generate_resume', True):
        master_resume = _resolve_master_resume(user, data.get('master_resume_id'))
        if master_resume is None:
            return _error('No matching master resume. Upload one in QuickResume, '
                          'or send generate_resume=false.')
        blocked = reserve_generation(request, user)
        if blocked is not None:
            return blocked

    # Deferred to avoid a views <-> api_views import cycle.
    from .views import (
        _watch_company_from_jd, infer_job_category, infer_job_role, run_fit_analysis,
        run_fit_assessment,
    )
    jd = JobDescription.objects.create(
        owner=user, title=title or 'Untitled', company=company, content=content, url=url,
    )
    application = Application.objects.create(job_description=jd, owner=user)
    _watch_company_from_jd(jd)
    run_fit_analysis(jd)
    run_fit_assessment(jd)
    infer_job_role(jd)
    infer_job_category(jd)

    if stage != 'saved':
        transition_application(application, stage, source='manual', actor=user, reason='Created via API.')
    if master_resume is not None:
        set_application_master_resume(application, master_resume)

    application = _applications_for(user).get(pk=application.pk)
    body = _application_payload(request, application, detail=True)
    body['created'] = True
    return JsonResponse(body, status=201)


@api_auth
@require_GET
def api_application_detail(request, user, pk):
    application = get_object_or_404(_applications_for(user), pk=pk)
    return JsonResponse(_application_payload(request, application, detail=True))


@api_auth
@require_POST
def api_application_stage(request, user, pk):
    application = get_object_or_404(Application, pk=pk, owner=user)
    data = _json_body(request)
    if data is None:
        return _error('Invalid JSON')
    stage = data.get('stage')
    if stage not in dict(Application.STAGE_CHOICES):
        return _error('Invalid stage')
    try:
        transition_application(
            application, stage, source='manual', actor=user,
            reason=str(data.get('reason') or '')[:500],
        )
    except ValidationError as exc:
        return _error('; '.join(exc.messages))
    return JsonResponse({
        'id': application.pk, 'stage': application.stage,
        'stage_display': application.get_stage_display(),
    })


@api_auth
@require_POST
def api_application_generate(request, user, pk):
    """(Re)queue tailored-resume generation; poll the application for the result."""
    application = get_object_or_404(Application, pk=pk, owner=user)
    data = _json_body(request)
    if data is None:
        return _error('Invalid JSON')
    master_resume = _resolve_master_resume(user, data.get('master_resume_id') or application.master_resume_id)
    if master_resume is None:
        return _error('No matching master resume')
    if application.generation_status in ('queued', 'generating'):
        return _error('Generation is already in progress', 409)
    blocked = reserve_generation(request, user)
    if blocked is not None:
        return blocked
    if application.master_resume_id == master_resume.pk:
        # set_application_master_resume only queues on a change; clear first to force a re-run.
        set_application_master_resume(application, None)
    set_application_master_resume(application, master_resume)
    return JsonResponse({'id': application.pk, 'generation_status': application.generation_status}, status=202)


@api_auth
@require_POST
def api_application_note(request, user, pk):
    application = get_object_or_404(Application, pk=pk, owner=user)
    data = _json_body(request)
    content = str((data or {}).get('content') or '').strip()
    if not content:
        return _error('content is required')
    entry = ApplicationLogEntry.objects.create(application=application, content=content[:5000])
    return JsonResponse({'id': entry.pk, 'created_at': entry.created_at.isoformat()}, status=201)


@api_auth
@require_GET
def api_resume_pdf(request, user, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=user)
    if not resume.pdf_file or resume.pdf_is_stale:
        raise Http404('No current PDF for this resume.')
    try:
        return FileResponse(resume.pdf_file.open('rb'), content_type='application/pdf')
    except OSError:
        raise Http404('PDF file not found.')


@csrf_exempt
@require_GET
def api_openapi(request):
    """Public (no secrets): the schema a ChatGPT Action imports."""
    from .api_spec import build_spec
    return JsonResponse(build_spec(request.build_absolute_uri('/').rstrip('/')))
