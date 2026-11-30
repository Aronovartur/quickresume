from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from resume.models import (
    Application, ApplicationLogEntry, AppSettings, JobDescription, MasterResume, TailoredResume,
)

from .models import AnalysisRun, PostMortem, Suggestion
from .services.post_mortem import build_messages as build_post_mortem_messages
from .services.post_mortem import parse_post_mortem, run_post_mortem
from .services.queue import queue_analysis_for_application, queue_post_mortem_for_application
from .services.suggestions import parse_suggestions, run_analysis


class ModelDefaultsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )
        self.job_description = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )

    def test_run_defaults_to_queued_status(self):
        run = AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume, job_description=self.job_description,
        )
        self.assertEqual(run.status, AnalysisRun.STATUS_QUEUED)
        self.assertIn(str(run.job_description), str(run))

    def test_suggestion_defaults_to_pending(self):
        run = AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume, job_description=self.job_description,
        )
        suggestion = Suggestion.objects.create(
            run=run, suggested_bullet='**Cost Reduction:** Cut spend by 10%.',
            rationale='Addresses the JD\'s cost-efficiency requirement.',
            grounding=Suggestion.GROUNDING_EXISTING,
        )
        self.assertEqual(suggestion.status, Suggestion.STATUS_PENDING)

    def test_runs_ordered_newest_first(self):
        older = AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume, job_description=self.job_description,
        )
        newer = AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume, job_description=self.job_description,
        )
        self.assertEqual(list(AnalysisRun.objects.all()), [newer, older])


class ParseSuggestionsTests(TestCase):
    def test_empty_string_returns_no_suggestions(self):
        self.assertEqual(parse_suggestions(''), [])

    def test_parses_well_formed_multi_block_response(self):
        raw = (
            "===SUGGESTION===\n"
            "ROLE_HINT: Acme Corp | Analyst\n"
            "GROUNDING: existing_content\n"
            "BULLET: **Cost Reduction:** Cut vendor spend by 12% through contract renegotiation.\n"
            "RATIONALE: JD asks for cost-efficiency; role's tools line already lists procurement software.\n"
            "===SUGGESTION===\n"
            "ROLE_HINT: \n"
            "GROUNDING: needs_confirmation\n"
            "BULLET: Do you have experience with SQL? If so, describe scale and outcome.\n"
            "RATIONALE: JD lists SQL as a core requirement with no basis anywhere in the resume.\n"
        )
        result = parse_suggestions(raw)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['role_hint'], 'Acme Corp | Analyst')
        self.assertEqual(result[0]['grounding'], 'existing_content')
        self.assertIn('Cost Reduction', result[0]['suggested_bullet'])
        self.assertEqual(result[1]['role_hint'], '')
        self.assertEqual(result[1]['grounding'], 'needs_confirmation')

    def test_missing_grounding_label_defaults_to_needs_confirmation(self):
        raw = (
            "===SUGGESTION===\n"
            "ROLE_HINT: \n"
            "BULLET: Some drafted bullet.\n"
            "RATIONALE: Some reason.\n"
        )
        result = parse_suggestions(raw)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['grounding'], 'needs_confirmation')

    def test_block_with_no_bullet_is_dropped(self):
        raw = "===SUGGESTION===\nROLE_HINT: \nGROUNDING: existing_content\nRATIONALE: No bullet given.\n"
        self.assertEqual(parse_suggestions(raw), [])

    def test_parses_rewrite_type_with_original_text(self):
        raw = (
            "===SUGGESTION===\n"
            "TYPE: rewrite\n"
            "ROLE_HINT: Acme Corp | Analyst\n"
            "GROUNDING: existing_content\n"
            "ORIGINAL: **Reporting:** Oversaw weekly reports for the team.\n"
            "BULLET: **Reporting:** Led weekly reporting for the team.\n"
            "RATIONALE: JD repeatedly says 'led'; original uses 'oversaw'.\n"
        )
        result = parse_suggestions(raw)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['suggestion_type'], 'rewrite')
        self.assertEqual(result[0]['grounding'], 'existing_content')
        self.assertIn('Oversaw', result[0]['original_text'])
        self.assertIn('Led', result[0]['suggested_bullet'])

    def test_missing_type_label_defaults_to_addition(self):
        raw = (
            "===SUGGESTION===\n"
            "ROLE_HINT: \n"
            "GROUNDING: existing_content\n"
            "BULLET: **Thing:** Did the thing.\n"
            "RATIONALE: Some reason.\n"
        )
        result = parse_suggestions(raw)
        self.assertEqual(result[0]['suggestion_type'], 'addition')
        self.assertEqual(result[0]['original_text'], '')

    def test_rewrite_with_missing_grounding_label_defaults_to_existing_content(self):
        raw = (
            "===SUGGESTION===\n"
            "TYPE: rewrite\n"
            "ORIGINAL: Some original line.\n"
            "BULLET: Some reworded line.\n"
            "RATIONALE: Some reason.\n"
        )
        result = parse_suggestions(raw)
        self.assertEqual(result[0]['grounding'], 'existing_content')


class RunAnalysisTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )
        self.job_description = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )

        AppSettings.set('gap_analysis_enabled', '1', user=self.user)
    @patch('analysis.services.suggestions.OpenRouterService')
    def test_successful_call_returns_completed_status_and_parsed_suggestions(self, mock_service_cls):
        mock_service_cls.return_value.ask.return_value = {
            'content': (
                "===SUGGESTION===\n"
                "ROLE_HINT: \n"
                "GROUNDING: existing_content\n"
                "BULLET: **Reporting:** Built weekly dashboards for leadership.\n"
                "RATIONALE: JD asks for reporting experience.\n"
            ),
        }
        result = run_analysis(self.master_resume, self.job_description, 'anthropic/claude-opus-4')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(result['suggestions']), 1)
        self.assertEqual(result['error'], '')

    @patch('analysis.services.suggestions.OpenRouterService')
    def test_runtime_error_returns_failed_status(self, mock_service_cls):
        mock_service_cls.return_value.ask.side_effect = RuntimeError('OpenRouter API error: boom')
        result = run_analysis(self.master_resume, self.job_description, 'anthropic/claude-opus-4')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['suggestions'], [])
        self.assertIn('boom', result['error'])


class ViewOwnerScopingTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='password-for-alice')
        self.bob = User.objects.create_user(username='bob', password='password-for-bob')

        self.alice_master = MasterResume.objects.create(
            owner=self.alice, name='Alice Master', content='Alice resume content',
        )
        self.alice_jd = JobDescription.objects.create(
            owner=self.alice, title='Alice Job', content='Alice JD content',
        )
        self.alice_run = AnalysisRun.objects.create(
            owner=self.alice, master_resume=self.alice_master, job_description=self.alice_jd,
        )
        self.alice_suggestion = Suggestion.objects.create(
            run=self.alice_run, suggested_bullet='**Thing:** Did the thing.',
            rationale='Because reasons.', grounding=Suggestion.GROUNDING_EXISTING,
        )

        AppSettings.set('gap_analysis_enabled', '1', user=self.alice)
    @patch('analysis.views.run_analysis')
    def test_run_new_creates_owned_run_and_suggestions(self, mock_run_analysis):
        mock_run_analysis.return_value = {
            'status': 'completed', 'model_id': 'test/model', 'raw_response': 'raw',
            'suggestions': [{
                'role_hint': '', 'grounding': 'existing_content',
                'suggested_bullet': '**Thing:** Did it.', 'rationale': 'Reason.',
            }],
            'error': '',
        }
        self.client.force_login(self.alice)
        response = self.client.post(reverse('analysis_run_new'), {
            'master_resume_id': self.alice_master.pk,
            'job_description_id': self.alice_jd.pk,
            'model_id': 'test/model',
        })
        run = AnalysisRun.objects.exclude(pk=self.alice_run.pk).get()
        self.assertRedirects(response, reverse('analysis_run_detail', args=[run.pk]))
        self.assertEqual(run.owner, self.alice)
        self.assertEqual(run.suggestions.count(), 1)

    def test_run_new_404s_for_another_users_master_resume(self):
        AppSettings.set('gap_analysis_enabled', '1', user=self.bob)
        self.client.force_login(self.bob)
        response = self.client.post(reverse('analysis_run_new'), {
            'master_resume_id': self.alice_master.pk,
            'job_description_id': self.alice_jd.pk,
            'model_id': 'test/model',
        })
        self.assertEqual(response.status_code, 404)

    def test_run_detail_404s_for_another_user(self):
        self.client.force_login(self.bob)
        response = self.client.get(reverse('analysis_run_detail', args=[self.alice_run.pk]))
        self.assertEqual(response.status_code, 404)

    def test_suggestion_accept_404s_for_another_user_and_leaves_status_unchanged(self):
        self.client.force_login(self.bob)
        response = self.client.post(reverse('analysis_suggestion_accept', args=[self.alice_suggestion.pk]))
        self.assertEqual(response.status_code, 404)
        self.alice_suggestion.refresh_from_db()
        self.assertEqual(self.alice_suggestion.status, Suggestion.STATUS_PENDING)

    def test_suggestion_reject_404s_for_another_user_and_leaves_status_unchanged(self):
        self.client.force_login(self.bob)
        response = self.client.post(reverse('analysis_suggestion_reject', args=[self.alice_suggestion.pk]))
        self.assertEqual(response.status_code, 404)
        self.alice_suggestion.refresh_from_db()
        self.assertEqual(self.alice_suggestion.status, Suggestion.STATUS_PENDING)

    def test_suggestion_accept_by_owner_flips_status(self):
        self.client.force_login(self.alice)
        response = self.client.post(reverse('analysis_suggestion_accept', args=[self.alice_suggestion.pk]))
        self.assertRedirects(response, reverse('analysis_run_detail', args=[self.alice_run.pk]))
        self.alice_suggestion.refresh_from_db()
        self.assertEqual(self.alice_suggestion.status, Suggestion.STATUS_ACCEPTED)

    def test_accept_addition_inserts_bullet_into_matching_role(self):
        self.alice_master.content = 'Acme | Analyst\n- one\n- two\n\nGlobex | Lead\n- three\n'
        self.alice_master.save()
        self.alice_suggestion.suggestion_type = Suggestion.TYPE_ADDITION
        self.alice_suggestion.role_hint = 'Acme | Analyst'
        self.alice_suggestion.suggested_bullet = 'NEW'
        self.alice_suggestion.save()
        self.client.force_login(self.alice)
        self.client.post(reverse('analysis_suggestion_accept', args=[self.alice_suggestion.pk]))
        self.alice_master.refresh_from_db()
        self.assertEqual(
            self.alice_master.content,
            'Acme | Analyst\n- one\n- two\n- NEW\n\nGlobex | Lead\n- three\n',
        )

    def test_accept_rewrite_replaces_original_line(self):
        self.alice_master.content = 'Acme | Analyst\n- old bullet\n- keep\n'
        self.alice_master.save()
        self.alice_suggestion.suggestion_type = Suggestion.TYPE_REWRITE
        self.alice_suggestion.original_text = 'old bullet'
        self.alice_suggestion.suggested_bullet = 'better bullet'
        self.alice_suggestion.save()
        self.client.force_login(self.alice)
        self.client.post(reverse('analysis_suggestion_accept', args=[self.alice_suggestion.pk]))
        self.alice_master.refresh_from_db()
        self.assertEqual(self.alice_master.content, 'Acme | Analyst\n- better bullet\n- keep\n')

    def test_accept_rewrite_with_missing_original_stays_pending(self):
        self.alice_master.content = 'nothing relevant'
        self.alice_master.save()
        self.alice_suggestion.suggestion_type = Suggestion.TYPE_REWRITE
        self.alice_suggestion.original_text = 'not in resume'
        self.alice_suggestion.save()
        self.client.force_login(self.alice)
        self.client.post(reverse('analysis_suggestion_accept', args=[self.alice_suggestion.pk]))
        self.alice_suggestion.refresh_from_db()
        self.alice_master.refresh_from_db()
        self.assertEqual(self.alice_suggestion.status, Suggestion.STATUS_PENDING)
        self.assertEqual(self.alice_master.content, 'nothing relevant')


class QueueAnalysisForApplicationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.job_description = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.application = Application.objects.create(owner=self.user, job_description=self.job_description)

        AppSettings.set('gap_analysis_enabled', '1', user=self.user)
    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_noop_when_no_master_resume_assigned(self, mock_launch):
        result = queue_analysis_for_application(self.application)
        self.assertIsNone(result)
        self.assertEqual(AnalysisRun.objects.count(), 0)
        mock_launch.assert_not_called()

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_creates_queued_run_and_wakes_worker_when_master_resume_assigned(self, mock_launch):
        master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )
        self.application.master_resume = master_resume
        self.application.save(update_fields=['master_resume'])

        run = queue_analysis_for_application(self.application)

        self.assertEqual(run.status, AnalysisRun.STATUS_QUEUED)
        self.assertIsNotNone(run.queued_at)
        self.assertEqual(run.owner, self.user)
        self.assertEqual(run.master_resume, master_resume)
        self.assertEqual(run.job_description, self.job_description)
        mock_launch.assert_called_once()


class ProcessAnalysisQueueCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )
        self.job_description = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.run = AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume, job_description=self.job_description,
            status=AnalysisRun.STATUS_QUEUED, queued_at=timezone.now(),
        )
        from surveillance.models import CronJobRun
        self.job_run = CronJobRun.objects.create(
            command_name='process_analysis_queue', status=CronJobRun.STATUS_RUNNING,
        )

        AppSettings.set('gap_analysis_enabled', '1', user=self.user)
    def test_no_model_configured_marks_run_failed(self):
        call_command('process_analysis_queue', job_run_id=self.job_run.id)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AnalysisRun.STATUS_FAILED)
        self.assertIn('Primary Model', self.run.error)

    @patch('analysis.management.commands.process_analysis_queue.run_analysis')
    def test_successful_run_completes_and_creates_suggestions(self, mock_run_analysis):
        from resume.models import AppSettings
        AppSettings.set('default_model', 'anthropic/claude-opus-4', user=self.user)
        mock_run_analysis.return_value = {
            'status': 'completed', 'model_id': 'anthropic/claude-opus-4', 'raw_response': 'raw',
            'suggestions': [{
                'role_hint': '', 'grounding': 'existing_content',
                'suggested_bullet': '**Thing:** Did it.', 'rationale': 'Reason.',
            }],
            'error': '',
        }
        call_command('process_analysis_queue', job_run_id=self.job_run.id)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, AnalysisRun.STATUS_COMPLETED)
        self.assertEqual(self.run.suggestions.count(), 1)


