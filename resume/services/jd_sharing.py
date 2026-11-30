"""Create, resolve and render public share links for job descriptions."""
import datetime

from django.conf import settings
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from resume.models import JobDescriptionShare

MAX_HOURS = 24 * 365


def create_share(job_description, hours=None):
    """`hours` None/'' means no expiry."""
    expires_at = None
    if hours not in (None, ''):
        hours = int(hours)
        if not 1 <= hours <= MAX_HOURS:
            raise ValueError(f'Validity must be between 1 hour and {MAX_HOURS} hours.')
        expires_at = timezone.now() + datetime.timedelta(hours=hours)
    return JobDescriptionShare.objects.create(job_description=job_description, expires_at=expires_at)


def active_share_for_token(token):
    """Live share for `token`, or None (unknown, expired and revoked look alike)."""
    return (JobDescriptionShare.objects.select_related('job_description')
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
                    token=token, revoked_at__isnull=True).first())


def record_view(share):
    JobDescriptionShare.objects.filter(pk=share.pk).update(
        view_count=F('view_count') + 1, last_viewed_at=timezone.now(),
    )


def share_url(request, share):
    path = reverse('shared_job_description', args=[share.token])
    base = getattr(settings, 'PUBLIC_BASE_URL', '')
    return f'{base}{path}' if base else request.build_absolute_uri(path)
