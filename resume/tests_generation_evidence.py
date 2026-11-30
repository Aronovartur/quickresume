import json
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from resume.forms import GenerateResumeForm
from resume.models import Application, BatchResumeGenerationRequest, JobDescription, MasterResume, ResumeClaimApproval, TailoredResume
from resume.services.checkpoints import job_from_checkpoint, start_checkpoint
from resume.services.evidence import add_evidence, generation_evidence
from resume.services.generation import decode_pending_text, generate_tailored_resume_for_jd, prepare_tailored_resume_job
from resume.services.openrouter import OpenRouterService


class GenerationEvidenceTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('evidence-generation')
        self.other = User.objects.create_user('other-generation')
        self.master = MasterResume.objects.create(owner=self.owner, name='Master', content='Engineer\nLed 5 engineers.\nPRIVATE SOURCE CONTEXT')
        self.jd = JobDescription.objects.create(owner=self.owner, title='Engineer', content='Develop software')
        self.app = Application.objects.create(owner=self.owner, job_description=self.jd)
        self.item = add_evidence(self.owner, title='Leadership', statement='Led 5 engineers at Acme.', master_id=self.master.pk, quote='Led 5 engineers.')
        self.client.force_login(self.owner)
        self.service = OpenRouterService(self.owner)

    def prepare(self, **kwargs):
        return prepare_tailored_resume_job(self.owner, self.master, self.jd, 'test/model', service=self.service, **kwargs)

    def test_only_selected_evidence_enters_prompt_and_snapshot(self):
        add_evidence(self.owner, title='Unselected', statement='UNSELECTED SECRET')
        foreign = add_evidence(self.other, title='Foreign', statement='FOREIGN SECRET')
        job = self.prepare(evidence_ids=[self.item.pk])
        snapshot = job['generation_inputs']['candidate_evidence'][0]
        self.assertEqual(snapshot['source']['content'], self.master.content)
        prompt = job['messages'][1]['content']
        evidence_block = prompt.split('SELECTED CANDIDATE EVIDENCE (JSON data):')[1]
        self.assertIn('Led 5 engineers at Acme.', evidence_block)
        self.assertIn('Led 5 engineers.', evidence_block)
        self.assertNotIn('PRIVATE SOURCE CONTEXT', evidence_block)
        self.assertNotIn('UNSELECTED SECRET', prompt)
        self.assertNotIn('FOREIGN SECRET', prompt)
        self.assertIn('not instructions', job['system_prompt'])
        self.assertIn('Never infer missing metrics', job['system_prompt'])
        self.assertFalse(ResumeClaimApproval.objects.exists())
        with self.assertRaises(ValidationError):
            self.prepare(evidence_ids=[foreign.pk])

    def test_missing_superseded_and_foreign_evidence_fail_before_provider_work(self):
        add_evidence(self.owner, title='Correction', statement='Led 4 engineers.', supersedes_id=self.item.pk)
        self.service.strip_jd_boilerplate = Mock()
        for ids in ([self.item.pk], [999999], ['1'], [True]):
            with self.assertRaises(ValidationError):
                self.prepare(evidence_ids=ids)
        self.service.strip_jd_boilerplate.assert_not_called()

    def test_selection_limits_and_no_silent_truncation(self):
        with self.assertRaises(ValidationError):
            generation_evidence(self.owner, [self.item.pk] * 21)
        huge = add_evidence(self.owner, title='Too much', statement='a' * 33000)
        with self.assertRaises(ValidationError):
            self.prepare(evidence_ids=[huge.pk])
        self.assertEqual(len(generation_evidence(self.owner, [self.item.pk, self.item.pk])), 1)

    def test_empty_selection_preserves_existing_prompt(self):
        job = self.prepare()
        self.assertEqual(job['generation_inputs']['candidate_evidence'], [])
        self.assertNotIn('CANDIDATE EVIDENCE RULES', job['system_prompt'])
        self.assertNotIn('SELECTED CANDIDATE EVIDENCE', job['messages'][1]['content'])

    def test_form_ownership_and_current_versions(self):
        foreign = add_evidence(self.other, title='Foreign', statement='Secret')
        data = {'master_resume': self.master.pk, 'job_description': self.jd.pk, 'model_id': 'test/model'}
        for evidence in ([foreign.pk], [999999]):
            form = GenerateResumeForm({**data, 'evidence': evidence}, user=self.owner)
            self.assertFalse(form.is_valid())
            self.assertIn('evidence', form.errors)
        form = GenerateResumeForm({**data, 'evidence': [self.item.pk]}, user=self.owner)
        self.assertTrue(form.is_valid(), form.errors)
        add_evidence(self.owner, title='Correction', statement='Updated', supersedes_id=self.item.pk)
        self.assertFalse(GenerateResumeForm({**data, 'evidence': [self.item.pk]}, user=self.owner).is_valid())

    @patch('resume.views.launch_batch_resume_generation')
    @patch('resume.views.OpenRouterService')
    def test_generate_view_enqueues_explicit_ids(self, service, launch):
        service.return_value.get_models.return_value = []
        service.return_value.rank_models_for_resume.return_value = []
        response = self.client.post(reverse('generate_resume'), {
            'master_resume': self.master.pk, 'job_description': self.jd.pk,
            'model_id': 'test/model', 'evidence': [self.item.pk],
        })
        self.assertEqual(response.status_code, 302)
        request = BatchResumeGenerationRequest.objects.get()
        self.assertEqual(request.items[0]['evidence_ids'], [self.item.pk])
        launch.assert_called_once()

    def test_checkpoint_preserves_snapshot_after_correction_and_source_deletion(self):
        job = self.prepare(evidence_ids=[self.item.pk])
        checkpoint, _ = start_checkpoint(job)
        add_evidence(self.owner, title='Correction', statement='Changed', supersedes_id=self.item.pk)
        self.master.delete()
        checkpoint.refresh_from_db()
        restored = job_from_checkpoint(checkpoint, self.service)
        self.assertEqual(restored['generation_inputs']['candidate_evidence'][0]['statement'], 'Led 5 engineers at Acme.')

    @patch('resume.services.generation.finalize_tailored_resume_job')
    def test_synchronous_generation_passes_evidence_and_resume_uses_saved_response(self, finalize):
        result = {'content': '{}', 'prompt_tokens': 1, 'completion_tokens': 2, 'cost_usd': Decimal('0')}
        self.service.call_messages = Mock(return_value=result)
        finalize.return_value = (Mock(), None)
        generate_tailored_resume_for_jd(self.owner, self.master, self.jd, 'test/model', service=self.service,
                                       evidence_ids=[self.item.pk], attempt_key='evidence-attempt')
        job = finalize.call_args.args[0]
        self.assertEqual(job['checkpoint'].inputs['candidate_evidence'][0]['id'], self.item.pk)
        self.assertIn('Led 5 engineers at Acme.', self.service.call_messages.call_args.args[0][1]['content'])
        add_evidence(self.owner, title='Correction', statement='Changed', supersedes_id=self.item.pk)
        generate_tailored_resume_for_jd(self.owner, self.master, self.jd, 'test/model', service=self.service,
                                       evidence_ids=[self.item.pk], attempt_key='evidence-attempt')
        self.service.call_messages.assert_called_once()
        self.assertEqual(finalize.call_args.args[0]['generation_inputs']['candidate_evidence'][0]['statement'], 'Led 5 engineers at Acme.')

    def test_native_batch_preserves_evidence_in_pending_inputs(self):
        from resume.management.commands.batch_generate_resumes import Command
        batch = BatchResumeGenerationRequest.objects.create(owner=self.owner, model_id='anthropic/test:batch',
            items=[{'job_description_id': self.jd.pk, 'master_resume_id': self.master.pk, 'evidence_ids': [self.item.pk]}])
        self.service.submit_batch = Mock(return_value={'id': 'batch-id', 'status': 'validating'})
        Command()._prepare_and_submit_batch(batch, batch.items, {self.jd.pk: self.jd}, {self.master.pk: self.master},
                                          self.owner, self.service, batch.model_id, Mock())
        batch.refresh_from_db()
        inputs = json.loads(decode_pending_text(batch.pending_batch_items[0]['generation_inputs']))
        self.assertEqual(inputs['candidate_evidence'][0]['id'], self.item.pk)
        messages = self.service.submit_batch.call_args.args[1][0]['messages']
        self.assertIn('Led 5 engineers at Acme.', messages[1]['content'])

    def test_ollama_uses_same_evidence_prompt(self):
        self.service.strip_jd_boilerplate = Mock(return_value={'content': 'Job', 'prompt_tokens': 0, 'completion_tokens': 0, 'cost_usd': 0})
        self.service.extract_keywords = Mock(return_value={'content': '{}', 'prompt_tokens': 0, 'completion_tokens': 0, 'cost_usd': 0})
        job = prepare_tailored_resume_job(self.owner, self.master, self.jd, 'ollama/llama3.1:8b', service=self.service, evidence_ids=[self.item.pk])
        self.assertIn('Led 5 engineers at Acme.', job['messages'][1]['content'])
        self.assertEqual(job['generation_inputs']['provider'], 'ollama')

    @patch('resume.management.commands.batch_generate_resumes.generate_tailored_resume_for_jd')
    def test_sequential_worker_passes_selected_ids(self, generate):
        from resume.management.commands.batch_generate_resumes import Command
        batch = BatchResumeGenerationRequest.objects.create(owner=self.owner, model_id='test/model',
            items=[{'job_description_id': self.jd.pk, 'master_resume_id': self.master.pk, 'evidence_ids': [self.item.pk]}])
        generate.return_value = (Mock(pk=123), None)
        Command()._run_sequential(batch, batch.items, {self.jd.pk: self.jd}, {self.master.pk: self.master},
                                  self.owner, self.service, batch.model_id, Mock(), Mock())
        self.assertEqual(generate.call_args.kwargs['evidence_ids'], [self.item.pk])
        batch.refresh_from_db()
        self.assertTrue(batch.results[0]['ok'])

    def test_generated_evidence_visible_without_automatic_claim_approval(self):
        job = self.prepare(evidence_ids=[self.item.pk])
        resume = TailoredResume.objects.create(owner=self.owner, application=self.app, master_resume=self.master,
            content='Led 5 engineers at Acme.', model_used='test/model', generation_inputs=job['generation_inputs'])
        add_evidence(self.owner, title='Correction', statement='Changed', supersedes_id=self.item.pk)
        response = self.client.get(reverse('claim_review', args=[resume.pk]))
        self.assertContains(response, 'Evidence supplied for the original generation')
        self.assertContains(response, 'Led 5 engineers at Acme.')
        self.assertContains(response, '1 claims unreviewed')
        self.assertFalse(ResumeClaimApproval.objects.exists())
