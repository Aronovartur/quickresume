"""Launch and track management-command subprocesses through database records.

Leased workers heartbeat independently and stop cooperatively. Resume,
analysis and interview queues each serialize their own worker launches using
PostgreSQL advisory locks. Domain-specific launchers (scraping, batches,
government jobs, exports) live with their apps and build on this module.
"""

import os
import signal
import subprocess
import sys
import datetime

from django.db import connection, transaction
from django.utils import timezone

from django.conf import settings

from surveillance.models import CronJobRun
from .queue_policy import queue_retry_at
from .lifecycle import LEASE_SECONDS, assert_worker_active, recover_expired_workers, mark_interrupted_items, INTERRUPTED_MESSAGE


class JobAlreadyRunningError(Exception):
    """Raised when a job is triggered while another is already running."""

    def __init__(self, running_job):
        self.running_job = running_job
        super().__init__(f'{running_job.command_name} is already running (started {running_job.started_at})')


class ProgressReporter:
    """
    Instantiated by a target command once it knows its total item count,
    then updated once per item in its existing loop. A no-op whenever
    job_run_id is None, so running a command by hand (no --job-run-id)
    behaves exactly as it always has.
    """

    def __init__(self, job_run_id, total):
        self.job_run_id = job_run_id
        if self.job_run_id is not None:
            CronJobRun.objects.filter(id=self.job_run_id).update(total=total)

    def update(self, current, label=''):
        if self.job_run_id is None:
            return
        assert_worker_active()
        CronJobRun.objects.filter(id=self.job_run_id).update(current=current, current_label=label[:200])


def require_triggering_user(job_run_id, command_name):
    """
    The user who started this run, for a command that spends the owner's own
    LLM or paid-search money. Refuses (CommandError) when there is none —
    i.e. when the command was run bare from cron or a shell rather than
    launched by a logged-in user from the Cron Jobs page. Anything that bills
    an API key must be a deliberate, manual action by that key's owner; only
    the keyless native-ATS syncs are allowed to run unattended.
    """
    from django.core.management.base import CommandError

    job_run = CronJobRun.objects.filter(id=job_run_id).select_related('triggered_by').first() if job_run_id else None
    if job_run is None or job_run.triggered_by is None:
        raise CommandError(
            f'{command_name} spends API credits, so it only runs when a logged-in user starts it '
            'from the Cron Jobs page (billed to their own key) — not from cron or a bare shell.'
        )
    return job_run.triggered_by


def _create_job_run(command_name, user=None):
    return CronJobRun.objects.create(
        command_name=command_name,
        status=CronJobRun.STATUS_RUNNING,
        triggered_by=user if user and user.is_authenticated else None,
        lease_expires_at=timezone.now() + datetime.timedelta(seconds=LEASE_SECONDS),
    )


def _spawn_subprocess(job_run, user=None):
    """
    Spawns:
        <venv python> manage.py run_cron_job <job_run.command_name> --job-run-id <job_run.id>
    as a detached subprocess for an already-created job_run row, and stamps
    its pid. Split out from launch_job so launch_company_discovery can
    create job_run, attach its CompanyDiscoveryRequest, and only then spawn
    the subprocess — the child reads that request via job_run.discovery_
    request as soon as it starts, so the link must already be saved first.
    """
    manage_py = str(settings.BASE_DIR / 'manage.py')
    cmd = [sys.executable, manage_py, 'run_cron_job', job_run.command_name, '--job-run-id', str(job_run.id)]

    # Detach so the subprocess isn't torn down along with whatever signal
    # (e.g. a graceful gunicorn worker restart) might hit this process's
    # own process group.
    popen_kwargs = {}
    if os.name == 'nt':
        popen_kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs['start_new_session'] = True

    # Force UTF-8 for the subprocess's text I/O. Without this, Windows falls
    # back to the system codepage (cp1252) for stdout/stderr — even though
    # both go to DEVNULL here, Python still encodes text before discarding
    # it, so any command that writes a non-ASCII company name, job title, or
    # LLM response (self.stdout.write(...)) crashes with a charmap
    # UnicodeEncodeError instead of silently succeeding.
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    if user and user.is_authenticated:
        # A user-started run bills that user's own credentials and nobody else's. The child
        # would otherwise inherit whatever keys the server process was started with (the
        # operator's), which a user with no key of their own must not silently fall back to,
        # so the private names are removed first and only this user's own values put back.
        # Shared system jobs (no user) keep the environment unchanged.
        from resume.models import AppSettings
        private_env_settings = {
            'OPENROUTER_API_KEY': 'openrouter_api_key',
            'BRAVE_SEARCH_API_KEY': 'brave_search_api_key',
            'PERPLEXITY_API_KEY': 'perplexity_api_key',
        }
        for env_name, setting_key in private_env_settings.items():
            env.pop(env_name, None)
            value = AppSettings.get(setting_key, '', user=user)
            if value:
                env[env_name] = value

    try:
        process = subprocess.Popen(
            cmd,
            cwd=str(settings.BASE_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
            **popen_kwargs,
        )
    except OSError as exc:
        CronJobRun.objects.filter(pk=job_run.pk, status='running').update(
            status='failed', error_message=f'Worker could not start: {exc}', finished_at=timezone.now(),
        )
        raise

    job_run.pid = process.pid
    job_run.save(update_fields=['pid'])


def _queue_capacity(command_name):
    """How many workers of this queue may run at once. Paid LLM queues stay at one."""
    if command_name == 'process_interview_queue':
        from interviews.services.capacity import worker_limit
        return worker_limit()
    return 1


def _launch_queue(command_name, user=None):
    recover_expired_workers()
    with transaction.atomic():
        # Serialize the check/create across web processes; the project uses PostgreSQL.
        lock_id = {'process_resume_queue': 739101, 'process_analysis_queue': 739102,
                   'process_interview_queue': 739104}[command_name]
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [lock_id])
        running = CronJobRun.objects.filter(status='running', command_name=command_name).count()
        if running >= _queue_capacity(command_name):
            return None
        if queue_retry_at(command_name) is not None:
            return None
        # Pre-lease rows have no worker identity. Treat unfinished calls as
        # uncertain failures, never automatically repeat a potentially paid call.
        if command_name == 'process_resume_queue':
            from resume.models import Application
            Application.objects.filter(generation_status='generating').update(
                generation_status='failed', generation_error=INTERRUPTED_MESSAGE,
            )
        elif command_name == 'process_interview_queue':
            from interviews.services.queue import has_queued, requeue_interrupted
            if running:
                # Live workers own the items in flight; an extra worker is only worth
                # starting when something is waiting for it.
                if not has_queued():
                    return None
            else:
                # Transcription costs nothing to repeat, so interrupted items are re-queued.
                requeue_interrupted()
        else:
            from analysis.models import AnalysisRun, FollowUpDraft, PostMortem
            for model in (AnalysisRun, PostMortem, FollowUpDraft):
                model.objects.filter(status='generating', queued_at__isnull=False).update(
                    status='failed', error=INTERRUPTED_MESSAGE,
                )
        job_run = _create_job_run(command_name, user)
        transaction.on_commit(lambda: _spawn_subprocess(job_run, user), robust=True)
        return job_run


