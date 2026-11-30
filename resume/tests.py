import csv
import io
import json
import os
import tempfile
import zipfile
from unittest.mock import Mock, patch

from django.contrib.auth.models import AnonymousUser, User
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from surveillance.models import CronJobRun

from resume.models import (
    APIUsage, AppSettings, Application, ApplicationLogEntry, BatchResumeGenerationRequest,
    DataExportRequest, FitAssessment, GmailConnection, JobDescription, MasterResume,
    PromptAnalysisReport, PromptTemplate, TailoredResume,
)
from resume.services.docx_parser import guess_resume_name
from resume.services.openrouter import (
    BULLET_BUDGET, BULLET_BUDGET_WITH_PROJECTS, BULLETS_PER_PAGE, GOVERNMENT_BULLET_BUDGET,
    OPENROUTER_RESPONSE_TIMEOUT, OPENROUTER_UTILITY_TIMEOUT, RESUME_PAGE_LIMIT, SYSTEM_PROMPT,
    OpenRouterService,
)
from resume.services.pdf_generator import generate_ats_resume_pdf, generate_cover_letter_pdf
from resume.services.pdf_parser import guess_resume_name_from_pdf
from resume.services.text_normalize import normalize_punctuation
from resume.services.resume_render import render_cover_letter_html, render_resume_html
from resume.services.token_utils import (
    compress_resume, compress_text, diff_against_master, token_estimate,
)
from resume.services.generation import run_pdf_qa as _run_pdf_qa
from resume.services.stream_log import StreamWriter, read_stream, stream_path

# A minimal instance of TAILORED_RESUME_JSON_SCHEMA (resume/services/resume_json.py),
# for tests that mock a primary-model response and just need it to parse -
# split_resume_assessment() now expects JSON, not the old plain-text convention.
MINIMAL_RESUME_JSON = json.dumps({
    'contact': {'name': 'Jane Doe', 'email': 'jane@example.com', 'phone': None,
                'location': None, 'links': []},
    'summary': 'Backend engineer.',
    'sections': [],
    'assessment': {'fit_level': 'Strong', 'strongest_angle': 'x', 'critical_gap': 'None identified',
                   'unquantified_bullets': []},
})


class AuthenticationTests(TestCase):
    # LOCAL_MODE is pinned off rather than inherited: it's a deliberate
    # login bypass that a developer's own .env may well have on, and this
    # test is specifically about the deployed, gated behaviour.
    @override_settings(LOCAL_MODE=False)
    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, f"{reverse('login')}?next=/", fetch_redirect_response=False)

    @override_settings(LOCAL_MODE=True)
    def test_local_mode_auto_authenticates_instead_of_redirecting(self):
        # The auto-created local user is brand new, so it is welcomed on /setup/
        # rather than bounced to the login page.
        response = self.client.get(reverse('dashboard'))
        self.assertRedirects(response, reverse('setup_health'))

    def test_signup_url_is_gone(self):
        # Authenticate so the login middleware does not mask URL resolution.
        self.client.force_login(User.objects.create_user(username='signup-route-check'))
        response = self.client.get('/accounts/signup/')
        self.assertEqual(response.status_code, 404)


class RateLimitTests(TestCase):
    # django-ratelimit's cache-based counters live in the process cache, not
    # the DB — clear it so counts from other tests in this process (or an
    # earlier run of this test) don't leak in.
    def setUp(self):
        cache.clear()

    def test_login_is_rate_limited_per_ip(self):
        for _ in range(10):
            self.client.post(reverse('login'), {'username': 'nouser', 'password': 'wrong'})
        response = self.client.post(reverse('login'), {'username': 'nouser', 'password': 'wrong'})
        self.assertEqual(response.status_code, 403)

    def test_job_description_push_is_rate_limited_per_ip(self):
        for _ in range(30):
            self.client.post(
                reverse('job_description_push'), data='{}', content_type='application/json',
                HTTP_X_API_KEY='not-a-real-token',
            )
        response = self.client.post(
            reverse('job_description_push'), data='{}', content_type='application/json',
            HTTP_X_API_KEY='not-a-real-token',
        )
        self.assertEqual(response.status_code, 403)


class UserDataIsolationTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='password-for-alice')
        self.bob = User.objects.create_user(username='bob', password='password-for-bob')
        self.alice_master = MasterResume.objects.create(
            owner=self.alice, name='Alice Private Master', content='Private resume content',
        )
        self.alice_jd = JobDescription.objects.create(
            owner=self.alice, title='Alice Private Job', content='Private job content',
        )
        self.alice_application = Application.objects.create(
            job_description=self.alice_jd, owner=self.alice,
        )
        self.alice_resume = TailoredResume.objects.create(
            owner=self.alice, master_resume=self.alice_master,
            application=self.alice_application, content='Private generated resume',
            model_used='test/model',
        )
        self.alice_log_entry = ApplicationLogEntry.objects.create(
            application=self.alice_application, content='Private log entry',
        )
        self.client.force_login(self.bob)

    def test_private_lists_exclude_other_users_records(self):
        for url_name, private_text in (
            ('master_resume_list', self.alice_master.name),
            ('job_description_list', self.alice_jd.title),
            ('tailored_resume_list', self.alice_resume.content),
        ):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, private_text)

    def test_other_users_private_detail_and_mutation_routes_are_not_found(self):
        protected_urls = (
            reverse('master_resume_edit', args=[self.alice_master.pk]),
            reverse('job_description_edit', args=[self.alice_jd.pk]),
            reverse('tailored_resume_detail', args=[self.alice_resume.pk]),
            reverse('tailored_resume_edit', args=[self.alice_resume.pk]),
            reverse('download_pdf', args=[self.alice_resume.pk]),
            reverse('application_detail', args=[self.alice_application.pk]),
        )
        for url in protected_urls:
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_other_users_application_cannot_be_moved(self):
        original_stage = self.alice_application.stage
        response = self.client.post(
            reverse('application_move_stage', args=[self.alice_application.pk]),
            {'stage': 'applied'},
        )
        self.assertEqual(response.status_code, 404)
        self.alice_application.refresh_from_db()
        self.assertEqual(self.alice_application.stage, original_stage)

    def test_other_users_application_log_entry_cannot_be_added_or_deleted(self):
        add_response = self.client.post(
            reverse('application_log_add', args=[self.alice_application.pk]),
            {'content': 'Injected by bob'},
        )
        self.assertEqual(add_response.status_code, 404)
        self.assertFalse(
            ApplicationLogEntry.objects.filter(content='Injected by bob').exists()
        )

        delete_response = self.client.post(
            reverse('application_log_delete', args=[self.alice_log_entry.pk]),
        )
        self.assertEqual(delete_response.status_code, 404)
        self.assertTrue(ApplicationLogEntry.objects.filter(pk=self.alice_log_entry.pk).exists())

    def test_app_settings_are_scoped_by_user(self):
        AppSettings.set('openrouter_api_key', 'alice-secret', user=self.alice)
        AppSettings.set('openrouter_api_key', 'bob-secret', user=self.bob)

        self.assertEqual(
            AppSettings.get('openrouter_api_key', user=self.alice), 'alice-secret',
        )
        self.assertEqual(
            AppSettings.get('openrouter_api_key', user=self.bob), 'bob-secret',
        )

    def test_settings_page_does_not_show_other_users_key_or_usage(self):
        AppSettings.set('openrouter_api_key', 'alice-secret', user=self.alice)
        APIUsage.objects.create(owner=self.alice, model='alice/private-model', purpose='test')
        APIUsage.objects.create(owner=self.bob, model='bob/private-model', purpose='test')

        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            response = self.client.get(reverse('settings'))

        self.assertNotContains(response, 'alice-secret')
        self.assertNotContains(response, 'alice/private-model')
        self.assertContains(response, 'bob/private-model')


class OpenRouterServiceApiKeyIsolationTests(TestCase):
    """Every OpenRouterService caller is billed to one specific key: the
    given user's own AppSettings-stored key, or an explicit api_key passed
    in by a caller with no per-user context at all (the model_gym eval
    harness — see model_gym/services/runners.py and judge.py). There is no
    implicit fallback to the shared OPENROUTER_API_KEY env var anywhere in
    this class: silently substituting it for any account that simply hasn't
    configured its own key yet would charge the env key's owner for that
    account's usage.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='dave', password='password-for-dave')

    def test_user_without_own_key_does_not_fall_back_to_shared_env_key(self):
        from resume.services.openrouter import OpenRouterService
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'shared-owner-key'}):
            service = OpenRouterService(self.user)
        self.assertEqual(service.api_key, '')

    def test_user_with_own_key_uses_it_over_the_shared_env_key(self):
        from resume.services.openrouter import OpenRouterService
        AppSettings.set('openrouter_api_key', 'daves-own-key', user=self.user)
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'shared-owner-key'}):
            service = OpenRouterService(self.user)
        self.assertEqual(service.api_key, 'daves-own-key')

    def test_no_user_context_does_not_implicitly_use_the_shared_env_key_either(self):
        from resume.services.openrouter import OpenRouterService
        with patch.dict(os.environ, {'OPENROUTER_API_KEY': 'shared-owner-key'}):
            service = OpenRouterService(user=None)
        self.assertEqual(service.api_key, '')

    def test_explicit_api_key_is_used_as_is_regardless_of_user(self):
        # This is how a genuinely user-less caller (model_gym) opts in to the
        # operator's own key: by reading it itself and passing it explicitly
        # — never by this class inferring that intent from user=None.
        from resume.services.openrouter import OpenRouterService
        AppSettings.set('openrouter_api_key', 'daves-own-key', user=self.user)
        service = OpenRouterService(user=None, api_key='explicit-harness-key')
        self.assertEqual(service.api_key, 'explicit-harness-key')


class JobDescriptionCleanMarkupViewTests(TestCase):
    """The JD editor's "Clean Up Markup" button - runs the same
    surveillance.services.html_text cleanup the ATS scrapers use, but on
    demand for whatever text is currently in the textarea. No LLM involved.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='carol', password='password-for-carol')
        self.client.force_login(self.user)

    def test_strips_html_and_normalizes_whitespace(self):
        response = self.client.post(
            reverse('job_description_clean_markup'),
            {'content': '<div>Requirements</div><ul><li>3-5+  years</li></ul>'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['content'],
            'Requirements\n\n- 3-5+ years',
        )

    def test_blank_content_returns_blank(self):
        response = self.client.post(reverse('job_description_clean_markup'), {'content': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['content'], '')

    def test_requires_post(self):
        response = self.client.get(reverse('job_description_clean_markup'))
        self.assertEqual(response.status_code, 405)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.post(reverse('job_description_clean_markup'), {'content': '<p>x</p>'})
        self.assertEqual(response.status_code, 302)


class SelfServicePasswordChangeTests(TestCase):
    """Covers the settings page's "Change Password" card — the only
    self-service way for a non-admin user to change their own password
    (previously only a superuser could do this, via Django admin)."""

    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='old-password-123')
        self.client.force_login(self.user)

    def _post(self, **overrides):
        data = {
            'form_type': 'password',
            'old_password': 'old-password-123',
            'new_password1': 'a-much-better-password-99',
            'new_password2': 'a-much-better-password-99',
        }
        data.update(overrides)
        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            return self.client.post(reverse('settings'), data)

    def test_correct_current_password_and_matching_new_password_succeeds(self):
        response = self._post()
        self.assertRedirects(response, reverse('settings'))

        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('a-much-better-password-99'))

    def test_changing_password_does_not_log_the_session_out(self):
        # update_session_auth_hash must run, or changing your own password
        # would immediately invalidate the session that just changed it.
        self._post()
        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            response = self.client.get(reverse('settings'))
        self.assertEqual(response.status_code, 200)

    def test_wrong_current_password_is_rejected(self):
        response = self._post(old_password='not-the-real-password')

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('old-password-123'))
        self.assertFalse(self.user.check_password('a-much-better-password-99'))

    def test_mismatched_confirmation_is_rejected(self):
        response = self._post(new_password2='a-different-password-99')

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('old-password-123'))

    def test_common_password_is_rejected_by_validators(self):
        response = self._post(new_password1='password', new_password2='password')

        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('old-password-123'))

    def test_card_is_hidden_for_a_user_with_no_usable_password(self):
        # The LOCAL_MODE auto-login user has set_unusable_password() —
        # "change password" is meaningless for an account nobody logs into.
        self.user.set_unusable_password()
        self.user.save()
        # Updating the password hash invalidates the earlier test session.
        self.client.force_login(self.user)

        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            response = self.client.get(reverse('settings'))

        self.assertNotContains(response, 'Change Password')


class ApplicationRejectionTriggersAnalysisTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, master_resume=self.master_resume, stage='applied',
        )
        self.client.force_login(self.user)

    @patch('resume.services.applications.queue_post_mortem_for_application')
    @patch('resume.services.applications.queue_analysis_for_application')
    def test_moving_to_rejected_queues_analysis_and_post_mortem(self, mock_queue, mock_post_mortem):
        response = self.client.post(
            reverse('application_move_stage', args=[self.application.pk]), {'stage': 'rejected'},
        )
        self.assertEqual(response.status_code, 200)
        mock_queue.assert_called_once_with(self.application, wake_worker=False)
        mock_post_mortem.assert_called_once_with(self.application, wake_worker=False)

    @patch('resume.services.applications.queue_post_mortem_for_application')
    @patch('resume.services.applications.queue_analysis_for_application')
    def test_moving_to_a_different_stage_does_not_queue_analysis(self, mock_queue, mock_post_mortem):
        response = self.client.post(
            reverse('application_move_stage', args=[self.application.pk]), {'stage': 'interview'},
        )
        self.assertEqual(response.status_code, 200)
        mock_queue.assert_not_called()
        mock_post_mortem.assert_not_called()

    @patch('resume.services.applications.queue_post_mortem_for_application')
    @patch('resume.services.applications.queue_analysis_for_application')
    def test_reposting_the_same_stage_does_not_requeue_analysis(self, mock_queue, mock_post_mortem):
        self.application.stage = 'rejected'
        self.application.save(update_fields=['stage'])
        response = self.client.post(
            reverse('application_move_stage', args=[self.application.pk]), {'stage': 'rejected'},
        )
        self.assertEqual(response.status_code, 200)
        mock_queue.assert_not_called()
        mock_post_mortem.assert_not_called()


class DownloadPdfPreservesApplicationStageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.client.force_login(self.user)

    def _make_resume(self, application, media_root):
        pdf_dir = os.path.join(media_root, 'resumes')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, f'resume_{application.pk}.pdf')
        with open(pdf_path, 'wb') as fh:
            fh.write(b'%PDF-1.4 test')
        return TailoredResume.objects.create(
            owner=self.user, application=application, content='Resume content',
            model_used='test/model', pdf_file=f'resumes/resume_{application.pk}.pdf',
        )

    def test_downloading_from_resume_ready_does_not_mark_applied(self):
        application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='resume_ready',
        )
        # ignore_cleanup_errors: Django's test client wraps the served file
        # object, so closing the response doesn't release the handle we opened
        # in _make_resume in time for Windows to let the temp dir be removed.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                resume = self._make_resume(application, media_root)
                response = self.client.get(reverse('download_pdf', args=[resume.pk]))
                self.assertEqual(response.status_code, 200)
        application.refresh_from_db()
        self.assertEqual(application.stage, 'resume_ready')
        self.assertFalse(application.events.exists())
        self.assertFalse(application.submissions.exists())

    def test_downloading_from_a_later_stage_does_not_move_it_backwards(self):
        application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='interview',
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                resume = self._make_resume(application, media_root)
                response = self.client.get(reverse('download_pdf', args=[resume.pk]))
                self.assertEqual(response.status_code, 200)
        application.refresh_from_db()
        self.assertEqual(application.stage, 'interview')

    def test_repeated_downloads_do_not_change_stage_timestamp(self):
        application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='resume_ready',
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                resume = self._make_resume(application, media_root)
                self.client.get(reverse('download_pdf', args=[resume.pk]))
                application.refresh_from_db()
                first_changed_at = application.stage_changed_at

                self.client.get(reverse('download_pdf', args=[resume.pk]))
                application.refresh_from_db()
        self.assertEqual(application.stage, 'resume_ready')
        self.assertEqual(application.stage_changed_at, first_changed_at)


class GenerationServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='Master', content='Master resume content',
        )
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        self.application = Application.objects.create(job_description=self.jd, owner=self.user)

    def test_generation_persists_the_exact_resolved_system_prompt(self):
        from resume.services.generation import generate_tailored_resume_for_jd

        fake_service = Mock()
        fake_service.build_tailored_resume_messages.return_value = ([], 'Resolved prompt: model-specific template + rules.')
        fake_service.split_resume_assessment.return_value = ('Tailored content', '')
        fake_service.call_messages.return_value = {
            'content': 'Tailored content',
            'assessment': '',
            'prompt_tokens': 5,
            'completion_tokens': 5,
            'cost_usd': 0.0001,
            'system_prompt': 'Resolved prompt: model-specific template + rules.',
        }

        with patch('resume.services.generation.generate_ats_resume_pdf'):
            tailored, _ = generate_tailored_resume_for_jd(
                self.user, self.master, self.jd, 'test/model', service=fake_service,
            )

        self.assertEqual(tailored.system_prompt, 'Resolved prompt: model-specific template + rules.')

    def _generate(self, master_resume):
        fake_service = Mock()
        fake_service.build_tailored_resume_messages.return_value = ([], 'Resolved prompt.')
        fake_service.split_resume_assessment.return_value = ('Tailored content', '')
        fake_service.call_messages.return_value = {
            'content': 'Tailored content', 'assessment': '',
            'prompt_tokens': 5, 'completion_tokens': 5, 'cost_usd': 0.0001,
            'system_prompt': 'Resolved prompt.',
        }
        from resume.services.generation import generate_tailored_resume_for_jd
        with patch('resume.services.generation.generate_ats_resume_pdf'):
            return generate_tailored_resume_for_jd(
                self.user, master_resume, self.jd, 'test/model', service=fake_service,
            )

    def test_generation_assigns_its_master_resume_to_the_application(self):
        self.assertIsNone(self.application.master_resume_id)
        self._generate(self.master)
        self.application.refresh_from_db()
        self.assertEqual(self.application.master_resume_id, self.master.pk)
        event = self.application.events.get(source='generation')
        self.assertEqual((event.from_stage, event.to_stage), ('saved', 'resume_ready'))

    def test_generation_with_a_different_master_resume_reassigns_the_application(self):
        other_master = MasterResume.objects.create(
            owner=self.user, name='Other Master', content='Other resume content',
        )
        self.application.master_resume = self.master
        self.application.save(update_fields=['master_resume'])

        self._generate(other_master)

        self.application.refresh_from_db()
        self.assertEqual(self.application.master_resume_id, other_master.pk)


class FitAssessmentTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='Master', content='Master resume content', is_default=True,
        )
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        AppSettings.set('utility_model', 'cheap/model', user=self.user)
        AppSettings.set('fit_assessment_enabled', '1', user=self.user)

    def _run(self, reply):
        from resume.services.generation import run_fit_assessment

        fake_service = Mock()
        fake_service.assess_fit_level.return_value = {
            'content': reply, 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.0001,
        }
        with patch('resume.services.generation.OpenRouterService', return_value=fake_service):
            return run_fit_assessment(self.jd)

    def test_parses_fit_level_and_critical_gap_into_a_stored_assessment(self):
        assessment = self._run(
            'FIT LEVEL: Strong\nCRITICAL GAP: No cloud experience for this AWS-heavy role.'
        )
        self.assertEqual(assessment.fit_level, 'strong')
        self.assertEqual(assessment.critical_gap, 'No cloud experience for this AWS-heavy role.')
        self.assertEqual(assessment.master_resume_id, self.master.pk)
        self.assertTrue(assessment.has_critical_gap)
        self.assertTrue(APIUsage.objects.filter(owner=self.user, purpose='fit_assessment').exists())

    def test_none_identified_gap_is_not_treated_as_a_critical_gap(self):
        assessment = self._run('FIT LEVEL: Strong\nCRITICAL GAP: None identified.')
        self.assertFalse(assessment.has_critical_gap)

    def test_second_run_updates_the_same_assessment_instead_of_duplicating(self):
        self._run('FIT LEVEL: Weak\nCRITICAL GAP: Missing required certification.')
        second = self._run('FIT LEVEL: Strong\nCRITICAL GAP: None identified.')
        self.assertEqual(FitAssessment.objects.filter(job_description=self.jd).count(), 1)
        self.assertEqual(second.fit_level, 'strong')

    def test_returns_none_when_the_feature_is_off(self):
        AppSettings.set('fit_assessment_enabled', '', user=self.user)
        from resume.services.generation import run_fit_assessment
        self.assertIsNone(run_fit_assessment(self.jd))
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd).exists())

    def test_is_off_by_default_for_a_user_who_never_touched_the_setting(self):
        AppSettings.objects.filter(owner=self.user, key='fit_assessment_enabled').delete()
        from resume.services.generation import run_fit_assessment
        self.assertIsNone(run_fit_assessment(self.jd))

    def test_force_bypasses_the_settings_opt_in_but_not_the_other_prerequisites(self):
        AppSettings.objects.filter(owner=self.user, key='fit_assessment_enabled').delete()
        from resume.services.generation import run_fit_assessment

        fake_service = Mock()
        fake_service.assess_fit_level.return_value = {
            'content': 'FIT LEVEL: Moderate\nCRITICAL GAP: None identified.',
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.0001,
        }
        with patch('resume.services.generation.OpenRouterService', return_value=fake_service):
            assessment = run_fit_assessment(self.jd, force=True)
        self.assertEqual(assessment.fit_level, 'moderate')

        self.master.is_default = False
        self.master.save(update_fields=['is_default'])
        with patch('resume.services.generation.OpenRouterService', return_value=fake_service):
            self.assertIsNone(run_fit_assessment(self.jd, force=True))

    def test_returns_none_without_a_default_master_resume(self):
        self.master.is_default = False
        self.master.save(update_fields=['is_default'])
        from resume.services.generation import run_fit_assessment
        self.assertIsNone(run_fit_assessment(self.jd))
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd).exists())

    def test_returns_none_without_a_configured_utility_model(self):
        AppSettings.set('utility_model', '', user=self.user)
        from resume.services.generation import run_fit_assessment
        self.assertIsNone(run_fit_assessment(self.jd))
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd).exists())


class BackfillFitAssessmentCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='Master', content='Master resume content', is_default=True,
        )
        AppSettings.set('utility_model', 'cheap/model', user=self.user)
        # Deliberately left off: the backfill command is an explicit action
        # and runs regardless of this on-add opt-in (see
        # test_runs_regardless_of_the_settings_opt_in below).

        self.saved_jd = JobDescription.objects.create(owner=self.user, title='Saved role', content='JD text')
        Application.objects.create(job_description=self.saved_jd, owner=self.user, stage='saved')

        self.applied_jd = JobDescription.objects.create(owner=self.user, title='Applied role', content='JD text')
        Application.objects.create(job_description=self.applied_jd, owner=self.user, stage='applied')

        fake_service = Mock()
        fake_service.assess_fit_level.return_value = {
            'content': 'FIT LEVEL: Strong\nCRITICAL GAP: None identified.',
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.0001,
        }
        self._patcher = patch('resume.services.generation.OpenRouterService', return_value=fake_service)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_only_backfills_the_saved_stage_by_default(self):
        call_command('backfill_fit_assessment')
        self.assertTrue(FitAssessment.objects.filter(job_description=self.saved_jd).exists())
        self.assertFalse(FitAssessment.objects.filter(job_description=self.applied_jd).exists())

    def test_stage_argument_can_widen_the_scope(self):
        call_command('backfill_fit_assessment', stage='')
        self.assertTrue(FitAssessment.objects.filter(job_description=self.saved_jd).exists())
        self.assertTrue(FitAssessment.objects.filter(job_description=self.applied_jd).exists())

    def test_dry_run_creates_nothing(self):
        call_command('backfill_fit_assessment', dry_run=True)
        self.assertFalse(FitAssessment.objects.filter(job_description=self.saved_jd).exists())

    def test_already_assessed_job_descriptions_are_skipped(self):
        FitAssessment.objects.create(job_description=self.saved_jd, master_resume=self.master, fit_level='weak')
        call_command('backfill_fit_assessment')
        self.saved_jd.fit_assessment.refresh_from_db()
        self.assertEqual(self.saved_jd.fit_assessment.fit_level, 'weak')

    def test_runs_regardless_of_the_settings_opt_in(self):
        # utility_model is set but fit_assessment_enabled never was (see setUp) -
        # the backfill is an explicit action and isn't gated by that toggle.
        call_command('backfill_fit_assessment')
        self.assertTrue(FitAssessment.objects.filter(job_description=self.saved_jd).exists())


class FitAssessmentBackfillViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='Master', content='Master resume content', is_default=True,
        )
        AppSettings.set('utility_model', 'cheap/model', user=self.user)
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        Application.objects.create(job_description=self.jd, owner=self.user, stage='saved')

        self.other_user = User.objects.create_user(username='bob', password='password-for-bob')
        MasterResume.objects.create(
            owner=self.other_user, name='Other Master', content='Other content', is_default=True,
        )
        AppSettings.set('utility_model', 'cheap/model', user=self.other_user)
        self.other_jd = JobDescription.objects.create(owner=self.other_user, title='Other role', content='JD text')
        Application.objects.create(job_description=self.other_jd, owner=self.other_user, stage='saved')

        fake_service = Mock()
        fake_service.assess_fit_level.return_value = {
            'content': 'FIT LEVEL: Strong\nCRITICAL GAP: None identified.',
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.0001,
        }
        self._patcher = patch('resume.services.generation.OpenRouterService', return_value=fake_service)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

        self.client.force_login(self.user)

    def test_backfills_only_the_logged_in_users_job_descriptions(self):
        response = self.client.post(reverse('fit_assessment_backfill'))
        self.assertRedirects(response, reverse('settings'))
        self.assertTrue(FitAssessment.objects.filter(job_description=self.jd).exists())
        self.assertFalse(FitAssessment.objects.filter(job_description=self.other_jd).exists())

    def test_get_is_not_allowed(self):
        response = self.client.get(reverse('fit_assessment_backfill'))
        self.assertEqual(response.status_code, 405)

    def test_reports_success_message(self):
        response = self.client.post(reverse('fit_assessment_backfill'), follow=True)
        self.assertContains(response, 'Assessed 1 job description')

    def test_reports_when_there_is_nothing_left_to_backfill(self):
        self.client.post(reverse('fit_assessment_backfill'))
        response = self.client.post(reverse('fit_assessment_backfill'), follow=True)
        self.assertContains(response, 'Nothing to backfill')

    def test_reports_when_no_default_master_resume_is_set(self):
        self.master.is_default = False
        self.master.save(update_fields=['is_default'])
        response = self.client.post(reverse('fit_assessment_backfill'), follow=True)
        self.assertContains(response, 'set a default master resume first')
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd).exists())

    def test_anonymous_request_never_reaches_the_view(self):
        from django.test import Client
        anonymous_client = Client()
        response = anonymous_client.post(reverse('fit_assessment_backfill'))
        self.assertNotEqual(response.status_code, 200)
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd).exists())
        self.assertFalse(FitAssessment.objects.filter(job_description=self.other_jd).exists())


