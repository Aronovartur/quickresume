"""Scheduling policy shared by queue launchers, workers and the status page."""
import datetime

from django.db.models.functions import Coalesce
from django.utils import timezone

from surveillance.models import CronJobRun

QUEUE_COMMANDS = ('process_resume_queue', 'process_analysis_queue', 'process_interview_queue')


def oldest_first(queryset):
    # Old rows without a queue timestamp retain their creation age.
    return queryset.annotate(queue_time=Coalesce('queued_at', 'created_at')).order_by('queue_time', 'pk')


def queue_retry_at(command_name):
    """Back off only consecutive failures before a worker acquires its lease.

    No model request is retried here. Existing queued items stay untouched.
    Delay increases 30, 60, 120, 240, 480, 900 seconds and stays at 900.
    A claimed worker, successful run or manual stop resets the sequence.
    """
    if command_name not in QUEUE_COMMANDS:
        return None
    runs = list(CronJobRun.objects.filter(command_name=command_name)
                .order_by('-started_at', '-pk').values(
                    'status', 'worker_token', 'lease_expires_at', 'finished_at',
                )[:6])
    failures = 0
    for run in runs:
        if (run['status'] != 'failed' or run['worker_token'] is not None
                or run['lease_expires_at'] is None or run['finished_at'] is None):
            break
        failures += 1
    if not failures:
        return None
    retry_at = runs[0]['finished_at'] + datetime.timedelta(seconds=min(30 * 2 ** (failures - 1), 900))
    return retry_at if retry_at > timezone.now() else None
