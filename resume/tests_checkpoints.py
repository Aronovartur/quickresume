import io
import json
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, JobDescription, MasterResume, GenerationCheckpoint, TailoredResume, APIUsage, ResumeArtifact, BatchResumeGenerationRequest
from resume.services.checkpoints import start_checkpoint, save_response, job_from_checkpoint
from resume.services.generation import generate_tailored_resume_for_jd, finalize_tailored_resume_job, poll_and_finalize_openrouter_batch, encode_pending_text
from resume.services.openrouter import OpenRouterService
from resume.services.revisions import save_revision
from resume.services.data_export import build_export_zip
from surveillance.models import CronJobRun
from workers.services.lifecycle import worker_lease, resume_item, WorkerInterrupted

RESULT = {'content': json.dumps({
    'contact': {'name': 'Jane Doe', 'email': None, 'phone': None, 'location': None, 'links': []},
    'summary': 'Backend engineer.', 'sections': [],
    'assessment': {'fit_level': 'Strong', 'strongest_angle': 'Backend', 'critical_gap': 'None', 'unquantified_bullets': []},
}), 'prompt_tokens': 100, 'completion_tokens': 30, 'cost_usd': Decimal('0.001')}


class CheckpointFixtures:
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user('checkpoint-owner')
        self.other = User.objects.create_user('checkpoint-other')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='Original résumé')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Original JD')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd)
        self.service = OpenRouterService(self.user)
        self.job = {'user': self.user, 'master_resume': self.master, 'job_description': self.jd,
                    'model_id': 'test/model', 'notes': 'original note', 'system_prompt': 'Original prompt',
                    'generation_inputs': {'master_resume': {'content': 'Original résumé'},
                                          'job_description': {'content': 'Original JD'}}, 'service': self.service}
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.client.force_login(self.user)

    def checkpoint(self):
        checkpoint, _ = start_checkpoint(self.job)
        self.job['checkpoint'] = checkpoint
        return save_response(checkpoint, RESULT)


