import os
import tempfile

from django.core.files import File
from django.core.management.base import BaseCommand, CommandError

from resume.models import DataExportRequest
from resume.services.data_export import build_export_zip
from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — the Settings page\'s "Export My Data" '
        'button (surveillance/services/job_runner.py:launch_data_export) spawns this as the '
        'actual OS subprocess. Reads the DataExportRequest attached to the given CronJobRun, '
        'builds the zip to a temp file, then attaches it to the request\'s export_file.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        job_run_id = options['job_run_id']
        try:
            job_run = CronJobRun.objects.get(id=job_run_id)
        except CronJobRun.DoesNotExist:
            raise CommandError(f'No CronJobRun with id={job_run_id}')

        try:
            export_request = job_run.data_export_request
        except DataExportRequest.DoesNotExist:
            raise CommandError(f'CronJobRun {job_run_id} has no attached DataExportRequest.')

        user = export_request.owner
        progress = ProgressReporter(job_run_id, total=24)

        fd, tmp_path = tempfile.mkstemp(suffix='.zip')
        os.close(fd)
        try:
            build_export_zip(
                user, tmp_path,
                progress=lambda current, total, label: progress.update(current, label=label),
            )
            filename = f'quickresume_export_{user.get_username()}_{export_request.pk}.zip'
            with open(tmp_path, 'rb') as fh:
                export_request.export_file.save(filename, File(fh), save=False)
            export_request.file_size = os.path.getsize(tmp_path)
            export_request.save(update_fields=['export_file', 'file_size'])
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