class ParsePostMortemTests(TestCase):
    def test_empty_string_returns_empty_sections(self):
        result = parse_post_mortem('')
        self.assertEqual(result, {
            'summary': '', 'lessons_learned': '', 'action_items': '', 'prompt_suggestions': '',
        })

    def test_parses_all_four_sections(self):
        raw = (
            "===SUMMARY===\n"
            "Rejected at the applied stage; most likely competition, not the resume.\n"
            "===LESSONS===\n"
            "- The application sat at 'applied' for 40 days with no follow-up.\n"
            "- ATS score was already strong.\n"
            "===ACTIONS===\n"
            "- Follow up within two weeks of applying.\n"
            "===PROMPT_SUGGESTIONS===\n"
            "- Add a rule to mirror the JD's exact job title in the summary line.\n"
        )
        result = parse_post_mortem(raw)
        self.assertIn('competition', result['summary'])
        self.assertEqual(len(result['lessons_learned'].splitlines()), 2)
        self.assertIn('Follow up', result['action_items'])
        self.assertIn('exact job title', result['prompt_suggestions'])

    def test_missing_and_empty_sections_fall_back_to_blank(self):
        raw = (
            "===SUMMARY===\n"
            "Not much signal here.\n"
            "===PROMPT_SUGGESTIONS===\n"
        )
        result = parse_post_mortem(raw)
        self.assertEqual(result['summary'], 'Not much signal here.')
        self.assertEqual(result['lessons_learned'], '')
        self.assertEqual(result['action_items'], '')
        self.assertEqual(result['prompt_suggestions'], '')

    def test_unrecognized_section_label_does_not_bleed_into_previous_section(self):
        raw = (
            "===SUMMARY===\n"
            "The summary.\n"
            "===EXTRA===\n"
            "Stray content the format does not define.\n"
        )
        result = parse_post_mortem(raw)
        self.assertEqual(result['summary'], 'The summary.')


class PostMortemMessagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content here',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='rejected',
        )

    def test_minimal_application_includes_jd_and_timeline_only(self):
        messages = build_post_mortem_messages(self.application)
        user_content = messages[1]['content']
        self.assertIn('[JOB DESCRIPTION]', user_content)
        self.assertIn('JD content here', user_content)
        self.assertIn('[APPLICATION TIMELINE]', user_content)
        self.assertNotIn('[TAILORED RESUME]', user_content)
        self.assertNotIn('[CANDIDATE LOG]', user_content)

    def test_resume_prompt_qa_and_log_sections_appear_when_present(self):
        TailoredResume.objects.create(
            owner=self.user, application=self.application, content='Tailored resume body',
            system_prompt='The exact tailoring prompt', model_used='test/model',
            ats_score=88, qa_status='passed',
        )
        ApplicationLogEntry.objects.create(
            application=self.application, content='Called the recruiter, no reply.',
        )
        user_content = build_post_mortem_messages(self.application)[1]['content']
        self.assertIn('[TAILORED RESUME]\nTailored resume body', user_content)
        self.assertIn('[TAILORING SYSTEM PROMPT]\nThe exact tailoring prompt', user_content)
        self.assertIn('ATS score: 88/100', user_content)
        self.assertIn('QA check: Passed', user_content)
        self.assertIn('Called the recruiter, no reply.', user_content)


class RunPostMortemTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='rejected',
        )

    @patch('analysis.services.post_mortem.OpenRouterService')
    def test_successful_call_returns_completed_status_and_parsed_sections(self, mock_service_cls):
        mock_service_cls.return_value.ask.return_value = {
            'content': (
                "===SUMMARY===\nLikely a volume rejection.\n"
                "===LESSONS===\n- Lesson one.\n"
                "===ACTIONS===\n- Action one.\n"
                "===PROMPT_SUGGESTIONS===\n"
            ),
        }
        result = run_post_mortem(self.application, 'anthropic/claude-opus-4')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['sections']['summary'], 'Likely a volume rejection.')
        self.assertEqual(result['error'], '')

    @patch('analysis.services.post_mortem.OpenRouterService')
    def test_runtime_error_returns_failed_status(self, mock_service_cls):
        mock_service_cls.return_value.ask.side_effect = RuntimeError('OpenRouter API error: boom')
        result = run_post_mortem(self.application, 'anthropic/claude-opus-4')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('boom', result['error'])


class QueuePostMortemForApplicationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        AppSettings.set('postmortem_enabled', '1', user=self.user)
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='rejected',
        )

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_creates_queued_post_mortem_and_wakes_worker_without_a_master_resume(self, mock_launch):
        post_mortem = queue_post_mortem_for_application(self.application)
        self.assertEqual(post_mortem.status, PostMortem.STATUS_QUEUED)
        self.assertIsNotNone(post_mortem.queued_at)
        self.assertEqual(post_mortem.owner, self.user)
        self.assertEqual(post_mortem.application, self.application)
        mock_launch.assert_called_once()

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_pending_post_mortem_is_not_duplicated(self, mock_launch):
        first = queue_post_mortem_for_application(self.application)
        second = queue_post_mortem_for_application(self.application)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(PostMortem.objects.count(), 1)

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_completed_post_mortem_does_not_block_a_new_one(self, mock_launch):
        PostMortem.objects.create(
            owner=self.user, application=self.application, status=PostMortem.STATUS_COMPLETED,
        )
        queue_post_mortem_for_application(self.application)
        self.assertEqual(PostMortem.objects.count(), 2)


class ProcessPostMortemQueueCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.jd = JobDescription.objects.create(
            owner=self.user, title='Data Analyst', content='JD content',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, stage='rejected',
        )
        self.post_mortem = PostMortem.objects.create(
            owner=self.user, application=self.application,
            status=PostMortem.STATUS_QUEUED, queued_at=timezone.now(),
        )
        from surveillance.models import CronJobRun
        self.job_run = CronJobRun.objects.create(
            command_name='process_analysis_queue', status=CronJobRun.STATUS_RUNNING,
        )

    def test_no_model_configured_marks_post_mortem_failed(self):
        call_command('process_analysis_queue', job_run_id=self.job_run.id)
        self.post_mortem.refresh_from_db()
        self.assertEqual(self.post_mortem.status, PostMortem.STATUS_FAILED)
        self.assertIn('Primary Model', self.post_mortem.error)

    @patch('analysis.management.commands.process_analysis_queue.run_post_mortem')
    def test_successful_run_completes_and_stores_sections(self, mock_run_post_mortem):
        from resume.models import AppSettings
        AppSettings.set('default_model', 'anthropic/claude-opus-4', user=self.user)
        mock_run_post_mortem.return_value = {
            'status': 'completed', 'model_id': 'anthropic/claude-opus-4', 'raw_response': 'raw',
            'sections': {
                'summary': 'Story of the rejection.',
                'lessons_learned': '- Lesson.',
                'action_items': '- Action.',
                'prompt_suggestions': '- Prompt tweak.',
            },
            'error': '',
        }
        call_command('process_analysis_queue', job_run_id=self.job_run.id)
        self.post_mortem.refresh_from_db()
        self.assertEqual(self.post_mortem.status, PostMortem.STATUS_COMPLETED)
        self.assertEqual(self.post_mortem.summary, 'Story of the rejection.')
        self.assertEqual(self.post_mortem.lessons_learned, '- Lesson.')
        self.assertEqual(self.post_mortem.action_items, '- Action.')
        self.assertEqual(self.post_mortem.prompt_suggestions, '- Prompt tweak.')


class PostMortemRunViewTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username='alice', password='password-for-alice')
        self.bob = User.objects.create_user(username='bob', password='password-for-bob')
        self.alice_jd = JobDescription.objects.create(
            owner=self.alice, title='Alice Job', content='Alice JD content',
        )
        self.alice_application = Application.objects.create(
            owner=self.alice, job_description=self.alice_jd, stage='rejected',
        )

    @patch('analysis.views.queue_post_mortem_for_application')
    def test_owner_can_queue_a_post_mortem(self, mock_queue):
        self.client.force_login(self.alice)
        response = self.client.post(
            reverse('analysis_post_mortem_run', args=[self.alice_application.pk]),
        )
        self.assertRedirects(
            response, reverse('application_detail', args=[self.alice_application.pk]),
        )
        mock_queue.assert_called_once_with(self.alice_application)

    @patch('analysis.views.queue_post_mortem_for_application')
    def test_404s_for_another_users_application(self, mock_queue):
        self.client.force_login(self.bob)
        response = self.client.post(
            reverse('analysis_post_mortem_run', args=[self.alice_application.pk]),
        )
        self.assertEqual(response.status_code, 404)
        mock_queue.assert_not_called()


class BackfillRejectedAnalysisCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='password-for-jane')
        self.master_resume = MasterResume.objects.create(
            owner=self.user, name='Jane Master', content='Jane resume content',
        )

    def _rejected_application(self, jd_title, master_resume=None):
        jd = JobDescription.objects.create(owner=self.user, title=jd_title, content='JD content')
        return Application.objects.create(
            owner=self.user, job_description=jd, master_resume=master_resume, stage='rejected',
        )

    @patch('analysis.management.commands.backfill_rejected_analysis.queue_analysis_for_application')
    def test_queues_rejected_applications_with_a_master_resume(self, mock_queue):
        application = self._rejected_application('Data Analyst', master_resume=self.master_resume)
        call_command('backfill_rejected_analysis')
        mock_queue.assert_called_once_with(application)

    @patch('analysis.management.commands.backfill_rejected_analysis.queue_analysis_for_application')
    def test_skips_rejected_application_with_no_master_resume(self, mock_queue):
        self._rejected_application('Data Analyst', master_resume=None)
        call_command('backfill_rejected_analysis')
        mock_queue.assert_not_called()

    @patch('analysis.management.commands.backfill_rejected_analysis.queue_analysis_for_application')
    def test_skips_application_that_already_has_a_completed_run(self, mock_queue):
        application = self._rejected_application('Data Analyst', master_resume=self.master_resume)
        AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume,
            job_description=application.job_description, status=AnalysisRun.STATUS_COMPLETED,
        )
        call_command('backfill_rejected_analysis')
        mock_queue.assert_not_called()

    @patch('analysis.management.commands.backfill_rejected_analysis.queue_analysis_for_application')
    def test_retries_application_whose_only_run_failed(self, mock_queue):
        application = self._rejected_application('Data Analyst', master_resume=self.master_resume)
        AnalysisRun.objects.create(
            owner=self.user, master_resume=self.master_resume,
            job_description=application.job_description, status=AnalysisRun.STATUS_FAILED,
        )
        call_command('backfill_rejected_analysis')
        mock_queue.assert_called_once_with(application)

    @patch('analysis.management.commands.backfill_rejected_analysis.queue_analysis_for_application')
    def test_dry_run_does_not_queue_anything(self, mock_queue):
        self._rejected_application('Data Analyst', master_resume=self.master_resume)
        call_command('backfill_rejected_analysis', dry_run=True)
        mock_queue.assert_not_called()


class PostMortemToggleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='pm-off', password='x')
        jd = JobDescription.objects.create(owner=self.user, title='Analyst', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd, stage='rejected')
        self.client.force_login(self.user)

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_off_by_default_queues_nothing(self, mock_launch):
        self.assertIsNone(queue_post_mortem_for_application(self.application))
        self.assertEqual(PostMortem.objects.count(), 0)
        mock_launch.assert_not_called()

    def test_run_post_mortem_makes_no_model_call_when_off(self):
        with patch('analysis.services.post_mortem.OpenRouterService') as service:
            result = run_post_mortem(self.application, 'model', user=self.user)
        self.assertEqual(result['status'], 'failed')
        service.assert_not_called()

    def test_manual_run_refused_when_off(self):
        self.client.post(reverse('analysis_post_mortem_run', args=[self.application.pk]))
        self.assertEqual(PostMortem.objects.count(), 0)

    def test_card_hidden_when_off_and_run_button_hidden_for_existing(self):
        url = reverse('application_detail', args=[self.application.pk])
        self.assertNotContains(self.client.get(url), 'Rejection Post Mortem')
        PostMortem.objects.create(
            owner=self.user, application=self.application, status='completed', summary='s',
        )
        response = self.client.get(url)
        self.assertContains(response, 'Rejection Post Mortem')
        self.assertNotContains(response, reverse('analysis_post_mortem_run', args=[self.application.pk]))

    def test_settings_page_saves_toggle(self):
        self.client.post(reverse('settings'), {'gmail_auto_accept': 'on', 'postmortem_enabled': 'on'})
        self.assertEqual(AppSettings.get('postmortem_enabled', '', user=self.user), '1')
        self.client.post(reverse('settings'), {'gmail_auto_accept': 'on'})
        self.assertEqual(AppSettings.get('postmortem_enabled', '', user=self.user), '')


class GapAnalysisToggleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='gap-off', password='x')
        self.master = MasterResume.objects.create(owner=self.user, name='M', content='resume')
        self.jd = JobDescription.objects.create(owner=self.user, title='Analyst', content='JD')
        self.application = Application.objects.create(
            owner=self.user, job_description=self.jd, master_resume=self.master, stage='rejected',
        )
        self.client.force_login(self.user)

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_off_by_default_queues_nothing(self, mock_launch):
        self.assertIsNone(queue_analysis_for_application(self.application))
        self.assertEqual(AnalysisRun.objects.count(), 0)
        mock_launch.assert_not_called()

    def test_run_analysis_makes_no_model_call_when_off(self):
        from .services.suggestions import run_analysis
        with patch('analysis.services.suggestions.OpenRouterService') as service:
            result = run_analysis(self.master, self.jd, 'model', user=self.user)
        self.assertEqual(result['status'], 'failed')
        service.assert_not_called()

    def test_manual_run_refused_when_off(self):
        with patch('analysis.views.run_analysis') as run:
            response = self.client.post(reverse('analysis_run_new'), {
                'master_resume_id': self.master.pk, 'job_description_id': self.jd.pk, 'model_id': 'm',
            })
        self.assertRedirects(response, reverse('analysis_run_list'))
        run.assert_not_called()
        self.assertEqual(AnalysisRun.objects.count(), 0)

    @patch('analysis.services.queue.launch_analysis_queue_worker')
    def test_queues_when_on(self, mock_launch):
        AppSettings.set('gap_analysis_enabled', '1', user=self.user)
        self.assertIsNotNone(queue_analysis_for_application(self.application))

    def test_settings_page_saves_toggle_in_optional_section(self):
        response = self.client.get(reverse('settings'))
        self.assertContains(response, 'Optional features')
        self.assertContains(response, 'name="gap_analysis_enabled"')
