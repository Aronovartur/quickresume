from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from advisor.models import AdvisorSession
from advisor.services.agent import run_turn
from advisor.services.prompts import build_system_prompt
from advisor.services.tools import _format_pay, _humanize_ago, dispatch_tool
from resume.models import Application, ApplicationLogEntry, JobDescription
from surveillance.models import Job


class _StubUser:
    def __init__(self, user_id):
        self.id = user_id


class _StubSession:
    def __init__(self, user_id, linked_application=None):
        self.owner = _StubUser(user_id)
        self.linked_application = linked_application


class FormatPayTests(TestCase):
    def _job(self, **kwargs):
        return Job(**kwargs)

    def test_range_when_min_and_max_differ(self):
        job = self._job(pay_min=Decimal('80000'), pay_max=Decimal('100000'), pay_period=Job.PAY_PERIOD_YEAR)
        self.assertEqual(_format_pay(job), 'USD 80,000–100,000 / Per Year')

    def test_single_value_when_min_equals_max(self):
        job = self._job(pay_min=Decimal('50'), pay_max=Decimal('50'), pay_period=Job.PAY_PERIOD_HOUR)
        self.assertEqual(_format_pay(job), 'USD 50 / Per Hour')

    def test_single_value_when_only_one_bound_set(self):
        job = self._job(pay_min=Decimal('90000'), pay_period=Job.PAY_PERIOD_YEAR)
        self.assertEqual(_format_pay(job), 'USD 90,000 / Per Year')

    def test_falls_back_to_pay_raw_when_no_bounds(self):
        job = self._job(pay_raw='Competitive salary')
        self.assertEqual(_format_pay(job), 'Competitive salary')

    def test_defaults_currency_to_usd(self):
        job = self._job(pay_min=Decimal('100'), pay_period=Job.PAY_PERIOD_HOUR)
        self.assertTrue(_format_pay(job).startswith('USD '))

    def test_omits_suffix_when_no_period(self):
        job = self._job(pay_min=Decimal('100000'))
        self.assertEqual(_format_pay(job), 'USD 100,000')


class HumanizeAgoTests(TestCase):
    def test_none_returns_empty_string(self):
        self.assertEqual(_humanize_ago(None), '')

    def test_today(self):
        self.assertEqual(_humanize_ago(timezone.now()), 'today')

    def test_one_day_ago_is_singular(self):
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=1)), '1 day ago')

    def test_days_ago(self):
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=5)), '5 days ago')

    def test_month_boundary(self):
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=30)), '1 month ago')
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=65)), '2 months ago')

    def test_year_boundary(self):
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=365)), '1 year ago')
        self.assertEqual(_humanize_ago(timezone.now() - timedelta(days=800)), '2 years ago')


class DispatchToolTests(TestCase):
    def test_unknown_tool_returns_error(self):
        result = dispatch_tool('not_a_real_tool', {}, session=None)
        self.assertEqual(result, {'error': 'Unknown tool "not_a_real_tool"'})

    @patch.dict('advisor.services.tools._HANDLERS', {'boom': lambda **kwargs: 1 / 0}, clear=False)
    def test_handler_exception_is_swallowed_into_error_dict(self):
        result = dispatch_tool('boom', {}, session=None)
        self.assertIn('error', result)


class UpdateApplicationStageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.other_user = User.objects.create_user(username='bob', password='password-for-bob')
        self.jd = JobDescription.objects.create(owner=self.user, company='Acme', title='Engineer', content='JD text')
        self.application = Application.objects.create(job_description=self.jd, owner=self.user)
        self.session = type('S', (), {'owner': self.user})()

    def test_moves_to_new_stage(self):
        result = dispatch_tool(
            'update_application_stage',
            {'application_id': self.application.pk, 'stage': 'applied'},
            self.session,
        )
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'applied')
        self.assertEqual(result['stage'], 'Applied')

    def test_rejects_invalid_stage(self):
        result = dispatch_tool(
            'update_application_stage',
            {'application_id': self.application.pk, 'stage': 'not_a_real_stage'},
            self.session,
        )
        self.assertIn('error', result)
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'saved')

    def test_cannot_move_another_users_application(self):
        result = dispatch_tool(
            'update_application_stage',
            {'application_id': self.application.pk, 'stage': 'applied'},
            type('S', (), {'owner': self.other_user})(),
        )
        self.assertIn('error', result)
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'saved')

    @patch('advisor.services.tools.queue_post_mortem_for_application')
    @patch('advisor.services.tools.queue_analysis_for_application')
    def test_moving_to_rejected_queues_analysis(self, mock_analysis, mock_post_mortem):
        dispatch_tool(
            'update_application_stage',
            {'application_id': self.application.pk, 'stage': 'rejected'},
            self.session,
        )
        mock_analysis.assert_called_once()
        mock_post_mortem.assert_called_once()


class AddApplicationLogEntryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.other_user = User.objects.create_user(username='bob', password='password-for-bob')
        self.jd = JobDescription.objects.create(owner=self.user, company='Acme', title='Engineer', content='JD text')
        self.application = Application.objects.create(job_description=self.jd, owner=self.user)
        self.session = type('S', (), {'owner': self.user})()

    def test_adds_log_entry(self):
        result = dispatch_tool(
            'add_application_log_entry',
            {'application_id': self.application.pk, 'content': 'Called the recruiter.'},
            self.session,
        )
        self.assertEqual(result['status'], 'logged')
        self.assertEqual(self.application.log_entries.count(), 1)
        self.assertEqual(self.application.log_entries.first().content, 'Called the recruiter.')

    def test_rejects_empty_content(self):
        result = dispatch_tool(
            'add_application_log_entry',
            {'application_id': self.application.pk, 'content': '   '},
            self.session,
        )
        self.assertIn('error', result)
        self.assertEqual(self.application.log_entries.count(), 0)

    def test_cannot_log_on_another_users_application(self):
        result = dispatch_tool(
            'add_application_log_entry',
            {'application_id': self.application.pk, 'content': 'Sneaky note'},
            type('S', (), {'owner': self.other_user})(),
        )
        self.assertIn('error', result)
        self.assertEqual(self.application.log_entries.count(), 0)


class BuildSystemPromptTests(TestCase):
    @patch('advisor.services.prompts.AppSettings.get')
    def test_includes_background_when_present(self, mock_get):
        mock_get.return_value = 'Five years in backend engineering.'
        prompt = build_system_prompt(_StubSession(1))
        self.assertIn('Five years in backend engineering.', prompt)
        self.assertIn('CANDIDATE BACKGROUND', prompt)

    @patch('advisor.services.prompts.AppSettings.get')
    def test_falls_back_when_no_background(self, mock_get):
        mock_get.return_value = ''
        prompt = build_system_prompt(_StubSession(1))
        self.assertIn('No candidate background is on file yet', prompt)

    @patch('advisor.services.prompts.AppSettings.get')
    def test_mentions_linked_application(self, mock_get):
        mock_get.return_value = ''

        class _StubJD:
            company = 'Acme Corp'
            title = 'Senior Engineer'

        class _StubApplication:
            pk = 42
            job_description = _StubJD()

            def get_stage_display(self):
                return 'Applied'

        prompt = build_system_prompt(_StubSession(1, linked_application=_StubApplication()))
        self.assertIn('application_id=42', prompt)
        self.assertIn('Acme Corp — Senior Engineer', prompt)
        self.assertIn('get_resume_jd_context(42)', prompt)


