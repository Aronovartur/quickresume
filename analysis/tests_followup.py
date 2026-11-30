from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, ApplicationLogEntry, AppSettings, JobDescription
from resume.services.applications import transition_application

from .models import FollowUpDraft
from .services.followup import (
    build_email, infer_pattern, parse_followup, run_followup, validate_recipient,
)
from .services.queue import queue_followup_for_application

SNIPPETS = [
    {'n': 1, 'title': 'Maria Núñez - Senior Technical Recruiter - Acme Corp | LinkedIn',
     'url': 'https://www.linkedin.com/in/maria', 'description': 'Recruiting engineers at Acme Corp.'},
    {'n': 2, 'title': 'Press', 'url': 'https://acme.com/press',
     'description': 'Contact press@acme.com or tom.baker@acme.com for questions.'},
]


class PureHelperTests(TestCase):
    def test_parse_followup_sections(self):
        raw = ('===RECIPIENT_NAME===\nMaria Nunez\n===RECIPIENT_SOURCE===\n1\n'
               '===SUBJECT===\nHi\n===BODY===\n{{GREETING}}\nline\n{{SIGNATURE}}')
        fields = parse_followup(raw)
        self.assertEqual(fields['recipient_name'], 'Maria Nunez')
        self.assertEqual(fields['recipient_source'], '1')
        self.assertTrue(fields['body'].startswith('{{GREETING}}'))
        self.assertEqual(fields['recipient_title'], '')

    def test_build_email_patterns_and_accents(self):
        self.assertEqual(build_email('Maria Núñez', 'first.last', 'acme.com'), 'maria.nunez@acme.com')
        self.assertEqual(build_email('Maria Núñez', 'flast', 'acme.com'), 'mnunez@acme.com')
        self.assertEqual(build_email('Jean-Luc Van Der Berg', 'first_last', 'acme.com'), 'jeanluc_berg@acme.com')

    def test_build_email_needs_two_names_and_a_domain(self):
        self.assertEqual(build_email('Maria', 'first.last', 'acme.com'), '')
        self.assertEqual(build_email('Maria Nunez', 'first.last', ''), '')

    def test_infer_pattern_ignores_generic_mailboxes(self):
        self.assertEqual(infer_pattern(SNIPPETS, 'acme.com'), 'first.last')
        self.assertEqual(infer_pattern(SNIPPETS, 'other.com'), '')
        only_generic = [{'title': '', 'description': 'press@acme.com info@acme.com'}]
        self.assertEqual(infer_pattern(only_generic, 'acme.com'), '')

    def test_validate_recipient_accepts_supported_person(self):
        self.assertIsNotNone(validate_recipient('Maria Nunez', '1', SNIPPETS, 'Acme Corp'))

    def test_validate_recipient_rejects_fabrication(self):
        self.assertIsNone(validate_recipient('Jane Doe', '1', SNIPPETS, 'Acme Corp'))
        self.assertIsNone(validate_recipient('Maria Nunez', '9', SNIPPETS, 'Acme Corp'))
        self.assertIsNone(validate_recipient('Maria Nunez', '', SNIPPETS, 'Acme Corp'))
        self.assertIsNone(validate_recipient('Maria', '1', SNIPPETS, 'Acme Corp'))

    def test_validate_recipient_rejects_other_company(self):
        self.assertIsNone(validate_recipient('Maria Nunez', '1', SNIPPETS, 'Globex'))


class RunFollowupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('jane', password='x', first_name='Jane', last_name='Roe')
        AppSettings.set('followup_drafts_enabled', '1', user=self.user)
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme Corp', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd, stage='applied')
        self.raw = ('===RECIPIENT_NAME===\nMaria Núñez\n===RECIPIENT_TITLE===\nSenior Technical Recruiter\n'
                    '===RECIPIENT_SOURCE===\n1\n===SUBJECT===\nEngineer application\n'
                    '===BODY===\n{{GREETING}}\nChecking in.\n{{SIGNATURE}}')

    def _run(self, raw, snippets=SNIPPETS, domain='acme.com'):
        service = MagicMock()
        service.ask.return_value = {'content': raw}
        with patch('analysis.services.followup._model_id', return_value='m'), \
             patch('analysis.services.followup.gather_research', return_value=(domain, snippets)), \
             patch('analysis.services.followup.OpenRouterService', return_value=service):
            return run_followup(self.application, self.user)

    def test_builds_address_from_validated_recipient_and_seen_pattern(self):
        result = self._run(self.raw)
        self.assertEqual(result['recipient_email'], 'maria.nunez@acme.com')
        self.assertEqual(result['confidence'], 'medium')
        self.assertTrue(result['body'].startswith('Hi Maria,'))
        self.assertTrue(result['body'].rstrip().endswith('Jane Roe'))

    def test_unsupported_recipient_is_dropped(self):
        result = self._run(self.raw.replace('Maria Núñez', 'Jane Doe'))
        self.assertEqual(result['recipient_email'], '')
        self.assertEqual(result['confidence'], 'none')
        self.assertTrue(result['body'].startswith('Hello,'))

    def test_low_confidence_when_pattern_not_seen(self):
        result = self._run(self.raw, snippets=SNIPPETS[:1])
        self.assertEqual(result['recipient_email'], 'maria.nunez@acme.com')
        self.assertEqual(result['confidence'], 'low')

    def test_no_domain_means_no_address(self):
        result = self._run(self.raw, domain='')
        self.assertEqual(result['recipient_email'], '')

    def test_missing_model_is_reported(self):
        with patch('analysis.services.followup._model_id', return_value=''):
            self.assertIn('error', run_followup(self.application, self.user))

    def test_empty_body_is_an_error(self):
        self.assertIn('error', self._run('===SUBJECT===\nHi'))


class QueueAndViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('jane', password='x')
        self.other = User.objects.create_user('bob', password='x')
        AppSettings.set('followup_drafts_enabled', '1', user=self.user)
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd)

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_queue_dedupes_pending_draft(self, _launch):
        first = queue_followup_for_application(self.application)
        self.assertEqual(queue_followup_for_application(self.application).pk, first.pk)
        self.assertEqual(FollowUpDraft.objects.count(), 1)
        self.assertGreater(first.send_after, timezone.localdate())

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_queue_skips_application_without_company(self, _launch):
        self.application.job_description.company = ''
        self.application.job_description.save()
        self.assertIsNone(queue_followup_for_application(self.application))

    @patch('resume.services.applications.launch_analysis_queue_worker')
    def test_moving_to_applied_queues_one_draft(self, _launch):
        with self.captureOnCommitCallbacks(execute=True):
            transition_application(self.application, 'applied', source='manual', actor=self.user)
        self.assertEqual(self.application.followup_drafts.count(), 1)
        with self.captureOnCommitCallbacks(execute=True):
            transition_application(self.application, 'interview', source='manual', actor=self.user)
            transition_application(self.application, 'applied', source='manual', actor=self.user)
        self.assertEqual(self.application.followup_drafts.count(), 1)

    def _draft(self, owner):
        return FollowUpDraft.objects.create(
            owner=owner, application=self.application, status='completed',
            recipient_email='a@acme.com', subject='s', body='b',
        )

    def test_mark_sent_logs_once_and_is_owner_scoped(self):
        draft = self._draft(self.user)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reverse('analysis_followup_sent', args=[draft.pk])).status_code, 404)
        self.client.force_login(self.user)
        for _ in range(2):
            self.client.post(reverse('analysis_followup_sent', args=[draft.pk]))
        draft.refresh_from_db()
        self.assertIsNotNone(draft.sent_at)
        self.assertEqual(ApplicationLogEntry.objects.filter(application=self.application).count(), 1)

    def test_detail_page_renders_draft(self):
        self._draft(self.user)
        self.application.stage = 'applied'
        self.application.save()
        self.client.force_login(self.user)
        response = self.client.get(reverse('application_detail', args=[self.application.pk]))
        self.assertContains(response, 'Follow-up Email')
        self.assertContains(response, 'mailto:a%40acme.com')

    def test_dismiss_hides_draft(self):
        draft = self._draft(self.user)
        self.client.force_login(self.user)
        self.client.post(reverse('analysis_followup_dismiss', args=[draft.pk]))
        draft.refresh_from_db()
        self.assertTrue(draft.dismissed)


