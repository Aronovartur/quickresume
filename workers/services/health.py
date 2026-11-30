import datetime

from django.utils import timezone

from surveillance.models import WorkerHeartbeat


def record_watchdog_pass(healthy):
    WorkerHeartbeat.objects.update_or_create(name='recovery_watchdog',
        defaults={'seen_at': timezone.now(), 'healthy': healthy})


def watchdog_health():
    heartbeat = WorkerHeartbeat.objects.filter(name='recovery_watchdog').first()
    if heartbeat is None:
        return {'status': 'unknown', 'message': 'No watchdog heartbeat recorded. Start the recovery watchdog.', 'seen_at': None}
    if heartbeat.seen_at <= timezone.now() - datetime.timedelta(seconds=120):
        return {'status': 'stale', 'message': 'The watchdog has not checked in recently. Check or restart its process.', 'seen_at': heartbeat.seen_at}
    if not heartbeat.healthy:
        return {'status': 'error', 'message': 'The watchdog reported a recovery error. Check its logs.', 'seen_at': heartbeat.seen_at}
    return {'status': 'healthy', 'message': 'A recovery watchdog checked in recently.', 'seen_at': heartbeat.seen_at}
