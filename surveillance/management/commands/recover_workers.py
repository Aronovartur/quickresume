import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from analysis.models import AnalysisRun, PostMortem
from resume.models import Application
from surveillance.services.job_runner import start_next_queued_govjobs, start_next_queued_remotejobs
from workers.services.runner import launch_analysis_queue_worker, launch_resume_queue_worker
from workers.services.lifecycle import recover_expired_workers
from workers.services.health import record_watchdog_pass


class Command(BaseCommand):
    help = 'Recover expired workers and wake untouched queued work. Never automatically retries in-flight paid calls.'

    def add_arguments(self, parser):
        parser.add_argument('--watch', action='store_true', help='Check every 30 seconds until stopped.')

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            healthy = True
            try:
                recovered = recover_expired_workers()
                if Application.objects.filter(generation_status='queued').exists():
                    launch_resume_queue_worker()
                if (AnalysisRun.objects.filter(status='queued').exists()
                        or PostMortem.objects.filter(status='queued').exists()):
                    launch_analysis_queue_worker()
                # A waiting Government JDs run is normally started by the run ahead of it; this
                # catches the case where that run died without handing on. No-op when none waits.
                start_next_queued_govjobs()
                start_next_queued_remotejobs()
                if recovered:
                    self.stdout.write(f'Recovered {len(recovered)} expired worker(s). In-flight calls require review before retry.')
            except Exception as exc:
                healthy = False
                if not options['watch']:
                    raise
                self.stderr.write(f'Worker recovery unavailable; will retry: {exc}')
            if options['watch']:
                try:
                    record_watchdog_pass(healthy)
                except Exception:
                    self.stderr.write('Could not record watchdog heartbeat; check database connectivity and migrations.')
            if not options['watch']:
                return
            time.sleep(30)
