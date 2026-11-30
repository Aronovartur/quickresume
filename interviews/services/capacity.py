"""How much transcription work may run at once, and how many CPU threads each job gets."""
import os

from django.conf import settings

MAX_WORKERS = 8
MAX_AUTO_THREADS = 8  # CTranslate2 stops scaling well past this on CPU


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def worker_limit():
    """Concurrent transcription workers allowed (WHISPER_WORKERS, clamped to 1..8)."""
    return min(max(_int(getattr(settings, 'WHISPER_WORKERS', 1), 1), 1), MAX_WORKERS)


def cpu_threads(workers=None):
    """
    Threads for one transcription. WHISPER_CPU_THREADS wins when set; otherwise the
    machine's cores are shared out between `workers` (default: the configured limit),
    so several workers never fight over the same cores.
    """
    explicit = _int(getattr(settings, 'WHISPER_CPU_THREADS', 0), 0)
    if explicit > 0:
        return explicit
    workers = max(workers or worker_limit(), 1)
    return max(1, min(MAX_AUTO_THREADS, (os.cpu_count() or 2) // workers))
