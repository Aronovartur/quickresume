"""Tests for the Government JDs refresh on the Background Work page: switches, queueing, the worker."""
import datetime
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from govjobs.models import GovJobsRunRequest
from govjobs.services import pipeline
from resume.models import AppSettings
from surveillance.management.commands.run_cron_job import _VALID_TARGET_COMMANDS
from surveillance.models import CronJobRun
from surveillance.services import job_runner
from workers.services import runner as worker_runner
from workers.services.lifecycle import WorkerInterrupted

User = get_user_model()
SPAWN = 'surveillance.services.job_runner._spawn_subprocess'
MODEL_KEY = 'govt_fit_model'


class PipelineTests(SimpleTestCase):
    def test_steps_run_in_pipeline_order_whatever_the_click_order(self):
        self.assertEqual(pipeline.ordered(['assess', 'scrape', 'score']), ['scrape', 'score', 'assess'])

    def test_unknown_and_repeated_names_are_dropped(self):
        self.assertEqual(pipeline.ordered(['score', 'rm -rf', 'score', '']), ['score'])

    def test_only_the_model_read_is_paid_and_it_starts_off(self):
        self.assertEqual([s.key for s in pipeline.STEPS if not s.default_on], ['assess'])

    def test_assess_is_bounded(self):
        user = mock.Mock(**{'get_username.return_value': 'me'})
        self.assertEqual(pipeline.BY_KEY['assess'].arguments(user), ['--username', 'me', '--top', str(pipeline.ASSESS_TOP)])

    def test_the_worker_command_is_whitelisted(self):
        self.assertIn('run_govjobs_steps', _VALID_TARGET_COMMANDS)


class RunTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('runner')
        self.other = User.objects.create_user('someone-else')

    def request_for(self, user=None, steps=('scrape', 'score'), **extra):
        return GovJobsRunRequest.objects.create(owner=user or self.user, steps=list(steps), **extra)


class RememberedStepsTests(RunTestCase):
    def test_defaults_before_anything_is_saved(self):
        self.assertEqual(pipeline.remembered_steps(self.user), ['scrape', 'backfill', 'score'])

    def test_the_last_choice_is_remembered_per_user(self):
        pipeline.remember_steps(self.user, ['score', 'scrape'])
        self.assertEqual(pipeline.remembered_steps(self.user), ['scrape', 'score'])
        self.assertEqual(pipeline.remembered_steps(self.other), ['scrape', 'backfill', 'score'])

    def test_a_corrupt_saved_value_falls_back_to_the_defaults(self):
        AppSettings.set(pipeline.SETTING_KEY, '{not json', user=self.user)
        self.assertEqual(pipeline.remembered_steps(self.user), ['scrape', 'backfill', 'score'])


class LaunchTests(RunTestCase):
    def launch(self, run_request):
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            job = job_runner.launch_govjobs_run(run_request, user=run_request.owner)
        return job, spawn

    def test_an_idle_queue_starts_the_run_straight_away(self):
        run = self.request_for()
        job, spawn = self.launch(run)
        run.refresh_from_db()
        self.assertEqual((job.command_name, run.cron_job_run_id, run.queued), ('run_govjobs_steps', job.pk, False))
        spawn.assert_called_once()

    def test_a_run_in_progress_makes_the_next_one_wait(self):
        CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=self.other)
        run = self.request_for()
        job, spawn = self.launch(run)
        run.refresh_from_db()
        self.assertIsNone(job)
        self.assertEqual((run.queued, run.cron_job_run_id), (True, None))
        spawn.assert_not_called()

    def test_other_kinds_of_job_do_not_block_it(self):
        CronJobRun.objects.create(command_name='sync_greenhouse_jobs', status='running')
        job, _ = self.launch(self.request_for())
        self.assertIsNotNone(job)

    def test_the_oldest_waiting_run_starts_when_the_slot_frees_up(self):
        running = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running')
        first, second = self.request_for(), self.request_for(user=self.other)
        self.launch(first), self.launch(second)
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            self.assertIsNone(job_runner.start_next_queued_govjobs())  # still busy
        spawn.assert_not_called()

        CronJobRun.objects.filter(pk=running.pk).update(status='succeeded')
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            started = job_runner.start_next_queued_govjobs()
        first.refresh_from_db(), second.refresh_from_db()
        self.assertEqual(first.cron_job_run_id, started.pk)
        self.assertTrue(second.queued)
        self.assertEqual(spawn.call_args.args[1], self.user)  # started for its owner, with their keys

    def test_stopping_the_running_job_hands_on_to_the_next(self):
        run = self.request_for()
        job, _ = self.launch(run)
        waiting = self.request_for(user=self.other)
        self.launch(waiting)
        self.assertTrue(GovJobsRunRequest.objects.get(pk=waiting.pk).queued)
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            worker_runner.stop_job(job)
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.cron_job_run_id)
        spawn.assert_called_once()


