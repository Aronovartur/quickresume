"""Create, resolve and render public share links for master resumes."""
import datetime
import secrets

from django.conf import settings
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from resume.models import MasterResumeShare

MAX_HOURS = 24 * 365

# (form value, label, hours) — the owner can also type a custom number of hours.
DURATION_PRESETS = [
    ('1', '1 hour', 1),
    ('24', '24 hours', 24),
    ('168', '7 days', 24 * 7),
    ('720', '30 days', 24 * 30),
    ('2160', '90 days', 24 * 90),
]


def create_share(master_resume, hours):
    hours = int(hours)
    if not 1 <= hours <= MAX_HOURS:
        raise ValueError(f'Validity must be between 1 hour and {MAX_HOURS} hours.')
    return MasterResumeShare.objects.create(
        master_resume=master_resume,
        token=secrets.token_urlsafe(32),
        expires_at=timezone.now() + datetime.timedelta(hours=hours),
    )


def active_share_for_token(token):
    """Return the live share for `token`, or None (unknown, expired and revoked look alike)."""
    share = (MasterResumeShare.objects.select_related('master_resume')
             .filter(token=token, revoked_at__isnull=True, expires_at__gt=timezone.now()).first())
    return share


def record_view(share):
    MasterResumeShare.objects.filter(pk=share.pk).update(
        view_count=F('view_count') + 1, last_viewed_at=timezone.now(),
    )


def share_url(request, share):
    """Absolute public URL. PUBLIC_BASE_URL wins so a link made on localhost can still be scanned."""
    path = reverse('shared_master_resume', args=[share.token])
    base = getattr(settings, 'PUBLIC_BASE_URL', '')
    return f'{base}{path}' if base else request.build_absolute_uri(path)


def qr_svg(url):
    import segno
    return segno.make(url, error='m').svg_inline(scale=5, border=2, dark='#000', light='#fff', omitsize=True)
