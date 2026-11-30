import logging

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter
from workers.services.lifecycle import WorkerInterrupted, assert_worker_active, worker_write

from ...models import InterviewRecording
from ...services.pipeline import transcribe_recording
from ...services.queue import claim_next
from ...services.transcribe import TranscriptionUnavailable

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — '
        'surveillance/services/job_runner.py:launch_interview_queue_worker spawns this whenever an '
        "interview recording is queued. Transcribes recordings with status='queued', oldest first, "
        'one at a time, until none are left — then exits. Up to WHISPER_WORKERS of these run side by side.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        self.job_run_id = options['job_run_id']
        if not CronJobRun.objects.filter(id=self.job_run_id).exists():
            raise CommandError(f'No CronJobRun with id={self.job_run_id}')

        progress = ProgressReporter(self.job_run_id, total=None)
        processed = 0
        while True:
            assert_worker_active(self.job_run_id)
            recording = claim_next(self.job_run_id)
            if recording is None:
                break
            self._process(recording)
            processed += 1
            progress.update(processed, label=recording.title)

    def _owned(self, recording):
        return InterviewRecording.objects.filter(
            pk=recording.pk, status=InterviewRecording.STATUS_TRANSCRIBING, worker_id=self.job_run_id,
        )

    def _process(self, recording):
        last = [-1]

        def on_progress(percent):
            # Written sparsely: a progress bar needs a few updates a minute, not hundreds.
            if percent - last[0] >= 2 or percent >= 100:
                assert_worker_active(self.job_run_id)
                self._owned(recording).update(progress=percent)
                last[0] = percent

        try:
            result = transcribe_recording(recording, progress=on_progress)
        except WorkerInterrupted:
            raise
        except TranscriptionUnavailable as exc:
            self._fail(recording, str(exc))
            return
        except Exception as exc:
            logger.exception('Transcription failed for recording %s', recording.pk)
            self._fail(recording, f'Transcription failed: {str(exc)[:500]}')
            return

        with worker_write():
            assert_worker_active(self.job_run_id)
            self._owned(recording).update(
                status=InterviewRecording.STATUS_READY, progress=100, error='',
                transcript=result['transcript'], language=result['language'],
                duration_seconds=result['duration'], stats=result['stats'],
                finished_at=timezone.now(),
            )

    def _fail(self, recording, message):
        self._owned(recording).update(status=InterviewRecording.STATUS_FAILED, error=message)
