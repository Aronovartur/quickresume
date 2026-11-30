from django.contrib.auth.views import LoginView
from django.utils.decorators import method_decorator
from django_ratelimit.decorators import ratelimit


class RateLimitedLoginView(LoginView):
    """LoginView with brute-force throttling.

    Two independent keys: per-IP (stops one source hammering many accounts)
    and per-submitted-username (stops distributed attempts against one
    account). Ratelimited raises PermissionDenied, which Django turns into
    a 403.

    The ratelimit decorators are wrapped in method_decorator because they're
    applied to a bound method: without it, `self` gets passed as the `request`
    argument, and django_ratelimit blows up trying to read `request.method`.
    """

    @method_decorator(ratelimit(key='ip', rate='10/m', method='POST', block=True))
    @method_decorator(ratelimit(key='post:username', rate='5/m', method='POST', block=True))
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)
