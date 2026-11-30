import logging
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST
from resume.models import TailoredResume
from resume.services.packets import packet_snapshot, application_packet_snapshot, build_resume_packet

logger = logging.getLogger(__name__)


@login_required
@require_POST
def export_resume_packet(request, pk):
    return _export_packet(request, pk)


@login_required
@require_POST
def export_application_packet(request, pk):
    return _export_packet(request, pk, include_letter=True)


def _export_packet(request, pk, include_letter=False):
    get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    try:
        version = int(request.POST.get('version', ''))
        if include_letter:
            letter_id = int(request.POST.get('letter_id', ''))
            letter_version = int(request.POST.get('letter_version', ''))
    except ValueError:
        return HttpResponse('Invalid revision.', status=400)
    try:
        if include_letter:
            snapshot = application_packet_snapshot(request.user, pk, version=version,
                letter_id=letter_id, letter_version=letter_version)
        else:
            snapshot = packet_snapshot(request.user, pk, version=version)
        data, filename = build_resume_packet(snapshot)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
        return redirect('cover_letter_editor' if include_letter else 'claim_review', pk=pk)
    except Exception:
        logger.exception('Application packet rendering failed for resume %s', pk)
        return HttpResponse('Packet rendering failed. No packet was exported. Try again after checking server logs.', status=503)
    response = HttpResponse(data, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@require_POST
def export_screening_packet(request, pk):
    from resume.models import Application
    from resume.services.screening_packets import screening_packet_snapshot
    get_object_or_404(Application, pk=pk, owner=request.user)
    try:
        snapshot = screening_packet_snapshot(request.user, pk, token=request.POST.get('selection', ''),
            include_letter=request.POST.get('include_letter') == 'on')
        data, filename = build_resume_packet(snapshot)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
        return redirect('screening_workspace', pk=pk)
    except TailoredResume.DoesNotExist:
        messages.error(request, 'The selected resume is unavailable. Reload the screening workspace.')
        return redirect('screening_workspace', pk=pk)
    except Exception:
        logger.exception('Screening packet rendering failed for application %s', pk)
        return HttpResponse('Packet rendering failed. No packet was exported.', status=503)
    response = HttpResponse(data, content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    return response
