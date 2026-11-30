"""
Speech-to-text with faster-whisper, run locally — audio never leaves the machine.

faster-whisper is an optional install (requirements-transcription.txt; the local
Docker image includes it). Without it recordings still capture and store fine and
wait in the queue with a clear message. The model loads once per worker process.
It decodes through PyAV, which bundles ffmpeg, so webm/opus from the browser, m4a,
mp3, wav and video containers all work without a system ffmpeg.
"""
import threading

from django.conf import settings

from .capacity import cpu_threads

_lock = threading.Lock()
_model = None


class TranscriptionUnavailable(RuntimeError):
    """faster-whisper is not installed in this environment."""


def _import_whisper():
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise TranscriptionUnavailable(
            'The transcription engine is not installed. Install it with '
            '"pip install -r requirements-transcription.txt" (already included in the local Docker image).'
        ) from exc
    return WhisperModel


def engine_status():
    """{'available': bool, 'model': str, 'detail': str} for the setup page."""
    try:
        _import_whisper()
    except TranscriptionUnavailable as exc:
        return {'available': False, 'model': settings.WHISPER_MODEL, 'detail': str(exc)}
    return {'available': True, 'model': settings.WHISPER_MODEL, 'detail': ''}


def _load_model():
    global _model
    with _lock:
        if _model is None:
            WhisperModel = _import_whisper()
            _model = WhisperModel(
                settings.WHISPER_MODEL,
                device=settings.WHISPER_DEVICE,
                compute_type=settings.WHISPER_COMPUTE_TYPE,
                download_root=str(settings.WHISPER_MODEL_DIR),
                cpu_threads=cpu_threads(),
            )
        return _model


def transcribe_file(path, on_progress=None, language=None):
    """
    Transcribe one audio file. Returns (segments, language, duration_seconds) where
    segments is [{"start", "end", "text"}]. `on_progress(fraction)` is called as
    segments arrive.

    Voice-activity filtering is on because each side of a call is recorded as its own
    track and is silent while the other person talks; Whisper tends to invent text
    over long silences otherwise.
    """
    model = _load_model()
    iterator, info = model.transcribe(
        str(path), language=language or None, vad_filter=True,
        condition_on_previous_text=False, beam_size=5,
    )
    duration = float(info.duration or 0)
    segments = []
    for segment in iterator:
        text = segment.text.strip()
        if text:
            segments.append({'start': round(segment.start, 2), 'end': round(segment.end, 2), 'text': text})
        if on_progress and duration:
            on_progress(min(segment.end / duration, 1.0))
    if on_progress:
        on_progress(1.0)
    return segments, info.language, duration