class WorkerCommandTests(RunTestCase):
    def make(self, steps):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=self.user)
        return job, self.request_for(steps=steps, cron_job_run=job)

    def run_command(self, job, side_effect=None):
        calls = []

        def fake(name, *args, **kwargs):
            calls.append((name, list(args)))
            kwargs['stdout'].write('first line\n%s: summary line\n' % name)
            if side_effect:
                side_effect(name)

        with mock.patch('govjobs.management.commands.run_govjobs_steps.call_command', side_effect=fake):
            try:
                call_command('run_govjobs_steps', job_run_id=job.pk)
                error = None
            except Exception as exc:
                error = exc
        return calls, error

    def test_runs_the_chosen_steps_in_order_and_records_each_outcome(self):
        job, run = self.make(['score', 'scrape'])
        calls, error = self.run_command(job)
        self.assertIsNone(error)
        self.assertEqual([c[0] for c in calls], ['scrape_gc_jobs', 'score_postings'])
        self.assertEqual(calls[1][1], ['--username', 'runner'])
        run.refresh_from_db()
        self.assertEqual([(r['step'], r['status']) for r in run.results], [('scrape', 'done'), ('score', 'done')])
        self.assertEqual(run.results[0]['detail'], 'scrape_gc_jobs: summary line')
        job.refresh_from_db()
        self.assertEqual((job.total, job.current_label), (2, 'Finished'))

    def test_unchosen_steps_do_not_run(self):
        job, _ = self.make(['backfill'])
        calls, _ = self.run_command(job)
        self.assertEqual([c[0] for c in calls], ['backfill_external_descriptions'])

    def test_the_model_read_is_skipped_without_a_model_and_makes_no_call(self):
        job, run = self.make(['score', 'assess'])
        calls, error = self.run_command(job)
        self.assertIsNone(error)
        self.assertEqual([c[0] for c in calls], ['score_postings'])
        run.refresh_from_db()
        self.assertEqual(run.results[-1]['status'], 'skipped')

    def test_the_model_read_runs_bounded_when_a_model_is_set(self):
        AppSettings.set(MODEL_KEY, 'x/model', user=self.user)
        job, _ = self.make(['assess'])
        calls, _ = self.run_command(job)
        self.assertEqual(calls, [('assess_postings', ['--username', 'runner', '--top', str(pipeline.ASSESS_TOP)])])

    def test_a_failed_step_does_not_stop_the_later_ones_but_fails_the_run(self):
        job, run = self.make(['scrape', 'score'])

        def boom(name):
            if name == 'scrape_gc_jobs':
                raise RuntimeError('site down')

        with self.assertLogs('govjobs', level='ERROR'):
            calls, error = self.run_command(job, side_effect=boom)
        self.assertEqual([c[0] for c in calls], ['scrape_gc_jobs', 'score_postings'])
        self.assertIsInstance(error, CommandError)
        self.assertIn('site down', str(error))
        run.refresh_from_db()
        self.assertEqual([r['status'] for r in run.results], ['failed', 'done'])

    def test_stopping_the_worker_ends_the_run_before_the_next_step(self):
        job, run = self.make(['scrape', 'score'])
        seen = []

        def update(self_, current, label=''):
            seen.append(label)
            if current == 1:
                raise WorkerInterrupted('stopped')

        with mock.patch('workers.services.runner.ProgressReporter.update', update):
            calls, error = self.run_command(job)
        self.assertIsInstance(error, WorkerInterrupted)
        self.assertEqual([c[0] for c in calls], ['scrape_gc_jobs'])
        run.refresh_from_db()
        self.assertEqual(len(run.results), 1)  # the finished step is kept

    def test_a_job_with_no_request_is_refused(self):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running')
        calls, error = self.run_command(job)
        self.assertIsInstance(error, CommandError)
        self.assertEqual(calls, [])


