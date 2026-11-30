import json

from django.core.management.base import BaseCommand, CommandError

from resume.models import BatchResumeGenerationRequest, JobDescription, MasterResume
from resume.services.generation import encode_pending_text, generate_tailored_resume_for_jd, prepare_tailored_resume_job
from resume.services.master_select import select_master_resume
from resume.services.ollama import is_ollama
from resume.services.openrouter import RESUME_RESPONSE_FORMAT, OpenRouterService
from resume.services.stream_log import StreamWriter
from surveillance.models import CronJobRun
from workers.services.runner import ProgressReporter


class Command(BaseCommand):
    help = (
        'Internal wrapper, not meant to be run by hand — the Batch Generate page '
        '(surveillance/services/job_runner.py:launch_batch_resume_generation) spawns this as '
        'the actual OS subprocess. Reads the BatchResumeGenerationRequest attached to the given '
        'CronJobRun and generates each tailored resume.\n\n'
        'For a regular model id, items are generated one at a time, committing results after '
        'every item so the detail page can show partial progress and a killed run keeps what it '
        'already finished. For a ":batch"-only model id (OpenRouter rejects those on the normal '
        'endpoint with "This model is only available through the Batch API"), every item is '
        "prepared and submitted together as one OpenRouter Batch API job, then this command "
        'exits immediately — OpenRouter processes batches async over up to a 24h window, and '
        'blocking this subprocess for that long would hold the single-job-at-a-time lock other '
        'background commands share (see job_runner.py) hostage. The batch is picked up later by '
        'poll_and_finalize_openrouter_batch(), called from the batch detail page on every load.'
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
            batch_request = job_run.batch_resume_request
        except BatchResumeGenerationRequest.DoesNotExist:
            raise CommandError(f'CronJobRun {job_run_id} has no attached BatchResumeGenerationRequest.')

        user = job_run.triggered_by
        service = OpenRouterService(user)
        items = batch_request.items
        model_id = batch_request.model_id

        jd_map = {
            jd.pk: jd for jd in
            JobDescription.objects.filter(owner=user, pk__in=[item['job_description_id'] for item in items])
        }
        master_resume_map = {
            mr.pk: mr for mr in
            MasterResume.objects.filter(owner=user, pk__in=[item['master_resume_id'] for item in items if item.get('master_resume_id')])
        }

        progress = ProgressReporter(job_run_id, total=len(items))
        # Echoes each step and each token to this job's transcript file so
        # the detail page can play the generation back live — see
        # resume/services/stream_log.py.
        stream = StreamWriter(job_run_id)

        if model_id.strip().endswith(':batch') and not is_ollama(model_id):
            # The Batch API submits every item up front and OpenRouter answers
            # over the next hours, so there is no live call to stream. The
            # transcript still gets a line saying so, rather than sitting empty
            # while the detail page polls.
            stream.status(
                f'{model_id} is a Batch API model — preparing every item and submitting '
                f'them together. Results arrive asynchronously.'
            )
            self._prepare_and_submit_batch(
                batch_request, items, jd_map, master_resume_map, user, service, model_id, progress,
            )
            stream.close()
        else:
            self._run_sequential(
                batch_request, items, jd_map, master_resume_map, user, service, model_id, progress,
                stream,
            )

    def _run_sequential(self, batch_request, items, jd_map, master_resume_map, user, service,
                        model_id, progress, stream):
        results = list(batch_request.results)

        for i, item in enumerate(items, start=1):
            jd = jd_map.get(item['job_description_id'])
            if jd is None:
                stream.error('A selected job description no longer exists.')
                results.append({
                    'job_description_id': item['job_description_id'],
                    'ok': False, 'error': 'Job description no longer exists.',
                })
                progress.update(i, label='skipped')
            else:
                progress.update(i - 1, label=str(jd))
                stream.item(str(jd))
                master_resume = master_resume_map.get(item.get('master_resume_id'))
                if not master_resume:
                    selection_options = {'utility_model_override': model_id} if is_ollama(model_id) else {}
                    master_resume, how = select_master_resume(user, jd, service=service, **selection_options)
                    if master_resume:
                        stream.status(f"Auto-selected master resume '{master_resume.name}' ({how}).")
                if not master_resume:
                    stream.error('No master resume selected and none could be auto-selected.')
                    results.append({
                        'job_description_id': jd.pk,
                        'ok': False, 'error': 'No master resume selected and none could be auto-selected.',
                    })
                else:
                    try:
                        tailored, pdf_error = generate_tailored_resume_for_jd(
                            user, master_resume, jd, model_id,
                            notes=batch_request.notes, is_government_job=batch_request.is_government_job,
                            service=service, stream=stream, attempt_key=f'batch:{batch_request.pk}:item:{i}',
                            **({'evidence_ids': item['evidence_ids']} if item.get('evidence_ids') else {}),
                        )
                        results.append({
                            'job_description_id': jd.pk, 'ok': True,
                            'tailored_resume_id': tailored.pk, 'pdf_error': pdf_error,
                        })
                        stream.end(f'Saved as resume #{tailored.pk}.')
                    except Exception as exc:
                        results.append({'job_description_id': jd.pk, 'ok': False, 'error': str(exc)})
                        stream.error(str(exc))
                progress.update(i, label=str(jd))

            batch_request.results = results
            batch_request.save(update_fields=['results'])

        stream.close()

    def _prepare_and_submit_batch(self, batch_request, items, jd_map, master_resume_map, user, service, model_id, progress):
        results = list(batch_request.results)
        pending_records = []
        batch_items = []

        for i, item in enumerate(items, start=1):
            jd = jd_map.get(item['job_description_id'])
            if jd is None:
                results.append({
                    'job_description_id': item['job_description_id'],
                    'ok': False, 'error': 'Job description no longer exists.',
                })
                progress.update(i, label='skipped')
                continue

            progress.update(i - 1, label=f'Preparing {jd}')
            master_resume = master_resume_map.get(item.get('master_resume_id'))
            if not master_resume:
                master_resume, _how = select_master_resume(user, jd, service=service)
            if not master_resume:
                results.append({
                    'job_description_id': jd.pk,
                    'ok': False, 'error': 'No master resume selected and none could be auto-selected.',
                })
                progress.update(i, label='skipped')
                continue

            try:
                job = prepare_tailored_resume_job(
                    user, master_resume, jd, model_id,
                    notes=batch_request.notes, is_government_job=batch_request.is_government_job,
                    service=service,
                    **({'evidence_ids': item['evidence_ids']} if item.get('evidence_ids') else {}),
                )
            except Exception as exc:
                results.append({'job_description_id': jd.pk, 'ok': False, 'error': str(exc)})
                progress.update(i, label='skipped')
                continue

            custom_id = f'jd-{jd.pk}'
            pending_records.append({
                'custom_id': custom_id,
                'job_description_id': jd.pk,
                'master_resume_id': master_resume.pk,
                # base64-encoded — see encode_pending_text() for why free
                # text can't go into this JSONField as-is on this DB.
                'notes': encode_pending_text(job['notes']),
                'system_prompt': encode_pending_text(job['system_prompt']),
                'generation_inputs': encode_pending_text(json.dumps(job.get('generation_inputs', {}))),
            })
            batch_items.append({'custom_id': custom_id, 'messages': job['messages']})
            progress.update(i, label=f'Prepared {jd}')

        batch_request.results = results
        update_fields = ['results']

        if batch_items:
            submission = service.submit_batch(
                model_id, batch_items, response_format=RESUME_RESPONSE_FORMAT,
            )
            batch_request.openrouter_batch_id = submission['id']
            batch_request.batch_api_status = submission.get('status', 'validating')
            batch_request.pending_batch_items = pending_records
            update_fields += ['openrouter_batch_id', 'batch_api_status', 'pending_batch_items']

        batch_request.save(update_fields=update_fields)
