import json
import mimetypes
import os
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from resume.models import Application

from .forms import RecordingDetailsForm, RecordingEditForm, UploadForm
from .models import InterviewRecording, InterviewTrack
from .services import chunks
from .services.analysis import PLANNED_SECTIONS
from .services.queue import queue_recording, wake_worker
from .services.capacity import cpu_threads, worker_limit
from .services.transcribe import engine_status

_AUDIO_TYPES = {
    '.webm': 'audio/webm', '.ogg': 'audio/ogg', '.oga': 'audio/ogg', '.opus': 'audio/ogg',
    '.m4a': 'audio/mp4', '.mp4': 'audio/mp4', '.mp3': 'audio/mpeg', '.aac': 'audio/aac',
    '.wav': 'audio/wav', '.flac': 'audio/flac', '.mov': 'video/quicktime', '.mkv': 'video/x-matroska',
}
_RANGE = re.compile(r'^bytes=(\d*)-(\d*)$')
_STREAM_BLOCK = 64 * 1024


def _own_recording(request, pk):
    return get_object_or_404(InterviewRecording, pk=pk, owner=request.user)


def _applications(user):
    return Application.objects.filter(owner=user).select_related('job_description').order_by('-created_at')


def _form_errors(form):
    return {field: [str(e) for e in errors] for field, errors in form.errors.items()}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@login_required
def interview_list(request):
    recordings = InterviewRecording.objects.filter(owner=request.user).select_related(
        'application__job_description',
    )
    return render(request, 'interviews/list.html', {'recordings': recordings, 'engine': engine_status()})


@login_required
def interview_record(request):
    initial_application = request.GET.get('application', '')
    return render(request, 'interviews/record.html', {
        'applications': _applications(request.user),
        'initial_application': initial_application if initial_application.isdigit() else '',
        'engine': engine_status(),
    })


@login_required
def interview_setup(request):
    return render(request, 'interviews/setup.html', {
        'engine': engine_status(), 'workers': worker_limit(), 'threads': cpu_threads(),
    })


@login_required
def interview_upload(request):
    if request.method == 'POST':
        form = UploadForm(request.POST, request.FILES, owner=request.user)
        if form.is_valid():
            data = form.cleaned_data
            recording = InterviewRecording.objects.create(
                owner=request.user, application=data['application'], title=data['title'],
                meeting_url=data['meeting_url'], consent_confirmed=True, consent_note=data['consent_note'],
                source=InterviewRecording.SOURCE_UPLOAD, status=InterviewRecording.STATUS_RECORDING,
            )
            try:
                for field, speaker in (
                    ('audio_mixed', InterviewTrack.SPEAKER_MIXED),
                    ('audio_them', InterviewTrack.SPEAKER_THEM),
                    ('audio_you', InterviewTrack.SPEAKER_YOU),
                ):
                    if data.get(field):
                        chunks.attach_upload(recording, speaker, data[field])
            except chunks.ChunkError as exc:
                chunks.delete_files(recording)
                recording.delete()
                form.add_error(None, str(exc))
            else:
                recording.status = InterviewRecording.STATUS_QUEUED
                recording.save(update_fields=['status'])
                queue_recording(recording)
                messages.success(request, 'Uploaded. Transcription will start shortly.')
                return redirect('interview_detail', pk=recording.pk)
    else:
        initial = {}
        application = request.GET.get('application', '')
        if application.isdigit():
            initial['application'] = application
        form = UploadForm(initial=initial, owner=request.user)
    return render(request, 'interviews/upload.html', {'form': form, 'engine': engine_status()})


@login_required
def interview_detail(request, pk):
    recording = _own_recording(request, pk)
    stats = recording.stats or {}
    fillers = sorted((stats.get('fillers') or {}).items(), key=lambda kv: -kv[1])
    you_share = round(stats['you_talk_share'] * 100) if 'you_talk_share' in stats else None
    return render(request, 'interviews/detail.html', {
        'recording': recording,
        'tracks': list(recording.tracks.all()),
        'stats': stats,
        'fillers': fillers,
        'you_share': you_share,
        'them_share': 100 - you_share if you_share is not None else None,
        'planned_sections': PLANNED_SECTIONS,
        'applications': _applications(request.user),
        'engine': engine_status(),
    })


# ---------------------------------------------------------------------------
# Browser recorder API
# ---------------------------------------------------------------------------

@login_required
@require_POST
def interview_start(request):
    form = RecordingDetailsForm(request.POST, owner=request.user)
    if not form.is_valid():
        return JsonResponse({'errors': _form_errors(form)}, status=400)
    data = form.cleaned_data
    recording = InterviewRecording.objects.create(
        owner=request.user, application=data['application'], title=data['title'],
        meeting_url=data['meeting_url'], consent_confirmed=True, consent_note=data['consent_note'],
        source=InterviewRecording.SOURCE_BROWSER,
    )
    return JsonResponse({
        'id': recording.pk,
        'chunk_url': reverse('interview_chunk', args=[recording.pk]),
        'finish_url': reverse('interview_finish', args=[recording.pk]),
        'detail_url': reverse('interview_detail', args=[recording.pk]),
    })


@login_required
@require_POST
def interview_chunk(request, pk):
    recording = _own_recording(request, pk)
    upload = request.FILES.get('chunk')
    seq = request.POST.get('seq', '')
    if upload is None or not seq.isdigit():
        return JsonResponse({'error': 'A chunk file and a numeric seq are required.'}, status=400)
    try:
        result = chunks.save_chunk(
            recording, request.POST.get('speaker', ''), int(seq), upload, request.POST.get('mime', ''),
        )
    except chunks.ChunkError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    return JsonResponse(result)


