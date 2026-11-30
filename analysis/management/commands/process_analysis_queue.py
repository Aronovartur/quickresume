import logging

from django.core.management.base import BaseCommand, CommandError

from resume.models import AppSettings
from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter
from workers.services.queue_policy import oldest_first
from workers.services.lifecycle import assert_worker_active, worker_write

from ...models import AnalysisRun, FollowUpDraft, PostMortem, Suggestion
from ...services.followup import run_followup
from ...services.post_mortem import run_post_mortem
from ...services.suggestions import run_analysis

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — '
        'surveillance/services/job_runner.py:launch_analysis_queue_worker spawns this as the '
        'actual OS subprocess whenever an application is rejected '
        '(see analysis/services/queue.py). Drains AnalysisRun (gap analysis, only queued when a '
        'master resume is assigned) and PostMortem (rejection retrospective) rows with '
        "status='queued', oldest first across both queues one at a time, "
        'until none are left — then exits.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--job-run-id', type=int, required=True)

    def handle(self, *args, **options):
        job_run_id = options['job_run_id']
        self.job_run_id = job_run_id
        try:
            CronJobRun.objects.get(id=job_run_id)
        except CronJobRun.DoesNotExist:
            raise CommandError(f'No CronJobRun with id={job_run_id}')

        progress = ProgressReporter(job_run_id, total=None)
        processed = 0

        while True:
            assert_worker_active(job_run_id)
            row = self._claim_next()
            if row is None:
                break
            if isinstance(row, AnalysisRun):
                row = AnalysisRun.objects.select_related('master_resume', 'job_description').get(pk=row.pk)
                self._process_analysis(row)
                label = str(row.job_description)
            elif isinstance(row, FollowUpDraft):
                row = FollowUpDraft.objects.select_related('application__job_description').get(pk=row.pk)
                self._process_followup(row)
                label = f'Follow-up draft: {row.application.job_description}'
            else:
                row = PostMortem.objects.select_related('application__job_description').get(pk=row.pk)
                self._process_post_mortem(row)
                label = f'Post mortem: {row.application.job_description}'
            processed += 1
            progress.update(processed, label=label)

    def _claim_next(self):
        """Atomically claim the oldest item across both analysis types."""
        while True:
            candidates = [oldest_first(model.objects.filter(status='queued')).first()
                          for model in (AnalysisRun, PostMortem, FollowUpDraft)]
            candidates = [row for row in candidates if row is not None]
            if not candidates:
                return None
            candidate = min(candidates, key=lambda row: (row.queue_time, row.pk, row._meta.label))
            claimed = type(candidate).objects.filter(pk=candidate.pk, status='queued').update(
                status='generating', worker_id=self.job_run_id,
            )
            if claimed:
                return candidate

    def _resolve_model_id(self, owner):
        return AppSettings.get('default_model', '', user=owner).strip()

    def _process_analysis(self, run):
        model_id = self._resolve_model_id(run.owner)
        if not model_id:
            self._fail(run, 'No Primary Model configured in Settings.')
            return

        try:
            result = run_analysis(run.master_resume, run.job_description, model_id, user=run.owner)
        except Exception as exc:
            logger.exception('Auto gap-analysis failed for run %s', run.pk)
            self._fail(run, str(exc)[:2000])
            return

        if result['status'] != AnalysisRun.STATUS_COMPLETED:
            self._fail(run, result['error'])
            return

        with worker_write():
            assert_worker_active(self.job_run_id)
            run.status = AnalysisRun.STATUS_COMPLETED
            run.model_id = result['model_id']
            run.raw_response = result['raw_response']
            run.save(update_fields=['status', 'model_id', 'raw_response'])
            Suggestion.objects.bulk_create([
                Suggestion(
                    run=run, role_hint=s['role_hint'],
                    suggestion_type=s.get('suggestion_type', Suggestion.TYPE_ADDITION),
                    original_text=s.get('original_text', ''),
                    suggested_bullet=s['suggested_bullet'],
                    rationale=s['rationale'], grounding=s['grounding'],
                )
                for s in result['suggestions']
            ])

    def _process_post_mortem(self, post_mortem):
        model_id = self._resolve_model_id(post_mortem.owner)
        if not model_id:
            self._fail(post_mortem, 'No Primary Model configured in Settings.')
            return

        try:
            result = run_post_mortem(post_mortem.application, model_id, user=post_mortem.owner)
        except Exception as exc:
            logger.exception('Post mortem failed for %s', post_mortem.pk)
            self._fail(post_mortem, str(exc)[:2000])
            return

        if result['status'] != PostMortem.STATUS_COMPLETED:
            self._fail(post_mortem, result['error'])
            return

        with worker_write():
            assert_worker_active(self.job_run_id)
            sections = result['sections']
            post_mortem.status = PostMortem.STATUS_COMPLETED
            post_mortem.model_id = result['model_id']
            post_mortem.raw_response = result['raw_response']
            post_mortem.summary = sections['summary']
            post_mortem.lessons_learned = sections['lessons_learned']
            post_mortem.action_items = sections['action_items']
            post_mortem.prompt_suggestions = sections['prompt_suggestions']
            post_mortem.save(update_fields=[
                'status', 'model_id', 'raw_response', 'summary', 'lessons_learned',
                'action_items', 'prompt_suggestions',
            ])

    def _process_followup(self, draft):
        try:
            result = run_followup(draft.application, draft.owner)
        except Exception as exc:
            logger.exception('Follow-up draft failed for %s', draft.pk)
            self._fail(draft, str(exc)[:2000])
            return

        if 'error' in result:
            if result.get('raw_response'):
                FollowUpDraft.objects.filter(pk=draft.pk, worker_id=self.job_run_id).update(
                    raw_response=result['raw_response'],
                )
            self._fail(draft, result['error'])
            return

        with worker_write():
            assert_worker_active(self.job_run_id)
            for field, value in result.items():
                setattr(draft, field, value)
            draft.status = FollowUpDraft.STATUS_COMPLETED
            draft.save(update_fields=[*result.keys(), 'status'])

    def _fail(self, row, message):
        type(row).objects.filter(pk=row.pk, status='generating', worker_id=self.job_run_id).update(
            status=row.STATUS_FAILED, error=message,
        )
