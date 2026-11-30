from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from resume.models import AppSettings, GmailConnection
from resume.services.gmail import DEFAULT_MODEL, sync_gmail_for_user
from surveillance.models import CronJobRun

User = get_user_model()


class Command(BaseCommand):
    help = (
        'Runs the Gmail application-status sync for every user with a connected Gmail account '
        '(Settings page). Meant to be triggered on a schedule (cron/systemd timer) — each '
        'invocation only looks at mail since that connection\'s last successful sync, so it\'s '
        'safe and cheap to run frequently (e.g. hourly). One connection failing (revoked access, '
        'no OpenRouter key, etc.) does not stop the others from being processed. '
        'When --job-run-id is passed (surveillance.services.job_runner.launch_gmail_sync spawns '
        'it this way for the "Sync Gmail Now" button, so a slow inbox can\'t make that request '
        'time out), the sync is scoped to just the CronJobRun\'s triggering user.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, default=None)

    def handle(self, *args, **options):
        connections = GmailConnection.objects.filter(refresh_token__gt='').select_related('user')

        job_run_id = options.get('job_run_id')
        if job_run_id is not None:
            job_run = CronJobRun.objects.select_related('triggered_by').get(id=job_run_id)
            if job_run.triggered_by_id:
                connections = connections.filter(user=job_run.triggered_by)

        if not connections:
            self.stdout.write('No connected Gmail accounts — nothing to do.')
            return

        for connection in connections:
            user = connection.user
            model_id = AppSettings.get('gmail_sync_model', '', user=user).strip() or DEFAULT_MODEL
            try:
                counts = sync_gmail_for_user(user, model_id)
            except Exception as exc:
                self.stderr.write(self.style.ERROR(f'{user}: sync failed — {exc}'))
                continue

            self.stdout.write(self.style.SUCCESS(
                f"{user}: scanned {counts['scanned']}, classified {counts['classified']} "
                f"({counts['llm_calls']} batch call(s)), proposed {counts.get('proposed', 0)} for review"
            ))