def launch_resume_queue_worker(user=None):
    return _launch_queue('process_resume_queue', user)


def launch_analysis_queue_worker(user=None):
    return _launch_queue('process_analysis_queue', user)


def launch_interview_queue_worker(user=None):
    return _launch_queue('process_interview_queue', user)


def launch_gmail_sync(user):
    """
    Runs sync_gmail (scoped to this one user — see that command's
    --job-run-id handling) as a detached subprocess instead of inline in the
    "Sync Gmail Now" request: a real inbox means dozens of sequential Gmail
    fetches plus several OpenRouter classification calls, easily exceeding a
    reverse proxy's response timeout (e.g. Cloudflare's 524) if run
    synchronously in the view.

    Refuses to double-launch for the same user rather than racing two syncs
    against the same GmailConnection.
    """
    running_job = CronJobRun.objects.filter(
        status=CronJobRun.STATUS_RUNNING, command_name='sync_gmail', triggered_by=user,
    ).first()
    if running_job is not None:
        raise JobAlreadyRunningError(running_job)

    job_run = _create_job_run('sync_gmail', user)
    _spawn_subprocess(job_run, user)
    return job_run


@transaction.atomic
def stop_job(job_run):
    """Stop leased workers cooperatively; signal only legacy local processes."""
    from django.utils import timezone

    current = CronJobRun.objects.select_for_update().get(pk=job_run.pk)
    if current.status != 'running':
        return
    # Lease-aware workers stop cooperatively. Never signal a possibly reused PID
    # or a process belonging to a different host.
    if current.pid and not current.worker_token and not current.worker_host:
        try:
            os.kill(current.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass  # already dead, or we can't signal it — still mark it stopped below

    job_run.status = CronJobRun.STATUS_STOPPED
    job_run.finished_at = timezone.now()
    job_run.save(update_fields=['status', 'finished_at'])
    mark_interrupted_items(job_run.pk)
    # Domain pipelines queue their own follow-up runs; imported here because
    # surveillance's launchers build on this module.
    from surveillance.services.job_runner import (
        start_next_queued_batch, start_next_queued_govjobs, start_next_queued_remotejobs,
    )
    if job_run.command_name == 'batch_generate_resumes' and job_run.triggered_by_id:
        transaction.on_commit(lambda: start_next_queued_batch(job_run.triggered_by), robust=True)
    if job_run.command_name == 'run_govjobs_steps':
        transaction.on_commit(start_next_queued_govjobs, robust=True)
    if job_run.command_name == 'run_remotejobs_steps':
        transaction.on_commit(start_next_queued_remotejobs, robust=True)


@transaction.atomic
def launch_section_generation(request, user):
    """Start one private leased worker after the request and worker link commit."""
    from resume.models import SectionGenerationRequest
    current = SectionGenerationRequest.objects.select_for_update().get(pk=request.pk, revision__tailored_resume__owner=user)
    if current.worker_id or current.started_at:
        return current.worker
    job = _create_job_run('generate_section_suggestion', user)
    current.worker = job
    current.save(update_fields=['worker'])

    def spawn():
        try:
            _spawn_subprocess(job, user)
        except OSError:
            SectionGenerationRequest.objects.filter(pk=current.pk).update(error='Worker could not start. No model request was made.')
    transaction.on_commit(spawn)
    return job