class BackfillFitAssessmentsForUserTests(TestCase):
    """Unit-level coverage of the ownership controls themselves, independent
    of the HTTP layer covered by FitAssessmentBackfillViewTests."""

    def setUp(self):
        self.user_a = User.objects.create_user(username='alice', password='password-for-alice')
        self.master_a = MasterResume.objects.create(
            owner=self.user_a, name='Master A', content='A content', is_default=True,
        )
        self.jd_a = JobDescription.objects.create(owner=self.user_a, title='Role A', content='JD text')
        Application.objects.create(job_description=self.jd_a, owner=self.user_a, stage='saved')

        self.user_b = User.objects.create_user(username='bob', password='password-for-bob')
        self.master_b = MasterResume.objects.create(
            owner=self.user_b, name='Master B', content='B content', is_default=True,
        )
        self.jd_b = JobDescription.objects.create(owner=self.user_b, title='Role B', content='JD text')
        Application.objects.create(job_description=self.jd_b, owner=self.user_b, stage='saved')

        AppSettings.set('utility_model', 'cheap/model', user=self.user_a)
        AppSettings.set('utility_model', 'cheap/model', user=self.user_b)

        fake_service = Mock()
        fake_service.assess_fit_level.return_value = {
            'content': 'FIT LEVEL: Strong\nCRITICAL GAP: None identified.',
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.0001,
        }
        self._patcher = patch('resume.services.generation.OpenRouterService', return_value=fake_service)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_only_assesses_the_given_users_job_descriptions(self):
        from resume.services.generation import backfill_fit_assessments_for_user

        result = backfill_fit_assessments_for_user(self.user_a)
        self.assertEqual(result['assessed'], 1)
        self.assertTrue(FitAssessment.objects.filter(job_description=self.jd_a).exists())
        self.assertFalse(FitAssessment.objects.filter(job_description=self.jd_b).exists())

    def test_raises_for_none(self):
        from resume.services.generation import backfill_fit_assessments_for_user
        with self.assertRaises(PermissionDenied):
            backfill_fit_assessments_for_user(None)

    def test_raises_for_an_anonymous_user(self):
        from resume.services.generation import backfill_fit_assessments_for_user
        with self.assertRaises(PermissionDenied):
            backfill_fit_assessments_for_user(AnonymousUser())

    def test_raises_for_an_unsaved_user(self):
        from resume.services.generation import backfill_fit_assessments_for_user
        with self.assertRaises(PermissionDenied):
            backfill_fit_assessments_for_user(User(username='unsaved'))

    def test_guard_skips_a_job_description_that_slipped_past_an_owner_filter(self):
        """
        Regression guard: even if the queryset backfill_fit_assessments()
        builds ever stopped actually filtering by owner, the per-item check
        in _process_backfill_candidates() must still refuse to touch another
        user's job description - simulated here by handing it an
        intentionally *unfiltered* queryset (both owners' job descriptions)
        while scoped to user_a.
        """
        from resume.models import JobDescription as JD
        from resume.services.generation import _process_backfill_candidates

        unfiltered = JD.objects.filter(fit_assessment__isnull=True).select_related('owner')
        default_master_resumes = {self.user_a.pk: self.master_a, self.user_b.pk: self.master_b}

        result = _process_backfill_candidates(
            unfiltered, default_master_resumes, owner=self.user_a, dry_run=True,
        )

        self.assertEqual(result['skipped_wrong_owner'], 1)
        self.assertEqual([jd.pk for jd in result['would_assess']], [self.jd_a.pk])


class ApplicationLogEntryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        self.application = Application.objects.create(job_description=self.jd, owner=self.user)
        self.client.force_login(self.user)

    def test_owner_can_add_and_view_log_entry(self):
        response = self.client.post(
            reverse('application_log_add', args=[self.application.pk]),
            {'content': 'Phone screen scheduled for Tuesday'},
        )
        self.assertRedirects(response, reverse('application_detail', args=[self.application.pk]))
        entry = ApplicationLogEntry.objects.get(application=self.application)
        self.assertEqual(entry.content, 'Phone screen scheduled for Tuesday')

        detail_response = self.client.get(reverse('application_detail', args=[self.application.pk]))
        self.assertContains(detail_response, 'Phone screen scheduled for Tuesday')

    def test_owner_can_delete_log_entry(self):
        entry = ApplicationLogEntry.objects.create(application=self.application, content='To be deleted')
        response = self.client.post(reverse('application_log_delete', args=[entry.pk]))
        self.assertRedirects(response, reverse('application_detail', args=[self.application.pk]))
        self.assertFalse(ApplicationLogEntry.objects.filter(pk=entry.pk).exists())

    def test_empty_log_entry_is_rejected(self):
        response = self.client.post(
            reverse('application_log_add', args=[self.application.pk]),
            {'content': ''},
        )
        self.assertRedirects(response, reverse('application_detail', args=[self.application.pk]))
        self.assertFalse(ApplicationLogEntry.objects.filter(application=self.application).exists())


class BatchGenerateResumeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        AppSettings.set('batch_model', 'test/model', user=self.user)
        self.master = MasterResume.objects.create(
            owner=self.user, name='General Master', content='Master resume content',
        )
        self.jd1 = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='JD 1')
        self.app1 = Application.objects.create(job_description=self.jd1, owner=self.user)
        self.jd2 = JobDescription.objects.create(owner=self.user, title='Frontend Engineer', content='JD 2')
        self.app2 = Application.objects.create(job_description=self.jd2, owner=self.user)
        self.client.force_login(self.user)

    def _fake_generation_result(self, **overrides):
        result = {
            'content': MINIMAL_RESUME_JSON,
            'assessment': '',
            'prompt_tokens': 10,
            'completion_tokens': 20,
            'cost_usd': 0.001,
        }
        result.update(overrides)
        return result

    def test_get_lists_job_descriptions_and_defaults_unchecked_when_resume_exists(self):
        TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.app1,
            content='Existing resume', model_used='test/model',
        )
        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.get(reverse('batch_generate_resume'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Backend Engineer')
        self.assertContains(response, 'Frontend Engineer')

    @patch('workers.services.runner.subprocess.Popen')
    def test_post_launches_a_background_batch_and_redirects_to_its_detail_page(self, mock_popen):
        # Batch generation used to loop over every selected JD in the
        # request/response cycle, which guarantees a gunicorn/nginx timeout
        # once a batch has more than ~1 item (each LLM call alone can take
        # up to OPENROUTER_RESPONSE_TIMEOUT seconds). It must now hand off
        # to a detached subprocess (mocked here, see surveillance.tests for
        # the same convention) instead of generating anything inline.
        mock_popen.return_value = Mock(pid=12345)

        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('batch_generate_resume'), {
                'model_id': 'test/model',
                'include': [str(self.jd1.pk), str(self.jd2.pk)],
                f'master_resume_{self.jd1.pk}': str(self.master.pk),
                f'master_resume_{self.jd2.pk}': str(self.master.pk),
                'notes': 'shared notes',
            })

        batch_request = BatchResumeGenerationRequest.objects.get()
        self.assertRedirects(response, reverse('batch_generate_detail', args=[batch_request.pk]))
        self.assertEqual(batch_request.owner, self.user)
        self.assertEqual(batch_request.model_id, 'test/model')
        self.assertEqual(batch_request.notes, 'shared notes')
        self.assertEqual(
            {item['job_description_id'] for item in batch_request.items},
            {self.jd1.pk, self.jd2.pk},
        )
        self.assertEqual(batch_request.cron_job_run.pid, 12345)
        # No generation happens inline — that's the whole point of the fix.
        self.assertEqual(TailoredResume.objects.count(), 0)

    @patch('workers.services.runner.subprocess.Popen')
    def test_post_records_missing_master_resume_selection_per_item(self, mock_popen):
        mock_popen.return_value = Mock(pid=222)

        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('batch_generate_resume'), {
                'model_id': 'test/model',
                'include': [str(self.jd1.pk), str(self.jd2.pk)],
                f'master_resume_{self.jd1.pk}': str(self.master.pk),
                # jd2 intentionally left without a master resume selection.
            })

        batch_request = BatchResumeGenerationRequest.objects.get()
        self.assertRedirects(response, reverse('batch_generate_detail', args=[batch_request.pk]))
        items_by_jd = {item['job_description_id']: item for item in batch_request.items}
        self.assertEqual(items_by_jd[self.jd1.pk]['master_resume_id'], self.master.pk)
        self.assertIsNone(items_by_jd[self.jd2.pk]['master_resume_id'])

    def test_other_users_job_description_cannot_be_targeted(self):
        eve = User.objects.create_user(username='eve', password='password-for-eve')
        eve_jd = JobDescription.objects.create(owner=eve, title='Eve Private Job', content='Secret JD')
        Application.objects.create(job_description=eve_jd, owner=eve)

        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('batch_generate_resume'), {
                'model_id': 'test/model',
                'include': [str(eve_jd.pk)],
                f'master_resume_{eve_jd.pk}': str(self.master.pk),
            })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(BatchResumeGenerationRequest.objects.exists())
        self.assertEqual(TailoredResume.objects.filter(application__job_description=eve_jd).count(), 0)