class ViewTests(RunTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def queue(self, steps, started=True):
        job = CronJobRun(pk=1) if started else None
        with mock.patch('surveillance.services.job_runner.launch_govjobs_run', return_value=job) as launch:
            response = self.client.post(reverse('govjobs_run_queue'), {'steps': steps}, follow=True)
        return response, launch

    def test_queueing_creates_a_run_in_order_and_remembers_the_switches(self):
        response, launch = self.queue(['score', 'scrape'])
        run = GovJobsRunRequest.objects.get()
        self.assertEqual((run.owner, run.steps), (self.user, ['scrape', 'score']))
        launch.assert_called_once()
        self.assertContains(response, 'Started in the background')
        self.assertEqual(pipeline.remembered_steps(self.user), ['scrape', 'score'])

    def test_a_run_made_while_another_is_going_says_it_is_waiting(self):
        response, _ = self.queue(['scrape'], started=False)
        self.assertContains(response, 'will start when the run in progress finishes')

    def test_switching_everything_off_queues_nothing(self):
        response, launch = self.queue([])
        self.assertContains(response, 'Switch on at least one step')
        self.assertEqual(GovJobsRunRequest.objects.count(), 0)
        launch.assert_not_called()

    def test_the_paid_step_is_refused_without_a_model(self):
        response, _ = self.queue(['scrape', 'assess'])
        self.assertEqual(GovJobsRunRequest.objects.get().steps, ['scrape'])
        self.assertContains(response, 'Set a Govt Fit Scoring Model in Settings')

    def test_only_the_paid_step_without_a_model_queues_nothing(self):
        self.queue(['assess'])
        self.assertEqual(GovJobsRunRequest.objects.count(), 0)

    def test_the_paid_step_is_allowed_with_a_model(self):
        AppSettings.set(MODEL_KEY, 'x/model', user=self.user)
        self.queue(['assess', 'score'])
        self.assertEqual(GovJobsRunRequest.objects.get().steps, ['score', 'assess'])

    def test_an_identical_waiting_run_is_not_queued_twice(self):
        self.request_for(steps=['scrape'], queued=True)
        response, launch = self.queue(['scrape'], started=False)
        self.assertEqual(GovJobsRunRequest.objects.count(), 1)
        self.assertContains(response, 'already waiting')
        launch.assert_not_called()

    def test_the_waiting_list_is_capped(self):
        for i in range(pipeline.MAX_WAITING):
            self.request_for(steps=['scrape'] + ['score'] * (i % 2), queued=True, )
        GovJobsRunRequest.objects.update(steps=['backfill'])
        response, launch = self.queue(['scrape'], started=False)
        self.assertContains(response, 'already waiting')
        launch.assert_not_called()

    def test_unknown_step_names_are_ignored(self):
        self.queue(['scrape', 'rm -rf /'])
        self.assertEqual(GovJobsRunRequest.objects.get().steps, ['scrape'])

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse('govjobs_run_queue')).status_code, 405)

    def test_a_waiting_run_can_be_removed_by_its_owner_only(self):
        mine = self.request_for(queued=True)
        theirs = self.request_for(user=self.other, queued=True)
        self.client.post(reverse('govjobs_run_cancel', args=[mine.pk]))
        self.assertFalse(GovJobsRunRequest.objects.filter(pk=mine.pk).exists())
        self.assertEqual(self.client.post(reverse('govjobs_run_cancel', args=[theirs.pk])).status_code, 404)
        self.assertTrue(GovJobsRunRequest.objects.filter(pk=theirs.pk).exists())

    def test_a_started_run_is_not_deleted_by_remove(self):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=self.user)
        started = self.request_for(cron_job_run=job)
        self.client.post(reverse('govjobs_run_cancel', args=[started.pk]))
        self.assertTrue(GovJobsRunRequest.objects.filter(pk=started.pk).exists())