class ApplicationDetailTabsTests(TestCase):
    def setUp(self):
        from resume.models import MasterResume, TailoredResume
        self.user = User.objects.create_user('tabs', password='x')
        AppSettings.set('followup_drafts_enabled', '1', user=self.user)
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd, stage='applied')
        master = MasterResume.objects.create(owner=self.user, name='M', content='c')
        self.resume = TailoredResume.objects.create(
            owner=self.user, master_resume=master, application=self.application,
            content='resume', model_used='m',
        )
        self.client.force_login(self.user)

    def test_page_has_every_tab_panel_and_balanced_markup(self):
        html = self.client.get(reverse('application_detail', args=[self.application.pk])).content.decode()
        for name in ('overview', 'resume', 'followup', 'activity', 'interviews'):
            self.assertIn(f'id="tab-{name}"', html)
            self.assertIn(f'data-tab="{name}"', html)
        self.assertEqual(html.count('<div'), html.count('</div>'))

    def test_links_to_edit_the_newest_resume(self):
        response = self.client.get(reverse('application_detail', args=[self.application.pk]))
        edit = reverse('tailored_resume_edit', args=[self.resume.pk])
        self.assertContains(response, f'href="{edit}"', count=2)
        self.assertContains(response, reverse('tailoring_editor', args=[self.resume.pk]))
        self.assertContains(response, reverse('resume_designer', args=[self.resume.pk]))


class FollowupToggleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('off', password='x')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd)
        self.client.force_login(self.user)

    def test_off_by_default_queues_nothing(self):
        self.assertIsNone(queue_followup_for_application(self.application))
        with patch('resume.services.applications.launch_analysis_queue_worker'), \
             self.captureOnCommitCallbacks(execute=True):
            transition_application(self.application, 'applied', source='manual', actor=self.user)
        self.assertEqual(FollowUpDraft.objects.count(), 0)

    def test_run_followup_makes_no_calls_when_off(self):
        with patch('analysis.services.followup.gather_research') as research, \
             patch('analysis.services.followup.OpenRouterService') as service:
            result = run_followup(self.application, self.user)
        self.assertIn('error', result)
        research.assert_not_called()
        service.assert_not_called()

    def test_manual_run_is_refused_when_off(self):
        self.client.post(reverse('analysis_followup_run', args=[self.application.pk]))
        self.assertEqual(FollowUpDraft.objects.count(), 0)

    def test_tab_hidden_when_off_but_shown_for_existing_draft(self):
        url = reverse('application_detail', args=[self.application.pk])
        self.assertNotContains(self.client.get(url), 'id="tab-followup"')
        FollowUpDraft.objects.create(
            owner=self.user, application=self.application, status='completed', subject='s', body='b',
        )
        response = self.client.get(url)
        self.assertContains(response, 'id="tab-followup"')
        self.assertNotContains(response, reverse('analysis_followup_run', args=[self.application.pk]))

    def test_settings_page_saves_toggle(self):
        from resume.views import settings_view  # noqa: F401  (import check only)
        response = self.client.get(reverse('settings'))
        self.assertContains(response, 'followup_drafts_enabled')
        form = {'gmail_auto_accept': 'on', 'followup_drafts_enabled': 'on'}
        self.client.post(reverse('settings'), form)
        self.assertEqual(AppSettings.get('followup_drafts_enabled', '', user=self.user), '1')
        self.client.post(reverse('settings'), {'gmail_auto_accept': 'on'})
        self.assertEqual(AppSettings.get('followup_drafts_enabled', '', user=self.user), '')
