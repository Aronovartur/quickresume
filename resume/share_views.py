from django.conf import settings
from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from .models import MasterResume, MasterResumeShare
from .services import sharing
from .services.resume_render import render_resume_html


def master_resume_shares(request, pk):
    """Owner page: create links and see each one's URL, QR code, expiry and views."""
    resume = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    rows = [
        {'share': s, 'url': sharing.share_url(request, s), 'qr': sharing.qr_svg(sharing.share_url(request, s))}
        for s in resume.shares.all() if s.is_active
    ]
    inactive = [s for s in resume.shares.all() if not s.is_active][:20]
    host = request.get_host().split(':')[0]
    return render(request, 'resume/master_resume_shares.html', {
        'resume': resume,
        'rows': rows,
        'inactive': inactive,
        'presets': sharing.DURATION_PRESETS,
        'max_hours': sharing.MAX_HOURS,
        'local_only': not settings.PUBLIC_BASE_URL and host in ('localhost', '127.0.0.1', '[::1]'),
    })


@require_POST
def master_resume_share_create(request, pk):
    resume = get_object_or_404(MasterResume, pk=pk, owner=request.user)
    raw = request.POST.get('custom_hours', '').strip() or request.POST.get('hours', '24')
    try:
        share = sharing.create_share(resume, raw)
    except ValueError as exc:
        messages.error(request, str(exc) if 'between' in str(exc) else 'Enter a whole number of hours.')
    else:
        messages.success(request, f'Link created — valid until {timezone.localtime(share.expires_at):%b %-d, %Y %H:%M}.')
    return redirect('master_resume_shares', pk=resume.pk)


@require_POST
def master_resume_share_revoke(request, pk, share_pk):
    share = get_object_or_404(MasterResumeShare, pk=share_pk, master_resume__pk=pk, master_resume__owner=request.user)
    if share.revoked_at is None:
        share.revoked_at = timezone.now()
        share.save(update_fields=['revoked_at'])
        messages.success(request, 'Link revoked. It no longer works.')
    return redirect('master_resume_shares', pk=pk)


@never_cache
@ratelimit(key='ip', rate='60/m', block=True)
def shared_master_resume(request, token):
    """Public, unauthenticated read-only view. Unknown, expired and revoked tokens all 404."""
    share = sharing.active_share_for_token(token)
    if share is None:
        raise Http404
    sharing.record_view(share)
    resume = share.master_resume
    response = render(request, 'resume/shared_master_resume.html', {
        'resume': resume,
        'body': mark_safe(render_resume_html(resume.content)),
        'expires_at': share.expires_at,
    })
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Referrer-Policy'] = 'no-referrer'
    return response
