import secrets

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.shortcuts import redirect
from django.urls import reverse

# Paths that must stay reachable without a logged-in session.
_EXEMPT_PREFIXES = (
    '/accounts/login/',
    '/accounts/logout/',
    settings.STATIC_URL,
    '/api/job-descriptions/push/',  # authenticated separately via a per-user JDPushToken
    '/api/v1/',                     # harness API — authenticated per request by the user's X-API-Key
    '/shared/resume/',              # public tokenised resume links — the token is the credential
    '/jds/',                        # public tokenised job description links — the UUID is the credential
    '/govjobs/api/capture/',        # same — the OPS board capture endpoint
    '/mcp/',                        # agent MCP endpoint — authenticated per request by an AgentConnection key
)

LOCAL_MODE_USERNAME = 'local'


def _get_local_user():
    """Get-or-create the single account LOCAL_MODE auto-authenticates as.

    Granted is_superuser (not just is_staff) because none of this project's
    ModelAdmin registrations assign per-model permissions — a merely-staff
    user would see an empty admin site.
    """
    from .models import JDPushToken  # deferred: avoid importing models at middleware load time

    User = get_user_model()
    user, created = User.objects.get_or_create(
        username=LOCAL_MODE_USERNAME,
        defaults={'is_staff': True, 'is_superuser': True},
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
        JDPushToken.objects.get_or_create(
            user=user, defaults={'token': secrets.token_urlsafe(32)}
        )
    return user


_CSP_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'"
)


class ContentSecurityPolicyMiddleware:
    """Restricts what origins pages may load resources/frame from.

    'unsafe-inline' is required for script-src/style-src because templates
    rely on inline <script> and style="..." throughout — this policy doesn't
    stop inline script execution, only loading of remote (non-same-origin)
    scripts, styles, and frames.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response.setdefault('Content-Security-Policy', _CSP_POLICY)
        return response


class RequireLoginMiddleware:
    """Gate every view behind login, except the exempt prefixes above.

    django.contrib.admin has its own login page, so it isn't exempted here —
    an anonymous request for /admin/ is bounced to our login page first, then
    Django admin applies its own staff check once the session is authenticated.

    In LOCAL_MODE, anonymous requests are auto-authenticated as a single
    local user instead of being redirected — see settings.LOCAL_MODE.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated or request.path_info.startswith(_EXEMPT_PREFIXES):
            return self.get_response(request)

        if settings.LOCAL_MODE:
            login(request, _get_local_user())
            return self.get_response(request)

        login_url = reverse('login')
        return redirect(f'{login_url}?next={request.path_info}')