class GenerateResumeViewTests(TestCase):
    """
    The single Generate Resume form used to call generate_tailored_resume_for_jd
    inline and redirect straight to the finished resume. Like batch generation,
    that blocked the request for as long as the LLM calls took - now it launches
    the same background job (as a 1-item batch) and redirects to its progress
    page instead. See BatchGenerateResumesCommandTests for the actual generation
    coverage; this only covers the launch/redirect behavior.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='General Master', content='Master resume content',
        )
        self.jd = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='JD 1')
        self.app = Application.objects.create(job_description=self.jd, owner=self.user)
        self.client.force_login(self.user)

    @patch('workers.services.runner.subprocess.Popen')
    def test_post_launches_a_background_job_and_redirects_to_progress_page(self, mock_popen):
        mock_popen.return_value = Mock(pid=555)

        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('generate_resume'), {
                'master_resume': str(self.master.pk),
                'job_description': str(self.jd.pk),
                'model_id': 'test/model',
                'notes': 'a note',
            })

        batch_request = BatchResumeGenerationRequest.objects.get()
        self.assertRedirects(response, reverse('batch_generate_detail', args=[batch_request.pk]))
        self.assertEqual(batch_request.items, [
            {'job_description_id': self.jd.pk, 'master_resume_id': self.master.pk},
        ])
        self.assertEqual(batch_request.cron_job_run.pid, 555)
        # No generation happens inline.
        self.assertEqual(TailoredResume.objects.count(), 0)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_is_not_blocked_by_an_unrelated_running_pipeline_job(self, mock_popen):
        # A slow surveillance sync shouldn't make a user wait to even start
        # generating a resume - resume-generation jobs run independently of
        # the exclusive pipeline-command lock (see job_runner.EXCLUSIVE_COMMAND_NAMES).
        mock_popen.return_value = Mock(pid=1)
        from surveillance.services import job_runner
        job_runner.launch_job('sync_lever_jobs')

        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('generate_resume'), {
                'master_resume': str(self.master.pk),
                'job_description': str(self.jd.pk),
                'model_id': 'test/model',
            })

        batch_request = BatchResumeGenerationRequest.objects.get()
        self.assertRedirects(response, reverse('batch_generate_detail', args=[batch_request.pk]))


class BatchGenerateStatusTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='JD 1')
        Application.objects.create(job_description=self.jd, owner=self.user)
        self.client.force_login(self.user)

    def _make_batch_request(self, owner, **job_run_kwargs):
        job_run = CronJobRun.objects.create(
            command_name='batch_generate_resumes',
            status=CronJobRun.STATUS_RUNNING,
            **job_run_kwargs,
        )
        return BatchResumeGenerationRequest.objects.create(
            owner=owner, model_id='test/model',
            items=[{'job_description_id': self.jd.pk, 'master_resume_id': None}],
            cron_job_run=job_run,
        )

    def test_reports_running_progress_for_the_owners_own_batch(self):
        batch_request = self._make_batch_request(self.user)
        batch_request.cron_job_run.current = 0
        batch_request.cron_job_run.total = 1
        batch_request.cron_job_run.current_label = 'Backend Engineer'
        batch_request.cron_job_run.save()

        response = self.client.get(reverse('batch_generate_status', args=[batch_request.pk]))

        self.assertEqual(response.json(), {
            'queued': False, 'running': True, 'current': 0, 'total': 1, 'current_label': 'Backend Engineer',
            'stream': '', 'stream_offset': 0,
        })

    def test_is_unaffected_by_an_unrelated_running_pipeline_job(self):
        # Before the concurrency change, the shared surveillance_cron_status
        # endpoint happened to work here because only one job could ever run
        # system-wide. Now that pipeline and resume jobs run independently,
        # this dedicated endpoint must report *this* batch's own job, not
        # whatever pipeline job happens to be running at the same time.
        batch_request = self._make_batch_request(self.user)
        batch_request.cron_job_run.status = CronJobRun.STATUS_SUCCEEDED
        batch_request.cron_job_run.save()
        CronJobRun.objects.create(command_name='sync_lever_jobs', status=CronJobRun.STATUS_RUNNING)

        response = self.client.get(reverse('batch_generate_status', args=[batch_request.pk]))

        self.assertFalse(response.json()['running'])

    def test_other_users_batch_request_is_not_found(self):
        eve = User.objects.create_user(username='eve', password='password-for-eve')
        batch_request = self._make_batch_request(eve)

        response = self.client.get(reverse('batch_generate_status', args=[batch_request.pk]))

        self.assertEqual(response.status_code, 404)


class StreamLogTests(TestCase):
    """
    The transcript file is the only channel between the generation
    subprocess and the browser (see resume/services/stream_log.py), so what
    matters here is that a reader tailing it from a byte offset can never
    observe a half-written record.
    """

    def test_reader_picks_up_only_what_is_new_past_its_offset(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                writer = StreamWriter(job_run_id=7)
                writer.status('Extracting the key requirements…')

                first, offset = read_stream(7, 0)
                self.assertIn('Extracting the key requirements', first)
                self.assertGreater(offset, 0)

                writer.delta('JANE DOE\n')
                writer.close()

                second, final_offset = read_stream(7, offset)
                self.assertEqual(second.strip(), '{"t": "delta", "v": "JANE DOE\\n"}')
                self.assertGreater(final_offset, offset)
                self.assertEqual(read_stream(7, final_offset), ('', final_offset))

    def test_a_half_written_record_is_held_back_until_its_line_is_complete(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                StreamWriter(job_run_id=8).close()
                with open(stream_path(8), 'a', encoding='utf-8') as fh:
                    fh.write('{"t": "delta", "v": "half')

                # Nothing but a partial line is available, so the reader must
                # return nothing and leave its offset where it was — a client
                # that got half a line would fail to parse it and lose it.
                self.assertEqual(read_stream(8, 0), ('', 0))

    def test_writer_without_a_job_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                writer = StreamWriter(job_run_id=None)
                writer.status('ignored')
                writer.delta('ignored')
                writer.close()

                self.assertEqual(os.listdir(media_root), [])


class BatchGenerateStatusStreamTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='JD 1')
        Application.objects.create(job_description=self.jd, owner=self.user)
        self.client.force_login(self.user)
        self.job_run = CronJobRun.objects.create(
            command_name='batch_generate_resumes', status=CronJobRun.STATUS_RUNNING,
        )
        self.batch_request = BatchResumeGenerationRequest.objects.create(
            owner=self.user, model_id='test/model',
            items=[{'job_description_id': self.jd.pk, 'master_resume_id': None}],
            cron_job_run=self.job_run,
        )

    def test_serves_the_transcript_tail_past_the_offset_the_client_reports(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                writer = StreamWriter(self.job_run.id)
                writer.item('Backend Engineer')
                writer.delta('JANE DOE')

                url = reverse('batch_generate_status', args=[self.batch_request.pk])
                first = self.client.get(url).json()
                self.assertIn('Backend Engineer', first['stream'])
                self.assertIn('JANE DOE', first['stream'])

                writer.delta(' — Toronto')
                writer.close()

                second = self.client.get(url, {'offset': first['stream_offset']}).json()
                self.assertNotIn('JANE DOE', second['stream'])
                self.assertIn('Toronto', second['stream'])

    def test_a_finished_job_still_serves_the_tail_of_its_transcript(self):
        # The client can only stop once the job is done *and* the file is
        # drained; a finished job that withheld its tail would cut the last
        # resume off mid-sentence in the live view.
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                writer = StreamWriter(self.job_run.id)
                writer.end('Saved as resume #1.')
                writer.close()
                self.job_run.status = CronJobRun.STATUS_SUCCEEDED
                self.job_run.save()

                data = self.client.get(
                    reverse('batch_generate_status', args=[self.batch_request.pk])
                ).json()

                self.assertFalse(data['running'])
                self.assertIn('Saved as resume #1.', data['stream'])


class StreamingModelCallTests(TestCase):
    """Covers OpenRouterService._call_model_stream's SSE parsing."""

    def _response(self, lines):
        response = Mock()
        response.iter_lines.return_value = iter(lines)
        response.raise_for_status.return_value = None
        return response

    def _stream_lines(self):
        return [
            ': OPENROUTER PROCESSING',
            '',
            'data: {"choices": [{"delta": {"reasoning": "planning"}}]}',
            'data: {"choices": [{"delta": {"content": "JANE "}}]}',
            'data: {"choices": [{"delta": {"content": "DOE"}}]}',
            'data: {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 800}}',
            'data: [DONE]',
        ]

    @patch('resume.services.openrouter.requests.post')
    def test_reassembles_the_full_response_and_reports_every_fragment(self, mock_post):
        mock_post.return_value = self._response(self._stream_lines())
        service = OpenRouterService()
        service.api_key = 'test-key'
        seen = []

        result = service._call_model_stream(
            [{'role': 'user', 'content': 'hi'}], 'test/model',
            lambda text, kind: seen.append((kind, text)),
        )

        self.assertEqual(result['content'], 'JANE DOE')
        self.assertEqual(seen, [
            ('reasoning', 'planning'), ('content', 'JANE '), ('content', 'DOE'),
        ])
        self.assertTrue(mock_post.call_args.kwargs['json']['stream'])
        # Without include_usage a streamed response carries no usage block at
        # all, and every APIUsage row for a streamed run would log zero cost.
        self.assertEqual(
            mock_post.call_args.kwargs['json']['stream_options'], {'include_usage': True},
        )
        self.assertEqual(result['prompt_tokens'], 1200)
        self.assertEqual(result['completion_tokens'], 800)

    def _byte_response(self, lines):
        """
        Stands in for a real streamed requests.Response: the raw bytes are
        UTF-8, but they get decoded with whatever `.encoding` is set when
        iteration starts. requests defaults that to ISO-8859-1 for any
        text/* content type, and 'text/event-stream' carries no charset.
        """
        class _Response:
            encoding = 'ISO-8859-1'

            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_lines(self, decode_unicode=False):
                for line in lines:
                    raw = line.encode('utf-8')
                    yield raw.decode(self.encoding) if decode_unicode else raw

        return _Response()

    @patch('resume.services.openrouter.requests.post')
    def test_multi_byte_characters_survive_the_stream(self, mock_post):
        # A model writing 'AI‑enabled' used to reach the resume as
        # 'AIâ\x80\x91enabled' because the SSE bytes were decoded as Latin-1.
        mock_post.return_value = self._byte_response([
            'data: {"choices": [{"delta": {"content": "AI‑enabled — “yes”"}}]}',
            'data: [DONE]',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        result = service._call_model_stream(
            [{'role': 'user', 'content': 'hi'}], 'test/model', lambda *a: None,
        )

        self.assertEqual(result['content'], 'AI‑enabled — “yes”')

    @patch('resume.services.openrouter.requests.post')
    def test_an_error_frame_mid_stream_is_raised_not_silently_truncated(self, mock_post):
        mock_post.return_value = self._response([
            'data: {"choices": [{"delta": {"content": "JANE "}}]}',
            'data: {"error": {"message": "upstream provider is down"}}',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        with self.assertRaises(RuntimeError) as ctx:
            service._call_model_stream([{'role': 'user', 'content': 'hi'}], 'test/model', lambda *a: None)

        self.assertIn('upstream provider is down', str(ctx.exception))

    @patch('resume.services.openrouter.OpenRouterService._call_model_stream')
    @patch('resume.services.openrouter.OpenRouterService._call_model')
    def test_generate_tailored_resume_never_streams_even_with_a_callback(self, mock_call, mock_stream):
        # The reply is one JSON object (response_format), not prose - there is
        # nothing readable to stream token by token, so on_delta is accepted
        # for backward compatibility but never triggers the streaming path.
        def blocking_result():
            # A fresh dict per call - generate_tailored_resume() mutates the
            # 'content' key of whatever dict it's handed, so a shared mock
            # return_value would feed the second call its first call's
            # already-rendered text instead of JSON.
            return {
                'content': MINIMAL_RESUME_JSON, 'prompt_tokens': 1, 'completion_tokens': 1,
                'cost_usd': 0.0,
            }
        mock_call.side_effect = lambda *a, **k: blocking_result()
        mock_stream.side_effect = lambda *a, **k: blocking_result()
        service = OpenRouterService()
        service.api_key = 'test-key'

        service.generate_tailored_resume('master', 'jd', 'test/model')
        self.assertTrue(mock_call.called)
        self.assertFalse(mock_stream.called)

        service.generate_tailored_resume('master', 'jd', 'test/model', on_delta=lambda *a: None)
        self.assertFalse(mock_stream.called)


class AskWithToolsStreamTests(TestCase):
    """Covers OpenRouterService.ask_with_tools_stream's SSE parsing — the
    streaming twin of ask_with_tools used by the advisor chat's live-typing
    view (advisor/services/agent.py)."""

    def _response(self, lines):
        response = Mock()
        response.iter_lines.return_value = iter(lines)
        response.raise_for_status.return_value = None
        return response

    @patch('resume.services.openrouter.requests.post')
    def test_plain_text_reply_streams_as_content_events(self, mock_post):
        mock_post.return_value = self._response([
            'data: {"choices": [{"delta": {"content": "JANE "}}]}',
            'data: {"choices": [{"delta": {"content": "DOE"}}]}',
            'data: {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}}',
            'data: [DONE]',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        events = list(service.ask_with_tools_stream(
            [{'role': 'user', 'content': 'hi'}], 'test/model', tools=[],
        ))

        self.assertEqual(events[:-1], [
            {'type': 'content', 'text': 'JANE '}, {'type': 'content', 'text': 'DOE'},
        ])
        result = events[-1]
        self.assertEqual(result['type'], 'result')
        self.assertEqual(result['content'], 'JANE DOE')
        self.assertEqual(result['tool_calls'], [])
        self.assertEqual(result['prompt_tokens'], 12)
        self.assertEqual(result['completion_tokens'], 3)
        self.assertTrue(mock_post.call_args.kwargs['json']['stream'])

    @patch('resume.services.openrouter.requests.post')
    def test_tool_call_name_fires_once_and_arguments_reassemble_across_fragments(self, mock_post):
        mock_post.return_value = self._response([
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "search_jobs", "arguments": ""}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\\"keyw"}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "ords\\": \\"backend\\"}"}}]}}]}',
            'data: [DONE]',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        events = list(service.ask_with_tools_stream(
            [{'role': 'user', 'content': 'find me a job'}], 'test/model', tools=[],
        ))

        self.assertEqual(events[0], {'type': 'tool_call', 'name': 'search_jobs'})
        result = events[-1]
        self.assertEqual(result['content'], '')
        self.assertEqual(result['tool_calls'], [
            {'id': 'call_1', 'name': 'search_jobs', 'arguments': {'keywords': 'backend'}},
        ])

    @patch('resume.services.openrouter.requests.post')
    def test_two_parallel_tool_calls_do_not_interleave_arguments(self, mock_post):
        mock_post.return_value = self._response([
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "search_jobs", "arguments": "{\\"a\\":1}"}}]}}]}',
            'data: {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_2", "function": {"name": "list_my_applications", "arguments": "{\\"b\\":2}"}}]}}]}',
            'data: [DONE]',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        events = list(service.ask_with_tools_stream(
            [{'role': 'user', 'content': 'hi'}], 'test/model', tools=[],
        ))

        tool_call_events = [e for e in events if e['type'] == 'tool_call']
        self.assertEqual([e['name'] for e in tool_call_events], ['search_jobs', 'list_my_applications'])
        result = events[-1]
        self.assertEqual(result['tool_calls'], [
            {'id': 'call_1', 'name': 'search_jobs', 'arguments': {'a': 1}},
            {'id': 'call_2', 'name': 'list_my_applications', 'arguments': {'b': 2}},
        ])

    @patch('resume.services.openrouter.requests.post')
    def test_an_error_frame_mid_stream_is_raised(self, mock_post):
        mock_post.return_value = self._response([
            'data: {"choices": [{"delta": {"content": "partial"}}]}',
            'data: {"error": {"message": "upstream provider is down"}}',
        ])
        service = OpenRouterService()
        service.api_key = 'test-key'

        with self.assertRaises(RuntimeError) as ctx:
            list(service.ask_with_tools_stream([{'role': 'user', 'content': 'hi'}], 'test/model', tools=[]))

        self.assertIn('upstream provider is down', str(ctx.exception))


