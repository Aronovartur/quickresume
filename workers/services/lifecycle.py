"""Worker leases and conservative recovery: uncertain paid calls are never replayed."""
import contextlib
import contextvars
import datetime
import logging
import socket
import threading
import uuid

from django.db import close_old_connections, connections, transaction
from django.utils import timezone

from surveillance.models import CronJobRun

logger = logging.getLogger('surveillance')
LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 20
_worker = contextvars.ContextVar('quickresume_worker', default=None)
_resume_item = contextvars.ContextVar('quickresume_resume_item', default=None)
INTERRUPTED_MESSAGE = (
    'Worker interrupted. The provider may have completed or charged for an in-flight request. '
    'Review existing results before retrying; a retry may incur another charge.'
)


class WorkerInterrupted(RuntimeError):
    pass


def current_worker_id():
    identity = _worker.get()
    return identity[0] if identity else None


def renew_lease(job_id, token):
    now = timezone.now()
    return CronJobRun.objects.filter(pk=job_id, worker_token=token, status='running',
                                    lease_expires_at__gt=now).update(
        heartbeat_at=now, lease_expires_at=now + datetime.timedelta(seconds=LEASE_SECONDS),
    ) == 1


def assert_worker_active(job_id=None, *, lock=False):
    identity = _worker.get()
    if identity is not None or job_id is not None:
        qs = CronJobRun.objects
        if lock:
            qs = qs.select_for_update()
        qs = qs.filter(pk=identity[0] if identity else job_id, status='running')
        if identity:
            qs = qs.filter(worker_token=identity[1], lease_expires_at__gt=timezone.now())
        if not qs.exists():
            raise WorkerInterrupted('Worker stopped or its lease expired. No further work will be saved.')
    item = _resume_item.get()
    if item:
        from resume.models import Application
        qs = Application.objects.select_for_update() if lock else Application.objects
        if not qs.filter(pk=item[0], generation_worker_id=item[1], generation_status='generating').exists():
            raise WorkerInterrupted('Resume generation was cancelled or superseded.')


@contextlib.contextmanager
def resume_item(application_id, job_id):
    token = _resume_item.set((application_id, job_id))
    try:
        yield
    finally:
        _resume_item.reset(token)


@contextlib.contextmanager
def worker_write():
    """Serialize result publication against cancellation/recovery."""
    with transaction.atomic():
        assert_worker_active(lock=True)
        yield


def _heartbeat_loop(stop, job_id, token):
    try:
        while not stop.wait(HEARTBEAT_SECONDS):
            close_old_connections()
            try:
                if not renew_lease(job_id, token):
                    return
            except Exception:
                # A database outage doesn't authorize taking another worker's lease.
                logger.exception('Could not renew worker lease for run %s', job_id)
    finally:
        connections.close_all()


@contextlib.contextmanager
def worker_lease(job_id, command_name):
    token = uuid.uuid4()
    now = timezone.now()
    claimed = CronJobRun.objects.filter(pk=job_id, status='running', worker_token__isnull=True,
                                        command_name=command_name).update(
        worker_token=token, worker_host=socket.gethostname(), heartbeat_at=now,
        lease_expires_at=now + datetime.timedelta(seconds=LEASE_SECONDS),
    )
    if not claimed:
        raise WorkerInterrupted('This run is stopped or already owned by another worker.')
    identity = _worker.set((job_id, token))
    stop = threading.Event()
    thread = threading.Thread(target=_heartbeat_loop, args=(stop, job_id, token), daemon=True)
    thread.start()
    try:
        yield token
    finally:
        stop.set()
        thread.join(timeout=2)
        _worker.reset(identity)


def mark_interrupted_items(job_id):
    from resume.models import Application
    from analysis.models import AnalysisRun, PostMortem
    Application.objects.filter(generation_worker_id=job_id, generation_status='generating').update(
        generation_status='failed', generation_error=INTERRUPTED_MESSAGE,
    )
    for model in (AnalysisRun, PostMortem):
        model.objects.filter(worker_id=job_id, status='generating').update(status='failed', error=INTERRUPTED_MESSAGE)
    # Transcription is free to repeat, so an interrupted recording is re-queued rather than parked.
    from interviews.services.queue import requeue_interrupted
    requeue_interrupted(job_id)


@transaction.atomic
def recover_expired_workers():
    """Mark expired runs failed and release claims, without repeating external requests."""
    now = timezone.now()
    recovered = []
    for run in CronJobRun.objects.select_for_update().filter(status='running', lease_expires_at__lte=now):
        run.status = 'failed'
        run.error_message = INTERRUPTED_MESSAGE
        run.finished_at = now
        run.save(update_fields=['status', 'error_message', 'finished_at'])
        mark_interrupted_items(run.pk)
        recovered.append(run.pk)
    return recovered
