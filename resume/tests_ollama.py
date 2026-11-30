import json
import tempfile
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from resume.forms import SettingsForm
from resume.models import AppSettings, BatchResumeGenerationRequest, Application, JobDescription, MasterResume, APIUsage
from resume.services import ollama
from resume.services.openrouter import OpenRouterService, RESUME_RESPONSE_FORMAT
from resume.services.generation import generate_tailored_resume_for_jd


class OllamaTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('local-user')
        self.other = User.objects.create_user('other-local-user')
        AppSettings.set('ollama_base_url', 'http://localhost:11434', user=self.user)
        self.service = OpenRouterService(self.user)
        self.service.api_key = ''
        self.model = 'ollama/example:8b'

    def response(self, content='Local text', **extra):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.json.return_value = {'message': {'content': content}, 'done': True,
                                      'prompt_eval_count': 12, 'eval_count': 7, **extra}
        return response

    @patch('resume.services.ollama.requests.post')
    def test_structured_generation_uses_native_schema_without_cloud_key(self, post):
        post.return_value = self.response()
        result = self.service.call_messages([{'role': 'user', 'content': 'Source'}], self.model,
                                           response_format=RESUME_RESPONSE_FORMAT, provider={'require_parameters': True})
        self.assertEqual(result['cost_usd'], Decimal('0'))
        self.assertEqual(result['prompt_tokens'], 12)
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'http://localhost:11434/api/chat')
        self.assertEqual(kwargs['json']['model'], 'example:8b')
        self.assertEqual(kwargs['json']['format'], RESUME_RESPONSE_FORMAT['json_schema']['schema'])
        self.assertNotIn('headers', kwargs)
        self.assertNotIn('provider', kwargs['json'])
        self.assertFalse(kwargs['allow_redirects'])

    @patch('resume.services.ollama.requests.get')
    def test_local_listing_works_without_openrouter(self, get):
        get.return_value.json.return_value = {'models': [{'name': 'example:8b'}]}
        models = self.service.get_models()
        self.assertEqual(models[0]['id'], self.model)
        get.assert_called_once_with('http://localhost:11434/api/tags', timeout=(5, 15), allow_redirects=False)

    @patch('resume.services.ollama.requests.get', side_effect=requests.ConnectionError)
    def test_unavailable_local_listing_is_actionable(self, get):
        with self.assertRaisesRegex(RuntimeError, 'Ollama is running'):
            self.service.get_models()

    @patch('resume.services.ollama.requests.post', side_effect=requests.Timeout)
    def test_timeout_has_no_cloud_fallback(self, post):
        with self.assertRaisesRegex(RuntimeError, 'Ollama timed out'):
            self.service.call_messages([], self.model)
        post.assert_called_once()

    @patch('resume.services.ollama.requests.post')
    def test_incomplete_and_empty_responses_are_rejected(self, post):
        for response in [self.response('', done=True), self.response(done=False), self.response(done_reason='length')]:
            post.return_value = response
            with self.assertRaisesRegex(RuntimeError, 'empty or incomplete'):
                self.service.call_messages([], self.model)

    @patch('resume.services.ollama.requests.post')
    def test_local_model_requires_own_endpoint(self, post):
        with self.assertRaisesRegex(ValueError, 'server address'):
            OpenRouterService(self.other).call_messages([], self.model)
        post.assert_not_called()

    @patch('resume.services.ollama.requests.post')
    def test_cloud_ollama_model_is_rejected(self, post):
        with self.assertRaisesRegex(ValueError, 'local Ollama model'):
            self.service.call_messages([], 'ollama/example:cloud')
        post.assert_not_called()

    @patch('resume.services.ollama.requests.post')
    def test_delta_callback_receives_local_response(self, post):
        post.return_value = self.response()
        callback = Mock()
        self.service.call_messages([], self.model, on_delta=callback)
        callback.assert_called_once_with('Local text', 'content')

    def test_settings_validate_server_origin(self):
        for invalid in ['file:///tmp/model', 'http://user:secret@localhost:11434', 'http://localhost:11434/api/chat', 'https://example.com/?token=secret']:
            form = SettingsForm({'ollama_base_url': invalid})
            self.assertFalse(form.is_valid())
            self.assertIn('ollama_base_url', form.errors)
        form = SettingsForm({'ollama_base_url': 'http://localhost:11434/'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['ollama_base_url'], 'http://localhost:11434')

    def test_settings_save_is_user_scoped(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('settings'), {'ollama_base_url': 'http://localhost:11435', 'default_model': self.model})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ollama.get_base_url(self.user), 'http://localhost:11435')
        self.assertEqual(ollama.get_base_url(self.other), '')

    @patch('resume.services.ollama.requests.post')
    def test_end_to_end_resume_preserves_pdf_revision_and_local_provenance(self, post):
        master = MasterResume.objects.create(owner=self.user, name='Source', content='Jane Doe. Backend engineer.')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Python engineer')
        Application.objects.create(owner=self.user, job_description=jd)
        AppSettings.set('utility_model', 'cloud/utility', user=self.user)
        resume_json = json.dumps({'contact': {'name': 'Jane Doe', 'email': None, 'phone': None,
            'location': None, 'links': []}, 'summary': 'Backend engineer.', 'sections': [],
            'assessment': {'fit_level': 'Strong', 'strongest_angle': 'Backend', 'critical_gap': 'None', 'unquantified_bullets': []}})
        post.side_effect = [self.response('Python engineer'), self.response('Python'),
                            self.response(resume_json), self.response('PASS')]
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            resume, error = generate_tailored_resume_for_jd(self.user, master, jd, self.model, service=self.service)
            self.assertIsNone(error)
            self.assertEqual(resume.revisions.count(), 1)
            self.assertTrue(resume.pdf_file.storage.exists(resume.pdf_file.name))
            self.assertEqual(resume.generation_inputs['provider'], 'ollama')
            self.assertEqual(resume.generation_inputs['utility_model'], self.model)
            self.assertEqual(resume.generation_inputs['parameters']['endpoint'], 'http://localhost:11434/api/chat')
            self.assertEqual(resume.qa_model, self.model)
        self.assertEqual(post.call_count, 4)
        for args, kwargs in post.call_args_list:
            self.assertEqual(args[0], 'http://localhost:11434/api/chat')
            self.assertEqual(kwargs['json']['model'], 'example:8b')
        self.assertFalse(APIUsage.objects.filter(owner=self.user).exclude(cost_usd=0).exists())

    @patch('resume.views.launch_batch_resume_generation')
    @patch('resume.services.ollama.requests.get')
    def test_generate_form_queues_selected_local_model(self, get, launch):
        get.return_value.json.return_value = {'models': [{'name': 'example:8b'}]}
        master = MasterResume.objects.create(owner=self.user, name='Source', content='Resume')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Job')
        self.client.force_login(self.user)
        with patch.dict('os.environ', {'OPENROUTER_API_KEY': ''}):
            response = self.client.post(reverse('generate_resume'), {
                'master_resume': master.pk, 'job_description': jd.pk, 'model_id': self.model,
            })
        self.assertEqual(response.status_code, 302)
        request = BatchResumeGenerationRequest.objects.get(owner=self.user)
        self.assertEqual(request.model_id, self.model)
        launch.assert_called_once()

    @patch('resume.services.openrouter.OpenRouterService.get_account_credits', return_value={})
    @patch('resume.services.ollama.requests.get')
    def test_local_models_still_show_when_cloud_listing_fails(self, get, credits):
        AppSettings.set('openrouter_api_key', 'test-only', user=self.user)
        local_response = Mock()
        local_response.json.return_value = {'models': [{'name': 'example:8b'}]}
        get.side_effect = [local_response, requests.ConnectionError('Unavailable')]
        self.client.force_login(self.user)
        response = self.client.get(reverse('settings'))
        self.assertContains(response, self.model)
        self.assertContains(response, 'OpenRouter model listing unavailable')