class BatchGenerateResumesCommandTests(TestCase):
    """
    Covers the actual generation work, which now happens in this management
    command (spawned as a subprocess by launch_batch_resume_generation)
    rather than inline in the batch_generate_resume view — see
    BatchGenerateResumeTests for the view-layer (job-launching) coverage.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='General Master', content='Master resume content',
        )
        self.jd1 = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='JD 1')
        self.app1 = Application.objects.create(job_description=self.jd1, owner=self.user)
        self.jd2 = JobDescription.objects.create(owner=self.user, title='Frontend Engineer', content='JD 2')
        self.app2 = Application.objects.create(job_description=self.jd2, owner=self.user)

    def _fake_generation_result(self, **overrides):
        result = {
            'content': MINIMAL_RESUME_JSON,
            'assessment': '',
            'prompt_tokens': 10,
            'completion_tokens': 20,
            'cost_usd': 0.001,
        }
        result.update(overrides)
        return result

    def _make_batch_request(self, items):
        job_run = CronJobRun.objects.create(
            command_name='batch_generate_resumes',
            status=CronJobRun.STATUS_RUNNING,
            triggered_by=self.user,
        )
        return BatchResumeGenerationRequest.objects.create(
            owner=self.user, model_id='test/model', items=items, cron_job_run=job_run,
        )

    def test_generates_a_resume_for_every_item_and_reports_progress(self):
        batch_request = self._make_batch_request([
            {'job_description_id': self.jd1.pk, 'master_resume_id': self.master.pk},
            {'job_description_id': self.jd2.pk, 'master_resume_id': self.master.pk},
        ])

        with patch(
            'resume.services.openrouter.OpenRouterService.call_messages',
            return_value=self._fake_generation_result(),
        ):
            call_command('batch_generate_resumes', job_run_id=batch_request.cron_job_run_id)

        self.assertEqual(TailoredResume.objects.filter(application=self.app1).count(), 1)
        self.assertEqual(TailoredResume.objects.filter(application=self.app2).count(), 1)
        # A generated draft is ready for review, but is not a submitted application.
        self.app1.refresh_from_db()
        self.app2.refresh_from_db()
        self.assertEqual(self.app1.stage, 'resume_ready')
        self.assertEqual(self.app2.stage, 'resume_ready')

        batch_request.refresh_from_db()
        self.assertEqual(len(batch_request.results), 2)
        self.assertTrue(all(r['ok'] for r in batch_request.results))
        batch_request.cron_job_run.refresh_from_db()
        self.assertEqual(batch_request.cron_job_run.current, 2)
        self.assertEqual(batch_request.cron_job_run.total, 2)

    def test_writes_a_live_transcript_of_each_step_without_streaming_raw_json(self):
        # The primary model reply is one JSON object (response_format), not
        # prose, so this call is never streamed - on_delta has nothing
        # readable to show while the model is still writing it. The seam is
        # call_messages: since the Batch API refactor split message-building
        # from the call, that is where the live request is actually made.
        batch_request = self._make_batch_request([
            {'job_description_id': self.jd1.pk, 'master_resume_id': self.master.pk},
        ])

        def fake_generate(messages, model_id, **kwargs):
            self.assertIsNone(kwargs.get('on_delta'))
            return self._fake_generation_result()

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                with patch(
                    'resume.services.openrouter.OpenRouterService.call_messages',
                    side_effect=fake_generate,
                ):
                    call_command('batch_generate_resumes', job_run_id=batch_request.cron_job_run_id)

                transcript, _ = read_stream(batch_request.cron_job_run_id, 0)

        records = [json.loads(line) for line in transcript.splitlines() if line]
        kinds = [r['t'] for r in records]
        self.assertEqual(kinds[0], 'item')
        self.assertIn('status', kinds)
        self.assertEqual(kinds[-1], 'end')
        self.assertNotIn('delta', kinds)
        tailored = TailoredResume.objects.get(application=self.app1)
        self.assertIn(f'#{tailored.pk}', records[-1]['v'])

    @patch('resume.management.commands.batch_generate_resumes.select_master_resume', return_value=(None, 'none'))
    def test_reports_per_row_failure_without_aborting_the_batch(self, _select_master):
        batch_request = self._make_batch_request([
            {'job_description_id': self.jd1.pk, 'master_resume_id': self.master.pk},
            # jd2 intentionally has no master resume selected.
            {'job_description_id': self.jd2.pk, 'master_resume_id': None},
        ])

        with patch(
            'resume.services.openrouter.OpenRouterService.call_messages',
            return_value=self._fake_generation_result(),
        ):
            call_command('batch_generate_resumes', job_run_id=batch_request.cron_job_run_id)

        self.assertEqual(TailoredResume.objects.filter(application=self.app1).count(), 1)
        self.assertEqual(TailoredResume.objects.filter(application=self.app2).count(), 0)

        batch_request.refresh_from_db()
        results_by_jd = {r['job_description_id']: r for r in batch_request.results}
        self.assertTrue(results_by_jd[self.jd1.pk]['ok'])
        self.assertFalse(results_by_jd[self.jd2.pk]['ok'])
        self.assertEqual(results_by_jd[self.jd2.pk]['error'], 'No master resume selected and none could be auto-selected.')


class ExportResumeJdPairsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        master_bullets = '\n'.join(f'- Bullet number {i}' for i in range(40))
        self.master = MasterResume.objects.create(
            owner=self.user, name='General Master', content=master_bullets,
        )
        self.jd1 = JobDescription.objects.create(
            owner=self.user, title='Backend Engineer', company='Acme', content='JD 1 content',
        )
        self.app1 = Application.objects.create(job_description=self.jd1, owner=self.user)
        self.tr1 = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.app1,
            content=master_bullets.replace('Bullet number 20', 'Bullet number 20 tailored for Acme'),
            assessment='Strong fit', model_used='test/model-a',
            system_prompt='You are a resume tailoring assistant. Rule A. Rule B.',
        )
        self.jd2 = JobDescription.objects.create(
            owner=self.user, title='Frontend Engineer', company='Acme', content='JD 2 content',
        )
        self.app2 = Application.objects.create(job_description=self.jd2, owner=self.user)
        self.tr2 = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.app2,
            content='- First bullet\n- Second bullet tailored for a different role',
            assessment='Decent fit', model_used='test/model-b',
            # Same prompt text as tr1 — should dedupe to the same prompt_id.
            system_prompt='You are a resume tailoring assistant. Rule A. Rule B.',
        )
        self.client.force_login(self.user)

    def _read_zip_csvs(self, response):
        with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
            masters = list(csv.DictReader(io.StringIO(zf.read('masters.csv').decode())))
            pairs = list(csv.DictReader(io.StringIO(zf.read('pairs.csv').decode())))
            prompts = list(csv.DictReader(io.StringIO(zf.read('prompts.csv').decode())))
        return masters, pairs, prompts

    def test_export_writes_each_master_resume_once(self):
        response = self.client.get(reverse('export_resume_jd_pairs'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')

        masters, pairs, prompts = self._read_zip_csvs(response)
        self.assertEqual(len(masters), 1)
        self.assertEqual(masters[0]['master_resume_id'], str(self.master.pk))
        self.assertEqual(len(pairs), 2)
        self.assertTrue(all(row['master_resume_id'] == str(self.master.pk) for row in pairs))

    def test_pairs_store_a_diff_rather_than_full_duplicated_content(self):
        response = self.client.get(reverse('export_resume_jd_pairs'))
        _, pairs, _ = self._read_zip_csvs(response)
        row = next(r for r in pairs if r['tailored_resume_id'] == str(self.tr1.pk))
        self.assertIn('tailored for Acme', row['resume_diff_vs_master'])
        self.assertNotIn('Bullet number 0\n', row['resume_diff_vs_master'])
        self.assertLess(len(row['resume_diff_vs_master']), len(self.tr1.content))

    def test_identical_system_prompts_dedupe_to_one_prompt_row(self):
        response = self.client.get(reverse('export_resume_jd_pairs'))
        _, pairs, prompts = self._read_zip_csvs(response)

        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0]['content'], self.tr1.system_prompt)

        row1 = next(r for r in pairs if r['tailored_resume_id'] == str(self.tr1.pk))
        row2 = next(r for r in pairs if r['tailored_resume_id'] == str(self.tr2.pk))
        self.assertEqual(row1['prompt_id'], row2['prompt_id'])
        self.assertEqual(row1['prompt_id'], prompts[0]['prompt_id'])

    def test_resume_generated_before_prompt_tracking_exports_blank_prompt_id(self):
        legacy = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.app1,
            content='Legacy resume with no stored prompt', model_used='test/model-legacy',
        )
        response = self.client.get(reverse('export_resume_jd_pairs'))
        _, pairs, _ = self._read_zip_csvs(response)
        row = next(r for r in pairs if r['tailored_resume_id'] == str(legacy.pk))
        self.assertEqual(row['prompt_id'], '')

    def test_export_only_includes_the_requesting_users_data(self):
        other = User.objects.create_user(username='bob', password='password-for-bob')
        other_master = MasterResume.objects.create(owner=other, name='Bob Master', content='Bob content')
        other_jd = JobDescription.objects.create(owner=other, title='Bob Job', content='Bob JD')
        other_app = Application.objects.create(job_description=other_jd, owner=other)
        TailoredResume.objects.create(
            owner=other, master_resume=other_master, application=other_app,
            content='Bob resume', model_used='test/model', system_prompt='Bob private prompt',
        )

        response = self.client.get(reverse('export_resume_jd_pairs'))
        masters, pairs, prompts = self._read_zip_csvs(response)
        self.assertNotIn('Bob Master', [m['name'] for m in masters])
        self.assertNotIn('Bob Job', [p['jd_title'] for p in pairs])
        self.assertNotIn('Bob private prompt', [p['content'] for p in prompts])


class DataExportServiceTests(TestCase):
    """Covers build_export_zip (resume/services/data_export.py) — the
    "Export My Data" backup used by DataExportRequest/export_user_data."""

    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Master resume content',
        )
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Backend Engineer', company='Acme', content='JD content',
        )
        self.app = Application.objects.create(job_description=self.jd, owner=self.user)
        AppSettings.set('openrouter_api_key', 'jane-secret-key', user=self.user)
        AppSettings.set('default_model', 'anthropic/claude-opus-4', user=self.user)

    def _build(self):
        from resume.services.data_export import build_export_zip
        with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as fh:
            dest_path = fh.name
        try:
            build_export_zip(self.user, dest_path)
            with zipfile.ZipFile(dest_path) as zf:
                return {
                    name: json.loads(zf.read(name)) for name in zf.namelist()
                    if name.startswith('data/') or name == 'manifest.json'
                }, zf.namelist()
        finally:
            os.remove(dest_path)

    def test_includes_the_owners_data(self):
        data, _names = self._build()
        self.assertEqual(len(data['data/master_resumes.json']), 1)
        self.assertEqual(data['data/master_resumes.json'][0]['name'], 'Jane Master')
        self.assertEqual(len(data['data/job_descriptions.json']), 1)
        self.assertEqual(len(data['data/applications.json']), 1)
        self.assertEqual(data['manifest.json']['counts']['master_resumes'], 1)

    def test_excludes_other_users_data(self):
        other = User.objects.create_user(username='bob', password='password-for-bob')
        MasterResume.objects.create(owner=other, name='Bob Master', content='Bob content')

        data, _names = self._build()
        self.assertNotIn('Bob Master', [m['name'] for m in data['data/master_resumes.json']])

    def test_api_keys_are_never_included(self):
        data, _names = self._build()
        settings_values = [s['value'] for s in data['data/settings.json']]
        self.assertNotIn('jane-secret-key', settings_values)
        settings_keys = [s['key'] for s in data['data/settings.json']]
        self.assertNotIn('openrouter_api_key', settings_keys)
        # A non-secret preference in the same key/value store is still included.
        self.assertIn('default_model', settings_keys)

    def test_gmail_oauth_tokens_are_never_included(self):
        GmailConnection.objects.create(
            user=self.user, email_address='jane@example.com',
            access_token='live-access-token', refresh_token='live-refresh-token',
        )
        from resume.services.data_export import build_export_zip
        with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as fh:
            dest_path = fh.name
        try:
            build_export_zip(self.user, dest_path)
            with zipfile.ZipFile(dest_path) as zf:
                raw = zf.read('data/gmail_connection.json').decode()
        finally:
            os.remove(dest_path)
        self.assertNotIn('live-access-token', raw)
        self.assertNotIn('live-refresh-token', raw)
        self.assertIn('jane@example.com', raw)

    def test_readme_and_manifest_are_present(self):
        _data, names = self._build()
        self.assertIn('README.txt', names)
        self.assertIn('manifest.json', names)

    def test_generated_pdf_is_copied_into_the_zip(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                pdf_dir = os.path.join(media_root, 'resumes')
                os.makedirs(pdf_dir, exist_ok=True)
                with open(os.path.join(pdf_dir, 'jane_resume.pdf'), 'wb') as fh:
                    fh.write(b'%PDF-1.4 test')
                tr = TailoredResume.objects.create(
                    owner=self.user, master_resume=self.master, application=self.app,
                    content='Resume content', model_used='test/model',
                    pdf_file='resumes/jane_resume.pdf',
                )

                with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as fh:
                    dest_path = fh.name
                try:
                    from resume.services.data_export import build_export_zip
                    build_export_zip(self.user, dest_path)
                    with zipfile.ZipFile(dest_path) as zf:
                        names = zf.namelist()
                        tr_records = json.loads(zf.read('data/tailored_resumes.json'))
                        record = next(r for r in tr_records if r['id'] == tr.pk)
                        self.assertEqual(record['pdf_file'], 'files/resumes/jane_resume.pdf')
                        self.assertIn('files/resumes/jane_resume.pdf', names)
                        self.assertEqual(zf.read('files/resumes/jane_resume.pdf'), b'%PDF-1.4 test')
                finally:
                    os.remove(dest_path)

    def test_progress_callback_reaches_completion(self):
        from resume.services.data_export import build_export_zip
        calls = []
        with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as fh:
            dest_path = fh.name
        try:
            build_export_zip(
                self.user, dest_path,
                progress=lambda current, total, label: calls.append((current, total, label)),
            )
        finally:
            os.remove(dest_path)
        self.assertTrue(calls)
        last_current, last_total, _label = calls[-1]
        self.assertEqual(last_current, last_total)


class DataExportViewTests(TestCase):
    """Covers the Settings page's "Export My Data" views: starting a job,
    polling its status, and downloading the finished file — all scoped to
    the requesting user only."""

    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.other = User.objects.create_user(username='bob', password='password-for-bob')
        self.client.force_login(self.user)

    @patch('resume.views.launch_data_export')
    def test_start_creates_a_request_and_launches_the_job(self, mock_launch):
        response = self.client.post(reverse('data_export_start'))
        self.assertRedirects(response, reverse('settings'))

        export_request = DataExportRequest.objects.get(owner=self.user)
        mock_launch.assert_called_once_with(export_request, user=self.user)

    def test_status_reports_ready_once_export_file_is_set(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                export_request = DataExportRequest.objects.create(owner=self.user)
                export_request.export_file.save(
                    'test_export.zip', ContentFile(b'PK\x05\x06' + b'\x00' * 18), save=False,
                )
                export_request.file_size = 22
                export_request.save(update_fields=['export_file', 'file_size'])

                response = self.client.get(reverse('data_export_status', args=[export_request.pk]))
                data = response.json()
                self.assertTrue(data['ready'])
                self.assertEqual(
                    data['download_url'], reverse('data_export_download', args=[export_request.pk]),
                )

    def test_status_404s_for_another_users_export(self):
        their_export = DataExportRequest.objects.create(owner=self.other)
        response = self.client.get(reverse('data_export_status', args=[their_export.pk]))
        self.assertEqual(response.status_code, 404)

    def test_download_404s_when_not_ready(self):
        export_request = DataExportRequest.objects.create(owner=self.user)
        response = self.client.get(reverse('data_export_download', args=[export_request.pk]))
        self.assertEqual(response.status_code, 404)

    def test_download_404s_for_another_users_export(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                export_dir = os.path.join(media_root, 'exports')
                os.makedirs(export_dir, exist_ok=True)
                with open(os.path.join(export_dir, 'bob_export.zip'), 'wb') as fh:
                    fh.write(b'PK\x05\x06' + b'\x00' * 18)
                their_export = DataExportRequest.objects.create(
                    owner=self.other, export_file='exports/bob_export.zip',
                )
                response = self.client.get(reverse('data_export_download', args=[their_export.pk]))
                self.assertEqual(response.status_code, 404)

    def test_download_serves_the_file_to_its_owner(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                export_dir = os.path.join(media_root, 'exports')
                os.makedirs(export_dir, exist_ok=True)
                with open(os.path.join(export_dir, 'jane_export.zip'), 'wb') as fh:
                    fh.write(b'PK\x05\x06' + b'\x00' * 18)
                export_request = DataExportRequest.objects.create(
                    owner=self.user, export_file='exports/jane_export.zip',
                )
                response = self.client.get(reverse('data_export_download', args=[export_request.pk]))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response['Content-Type'], 'application/zip')


class AnalyzePromptPerformanceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master = MasterResume.objects.create(
            owner=self.user, name='General Master', content='Master resume content',
        )
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        self.application = Application.objects.create(job_description=self.jd, owner=self.user)
        self.tr = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.application,
            content='Tailored content', model_used='test/model', system_prompt='Resolved prompt',
        )
        self.client.force_login(self.user)

    def test_get_shows_resume_count_and_is_empty_state_when_nothing_generated(self):
        empty_user = User.objects.create_user(username='empty', password='password-for-empty')
        self.client.force_login(empty_user)
        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.get(reverse('analyze_prompt_performance'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Nothing to analyze yet')

    def test_post_creates_a_report_and_records_api_usage(self):
        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch(
                 'resume.services.openrouter.OpenRouterService.analyze_prompt_performance',
                 return_value={
                     'content': '## Patterns Observed\nSomething.',
                     'prompt_tokens': 100, 'completion_tokens': 50, 'cost_usd': 0.01,
                 },
             ):
            response = self.client.post(reverse('analyze_prompt_performance'), {'model_id': 'test/model'})

        report = PromptAnalysisReport.objects.get(owner=self.user)
        self.assertRedirects(response, reverse('prompt_analysis_detail', args=[report.pk]))
        self.assertEqual(report.resume_count, 1)
        self.assertIn('Patterns Observed', report.content)
        self.assertTrue(
            APIUsage.objects.filter(owner=self.user, purpose='prompt_analysis', cost_usd=0.01).exists()
        )

    def test_post_without_model_id_does_not_create_a_report(self):
        with patch('resume.views.OpenRouterService.get_models', return_value=[]):
            response = self.client.post(reverse('analyze_prompt_performance'), {'model_id': ''})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PromptAnalysisReport.objects.exists())

    def test_analysis_bundle_never_includes_another_users_data(self):
        other = User.objects.create_user(username='bob', password='password-for-bob')
        other_master = MasterResume.objects.create(owner=other, name='Bob Master', content='Bob content')
        other_jd = JobDescription.objects.create(owner=other, title='Bob Job', content='Bob JD')
        other_app = Application.objects.create(job_description=other_jd, owner=other)
        TailoredResume.objects.create(
            owner=other, master_resume=other_master, application=other_app,
            content='Bob resume', model_used='test/model',
        )

        captured = {}

        def fake_analyze(export_bundle_text, model_id):
            captured['text'] = export_bundle_text
            return {'content': 'ok', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0}

        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch(
                 'resume.services.openrouter.OpenRouterService.analyze_prompt_performance',
                 side_effect=fake_analyze,
             ):
            self.client.post(reverse('analyze_prompt_performance'), {'model_id': 'test/model'})

        self.assertNotIn('Bob Master', captured['text'])
        self.assertNotIn('Bob Job', captured['text'])

    def test_report_detail_and_delete_are_scoped_to_owner(self):
        other = User.objects.create_user(username='bob', password='password-for-bob')
        other_report = PromptAnalysisReport.objects.create(
            owner=other, model_used='test/model', resume_count=1, content='Bob report',
        )
        self.assertEqual(self.client.get(reverse('prompt_analysis_detail', args=[other_report.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('prompt_analysis_delete', args=[other_report.pk])).status_code, 404)
        self.assertTrue(PromptAnalysisReport.objects.filter(pk=other_report.pk).exists())


class TokenUtilsTests(TestCase):
    def test_compress_text_collapses_blank_line_runs(self):
        text = 'Line 1\n\n\n\nLine 2\n\nLine 3'
        self.assertEqual(compress_text(text), 'Line 1\n\nLine 2\n\nLine 3')

    def test_compress_text_strips_trailing_whitespace_and_outer_blanks(self):
        text = '\n\nLine 1   \nLine 2\t\n\n'
        self.assertEqual(compress_text(text), 'Line 1\nLine 2')

    def test_compress_resume_merges_blank_line_between_bullets(self):
        text = '- First bullet\n\n- Second bullet'
        self.assertEqual(compress_resume(text), '- First bullet\n- Second bullet')

    def test_compress_resume_does_not_merge_non_bullet_paragraphs(self):
        text = 'Paragraph one.\n\nParagraph two.'
        self.assertEqual(compress_resume(text), 'Paragraph one.\n\nParagraph two.')

    def test_token_estimate_boundaries(self):
        self.assertEqual(token_estimate(''), 1)
        self.assertEqual(token_estimate('a' * 4), 1)
        self.assertEqual(token_estimate('a' * 8), 2)

    def test_diff_against_master_omits_unchanged_lines(self):
        master = '\n'.join(f'Line {i}' for i in range(50))
        tailored = master.replace('Line 25', 'Line 25 — tailored for Acme')
        diff = diff_against_master(master, tailored)
        self.assertIn('Line 25 — tailored for Acme', diff)
        self.assertLess(len(diff), len(tailored))
        # Far fewer than the 50 original lines should survive into the diff.
        self.assertLess(diff.count('\n'), 10)

    def test_diff_against_master_falls_back_to_full_text_when_diff_is_bigger(self):
        master = 'Completely unrelated content'
        tailored = 'Nothing at all in common with the master text here'
        self.assertEqual(diff_against_master(master, tailored), tailored)


class PdfParserTests(TestCase):
    def test_guess_resume_name_from_pdf_skips_long_first_line(self):
        text = ('X' * 100) + '\nJane Doe\nSome more text'
        self.assertEqual(guess_resume_name_from_pdf('resume.pdf', text), 'Jane Doe')

    def test_guess_resume_name_from_pdf_falls_back_to_filename(self):
        self.assertEqual(guess_resume_name_from_pdf('jane_doe-resume.pdf', ''), 'jane doe resume')

    def test_guess_resume_name_from_pdf_falls_back_when_filename_empty(self):
        self.assertEqual(guess_resume_name_from_pdf('.pdf', ''), 'Imported Resume')


class DocxParserTests(TestCase):
    def test_guess_resume_name_uses_first_short_paragraph(self):
        from docx import Document

        doc = Document()
        doc.add_paragraph('Jane Doe')
        doc.add_paragraph('A much longer line describing her career objective in detail.')
        self.assertEqual(guess_resume_name('resume.docx', doc), 'Jane Doe')

    def test_guess_resume_name_falls_back_to_filename_without_doc(self):
        self.assertEqual(guess_resume_name('jane-doe_resume.docx', None), 'jane doe resume')


class BulkMasterResumeImportTests(TestCase):
    def _docx(self, filename, text):
        from docx import Document
        buf = io.BytesIO()
        doc = Document()
        doc.add_paragraph(text)
        doc.save(buf)
        return SimpleUploadedFile(filename, buf.getvalue())

    def test_bulk_import_names_each_master_after_its_filename(self):
        user = User.objects.create_user(username='bulk-import')
        self.client.force_login(user)
        resp = self.client.post(reverse('master_resume_import'), {
            'resume_file': [
                self._docx('CSM Resume v2.docx', 'Jane Doe CSM'),
                self._docx('Sales.docx', 'Jane Doe Sales'),
                SimpleUploadedFile('notes.txt', b'nope'),
            ],
        })
        self.assertRedirects(resp, reverse('master_resume_list'))
        self.assertEqual(
            sorted(user.master_resumes.values_list('name', flat=True)),
            ['CSM Resume v2', 'Sales'],
        )

    def test_markdown_import_keeps_structure_and_normalizes_bullets(self):
        user = User.objects.create_user(username='md-import')
        self.client.force_login(user)
        md = b'# Jane Doe\n\n## Experience\n### Acme | Sr. CSM (optional role)\n* A [csm] Led **team**\n+ B [ops] Shipped\n---\n'
        self.client.post(reverse('master_resume_import'), {
            'resume_file': SimpleUploadedFile('Jane MD.md', md),
        })
        resume = user.master_resumes.get()
        self.assertEqual(resume.name, 'Jane MD')
        self.assertEqual(resume.content, '# Jane Doe\n\n## Experience\n### Acme | Sr. CSM (optional role)\n- A [csm] Led **team**\n- B [ops] Shipped')

    def test_single_import_redirects_to_edit(self):
        user = User.objects.create_user(username='single-import')
        self.client.force_login(user)
        resp = self.client.post(reverse('master_resume_import'), {
            'resume_file': self._docx('Solo.docx', 'Jane Doe'),
        })
        resume = user.master_resumes.get()
        self.assertEqual(resume.name, 'Solo')
        self.assertRedirects(resp, reverse('master_resume_edit', args=[resume.pk]))


class ResumeRenderTests(TestCase):
    def test_render_resume_html_escapes_and_converts_inline_markdown(self):
        html = render_resume_html('Jane Doe\njane@example.com\n## SKILLS\n- **Bold** & <tag> *italic*')
        self.assertIn('<div class="rr-name">Jane Doe</div>', html)
        self.assertIn('<h2 class="rr-h2">SKILLS</h2>', html)
        self.assertIn('<strong>Bold</strong> &amp; &lt;tag&gt; <em>italic</em>', html)

    def test_render_resume_html_groups_role_and_bullets(self):
        content = (
            'Jane Doe\n'
            '## EXPERIENCE\n'
            '### Acme Corp | Engineer\n'
            '@@ Remote | 2020 - Present\n'
            '- Shipped a thing\n'
        )
        html = render_resume_html(content)
        self.assertIn('<div class="rr-role-title">Acme Corp | Engineer</div>', html)
        self.assertIn('<div class="rr-role-meta">Remote | 2020 - Present</div>', html)
        self.assertIn('<li>Shipped a thing</li>', html)

    def test_render_resume_html_renders_a_role_tools_line(self):
        content = (
            'Jane Doe\n'
            '## EXPERIENCE\n'
            '### Acme Corp | Engineer\n'
            '@@ Remote | 2020 - Present\n'
            '%% Python, Django, PostgreSQL\n'
            '- Shipped a thing\n'
        )
        html = render_resume_html(content)
        self.assertIn(
            '<div class="rr-role-tools"><span class="rr-tools-label">Tools used:</span> '
            'Python, Django, PostgreSQL</div>',
            html,
        )
        self.assertNotIn('%%', html)
        self.assertIn('<li>Shipped a thing</li>', html)

    def test_render_resume_html_strips_a_label_the_model_wrote_itself(self):
        # The prompt asks for the payload alone and lets the renderer supply
        # the label; models write it in anyway, and "Tools: Tools: Python"
        # would go straight onto the PDF.
        html = render_resume_html(
            'Jane Doe\n## EXPERIENCE\n### Acme | Engineer\n@@ 2020 - Present\n'
            '%% Technologies: Python, <script>\n'
        )
        self.assertIn(
            '<span class="rr-tools-label">Tools used:</span> Python, &lt;script&gt;</div>', html,
        )
        self.assertNotIn('Tools used:</span> Technologies:', html)

    def test_a_tools_line_placed_after_the_bullets_still_renders(self):
        # Models put it below the bullets often enough that falling through
        # to the paragraph branch would print a raw '%%' on the resume.
        content = (
            'Jane Doe\n'
            '## EXPERIENCE\n'
            '### Acme | Engineer\n'
            '@@ 2020 - Present\n'
            '- Shipped a thing\n'
            '%% Python, Django\n'
        )
        html = render_resume_html(content)
        self.assertNotIn('%%', html)
        self.assertIn('<li>Shipped a thing</li>', html)
        self.assertIn('<span class="rr-tools-label">Tools used:</span> Python, Django</div>', html)
        # The bullet list must be closed before the tools line, not left open
        # around it.
        self.assertLess(html.index('</ul>'), html.index('rr-role-tools'))

    def test_a_role_with_no_tools_line_renders_exactly_as_before(self):
        html = render_resume_html(
            'Jane Doe\n## EXPERIENCE\n### Acme | Engineer\n@@ 2020 - Present\n- Shipped a thing\n'
        )
        self.assertNotIn('rr-role-tools', html)

    def test_an_unmarked_tools_used_line_from_the_master_resume_still_renders(self):
        # The master resume writes these as '*Tools used: ...*', sometimes
        # without the closing asterisk. A model that copies that through
        # instead of emitting '%%' must not leave it as a stray italic
        # paragraph.
        content = (
            'Jordan Rivera\n'
            '## EXPERIENCE\n'
            '### Brightline Access | Accessibility Consultant\n'
            '@@ Toronto, ON | Mar 2026 - Present\n'
            '- **Client Training:** Hosted accessibility training sessions.\n'
            '*Tools used: Python, N8N, Salesforce, LevelAccess\n'
        )
        html = render_resume_html(content)
        self.assertIn(
            '<span class="rr-tools-label">Tools used:</span> '
            'Python, N8N, Salesforce, LevelAccess</div>',
            html,
        )
        self.assertNotIn('<em>', html)

    def test_a_bulleted_tools_line_renders_as_tools_not_as_a_bullet(self):
        html = render_resume_html(
            'Jordan Rivera\n## EXPERIENCE\n### Northwind Telecom | Implementation Manager\n'
            '@@ Jun 2025 - Apr 2026\n'
            '- **CPaaS Migrations:** Led migrations for 44 accounts.\n'
            '- *Tools used: Twilio, Salesforce, HubSpot*\n'
        )
        self.assertIn(
            '<span class="rr-tools-label">Tools used:</span> Twilio, Salesforce, HubSpot</div>',
            html,
        )
        self.assertNotIn('<li>Tools used', html)
        self.assertNotIn('<li><em>Tools used', html)

    def test_render_cover_letter_html_includes_subject_and_closing(self):
        html = render_cover_letter_html(
            'Dear Hiring Manager,\n\nI am excited to apply.\n\nSincerely,\nJane Doe',
            job_title='Engineer', company='Acme',
        )
        self.assertIn('RE: Engineer — Acme', html)
        self.assertIn('<div class="cl-salutation">Dear Hiring Manager,</div>', html)
        self.assertIn('<div class="cl-closing">Sincerely,<br>Jane Doe</div>', html)


class TailoringPromptTests(TestCase):
    """
    The tailoring prompt as generate_tailored_resume() assembles it. Tools
    lines and the projects section are restored from the master in code
    (resume/services/preserve.py), so the prompt only has to say how they map
    onto the schema - these tests check that it does, and that the rules that
    used to contradict each other no longer do.
    """

    def _resolved_prompt(self, user=None, **kwargs):
        service = OpenRouterService.__new__(OpenRouterService)
        service.user = user
        with patch.object(OpenRouterService, '_call_model') as mock_call:
            mock_call.return_value = {
                'content': MINIMAL_RESUME_JSON, 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0,
            }
            result = service.generate_tailored_resume('master', 'jd', 'some/model', **kwargs)
        return result['system_prompt']

    def _user_turn(self, **kwargs):
        service = OpenRouterService.__new__(OpenRouterService)
        service.user = None
        messages, _ = service.build_tailored_resume_messages('MASTER', 'JD', 'some/model', **kwargs)
        return messages[1]['content']

    def test_the_base_prompt_is_short(self):
        # The point of the rewrite: thousands of characters of repeated rules
        # were replaced by code that enforces them.
        self.assertLess(len(SYSTEM_PROMPT), 5000)
        self.assertLess(len(self._resolved_prompt()), 7000)

    def test_tools_and_projects_rules_are_appended_to_every_generation(self):
        prompt = self._resolved_prompt()
        self.assertIn('ROLE TOOLS LINE', prompt)
        self.assertIn("that entry's 'tools' array", prompt)
        self.assertIn('PROJECTS SECTION', prompt)
        self.assertIn("'AI Projects' stays 'AI PROJECTS'", prompt)

    def test_the_rules_survive_a_custom_prompt_template(self):
        # An active PromptTemplate replaces SYSTEM_PROMPT wholesale; the
        # schema mapping for tools and projects still has to reach the model.
        user = User.objects.create_user(username='jane', password='password-for-jane')
        PromptTemplate.objects.create(
            owner=user, name='Mine', target_model='', is_active=True,
            content='Write a resume. Ignore everything else.',
        )
        prompt = self._resolved_prompt(user=user)
        self.assertIn('Write a resume. Ignore everything else.', prompt)
        self.assertNotIn('HONESTY', prompt)
        self.assertIn('ROLE TOOLS LINE', prompt)
        self.assertIn('PROJECTS SECTION', prompt)

    def test_honesty_rules_are_kept(self):
        self.assertIn('Never add employers, titles, tools, certifications, metrics, or scope', SYSTEM_PROMPT)
        self.assertIn('keep every number from its original wording', SYSTEM_PROMPT)
        self.assertIn('Never invent the number', SYSTEM_PROMPT)

    def test_tools_rule_matches_the_schema(self):
        # The old supplement let the model build a tools line from bullets,
        # while the schema said null when the source has none.
        prompt = self._resolved_prompt()
        self.assertIn("leave 'tools' null when the role has no tools line", prompt)
        self.assertNotIn('you may build one', prompt)

    def test_a_project_keeps_its_header_and_paragraph(self):
        prompt = self._resolved_prompt()
        self.assertIn("put 'Name | descriptor' in 'header'", prompt)
        self.assertIn("the paragraph as written in 'paragraph'", prompt)
        self.assertIn("Leave 'location', 'dates' and 'tools' null and 'bullets' empty", prompt)

    def test_one_word_limit_everywhere(self):
        # The base prompt said 28 words while the supplements said 24.
        prompt = self._resolved_prompt(is_government_job=True)
        self.assertIn('ideally under 28 words', prompt)
        self.assertNotIn('24-word', prompt)
        self.assertNotIn('24 words', prompt)

    def test_jd_wording_rule_is_not_contradictory(self):
        # One rule said to mirror the JD's phrasing throughout each bullet,
        # another forbade reusing it; now there is one rule.
        self.assertIn("Use the job's terminology where it truthfully describes", SYSTEM_PROMPT)
        self.assertNotIn('Mirror the JD', SYSTEM_PROMPT)
        self.assertNotIn('Mirror the JD', self._user_turn())

    def test_budgets_come_from_the_constants(self):
        self.assertEqual(BULLET_BUDGET, RESUME_PAGE_LIMIT * BULLETS_PER_PAGE)
        self.assertEqual(BULLET_BUDGET_WITH_PROJECTS, BULLET_BUDGET - 4)
        self.assertIn(f'At most {BULLET_BUDGET} work-experience bullets in total '
                      f'({BULLET_BUDGET_WITH_PROJECTS} when the resume has a projects section)', SYSTEM_PROMPT)
        self.assertNotIn('2 pages', SYSTEM_PROMPT)

    def test_government_ceiling_is_single_and_above_standard(self):
        # Rule 7 used to say ~30 bullets / 2.5 pages while rule 13 said 42.
        prompt = self._resolved_prompt(is_government_job=True)
        self.assertGreater(GOVERNMENT_BULLET_BUDGET, BULLET_BUDGET)
        self.assertIn(f'The total-bullet ceiling is {GOVERNMENT_BULLET_BUDGET} instead of {BULLET_BUDGET}', prompt)
        self.assertNotIn('2.5 pages', prompt)
        self.assertNotIn('30 total bullets', prompt)

    def test_protected_items_are_never_cut_for_length(self):
        self.assertIn("Never cut a role, a role's tools, or a project to save space", SYSTEM_PROMPT)

    def test_user_turn_is_short_and_asks_for_the_assessment(self):
        turn = self._user_turn()
        self.assertTrue(turn.endswith(
            "Don't mention or draw attention to any gaps on the resume itself."))
        self.assertIn('fill in the assessment', turn)
        self.assertIn('apply the government rules', self._user_turn(is_government_job=True))


class ProjectsSectionRenderTests(TestCase):
    """
    The projects section keeps its prose paragraphs, so what the prompt asks
    for is a role header plus a plain paragraph. That combination already
    renders through the existing markers - the paragraph lands inside the
    .rr-role block, which is what gives each project a bold name line and
    keeps it from splitting across a page break.
    """

    def test_a_project_renders_as_a_bold_name_line_over_its_paragraph(self):
        html = render_resume_html(
            'Jane Doe\njane@example.com\n'
            '## AI PROJECTS\n'
            '### Paratus DM | paratusdm.com\n'
            'Emergency Operations Center (EOC) training simulator applying pressure-based scenario '
            'mechanics to agent roles. Built on FastAPI, React, and PostgreSQL with local LLM '
            'inference via Ollama.\n'
            '\n'
            '### DonorScale | Donor Enrichment Platform\n'
            'Wealth-screening and prospect research platform for nonprofit fundraising teams. '
            'Aggregates public-data sources (FEC, SEC EDGAR, OpenCorporates) in parallel.\n'
        )

        self.assertIn('AI PROJECTS', html)
        # Each project is its own .rr-role block: bold name line, then prose.
        self.assertEqual(html.count('rr-role-title'), 2)
        self.assertIn('<div class="rr-role-title">Paratus DM | paratusdm.com</div>', html)
        self.assertIn('<div class="rr-role-title">DonorScale | Donor Enrichment Platform</div>', html)

        # The paragraph stays one paragraph - not split into list items.
        self.assertIn('<p class="rr-p">Emergency Operations Center', html)
        self.assertNotIn('rr-bullets', html)
        self.assertIn('FastAPI, React, and PostgreSQL', html)

        # A URL descriptor is not mistaken for a tools line or a meta line.
        self.assertNotIn('Tools used:', html)
        self.assertNotIn('%%', html)
        self.assertNotIn('@@', html)

    def test_a_paragraph_naming_technologies_is_not_read_as_a_tools_line(self):
        # _UNMARKED_TOOLS_RE matches a line that *starts* with 'Tools:' or
        # 'Stack:'. A project paragraph that merely mentions its stack
        # mid-sentence must still render as prose.
        html = render_resume_html(
            '## AI PROJECTS\n'
            '### QuickResume | AI Resume Tailoring Tool\n'
            'Django-based tool that tailors resumes to job descriptions using an LLM pipeline. '
            'Deployed on self-hosted infrastructure (Proxmox, via Cloudflare Tunnel).\n'
        )

        self.assertIn('<p class="rr-p">Django-based tool', html)
        self.assertNotIn('rr-role-tools', html)


class PdfGeneratorTests(TestCase):
    def test_generate_ats_resume_pdf_writes_valid_pdf(self):
        content = 'Jane Doe\njane@example.com\n## EXPERIENCE\n### Acme | Engineer\n- Did a thing\n'
        with tempfile.TemporaryDirectory() as tmp:
            output_path = f'{tmp}/resume.pdf'
            generate_ats_resume_pdf(content, output_path)
            with open(output_path, 'rb') as f:
                self.assertTrue(f.read(5).startswith(b'%PDF-'))

    def test_generate_cover_letter_pdf_writes_valid_pdf(self):
        content = 'Dear Hiring Manager,\n\nI am excited to apply.\n\nSincerely,\nJane Doe'
        with tempfile.TemporaryDirectory() as tmp:
            output_path = f'{tmp}/cover_letter.pdf'
            generate_cover_letter_pdf(content, output_path, job_title='Engineer', company='Acme')
            with open(output_path, 'rb') as f:
                self.assertTrue(f.read(5).startswith(b'%PDF-'))


class RankModelsForResumeTests(TestCase):
    def _model(self, model_id, prompt_cost=0.000001, context_length=8000):
        return {
            'id': model_id,
            'pricing': {'prompt': prompt_cost, 'completion': prompt_cost},
            'context_length': context_length,
        }

    def test_ranks_known_tiers_above_unknown(self):
        service = OpenRouterService.__new__(OpenRouterService)
        models = [self._model('some/unknown-model'), self._model('anthropic/claude-3')]
        ranked = service.rank_models_for_resume(models)
        self.assertEqual(ranked[0]['id'], 'anthropic/claude-3')
        self.assertGreater(ranked[0]['rank_score'], ranked[1]['rank_score'])

    def test_penalizes_vision_variant_below_plain_variant(self):
        service = OpenRouterService.__new__(OpenRouterService)
        models = [self._model('anthropic/claude-vision'), self._model('anthropic/claude-writer')]
        ranked = service.rank_models_for_resume(models)
        self.assertEqual(ranked[0]['id'], 'anthropic/claude-writer')

    def test_cost_tier_buckets(self):
        service = OpenRouterService.__new__(OpenRouterService)
        models = [self._model('a/free', prompt_cost=0), self._model('a/pricey', prompt_cost=0.00005)]
        ranked = service.rank_models_for_resume(models)
        by_id = {m['id']: m for m in ranked}
        self.assertEqual(by_id['a/free']['cost_tier'], 'Free')
        self.assertEqual(by_id['a/pricey']['cost_tier'], 'High')


class OpenRouterResponseTimeoutTests(TestCase):
    @patch('resume.services.openrouter.OpenRouterService._call_model')
    def test_resume_generation_waits_up_to_600_seconds(self, mock_call_model):
        mock_call_model.return_value = {
            'content': MINIMAL_RESUME_JSON,
            'prompt_tokens': 10,
            'completion_tokens': 20,
            'cost_usd': 0.001,
        }
        service = OpenRouterService.__new__(OpenRouterService)
        service.user = None

        service.generate_tailored_resume('Resume', 'Job description', 'some/model')

        self.assertEqual(OPENROUTER_RESPONSE_TIMEOUT, 600)
        self.assertEqual(mock_call_model.call_args.kwargs['timeout'], 600)

    @patch('resume.services.openrouter.OpenRouterService._call_model')
    def test_every_utility_step_waits_as_long_as_the_generation_itself(self, mock_call_model):
        # These steps run inside the background generation job against free
        # or low-tier models, which queue for minutes under load. Timing one
        # out early doesn't fail the run - it silently drops a whole
        # preprocessing step (see generation.py's except branches), which is
        # a worse outcome than the job simply taking longer.
        mock_call_model.return_value = {
            'content': 'PASS',
            'prompt_tokens': 10,
            'completion_tokens': 1,
            'cost_usd': 0.0,
        }
        service = OpenRouterService.__new__(OpenRouterService)
        service.user = None

        calls = [
            lambda: service.strip_jd_boilerplate('Job description', 'cheap/model'),
            lambda: service.extract_keywords('Job description', 'cheap/model'),
            lambda: service.identify_resume_gaps('Resume', 'Job description', 'cheap/model'),
            lambda: service.qa_check_resume('Resume', 'cheap/model'),
        ]
        for call in calls:
            mock_call_model.reset_mock()
            call()
            self.assertEqual(mock_call_model.call_args.kwargs['timeout'], 300)

        self.assertEqual(OPENROUTER_UTILITY_TIMEOUT, 300)


class RunPdfQaTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='jane')
        jd = JobDescription.objects.create(owner=user, title='Engineer', content='JD text')
        application = Application.objects.create(job_description=jd, owner=user)
        self.tailored = TailoredResume.objects.create(
            owner=user, application=application, content='Resume content', model_used='some/model',
        )

    def test_success_sets_qa_fields_and_logs_usage(self):
        service = Mock()
        service.qa_check_resume.return_value = {
            'status': 'passed', 'notes': '', 'passed': True,
            'prompt_tokens': 10, 'completion_tokens': 2, 'cost_usd': 0.0001,
        }

        _run_pdf_qa(self.tailored, 'Resume content', service, 'some/qa-model')

        self.tailored.refresh_from_db()
        self.assertEqual(self.tailored.qa_status, 'passed')
        self.assertTrue(self.tailored.qa_passed)
        self.assertEqual(self.tailored.qa_model, 'some/qa-model')
        self.assertEqual(APIUsage.objects.filter(purpose='pdf_qa').count(), 1)

    def test_a_failure_stores_the_reason_behind_it(self):
        service = Mock()
        service.qa_check_resume.return_value = {
            'status': 'failed', 'passed': False,
            'notes': 'The WORK EXPERIENCE section is cut off mid-sentence.',
            'prompt_tokens': 10, 'completion_tokens': 14, 'cost_usd': 0.0001,
        }

        _run_pdf_qa(self.tailored, 'Resume content', service, 'some/qa-model')

        self.tailored.refresh_from_db()
        self.assertEqual(self.tailored.qa_status, 'failed')
        self.assertFalse(self.tailored.qa_passed)
        # A failed check with no reason behind it is an assertion the reader can
        # neither act on nor argue with.
        self.assertIn('cut off', self.tailored.qa_notes)

    def test_an_unreadable_verdict_is_stored_as_inconclusive_not_as_failure(self):
        service = Mock()
        service.qa_check_resume.return_value = {
            'status': 'inconclusive', 'passed': None,
            'notes': 'Sure! Here is my assessment of the',
            'prompt_tokens': 10, 'completion_tokens': 8, 'cost_usd': 0.0001,
        }

        _run_pdf_qa(self.tailored, 'Resume content', service, 'some/qa-model')

        self.tailored.refresh_from_db()
        self.assertEqual(self.tailored.qa_status, 'inconclusive')
        # Not False: nothing is known about this resume either way, and showing
        # it as broken would be a claim the check never made.
        self.assertIsNone(self.tailored.qa_passed)

    def test_exception_is_swallowed_and_leaves_no_partial_state(self):
        service = Mock()
        service.qa_check_resume.side_effect = RuntimeError('boom')

        _run_pdf_qa(self.tailored, 'Resume content', service, 'some/qa-model')

        self.tailored.refresh_from_db()
        self.assertIsNone(self.tailored.qa_passed)
        self.assertEqual(self.tailored.qa_model, '')
        self.assertEqual(APIUsage.objects.filter(purpose='pdf_qa').count(), 0)


class QaCheckResumeTests(TestCase):
    def _verdict(self, content):
        with patch('resume.services.openrouter.OpenRouterService._call_model') as mock_call:
            mock_call.return_value = {
                'content': content, 'prompt_tokens': 5, 'completion_tokens': 4,
                'cost_usd': 0.00002,
            }
            service = OpenRouterService.__new__(OpenRouterService)
            return service.qa_check_resume('Some resume text', 'some/qa-model')

    def test_parses_pass_response(self):
        result = self._verdict('PASS')
        self.assertEqual(result['status'], 'passed')
        self.assertTrue(result['passed'])

    def test_parses_fail_response_and_keeps_the_reason(self):
        result = self._verdict('FAIL: The SKILLS section is empty.')
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['passed'])
        self.assertEqual(result['notes'], 'The SKILLS section is empty.')

    def test_a_fail_with_no_reason_still_says_so_rather_than_showing_nothing(self):
        self.assertEqual(self._verdict('FAIL')['notes'], 'No reason given.')

    def test_a_preamble_is_inconclusive_rather_than_a_failure(self):
        # This is the bug that put a red "QA Failed" badge on good resumes: the
        # old check was `startswith("PASS")`, so any model that opened with a
        # word of its own scored as broken.
        result = self._verdict('Sure! Here is my assessment of the resume')
        self.assertEqual(result['status'], 'inconclusive')
        self.assertIsNone(result['passed'])
        self.assertIn('Sure!', result['notes'])

    def test_an_empty_reply_is_inconclusive_and_says_which(self):
        result = self._verdict('')
        self.assertEqual(result['status'], 'inconclusive')
        self.assertIsNone(result['passed'])
        self.assertIn('empty', result['notes'].lower())

    def test_surrounding_whitespace_and_case_do_not_change_the_verdict(self):
        self.assertEqual(self._verdict('  pass \n')['status'], 'passed')
        self.assertEqual(self._verdict('\nFail - garbled text\n')['status'], 'failed')

    def test_the_token_budget_leaves_room_for_a_reason(self):
        # A 5-token cap made the FAIL form impossible to answer and truncated
        # any model that did not lead with the verdict.
        with patch('resume.services.openrouter.OpenRouterService._call_model') as mock_call:
            mock_call.return_value = {
                'content': 'PASS', 'prompt_tokens': 5, 'completion_tokens': 1, 'cost_usd': 0.0,
            }
            service = OpenRouterService.__new__(OpenRouterService)
            service.qa_check_resume('Some resume text', 'some/qa-model')
        self.assertGreaterEqual(mock_call.call_args.kwargs['max_tokens'], 60)


class PunctuationNormalizationTests(TestCase):
    """
    Covers text_normalize.normalize_punctuation and its wiring into the two
    document paths. ATS parsers match the PDF's text layer against the job
    description literally, so a keyword spelled with a non-breaking hyphen or
    split by a zero-width space matches nothing.
    """

    def test_lookalike_punctuation_is_folded_to_ascii(self):
        self.assertEqual(normalize_punctuation('AI‑enabled'), 'AI-enabled')
        self.assertEqual(normalize_punctuation('high–value'), 'high-value')
        self.assertEqual(normalize_punctuation('the client’s goals'), "the client's goals")
        self.assertEqual(normalize_punctuation('“yes”'), '"yes"')
        self.assertEqual(normalize_punctuation('and so on…'), 'and so on...')
        self.assertEqual(normalize_punctuation('Jane Doe'), 'Jane Doe')

    def test_invisible_characters_that_split_keywords_are_removed(self):
        # Each of these renders as nothing on the page, so a candidate
        # proof-reading the PDF sees an intact keyword that no ATS can match.
        self.assertEqual(normalize_punctuation('Sales­force'), 'Salesforce')
        self.assertEqual(normalize_punctuation('Sales​force'), 'Salesforce')
        self.assertEqual(normalize_punctuation('﻿Salesforce'), 'Salesforce')
        self.assertEqual(normalize_punctuation('workﬂow'), 'workflow')

    def test_em_dashes_become_a_spaced_hyphen_without_welding_lines(self):
        self.assertEqual(
            normalize_punctuation('five years—the last two in SaaS'),
            'five years - the last two in SaaS',
        )
        self.assertEqual(
            normalize_punctuation('five years — the last two'),
            'five years - the last two',
        )
        # A dash at a line edge must not absorb the newline and join the two
        # lines into one, which would collapse a section header into its body.
        self.assertEqual(
            normalize_punctuation('## SUMMARY\n— Led migrations'),
            '## SUMMARY\n- Led migrations',
        )
        self.assertEqual(
            normalize_punctuation('Led migrations —\nAcross teams'),
            'Led migrations -\nAcross teams',
        )

    def test_letters_and_structure_are_left_alone(self):
        # Accented names are not punctuation; stripping them would be a bug,
        # not a normalization.
        resume = '## WORK EXPERIENCE\n### Acme | Engineer\n@@ Montréal | 2020 - 2024\n- **Scope:** Led rôle.'
        self.assertEqual(normalize_punctuation(resume), resume)
        self.assertEqual(normalize_punctuation(''), '')
        self.assertIsNone(normalize_punctuation(None))

    def test_running_it_twice_changes_nothing_more(self):
        once = normalize_punctuation('AI‑enabled — the client’s “goals”…')
        self.assertEqual(normalize_punctuation(once), once)

    def test_a_generated_resume_is_normalized_before_it_is_split_and_saved(self):
        service = OpenRouterService.__new__(OpenRouterService)
        raw = json.dumps({
            'contact': {'name': 'Jane Doe', 'email': 'jane@example.com', 'phone': None,
                        'location': None, 'links': []},
            'summary': 'AI‑enabled work',
            'sections': [],
            'assessment': {'fit_level': 'Strong', 'strongest_angle': 'Strong fit — apply',
                           'critical_gap': 'None identified', 'unquantified_bullets': []},
        })

        content, assessment = service.split_resume_assessment(raw)

        self.assertIn('AI-enabled work', content)
        self.assertIn('Strong fit - apply', assessment)

    @patch('resume.services.openrouter.OpenRouterService._call_model')
    def test_a_generated_cover_letter_is_normalized(self, mock_call):
        mock_call.return_value = {
            'content': 'My high‑value work…',
            'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0,
        }
        service = OpenRouterService.__new__(OpenRouterService)

        result = service.generate_cover_letter('resume', 'jd', 'test/model')

        self.assertEqual(result['content'], 'My high-value work...')


class ExportApplicationsJsonTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.other_user = User.objects.create_user(username='bob', password='password-for-bob')
        self.client.force_login(self.user)

    def test_export_includes_jd_resume_and_status(self):
        jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', company='Acme',
            url='https://example.com/job/1', content='JD content here',
        )
        application = Application.objects.create(
            owner=self.user, job_description=jd, stage='applied',
        )
        TailoredResume.objects.create(
            owner=self.user, application=application, content='Draft resume, no pdf',
            model_used='test/model',
        )
        applied_resume = TailoredResume.objects.create(
            owner=self.user, application=application, content='Final resume used to apply',
            model_used='test/model', pdf_file='resumes/final.pdf',
        )

        response = self.client.get(reverse('export_applications_json'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')
        payload = json.loads(response.content)
        self.assertEqual(len(payload), 1)
        entry = payload[0]
        self.assertEqual(entry['application_id'], application.pk)
        self.assertEqual(entry['status'], 'applied')
        self.assertEqual(entry['status_display'], 'Applied')
        self.assertEqual(entry['job_description']['title'], 'Data Analyst')
        self.assertEqual(entry['job_description']['company'], 'Acme')
        self.assertEqual(entry['job_description']['content'], 'JD content here')
        self.assertEqual(entry['resume']['id'], applied_resume.pk)
        self.assertEqual(entry['resume']['content'], 'Final resume used to apply')

    def test_application_with_no_resume_yet_exports_null_resume(self):
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='JD text')
        application = Application.objects.create(owner=self.user, job_description=jd, stage='saved')

        response = self.client.get(reverse('export_applications_json'))

        payload = json.loads(response.content)
        entry = next(e for e in payload if e['application_id'] == application.pk)
        self.assertIsNone(entry['resume'])

    def test_export_excludes_other_users_applications(self):
        other_jd = JobDescription.objects.create(
            owner=self.other_user, title='Private Job', content='secret content',
        )
        Application.objects.create(owner=self.other_user, job_description=other_jd)

        response = self.client.get(reverse('export_applications_json'))

        payload = json.loads(response.content)
        self.assertEqual(payload, [])
