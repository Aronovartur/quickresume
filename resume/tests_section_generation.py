import json
import uuid
from decimal import Decimal
from unittest.mock import Mock, patch
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from resume.models import APIUsage, Application, JobDescription, MasterResume, TailoredResume, SectionGenerationRequest, ResumeSectionProposal
from resume.services.evidence import add_evidence
from resume.services.revisions import save_revision
from resume.services.section_generation import create_section_request, run_section_request, finish_section_request
from resume.services.tailoring import decide_section
from surveillance.models import CronJobRun
from workers.services.lifecycle import worker_lease, WorkerInterrupted
from workers.services.runner import launch_section_generation


class SectionGenerationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('section-ai')
        self.other = User.objects.create_user('section-ai-other')
        master = MasterResume.objects.create(owner=self.owner, name='Master', content='Source facts')
        jd = JobDescription.objects.create(owner=self.owner, title='Engineer', content='Job requirements')
        app = Application.objects.create(owner=self.owner, job_description=jd)
        self.resume = TailoredResume.objects.create(owner=self.owner, master_resume=master, application=app,
            content='Jane\n\n## SUMMARY\nOriginal summary\n\n## SKILLS\nPython\n', model_used='test',
            generation_inputs={'master_resume': {'content': 'Captured source'}, 'job_description': {'content': 'Captured job'}})
        self.evidence = add_evidence(self.owner, title='Project', statement='Built a reporting tool')
        self.service = Mock()
        self.service.call_messages.return_value = self.result()
        self.client.force_login(self.owner)

    def result(self, **changes):
        content = {'replacement': '## SUMMARY\nImproved summary\n\n', 'rationale': 'Highlights relevant work, using evidence.', 'questions': ['Is a documented outcome available?']}
        content.update(changes)
        return {'content': json.dumps(content), 'prompt_tokens': 100, 'completion_tokens': 40, 'cost_usd': Decimal('0.01')}

    def create(self, **changes):
        values = {'request_id': uuid.uuid4(), 'version': 1, 'section_index': 1, 'model_id': 'test/model',
                  'instruction': 'Emphasize reporting experience', 'evidence_ids': [self.evidence.pk]}
        values.update(changes)
        return create_section_request(self.owner, self.resume.pk, **values)[0]

    def test_inputs_capture_selected_evidence_and_original_source(self):
        request = self.create()
        prompt = json.loads(request.inputs['messages'][1]['content'])
        self.assertEqual(prompt['source_resume'], 'Captured source')
        self.assertEqual(prompt['job_description'], 'Captured job')
        self.assertNotIn('## SKILLS', prompt['section'])
        self.assertEqual(prompt['evidence'][0]['statement'], self.evidence.statement)
        self.assertEqual(request.inputs['evidence'][0]['source']['kind'], 'self_attested')

    def test_suggestion_creates_only_proposal_and_records_cost_once(self):
        request = self.create()
        proposal = run_section_request(request.pk, self.service)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.revision_number, 1)
        self.assertEqual(proposal.status, 'pending')
        self.assertIn('Clarification questions:', proposal.rationale)
        self.assertNotIn('documented outcome', proposal.replacement)
        self.assertEqual(run_section_request(request.pk, self.service).pk, proposal.pk)
        self.service.call_messages.assert_called_once()
        self.assertEqual(APIUsage.objects.filter(purpose='section_generation').count(), 1)
        self.assertEqual(ResumeSectionProposal.objects.count(), 1)
        decide_section(self.owner, self.resume.pk, proposal.pk, version=1, action='accept')
        self.resume.refresh_from_db()
        self.assertTrue(self.resume.content.endswith('## SKILLS\nPython\n'))

    def test_invalid_model_foreign_evidence_stale_and_empty_section_rejected(self):
        foreign = add_evidence(self.other, title='Secret', statement='Private')
        for kwargs in ({'model_id': 'anthropic/test:batch'}, {'model_id': ''}, {'evidence_ids': [foreign.pk]},
                       {'version': 2}, {'section_index': 99}, {'instruction': ''}):
            with self.assertRaises(ValidationError):
                self.create(**kwargs)
        self.assertFalse(SectionGenerationRequest.objects.exists())

    def test_ollama_model_supported(self):
        request = self.create(model_id='ollama/llama3.1:8b')
        run_section_request(request.pk, self.service)
        self.assertEqual(self.service.call_messages.call_args.args[1], 'ollama/llama3.1:8b')
        self.assertEqual(self.service.call_messages.call_args.kwargs['response_format']['json_schema']['name'], 'section_suggestion')

    def test_duplicate_form_identity_does_not_make_second_request(self):
        request = self.create()
        again = self.create(request_id=request.pk)
        self.assertEqual(again.pk, request.pk)
        self.assertEqual(SectionGenerationRequest.objects.count(), 1)

    def test_uncertain_provider_failure_never_automatically_retries(self):
        request = self.create()
        self.service.call_messages.side_effect = TimeoutError('Timed out')
        with self.assertRaises(TimeoutError):
            run_section_request(request.pk, self.service)
        with self.assertRaises(ValidationError):
            run_section_request(request.pk, self.service)
        self.service.call_messages.assert_called_once()
        self.assertFalse(APIUsage.objects.exists())

    def test_invalid_response_is_saved_with_usage_but_no_proposal(self):
        for result in (self.result(replacement='## OTHER\nWrong section'), self.result(replacement='## SUMMARY\nText\n## SKILLS\nOther'),
                       self.result(replacement=''), self.result(questions='not an array'), self.result(replacement='## SUMMARY\nOriginal summary\n\n')):
            request = self.create()
            self.service.call_messages.return_value = result
            with self.assertRaises(ValidationError):
                run_section_request(request.pk, self.service)
            request.refresh_from_db()
            self.assertIsNotNone(request.response_saved_at)
            self.assertIsNone(request.proposal_id)
        self.assertEqual(APIUsage.objects.count(), 5)

    def test_saved_response_recovers_after_finalizer_interruption_without_model_call(self):
        request = self.create()
        with patch('resume.services.section_generation.finish_section_request', side_effect=RuntimeError('Interrupted')):
            with self.assertRaises(RuntimeError):
                run_section_request(request.pk, self.service)
        proposal = finish_section_request(request.pk, owner=self.owner)
        self.assertEqual(finish_section_request(request.pk, owner=self.owner).pk, proposal.pk)
        self.service.call_messages.assert_called_once()
        self.assertEqual(APIUsage.objects.count(), 1)

    def test_late_response_saved_after_stop_but_not_published(self):
        request = self.create()
        worker = CronJobRun.objects.create(command_name='generate_section_suggestion', triggered_by=self.owner)
        request.worker = worker
        request.save()
        def stopped_response(*args, **kwargs):
            CronJobRun.objects.filter(pk=worker.pk).update(status='stopped')
            return self.result()
        self.service.call_messages.side_effect = stopped_response
        with worker_lease(worker.pk, worker.command_name):
            with self.assertRaises(WorkerInterrupted):
                run_section_request(request.pk, self.service)
        request.refresh_from_db()
        self.assertIsNotNone(request.response_saved_at)
        self.assertFalse(ResumeSectionProposal.objects.exists())
        self.assertIsNotNone(finish_section_request(request.pk, owner=self.owner))

    def test_recovery_blocks_running_worker_and_foreign_owner(self):
        request = self.create()
        run_section_request(request.pk, self.service)
        worker = CronJobRun.objects.create(command_name='generate_section_suggestion', triggered_by=self.owner)
        request.worker = worker
        request.save()
        for owner in (self.owner, self.other):
            with self.assertRaises(ValidationError):
                finish_section_request(request.pk, owner=owner)

    def test_draft_edited_in_flight_leaves_stale_proposal(self):
        request = self.create()
        save_revision(self.resume, content='Newer draft', notes='', expected_version=1)
        proposal = run_section_request(request.pk, self.service)
        with self.assertRaises(ValidationError):
            decide_section(self.owner, self.resume.pk, proposal.pk, version=2, action='accept')
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Newer draft')

    @patch('workers.services.runner._spawn_subprocess')
    def test_launcher_is_idempotent_and_runs_after_commit(self, spawn):
        request = self.create()
        with self.captureOnCommitCallbacks(execute=True):
            first = launch_section_generation(request, self.owner)
            second = launch_section_generation(request, self.owner)
            spawn.assert_not_called()
        self.assertEqual(first.pk, second.pk)
        spawn.assert_called_once()

    @patch('workers.services.runner.launch_section_generation')
    def test_form_enqueues_and_recovery_is_owner_scoped(self, launch):
        url = reverse('tailoring_editor', args=[self.resume.pk])
        token = uuid.uuid4()
        data = {'action': 'generate', 'request_id': token, 'version': 1, 'section_index': 1,
                'model_id': 'ollama/llama3.1:8b', 'instruction': 'Improve clarity', 'evidence': [self.evidence.pk]}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(SectionGenerationRequest.objects.count(), 1)
        self.assertContains(self.client.get(url), 'Recent AI requests')
        recover = reverse('recover_section_suggestion', args=[self.resume.pk, token])
        self.assertEqual(self.client.get(recover).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(recover).status_code, 404)

    def test_command_checks_owner_and_records_error(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError
        request = self.create()
        worker = CronJobRun.objects.create(command_name='generate_section_suggestion', triggered_by=self.owner)
        request.worker = worker
        request.save()
        with patch('resume.management.commands.generate_section_suggestion.run_section_request', side_effect=RuntimeError('Provider failed')):
            with self.assertRaises(CommandError):
                call_command('generate_section_suggestion', job_run_id=worker.pk)
        request.refresh_from_db()
        self.assertEqual(request.error, 'Provider failed')
