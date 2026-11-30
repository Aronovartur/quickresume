"""HTTP transport for the QuickResume MCP server (advisor/services/mcp.py).

Authenticated only by `Authorization: Bearer qra_...` (never a query string, never a session
cookie, no LOCAL_MODE fallback), so CSRF does not apply. Stateless: one JSON-RPC message per POST.
"""
import json
from urllib.parse import urlparse

from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from django_ratelimit.decorators import ratelimit

from .models import AgentConnection
from .services import mcp


def _client_ip(request):
    return request.META.get('HTTP_CF_CONNECTING_IP') or request.META.get('REMOTE_ADDR') or None


def _bearer(request):
    header = request.headers.get('Authorization', '')
    scheme, _, value = header.partition(' ')
    return value.strip() if scheme.lower() == 'bearer' else ''


def _rpc_error(status, code, message):
    return JsonResponse({'jsonrpc': '2.0', 'id': None, 'error': {'code': code, 'message': message}}, status=status)


@csrf_exempt
@ratelimit(key='ip', rate='120/m', block=True)
@ratelimit(key='header:authorization', rate='60/m', block=True)
def endpoint(request):
    if request.method != 'POST':
        # No server-initiated stream is offered, which the spec allows a server to say with 405.
        response = HttpResponse(status=405)
        response['Allow'] = 'POST'
        return response

    # DNS-rebinding guard from the MCP spec: a browser sends Origin, the CLIs do not.
    origin = request.headers.get('Origin')
    if origin and urlparse(origin).netloc != request.get_host():
        return _rpc_error(403, mcp.INVALID_REQUEST, 'Origin not allowed')

    connection = AgentConnection.lookup(_bearer(request))
    if connection is None or not connection.owner.is_active:
        response = _rpc_error(401, mcp.INVALID_REQUEST, 'Unauthorized')
        response['WWW-Authenticate'] = 'Bearer'
        return response
    AgentConnection.objects.filter(pk=connection.pk).update(last_used_at=timezone.now())

    if len(request.body) > mcp.MAX_BODY_BYTES:
        return _rpc_error(413, mcp.INVALID_REQUEST, 'Request too large')
    try:
        message = json.loads(request.body or b'')
    except (ValueError, UnicodeDecodeError):
        return _rpc_error(400, mcp.PARSE_ERROR, 'Parse error')
    if isinstance(message, list):
        return _rpc_error(400, mcp.INVALID_REQUEST, 'Batch requests are not supported')

    meta = {'ip': _client_ip(request), 'base_url': f'{request.scheme}://{request.get_host()}'}
    response = mcp.handle_message(connection, message, meta)
    if response is None:
        return HttpResponse(status=202)
    return JsonResponse(response)


@require_GET
@ratelimit(key='ip', rate='60/m', block=True)
def pdf_download(request, token):
    """Serve one resume PDF for a signed, 15-minute link made by get_resume_pdf_link."""
    resume = mcp.read_pdf_token(token)
    if resume is None or not resume.pdf_file or resume.pdf_is_stale:
        raise Http404('This link is invalid or has expired.')
    try:
        response = FileResponse(resume.pdf_file.open('rb'), content_type='application/pdf')
    except OSError:
        raise Http404('PDF file not found.')
    response['Cache-Control'] = 'private, no-store'
    return response
