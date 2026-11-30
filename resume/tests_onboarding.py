import datetime
import io
import tempfile
from unittest.mock import Mock, patch

import requests
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from resume.models import AppSettings, MasterResume, JobDescription, Application, TailoredResume
from resume.services.onboarding import setup_steps, check_provider
from surveillance.models import WorkerHeartbeat
from workers.services.health import record_watchdog_pass, watchdog_health


class OnboardingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('setup-owner')
        self.other = User.objects.create_user('setup-other')
        self.client.force_login(self.user)
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.override.disable)

    @patch('resume.services.onboarding.requests.get')
    def test_setup_get_never_contacts_providers_or_uses_other_accounts_data(self, get):
        MasterResume.objects.create(owner=self.other, name='Private', content='Other source')
        JobDescription.objects.create(owner=self.other, title='Private job', content='Other posting')
        AppSettings.set('default_model', 'ollama/private-model', user=self.other)
        response = self.client.get(reverse('setup_health'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['completed'], 0)
        self.assertNotContains(response, 'private-model')
        self.assertNotContains(response, 'Other source')
        get.assert_not_called()

    def test_checklist_requires_active_nonempty_source_and_current_existing_pdf(self):
        source = MasterResume.objects.create(owner=self.user, name='Draft', content='  \n ')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Requirements')
        app = Application.objects.create(owner=self.user, job_description=jd)
        resume = TailoredResume.objects.create(owner=self.user, application=app, master_resume=source,
                                               content='Draft', model_used='test/model', revision_number=2)
        resume.pdf_file.save('test.pdf', ContentFile(b'%PDF-test'))
        steps = {s['key']: s for s in setup_steps(self.user)[0]}
        self.assertFalse(steps['resume']['done'])
        self.assertTrue(steps['job']['done'])
        self.assertTrue(steps['generate']['done'])
        self.assertFalse(steps['pdf']['done'])
        source.content = 'Reviewed source'
        source.save()
        resume.pdf_revision_number = 2
        resume.save(update_fields=['pdf_revision_number'])
        steps = {s['key']: s for s in setup_steps(self.user)[0]}
        self.assertTrue(steps['resume']['done'])
        self.assertTrue(steps['pdf']['done'])
        resume.pdf_file.storage.delete(resume.pdf_file.name)
        self.assertFalse(setup_steps(self.user)[0][4]['done'])

    @patch('resume.services.onboarding.requests.get')
    def test_missing_model_does_not_issue_network_calls(self, get):
        result = check_provider(self.user)
        self.assertFalse(result['ok'])
        get.assert_not_called()

    @patch('resume.services.onboarding.ollama_models')
    def test_ollama_check_uses_user_configuration_and_exact_model(self, models):
        AppSettings.set('default_model', 'ollama/local:8b', user=self.user)
        AppSettings.set('ollama_base_url', 'http://host.docker.internal:11434', user=self.user)
        models.return_value = [{'id': 'ollama/local:8b'}]
        result = check_provider(self.user)
        self.assertTrue(result['ok'])
        models.assert_called_once_with(self.user)
        models.return_value = []
        result = check_provider(self.user)
        self.assertFalse(result['ok'])
        self.assertIn('not installed', result['message'])

    @patch('resume.services.onboarding.ollama_models', side_effect=RuntimeError('Private server details'))
    def test_ollama_failure_gives_docker_remedy_without_raw_error(self, models):
        AppSettings.set('default_model', 'ollama/local:8b', user=self.user)
        AppSettings.set('ollama_base_url', 'http://localhost:11434', user=self.user)
        response = self.client.post(reverse('setup_health'), {'target': 'primary'})
        self.assertContains(response, 'host.docker.internal')
        self.assertNotContains(response, 'Private server details')

    @patch('resume.services.onboarding.requests.get')
    def test_openrouter_check_verifies_key_and_catalog_without_generation(self, get):
        AppSettings.set('default_model', 'provider/model', user=self.user)
        AppSettings.set('openrouter_api_key', 'private-test-key', user=self.user)
        auth = Mock(status_code=200)
        auth.json.return_value = {'data': {'label': 'Account'}}
        catalog = Mock(status_code=200)
        catalog.json.return_value = {'data': [{'id': 'provider/model'}]}
        get.side_effect = [auth, catalog]
        result = check_provider(self.user)
        self.assertTrue(result['ok'])
        self.assertEqual(get.call_count, 2)
        self.assertTrue(get.call_args_list[0].args[0].endswith('/auth/key'))
        self.assertTrue(get.call_args_list[1].args[0].endswith('/models'))
        self.assertNotIn('private-test-key', str(result))

    @patch('resume.services.onboarding.requests.get')
    def test_rejected_key_and_network_errors_have_safe_actionable_messages(self, get):
        AppSettings.set('default_model', 'provider/model', user=self.user)
        AppSettings.set('openrouter_api_key', 'private-test-key', user=self.user)
        get.return_value = Mock(status_code=401)
        self.assertIn('rejected this API key', check_provider(self.user)['message'])
        get.side_effect = requests.ConnectionError('private-test-key')
        result = check_provider(self.user)
        self.assertFalse(result['ok'])
        self.assertNotIn('private-test-key', str(result))

    @patch('resume.services.onboarding.ollama_models')
    def test_batch_check_uses_override_and_falls_back_to_primary(self, models):
        AppSettings.set('default_model', 'ollama/primary', user=self.user)
        AppSettings.set('batch_model', 'ollama/batch', user=self.user)
        AppSettings.set('ollama_base_url', 'http://localhost:11434', user=self.user)
        models.return_value = [{'id': 'ollama/primary'}, {'id': 'ollama/batch'}]
        self.assertEqual(check_provider(self.user, 'batch')['model'], 'ollama/batch')
        AppSettings.set('batch_model', '', user=self.user)
        self.assertEqual(check_provider(self.user, 'batch')['model'], 'ollama/primary')
        self.assertEqual(self.client.post(reverse('setup_health'), {'target': 'unknown'}).status_code, 400)

    def test_manual_jobs_page_does_not_claim_a_schedule(self):
        response = self.client.get(reverse('surveillance_cron_dashboard'))
        self.assertContains(response, 'Manual Jobs')
        self.assertContains(response, 'does not configure schedules')


class WatchdogHealthTests(TestCase):
    def test_health_distinguishes_unknown_recent_error_and_stale(self):
        self.assertEqual(watchdog_health()['status'], 'unknown')
        record_watchdog_pass(True)
        self.assertEqual(watchdog_health()['status'], 'healthy')
        record_watchdog_pass(False)
        self.assertEqual(watchdog_health()['status'], 'error')
        WorkerHeartbeat.objects.update(seen_at=timezone.now() - datetime.timedelta(seconds=121))
        self.assertEqual(watchdog_health()['status'], 'stale')

    @patch('surveillance.management.commands.recover_workers.close_old_connections')
    def test_one_shot_recovery_does_not_claim_continuous_watchdog_health(self, close):
        call_command('recover_workers', stdout=io.StringIO())
        self.assertFalse(WorkerHeartbeat.objects.exists())

    @patch('surveillance.management.commands.recover_workers.close_old_connections')
    @patch('surveillance.management.commands.recover_workers.time.sleep', side_effect=KeyboardInterrupt)
    def test_watch_loop_records_idle_heartbeat(self, sleep, close):
        with self.assertRaises(KeyboardInterrupt):
            call_command('recover_workers', watch=True, stdout=io.StringIO())
        self.assertEqual(watchdog_health()['status'], 'healthy')

    @patch('surveillance.management.commands.recover_workers.close_old_connections')
    @patch('surveillance.management.commands.recover_workers.time.sleep', side_effect=KeyboardInterrupt)
    @patch('surveillance.management.commands.recover_workers.recover_expired_workers', side_effect=RuntimeError('recovery failed'))
    def test_watch_loop_records_failure_without_healthy_claim(self, recover, sleep, close):
        with self.assertRaises(KeyboardInterrupt):
            call_command('recover_workers', watch=True, stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(watchdog_health()['status'], 'error')


class GuidedOnboardingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('guided')
        self.client.force_login(self.user)

    def test_model_step_is_first_and_only_one_step_is_next(self):
        steps, _ = setup_steps(self.user)
        self.assertEqual(steps[0]['key'], 'model')
        self.assertEqual([s['key'] for s in steps if s['is_next']], ['model'])

    def test_new_account_is_redirected_to_setup_once(self):
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('setup_health'))
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)

    def test_account_with_data_is_not_redirected(self):
        MasterResume.objects.create(owner=self.user, name='Base', content='Experience')
        self.assertEqual(self.client.get(reverse('dashboard')).status_code, 200)

    def test_dismissed_account_is_not_redirected_and_card_hides(self):
        self.client.post(reverse('setup_health'), {'action': 'dismiss'})
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Hide this guide')

    def test_dashboard_card_shows_next_step_then_can_be_restored(self):
        AppSettings.set('onboarding_welcomed', '1', user=self.user)
        self.assertContains(self.client.get(reverse('dashboard')), 'Next: Choose a generation model')
        self.client.post(reverse('setup_health'), {'action': 'dismiss'})
        self.client.post(reverse('setup_health'), {'action': 'restore'})
        self.assertContains(self.client.get(reverse('dashboard')), 'Hide this guide')

    def test_dismissal_is_per_account(self):
        other = User.objects.create_user('guided-other')
        self.client.post(reverse('setup_health'), {'action': 'dismiss'})
        self.assertEqual(AppSettings.get('onboarding_dismissed', '', user=other), '')