def _json_body(request):
    try:
        data = json.loads(request.body or b'{}')
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@login_required
@require_POST
def interview_finish(request, pk):
    recording = _own_recording(request, pk)
    body = _json_body(request)
    counts = body.get('counts') if isinstance(body.get('counts'), dict) else None
    try:
        expected = {k: int(v) for k, v in counts.items()} if counts else None
        duration = float(body['duration']) if body.get('duration') is not None else None
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid counts or duration.'}, status=400)

    try:
        recording = chunks.finalize(recording, expected=expected, duration=duration, force=bool(body.get('force')))
    except chunks.MissingChunks as exc:
        return JsonResponse({'error': 'Some chunks have not arrived.', 'missing': exc.missing}, status=409)
    if recording.status == InterviewRecording.STATUS_QUEUED:
        wake_worker(recording.owner)
    return JsonResponse({'status': recording.status, 'detail_url': reverse('interview_detail', args=[recording.pk])})


@login_required
@require_GET
def interview_status(request, pk):
    recording = _own_recording(request, pk)
    return JsonResponse({
        'status': recording.status, 'progress': recording.progress,
        'error': recording.error, 'stale': recording.is_stale,
    })


# ---------------------------------------------------------------------------
# Audio and transcript downloads
# ---------------------------------------------------------------------------

def _iter_range(path, start, length):
    with open(path, 'rb') as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            block = f.read(min(_STREAM_BLOCK, remaining))
            if not block:
                break
            remaining -= len(block)
            yield block


def _serve_audio(request, path):
    """Serve a file with HTTP Range support, which browsers need to seek inside an <audio> element."""
    size = os.path.getsize(path)
    content_type = _AUDIO_TYPES.get(os.path.splitext(path)[1].lower()) or mimetypes.guess_type(path)[0] \
        or 'application/octet-stream'
    header = request.headers.get('Range', '').strip()
    if header:
        match = _RANGE.match(header)
        if not match or (not match.group(1) and not match.group(2)):
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{size}'})
        if match.group(1):
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else size - 1
        else:  # "bytes=-N": the last N bytes
            start = max(0, size - int(match.group(2)))
            end = size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{size}'})
        response = StreamingHttpResponse(_iter_range(path, start, end - start + 1), status=206, content_type=content_type)
        response['Content-Range'] = f'bytes {start}-{end}/{size}'
        response['Content-Length'] = str(end - start + 1)
    else:
        response = FileResponse(open(path, 'rb'), content_type=content_type)
        response['Content-Length'] = str(size)
    response['Accept-Ranges'] = 'bytes'
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@require_GET
def interview_audio(request, pk, speaker):
    recording = _own_recording(request, pk)
    track = get_object_or_404(InterviewTrack, recording=recording, speaker=speaker)
    if not track.audio or not os.path.exists(track.audio.path):
        raise Http404('Audio file is missing.')
    return _serve_audio(request, track.audio.path)


@login_required
@require_GET
def interview_transcript_txt(request, pk):
    from .templatetags.interview_extras import clock, speaker_name

    recording = _own_recording(request, pk)
    lines = [recording.title, '']
    for seg in recording.transcript:
        lines.append(f'[{clock(seg["start"])}] {speaker_name(seg["speaker"])}: {seg["text"]}')
    response = HttpResponse('\n'.join(lines) + '\n', content_type='text/plain; charset=utf-8')
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', recording.title).strip('_') or 'interview'
    response['Content-Disposition'] = f'attachment; filename="{safe}-transcript.txt"'
    return response


# ---------------------------------------------------------------------------
# Actions on one recording
# ---------------------------------------------------------------------------

@login_required
@require_POST
def interview_update(request, pk):
    recording = _own_recording(request, pk)
    form = RecordingEditForm(request.POST, owner=request.user)
    if form.is_valid():
        data = form.cleaned_data
        recording.title = data['title']
        recording.application = data['application']
        recording.meeting_url = data['meeting_url']
        recording.consent_note = data['consent_note']
        recording.save(update_fields=['title', 'application', 'meeting_url', 'consent_note', 'updated_at'])
        messages.success(request, 'Saved.')
    else:
        messages.error(request, ' '.join(e for errs in _form_errors(form).values() for e in errs))
    return redirect('interview_detail', pk=pk)


@login_required
@require_POST
def interview_retranscribe(request, pk):
    recording = _own_recording(request, pk)
    if recording.status not in (InterviewRecording.STATUS_READY, InterviewRecording.STATUS_FAILED):
        messages.error(request, 'This recording is not ready to be transcribed again.')
    elif not recording.tracks.exists():
        messages.error(request, 'This recording has no audio.')
    else:
        queue_recording(recording)
        messages.success(request, 'Queued for transcription.')
    return redirect('interview_detail', pk=pk)


@login_required
@require_POST
def interview_recover(request, pk):
    """Finish a browser recording whose tab closed, using whatever audio reached the server."""
    recording = _own_recording(request, pk)
    if recording.status != InterviewRecording.STATUS_RECORDING:
        messages.error(request, 'This recording has already been finished.')
        return redirect('interview_detail', pk=pk)
    recording = chunks.finalize(recording, force=True)
    if recording.status == InterviewRecording.STATUS_QUEUED:
        wake_worker(recording.owner)
        messages.success(request, 'Finished with the audio that was received. Transcription is queued.')
    else:
        messages.error(request, recording.error)
    return redirect('interview_detail', pk=pk)


@login_required
@require_POST
def interview_delete(request, pk):
    recording = _own_recording(request, pk)
    recording.delete()
    chunks.delete_files(recording)
    messages.success(request, 'Recording deleted, including its audio.')
    return redirect('interview_list')