class GenerationCheckpointTests(CheckpointFixtures, TestCase):
    def test_response_survives_interruption_before_resume_creation(self):
        with patch.object(self.service, 'call_messages', return_value=RESULT) as model_call, patch(
            'resume.services.generation.finalize_tailored_resume_job', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                generate_tailored_resume_for_jd(self.user, self.master, self.jd, 'test/model', service=self.service)
        checkpoint = GenerationCheckpoint.objects.get()
        self.assertEqual(checkpoint.response['content'], RESULT['content'])
        self.assertIsNotNone(checkpoint.response_saved_at)
        self.assertEqual(TailoredResume.objects.count(), 0)
        self.assertEqual(APIUsage.objects.filter(purpose='resume_generation').count(), 1)
        model_call.assert_called_once()
        with patch('resume.services.openrouter.requests.post') as network:
            response = self.client.post(reverse('generation_checkpoint_finish', args=[checkpoint.pk]))
            network.assert_not_called()
        self.assertEqual(response.status_code, 302)
        checkpoint.refresh_from_db()
        self.assertIsNotNone(checkpoint.output_id)
        self.assertIsNotNone(checkpoint.artifact_id)
        self.assertFalse(checkpoint.qa_started)

    @patch('resume.services.generation.run_pdf_qa')
    def test_repeated_finalization_creates_one_resume_pdf_usage_and_qa(self, qa):
        first, error = finalize_tailored_resume_job(self.job, RESULT)
        self.assertIsNone(error)
        second, error = finalize_tailored_resume_job(self.job, RESULT)
        self.assertIsNone(error)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(TailoredResume.objects.count(), 1)
        self.assertEqual(ResumeArtifact.objects.count(), 1)
        self.assertEqual(APIUsage.objects.filter(purpose='resume_generation').count(), 1)
        self.assertEqual(self.app.events.filter(source='generation').count(), 1)
        qa.assert_called_once()

    def test_pdf_failure_can_finish_without_repeating_primary_model(self):
        with patch('resume.services.generation.generate_ats_resume_pdf', side_effect=RuntimeError('Renderer stopped')):
            original, error = finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        self.assertIn('Renderer stopped', error)
        self.assertEqual(ResumeArtifact.objects.count(), 0)
        recovered, error = finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        self.assertIsNone(error)
        self.assertEqual(original.pk, recovered.pk)
        self.assertEqual(ResumeArtifact.objects.count(), 1)
        self.assertTrue(recovered.pdf_file.storage.exists(recovered.pdf_file.name))

    def test_recovery_preserves_newer_edits_and_original_inputs(self):
        checkpoint = self.checkpoint()
        resume, _ = finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        original_pdf = resume.pdf_file.name
        save_revision(resume, content='My newer edit', notes='', expected_version=1)
        self.master.content = 'Changed source'
        self.master.save()
        self.job['notes'] = 'Changed note'
        self.job['system_prompt'] = 'Changed prompt'
        recovered, _ = finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        self.assertEqual(recovered.content, 'My newer edit')
        self.assertEqual(recovered.system_prompt, 'Original prompt')
        self.assertEqual(recovered.notes, '')
        self.assertEqual(recovered.pdf_file.name, original_pdf)
        self.assertEqual(recovered.generation_inputs['master_resume']['content'], 'Original résumé')
        self.assertTrue(recovered.pdf_is_stale)

    def test_same_attempt_cannot_replace_its_saved_response(self):
        checkpoint = self.checkpoint()
        with self.assertRaisesRegex(ValueError, 'different saved response'):
            save_response(checkpoint, {**RESULT, 'content': 'replacement'})
        self.assertEqual(APIUsage.objects.count(), 1)

    def test_invalid_response_is_preserved_with_cost_for_inspection(self):
        with self.assertRaises(RuntimeError):
            finalize_tailored_resume_job(self.job, {**RESULT, 'content': 'not JSON'})
        self.assertEqual(GenerationCheckpoint.objects.get().response['content'], 'not JSON')
        self.assertEqual(APIUsage.objects.get().cost_usd, RESULT['cost_usd'])
        self.assertFalse(TailoredResume.objects.exists())

    def test_same_batch_identity_reuses_response_without_preprocessing_or_model_call(self):
        checkpoint, _ = start_checkpoint(self.job, 'batch:1:item:1')
        save_response(checkpoint, RESULT)
        with patch.object(self.service, 'call_messages') as model_call, patch(
            'resume.services.generation.prepare_tailored_resume_job') as prepare:
            resume, error = generate_tailored_resume_for_jd(
                self.user, self.master, self.jd, 'test/model', service=self.service, attempt_key='batch:1:item:1')
            model_call.assert_not_called()
            prepare.assert_not_called()
        self.assertIsNone(error)
        self.assertEqual(resume.system_prompt, 'Original prompt')

    def test_attempt_without_response_is_not_automatically_replayed(self):
        start_checkpoint(self.job, 'batch:1:item:1')
        with patch.object(self.service, 'call_messages') as model_call:
            with self.assertRaisesRegex(ValueError, 'no saved response'):
                generate_tailored_resume_for_jd(self.user, self.master, self.jd, 'test/model',
                                              service=self.service, attempt_key='batch:1:item:1')
            model_call.assert_not_called()

    def test_late_response_is_retained_but_cancelled_attempt_cannot_publish(self):
        run = CronJobRun.objects.create(command_name='process_resume_queue', status='running')
        Application.objects.filter(pk=self.app.pk).update(generation_status='generating', generation_worker=run)
        with worker_lease(run.pk, run.command_name), resume_item(self.app.pk, run.pk):
            checkpoint = self.checkpoint()
            Application.objects.filter(pk=self.app.pk).update(generation_status='cancelled')
            with self.assertRaises(WorkerInterrupted):
                finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        checkpoint.refresh_from_db()
        self.assertIsNotNone(checkpoint.response_saved_at)
        self.assertIsNone(checkpoint.output_id)

    def test_finish_rejects_active_worker_and_other_owners(self):
        checkpoint = self.checkpoint()
        checkpoint.worker = CronJobRun.objects.create(command_name='batch_generate_resumes', status='running')
        checkpoint.save(update_fields=['worker'])
        finish = reverse('generation_checkpoint_finish', args=[checkpoint.pk])
        self.assertEqual(self.client.get(finish).status_code, 405)
        self.assertEqual(self.client.post(finish).status_code, 409)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(finish).status_code, 404)
        self.assertEqual(self.client.get(reverse('generation_checkpoint_download', args=[checkpoint.pk])).status_code, 404)
        response = self.client.get(reverse('generation_checkpoints'))
        self.assertNotContains(response, str(checkpoint.pk))

    def test_recovery_does_not_replace_a_newer_master_assignment(self):
        checkpoint = self.checkpoint()
        newer = MasterResume.objects.create(owner=self.user, name='New master', content='New source')
        Application.objects.filter(pk=self.app.pk).update(master_resume=newer, generation_status='queued')
        response = self.client.post(reverse('generation_checkpoint_finish', args=[checkpoint.pk]))
        self.assertEqual(response.status_code, 302)
        self.app.refresh_from_db()
        self.assertEqual(self.app.master_resume_id, newer.pk)
        self.assertEqual(self.app.generation_status, 'queued')

    def test_deleted_output_is_not_silently_recreated(self):
        resume, _ = finalize_tailored_resume_job(self.job, RESULT, run_qa=False)
        resume.delete()
        with self.assertRaisesRegex(ValueError, 'output was deleted'):
            finalize_tailored_resume_job(self.job, RESULT, run_qa=False)

    def test_deleted_master_does_not_prevent_finishing_saved_response(self):
        checkpoint = self.checkpoint()
        self.master.delete()
        checkpoint.refresh_from_db()
        resume, error = finalize_tailored_resume_job(job_from_checkpoint(checkpoint, self.service), RESULT, run_qa=False)
        self.assertIsNone(error)
        self.assertIsNone(resume.master_resume_id)

    def test_export_includes_saved_responses(self):
        checkpoint = self.checkpoint()
        blob = io.BytesIO()
        build_export_zip(self.user, blob)
        with zipfile.ZipFile(blob) as archive:
            exported = json.loads(archive.read('data/generation_checkpoints.json'))
        self.assertEqual(exported[0]['id'], str(checkpoint.pk))
        self.assertEqual(exported[0]['response']['content'], RESULT['content'])

    @patch('resume.services.generation.run_pdf_qa')
    def test_repeated_async_batch_results_reuse_one_checkpoint_and_output(self, qa):
        record = {'custom_id': f'jd-{self.jd.pk}', 'job_description_id': self.jd.pk,
                  'master_resume_id': self.master.pk, 'notes': encode_pending_text('batch note'),
                  'system_prompt': encode_pending_text('batch prompt'),
                  'generation_inputs': encode_pending_text(json.dumps(self.job['generation_inputs']))}
        batch = BatchResumeGenerationRequest.objects.create(owner=self.user, model_id='test/model:batch',
            openrouter_batch_id='provider-job', pending_batch_items=[record])
        stale_copy = BatchResumeGenerationRequest.objects.get(pk=batch.pk)
        with patch('resume.services.generation.OpenRouterService') as service_cls:
            service = service_cls.return_value
            service.get_batch.return_value = {'status': 'completed', 'results': [{'custom_id': record['custom_id']}]}
            service.parse_batch_result.return_value = RESULT
            service.split_resume_assessment.side_effect = self.service.split_resume_assessment
            poll_and_finalize_openrouter_batch(batch)
            poll_and_finalize_openrouter_batch(stale_copy)
        self.assertEqual(GenerationCheckpoint.objects.count(), 1)
        self.assertEqual(TailoredResume.objects.count(), 1)
        self.assertEqual(ResumeArtifact.objects.count(), 1)
        self.assertEqual(APIUsage.objects.filter(purpose='resume_generation').count(), 1)
        qa.assert_called_once()
        batch.refresh_from_db()
        self.assertEqual(len(batch.results), 1)
        self.assertTrue(batch.results[0]['ok'])

    def test_cross_owner_inputs_cannot_create_a_checkpoint(self):
        foreign_master = MasterResume.objects.create(owner=self.other, name='Private source', content='Private')
        with self.assertRaisesRegex(ValueError, 'same owner'):
            start_checkpoint({**self.job, 'master_resume': foreign_master})
        self.assertFalse(GenerationCheckpoint.objects.exists())


class ConcurrentCheckpointTests(CheckpointFixtures, TransactionTestCase):
    def test_two_finalizers_publish_one_output_and_initial_pdf(self):
        checkpoint = self.checkpoint()
        def finish():
            try:
                saved = GenerationCheckpoint.objects.get(pk=checkpoint.pk)
                resume, error = finalize_tailored_resume_job(job_from_checkpoint(saved, OpenRouterService(self.user)),
                                                            saved.response, run_qa=False)
                return resume.pk, error
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(finish) for _ in range(2)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(results[0], results[1])
        self.assertIsNone(results[0][1])
        self.assertEqual(TailoredResume.objects.count(), 1)
        self.assertEqual(ResumeArtifact.objects.count(), 1)
        self.assertEqual(APIUsage.objects.filter(purpose='resume_generation').count(), 1)