class RunTurnStreamingTests(TestCase):
    """run_turn is a generator so the view can stream progress to the
    browser: a 'status' event while a tool call is in flight, 'token' events
    for each fragment of the final answer, and a terminal 'result' event."""

    def setUp(self):
        self.user = get_user_model().objects.create(username='tester')
        self.session = AdvisorSession.objects.create(owner=self.user, model_id='test/model')

    @patch('advisor.services.agent.dispatch_tool')
    @patch('advisor.services.agent.OpenRouterService')
    def test_tool_call_status_then_streamed_final_answer(self, mock_service_cls, mock_dispatch):
        mock_dispatch.return_value = {'status': 'shortlisted', 'job_id': 7}
        service = mock_service_cls.return_value

        def fake_stream(messages, model_id, tools, tool_choice='auto'):
            if not any(m.get('role') == 'tool' for m in messages):
                yield {'type': 'tool_call', 'name': 'shortlist_job'}
                yield {
                    'type': 'result', 'content': '', 'tool_calls': [
                        {'id': 'call_1', 'name': 'shortlist_job', 'arguments': {'job_id': 7}},
                    ],
                    'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': Decimal('0.001'),
                }
            else:
                yield {'type': 'content', 'text': 'Sounds '}
                yield {'type': 'content', 'text': 'good!'}
                yield {
                    'type': 'result', 'content': 'Sounds good!', 'tool_calls': [],
                    'prompt_tokens': 20, 'completion_tokens': 8, 'cost_usd': Decimal('0.002'),
                }

        service.ask_with_tools_stream.side_effect = fake_stream

        events = list(run_turn(self.session, 'Shortlist job 7 please'))

        self.assertEqual([e['type'] for e in events], ['status', 'token', 'token', 'result'])
        self.assertEqual(events[0]['text'], 'Shortlisting job…')
        self.assertEqual(events[-1]['reply'], 'Sounds good!')
        self.assertEqual(events[-1]['new_recommendation_ids'], [7])

        roles = list(self.session.messages.order_by('created_at').values_list('role', flat=True))
        self.assertEqual(roles, ['user', 'assistant', 'tool', 'assistant'])

    @patch('advisor.services.agent.OpenRouterService')
    def test_plain_answer_with_no_tool_calls_streams_straight_to_tokens(self, mock_service_cls):
        service = mock_service_cls.return_value

        def fake_stream(messages, model_id, tools, tool_choice='auto'):
            yield {'type': 'content', 'text': 'Hi '}
            yield {'type': 'content', 'text': 'there!'}
            yield {
                'type': 'result', 'content': 'Hi there!', 'tool_calls': [],
                'prompt_tokens': 5, 'completion_tokens': 2, 'cost_usd': Decimal('0.0005'),
            }

        service.ask_with_tools_stream.side_effect = fake_stream

        events = list(run_turn(self.session, 'hello'))

        self.assertEqual([e['type'] for e in events], ['token', 'token', 'result'])
        self.assertEqual(events[-1]['reply'], 'Hi there!')
        self.assertEqual(events[-1]['new_recommendation_ids'], [])

    @patch('advisor.services.agent.OpenRouterService')
    def test_no_model_configured_raises_before_any_event(self, mock_service_cls):
        self.session.model_id = ''
        self.session.save(update_fields=['model_id'])

        with self.assertRaises(ValueError):
            list(run_turn(self.session, 'hello'))


class GovJobToolTests(TestCase):
    def setUp(self):
        from govjobs.models import GovJobPosting
        self.posting_model = GovJobPosting
        self.user = User.objects.create_user('gov', password='x')
        self.session = _StubSession(self.user.id)
        self.session.owner = self.user

    def _posting(self, ext, **kwargs):
        defaults = dict(
            source='gc_jobs', external_id=ext, title=f'Analyst {ext}',
            department_or_ministry='Treasury Board', source_url='https://example.test/x',
            description='python sql reporting', is_active=True,
        )
        defaults.update(kwargs)
        return self.posting_model.objects.create(**defaults)

    def test_search_hides_closed_by_default(self):
        self._posting('1')
        self._posting('2', is_active=False)
        result = dispatch_tool('search_gov_jobs', {}, session=self.session)
        self.assertEqual(result['count'], 1)
        result = dispatch_tool('search_gov_jobs', {'include_closed': True}, session=self.session)
        self.assertEqual(result['count'], 2)

    def test_rank_without_master_resume_reports_error(self):
        self._posting('1')
        result = dispatch_tool('search_gov_jobs', {'rank_by_resume': True}, session=self.session)
        self.assertIn('error', result)

    def test_details_unknown_id(self):
        result = dispatch_tool('get_gov_job_details', {'posting_id': 999}, session=self.session)
        self.assertIn('error', result)


class ApplicationStatsToolTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('stats', password='x')
        self.other = User.objects.create_user('other', password='x')
        self.session = _StubSession(self.user.id)
        self.session.owner = self.user

    def _app(self, owner, stage):
        jd = JobDescription.objects.create(owner=owner, title='T', company='C', content='x')
        return Application.objects.create(owner=owner, job_description=jd, stage=stage)

    def test_counts_only_own_applications_and_reached_stages(self):
        self._app(self.user, 'applied')
        self._app(self.user, 'interview')
        self._app(self.user, 'saved')
        self._app(self.other, 'offer')
        result = dispatch_tool('get_application_stats', {}, session=self.session)
        self.assertEqual(result['total_applications'], 3)
        self.assertEqual(result['sent_applications'], 2)
        self.assertEqual(result['reached_interview_or_later'], 1)
        self.assertEqual(result['offers'], 0)

    def test_empty_account(self):
        result = dispatch_tool('get_application_stats', {}, session=self.session)
        self.assertEqual(result['total_applications'], 0)
        self.assertIsNone(result['interview_rate_percent'])

    def test_my_analysis_empty(self):
        result = dispatch_tool('get_my_analysis', {}, session=self.session)
        self.assertEqual(result['post_mortems'], [])
        self.assertEqual(result['pending_resume_suggestions'], 0)