class BackgroundWorkPageTests(RunTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def page(self):
        return self.client.get(reverse('background_work'))

    def test_the_card_shows_a_switch_per_step_with_the_remembered_state(self):
        pipeline.remember_steps(self.user, ['scrape', 'score'])
        html = self.page().content.decode()
        for step in pipeline.STEPS:
            self.assertIn('id="gj-step-%s"' % step.key, html)
        self.assertRegex(html, r'id="gj-step-scrape"\s+checked')
        self.assertNotRegex(html, r'id="gj-step-backfill"\s+checked')
        self.assertContains(self.page(), 'Queue run')

    def test_the_paid_switch_is_disabled_with_a_note_when_no_model_is_set(self):
        html = self.page().content.decode()
        self.assertRegex(html, r'id="gj-step-assess"\s+disabled')
        self.assertIn('Govt Fit Scoring Model in <a href="%s">Settings</a> to turn this on' % reverse('settings'), html)

    def test_the_paid_switch_is_enabled_and_names_the_model_when_one_is_set(self):
        AppSettings.set(MODEL_KEY, 'x/model', user=self.user)
        response = self.page()
        self.assertNotRegex(response.content.decode(), r'id="gj-step-assess"\s+disabled')
        self.assertContains(response, 'x/model')

    def test_a_saved_paid_choice_is_not_pre_ticked_once_the_model_is_removed(self):
        pipeline.remember_steps(self.user, ['assess'])
        self.assertNotRegex(self.page().content.decode(), r'id="gj-step-assess"\s+checked')

    def test_recent_runs_show_state_and_step_results_for_this_user_only(self):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='succeeded', triggered_by=self.user)
        self.request_for(cron_job_run=job, results=[{'step': 'scrape', 'status': 'done', 'detail': '399 discovered'}])
        self.request_for(user=self.other, queued=True, steps=['backfill'])
        response = self.page()
        self.assertContains(response, '399 discovered')
        self.assertContains(response, 'Done')
        self.assertNotContains(response, 'Waiting')

    def test_a_waiting_run_offers_remove(self):
        self.request_for(queued=True)
        response = self.page()
        self.assertContains(response, 'Waiting')
        self.assertContains(response, 'Remove')

    def test_the_government_jds_page_links_to_it(self):
        self.assertContains(self.client.get(reverse('govjobs_posting_list')), reverse('background_work') + '#govjobs')


class WatchdogTests(RunTestCase):
    def test_the_watchdog_starts_a_waiting_run_whose_predecessor_died(self):
        CronJobRun.objects.create(command_name='run_govjobs_steps', status='failed')
        waiting = self.request_for(queued=True)
        # The command drops stale connections each pass, which would end the test's own transaction.
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True), \
                mock.patch('surveillance.management.commands.recover_workers.close_old_connections'):
            call_command('recover_workers')
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.cron_job_run_id)
        spawn.assert_called_once()

    def test_the_watchdog_leaves_it_waiting_while_a_run_is_still_going(self):
        CronJobRun.objects.create(command_name='run_govjobs_steps', status='running',
                                  lease_expires_at=timezone.now() + datetime.timedelta(hours=1))
        waiting = self.request_for(queued=True)
        # The command drops stale connections each pass, which would end the test's own transaction.
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True), \
                mock.patch('surveillance.management.commands.recover_workers.close_old_connections'):
            call_command('recover_workers')
        waiting.refresh_from_db()
        self.assertTrue(waiting.queued)
        spawn.assert_not_called()


class ScoreStepMessageTests(RunTestCase):
    def test_score_postings_says_so_when_there_is_no_resume_to_score_against(self):
        from io import StringIO
        out = StringIO()
        call_command('score_postings', stdout=out)
        self.assertIn('nothing was scored', out.getvalue())
