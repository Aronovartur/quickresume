import datetime
import uuid
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from analysis.models import AnalysisRun, PostMortem
from analysis.management.commands.process_analysis_queue import Command as AnalysisCommand
from resume.models import Application, JobDescription, MasterResume
from surveillance.models import CronJobRun
from workers.services.runner import launch_resume_queue_worker
from workers.services.queue_policy import oldest_first, queue_retry_at


class BackgroundWorkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('work-owner')
        self.other = User.objects.create_user('work-other')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='Source')
        self.jd = JobDescription.objects.create(owner=self.user, title='Owner job', content='Job')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd, generation_status='queued')
        self.client.force_login(self.user)

    def test_page_shows_only_owned_items_and_no_shared_worker_label(self):
        run = CronJobRun.objects.create(command_name='process_resume_queue', status='running',
                                        current_label='SECRET shared progress')
        self.app.generation_worker = run
        self.app.save(update_fields=['generation_worker'])
        other_jd = JobDescription.objects.create(owner=self.other, title='SECRET other job', content='Job')
        Application.objects.create(owner=self.other, job_description=other_jd, generation_status='queued')
        CronJobRun.objects.create(command_name='export_user_data', triggered_by=self.other,
                                  error_message='SECRET worker error')
        AnalysisRun.objects.create(owner=self.other, master_resume=self.master, job_description=other_jd,
                                    queued_at=timezone.now(), error='SECRET analysis')
        response = self.client.get(reverse('background_work'))
        self.assertContains(response, 'Owner job')
        self.assertNotContains(response, 'SECRET')
        self.assertContains(response, 'Cancel generation')
        self.assertEqual(response.context['page'].paginator.count, 1)

    def test_owned_analysis_retrospective_and_worker_are_visible(self):
        AnalysisRun.objects.create(owner=self.user, master_resume=self.master, job_description=self.jd,
                                   queued_at=timezone.now(), status='failed', error='<script>bad</script>')
        PostMortem.objects.create(owner=self.user, application=self.app, status='completed')
        CronJobRun.objects.create(command_name='export_user_data', triggered_by=self.user,
                                  status='running', current=2, total=4,
                                  lease_expires_at=timezone.now() - datetime.timedelta(seconds=1))
        response = self.client.get(reverse('background_work'))
        self.assertContains(response, 'Gap analysis')
        self.assertContains(response, 'Rejection retrospective')
        self.assertContains(response, '2 / 4 items processed')
        self.assertContains(response, 'awaiting recovery')
        self.assertContains(response, '&lt;script&gt;bad&lt;/script&gt;')
        self.assertNotContains(response, '<script>bad</script>')
        self.assertEqual(response.context['page'].paginator.count, 4)

    def test_page_paginates_and_active_work_precedes_recent_history(self):
        CronJobRun.objects.bulk_create([CronJobRun(command_name='export_user_data', triggered_by=self.user,
                                                  status='succeeded') for _ in range(30)])
        response = self.client.get(reverse('background_work'))
        self.assertEqual(len(response.context['page'].object_list), 25)
        self.assertEqual(response.context['page'].object_list[0]['kind'], 'resume')
        response = self.client.get(reverse('background_work'), {'page': 2})
        self.assertEqual(len(response.context['page'].object_list), 6)

    @patch('workers.services.runner.stop_job')
    def test_cancel_worker_is_post_only_and_owner_scoped(self, stop):
        other = CronJobRun.objects.create(command_name='export_user_data', triggered_by=self.other)
        shared = CronJobRun.objects.create(command_name='process_resume_queue', triggered_by=self.user)
        owned = CronJobRun.objects.create(command_name='batch_generate_resumes', triggered_by=self.user)
        self.assertEqual(self.client.get(reverse('background_worker_cancel', args=[owned.pk])).status_code, 405)
        for run in (other, shared):
            self.assertEqual(self.client.post(reverse('background_worker_cancel', args=[run.pk])).status_code, 404)
        stop.assert_not_called()
        self.assertRedirects(self.client.post(reverse('background_worker_cancel', args=[owned.pk])), reverse('background_work'))
        stop.assert_called_once_with(owned)

    def test_viewing_status_does_not_launch_or_retry_work(self):
        with patch('workers.services.runner._spawn_subprocess') as spawn:
            self.client.get(reverse('background_work'))
            spawn.assert_not_called()
        self.app.refresh_from_db()
        self.assertEqual(self.app.generation_status, 'queued')


class QueuePolicyTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = User.objects.create_user('queue-policy')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='Source')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Job')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd, generation_status='queued')

    def failed_start(self):
        return CronJobRun.objects.create(command_name='process_resume_queue', status='failed',
            finished_at=self.now, lease_expires_at=self.now, error_message='Worker could not start: unavailable')

    def test_startup_delay_increases_and_is_capped(self):
        with patch('workers.services.queue_policy.timezone.now', return_value=self.now):
            for delay in (30, 60, 120, 240, 480, 900, 900):
                self.failed_start()
                self.assertEqual(queue_retry_at('process_resume_queue'), self.now + datetime.timedelta(seconds=delay))

    def test_claimed_worker_resets_startup_failure_sequence(self):
        self.failed_start()
        CronJobRun.objects.create(command_name='process_resume_queue', status='failed',
                                 worker_token=uuid.uuid4(), finished_at=self.now, lease_expires_at=self.now)
        self.assertIsNone(queue_retry_at('process_resume_queue'))
        self.failed_start()
        with patch('workers.services.queue_policy.timezone.now', return_value=self.now):
            self.assertEqual(queue_retry_at('process_resume_queue'), self.now + datetime.timedelta(seconds=30))

    def test_legacy_failures_without_leases_do_not_block_launch(self):
        CronJobRun.objects.create(command_name='process_resume_queue', status='failed', finished_at=self.now)
        self.assertIsNone(queue_retry_at('process_resume_queue'))

    def test_launcher_keeps_queue_untouched_until_backoff_expires(self):
        self.failed_start()
        with patch('workers.services.runner._spawn_subprocess') as spawn:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertIsNone(launch_resume_queue_worker())
            spawn.assert_not_called()
            self.app.refresh_from_db()
            self.assertEqual(self.app.generation_status, 'queued')
            self.assertEqual(CronJobRun.objects.count(), 1)
            with patch('workers.services.queue_policy.timezone.now', return_value=self.now + datetime.timedelta(seconds=31)):
                with self.captureOnCommitCallbacks(execute=True):
                    self.assertIsNotNone(launch_resume_queue_worker())
            spawn.assert_called_once()

    def test_resume_worker_processes_oldest_waiting_first(self):
        other_jd = JobDescription.objects.create(owner=self.user, title='Newer', content='Job')
        newer = Application.objects.create(owner=self.user, job_description=other_jd,
            generation_status='queued', queued_at=self.now)
        Application.objects.filter(pk=self.app.pk).update(queued_at=self.now - datetime.timedelta(hours=1))
        run = CronJobRun.objects.create(command_name='process_resume_queue', status='running')
        seen = []
        def process(app):
            seen.append(app.pk)
            Application.objects.filter(pk=app.pk).update(generation_status='')
        with patch('resume.management.commands.process_resume_queue.Command._process', side_effect=process):
            call_command('process_resume_queue', job_run_id=run.pk)
        self.assertEqual(seen, [self.app.pk, newer.pk])

    def test_fifo_handles_equal_and_missing_timestamps_deterministically(self):
        other_jd = JobDescription.objects.create(owner=self.user, title='Other', content='Job')
        newer = Application.objects.create(owner=self.user, job_description=other_jd, generation_status='queued')
        Application.objects.update(queued_at=self.now)
        self.assertEqual(list(oldest_first(Application.objects.all()).values_list('pk', flat=True)), [self.app.pk, newer.pk])
        Application.objects.filter(pk=self.app.pk).update(queued_at=None, created_at=self.now - datetime.timedelta(days=1))
        self.assertEqual(oldest_first(Application.objects.all()).first().pk, self.app.pk)

    def test_old_retrospective_is_not_starved_by_gap_analysis(self):
        run = CronJobRun.objects.create(command_name='process_analysis_queue', status='running')
        analysis = AnalysisRun.objects.create(owner=self.user, master_resume=self.master,
            job_description=self.jd, queued_at=self.now)
        retrospective = PostMortem.objects.create(owner=self.user, application=self.app,
            queued_at=self.now - datetime.timedelta(hours=1))
        command = AnalysisCommand()
        command.job_run_id = run.pk
        first = command._claim_next()
        self.assertIsInstance(first, PostMortem)
        self.assertEqual(first.pk, retrospective.pk)
        second = command._claim_next()
        self.assertIsInstance(second, AnalysisRun)
        self.assertEqual(second.pk, analysis.pk)
        self.assertIsNone(command._claim_next())
