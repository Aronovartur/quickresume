from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django_ratelimit.decorators import ratelimit

from .models import JobDescription, JobDescriptionShare
from .services import jd_sharing


def job_description_shares(request, pk):
    """Owner page: create links, copy URLs, see views, revoke."""
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    shares = list(jd.shares.all())
    return render(request, 'resume/job_description_shares.html', {
        'jd': jd,
        'rows': [{'share': s, 'url': jd_sharing.share_url(request, s)} for s in shares if s.is_active],
        'inactive': [s for s in shares if not s.is_active][:20],
        'max_hours': jd_sharing.MAX_HOURS,
    })


@require_POST
def job_description_share_create(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    raw = request.POST.get('hours', '').strip()
    try:
        jd_sharing.create_share(jd, raw or None)
    except ValueError as exc:
        messages.error(request, str(exc) if 'between' in str(exc) else 'Enter a whole number of hours.')
    else:
        messages.success(request, 'Link created.')
    return redirect('job_description_shares', pk=jd.pk)


@require_POST
def job_description_share_revoke(request, pk, share_pk):
    share = get_object_or_404(JobDescriptionShare, pk=share_pk,
                              job_description__pk=pk, job_description__owner=request.user)
    if share.revoked_at is None:
        share.revoked_at = timezone.now()
        share.save(update_fields=['revoked_at'])
        messages.success(request, 'Link revoked. It no longer works.')
    return redirect('job_description_shares', pk=pk)


@never_cache
@ratelimit(key='ip', rate='60/m', block=True)
def shared_job_description(request, token):
    """Public read-only view. Unknown, expired and revoked tokens all 404."""
    share = jd_sharing.active_share_for_token(token)
    if share is None:
        raise Http404
    jd_sharing.record_view(share)
    response = render(request, 'resume/shared_job_description.html', {'jd': share.job_description})
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Referrer-Policy'] = 'no-referrer'
    return response
