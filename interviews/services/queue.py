"""
Transcription queue. There is no separate queue table: a recording with
status='queued', oldest first, IS the queue — the same shape as
analysis/services/queue.py. Background workers (process_interview_queue, spawned
through surveillance/services/job_runner.py; at most WHISPER_WORKERS at a time, one
by default) drain it. claim_next is a compare-and-set UPDATE, so workers never
take the same recording.

Unlike the paid LLM queues, transcription is free to repeat, so an interrupted
item goes back on the queue (up to MAX_ATTEMPTS) instead of being parked as
"uncertain".
"""
import logging

from django.db.models import F
from django.utils import timezone

from workers.services.queue_policy import oldest_first

from ..models import InterviewRecording

logger = logging.getLogger(__name__)

INTERRUPTED_MESSAGE = (
    'Transcription was interrupted several times. The speech model may be running out of memory — '
    'try a smaller WHISPER_MODEL (for example "base"), then retry.'
)


def wake_worker(user=None):
    """Start a queue worker if there is spare capacity. Failing to start leaves recordings queued."""
    from workers.services.runner import launch_interview_queue_worker
    try:
        return launch_interview_queue_worker(user)
    except Exception:
        logger.exception('Could not start the interview transcription worker')
        return None


def has_queued():
    return InterviewRecording.objects.filter(status=InterviewRecording.STATUS_QUEUED).exists()


def queue_recording(recording, *, wake=True):
    """Put a recording whose audio is complete on the queue (retry or first time)."""
    InterviewRecording.objects.filter(pk=recording.pk).update(
        status=InterviewRecording.STATUS_QUEUED, queued_at=timezone.now(), progress=0, error='', attempts=0,
    )
    recording.refresh_from_db()
    if wake:
        wake_worker(recording.owner)
    return recording


def claim_next(job_run_id):
    """Atomically claim the oldest queued recording for this worker, or None."""
    while True:
        candidate = oldest_first(InterviewRecording.objects.filter(status=InterviewRecording.STATUS_QUEUED)).first()
        if candidate is None:
            return None
        claimed = InterviewRecording.objects.filter(
            pk=candidate.pk, status=InterviewRecording.STATUS_QUEUED,
        ).update(
            status=InterviewRecording.STATUS_TRANSCRIBING, worker_id=job_run_id,
            attempts=F('attempts') + 1, progress=0, error='',
        )
        if claimed:
            return InterviewRecording.objects.get(pk=candidate.pk)


def requeue_interrupted(job_id=None):
    """
    Items left 'transcribing' by a worker that died: back on the queue, or failed once
    they have been tried MAX_ATTEMPTS times. With `job_id`, only that worker's items.
    """
    items = InterviewRecording.objects.filter(status=InterviewRecording.STATUS_TRANSCRIBING)
    if job_id is not None:
        items = items.filter(worker_id=job_id)
    items.filter(attempts__lt=InterviewRecording.MAX_ATTEMPTS).update(
        status=InterviewRecording.STATUS_QUEUED, progress=0,
    )
    items.filter(attempts__gte=InterviewRecording.MAX_ATTEMPTS).update(
        status=InterviewRecording.STATUS_FAILED, error=INTERRUPTED_MESSAGE,
    )
