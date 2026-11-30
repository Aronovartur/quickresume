"""Recovery tests use no provider requests or paid services."""
import datetime
import io
import os
import select
import subprocess
import sys
import uuid
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from analysis.models import AnalysisRun
from resume.models import Application, JobDescription, MasterResume
from surveillance.models import CronJobRun
from workers.services.runner import launch_resume_queue_worker, _spawn_subprocess, stop_job
from workers.services.lifecycle import (
    WorkerInterrupted, worker_lease, worker_write, resume_item,
    renew_lease, recover_expired_workers,
)


class WorkerRecoveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('worker-owner')
        self.other = User.objects.create_user('worker-other')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='Source')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Job')
        self.run = CronJobRun.objects.create(command_name='process_resume_queue', status='running')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd,
            master_resume=self.master, generation_status='generating', generation_worker=self.run)
        self.client.force_login(self.user)

    def expire(self):
        CronJobRun.objects.filter(pk=self.run.pk).update(
            lease_expires_at=timezone.now() - datetime.timedelta(seconds=1))

    def test_lease_has_single_owner_and_wrong_token_cannot_renew(self):
        with worker_lease(self.run.pk, self.run.command_name) as token:
            self.assertTrue(renew_lease(self.run.pk, token))
            self.assertFalse(renew_lease(self.run.pk, uuid.uuid4()))
            with self.assertRaises(WorkerInterrupted):
                with worker_lease(self.run.pk, self.run.command_name):
                    self.fail('Second worker acquired same run')

    def test_expired_lease_cannot_revive_or_publish(self):
        with worker_lease(self.run.pk, self.run.command_name) as token:
            self.expire()
            self.assertFalse(renew_lease(self.run.pk, token))
            with self.assertRaises(WorkerInterrupted):
                with worker_write():
                    self.fail('Expired worker published results')

    def test_recovery_fails_in_flight_calls_preserves_queued_work(self):
        analysis = AnalysisRun.objects.create(owner=self.user, master_resume=self.master,
            job_description=self.jd, status='generating', worker=self.run)
        other_jd = JobDescription.objects.create(owner=self.user, title='Other', content='Job')
        queued = Application.objects.create(owner=self.user, job_description=other_jd,
                                            generation_status='queued')
        self.expire()
        self.assertEqual(recover_expired_workers(), [self.run.pk])
        self.assertEqual(recover_expired_workers(), [])
        self.app.refresh_from_db()
        analysis.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual(self.app.generation_status, 'failed')
        self.assertIn('charge', self.app.generation_error)
        self.assertEqual(analysis.status, 'failed')
        self.assertEqual(queued.generation_status, 'queued')

    def test_unknown_legacy_lease_is_not_assumed_expired(self):
        self.assertEqual(recover_expired_workers(), [])

    def test_cancel_fences_current_item_without_stopping_shared_worker(self):
        with worker_lease(self.run.pk, self.run.command_name), resume_item(self.app.pk, self.run.pk):
            response = self.client.post(reverse('application_generation_cancel', args=[self.app.pk]))
            self.assertEqual(response.status_code, 302)
            with self.assertRaises(WorkerInterrupted):
                with worker_write():
                    self.fail('Cancelled item published')
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'running')

    def test_retry_is_idempotent_and_invalidates_old_item_claim(self):
        self.app.generation_status = 'failed'
        self.app.save(update_fields=['generation_status'])
        with patch('workers.services.runner.launch_resume_queue_worker') as launch:
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.client.post(reverse('application_generation_retry', args=[self.app.pk])).status_code, 302)
                self.assertEqual(self.client.post(reverse('application_generation_retry', args=[self.app.pk])).status_code, 409)
            launch.assert_called_once()
        with resume_item(self.app.pk, self.run.pk), self.assertRaises(WorkerInterrupted):
            with worker_write():
                self.fail('Superseded attempt published')

    def test_controls_are_post_only_and_owner_scoped(self):
        for name in ('application_generation_retry', 'application_generation_cancel'):
            url = reverse(name, args=[self.app.pk])
            self.assertEqual(self.client.get(url).status_code, 405)
            self.client.force_login(self.other)
            self.assertEqual(self.client.post(url).status_code, 404)
            self.client.force_login(self.user)

    def test_private_worker_controls_reject_other_users(self):
        self.run.triggered_by = self.other
        self.run.save(update_fields=['triggered_by'])
        for name in ('surveillance_cron_stop', 'surveillance_cron_force_reset'):
            response = self.client.post(reverse(name, args=[self.run.pk]))
            self.assertEqual(response.status_code, 404)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'running')

    def test_spawn_failure_releases_run_without_replaying_item(self):
        with patch('workers.services.runner.subprocess.Popen', side_effect=OSError('Cannot spawn')):
            with self.assertRaises(OSError):
                _spawn_subprocess(self.run)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'failed')
        self.assertIn('Cannot spawn', self.run.error_message)

    def test_queue_launch_waits_for_commit_and_deduplicates(self):
        self.run.status = 'succeeded'
        self.run.save(update_fields=['status'])
        with patch('workers.services.runner._spawn_subprocess') as spawn:
            with self.captureOnCommitCallbacks(execute=True):
                run = launch_resume_queue_worker()
                self.assertIsNotNone(run)
                spawn.assert_not_called()
                self.assertIsNone(launch_resume_queue_worker())
            spawn.assert_called_once()

    def test_stop_is_cooperative_and_cannot_be_overwritten_by_wrapper(self):
        def stop_during_call(*args, **kwargs):
            stop_job(self.run)
        with patch('surveillance.management.commands.run_cron_job.call_command', side_effect=stop_during_call), patch('workers.services.runner.os.kill') as kill:
            with self.assertRaises(WorkerInterrupted):
                call_command('run_cron_job', 'process_resume_queue', job_run_id=self.run.pk)
            kill.assert_not_called()
        self.run.refresh_from_db()
        self.app.refresh_from_db()
        self.assertEqual(self.run.status, 'stopped')
        self.assertEqual(self.app.generation_status, 'failed')

    def test_wrapper_records_completion(self):
        with patch('surveillance.management.commands.run_cron_job.call_command'):
            call_command('run_cron_job', 'process_resume_queue', job_run_id=self.run.pk)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, 'succeeded')
        self.assertIsNotNone(self.run.heartbeat_at)

    @patch("surveillance.management.commands.recover_workers.close_old_connections")
    def test_watchdog_only_wakes_queued_work(self, close_connections):
        self.expire()
        with patch('surveillance.management.commands.recover_workers.launch_resume_queue_worker') as resume_launch, patch('surveillance.management.commands.recover_workers.launch_analysis_queue_worker') as analysis_launch:
            call_command('recover_workers', stdout=io.StringIO())
            resume_launch.assert_not_called()
            analysis_launch.assert_not_called()
            self.app.generation_status = 'queued'
            self.app.save(update_fields=['generation_status'])
            call_command('recover_workers', stdout=io.StringIO())
            resume_launch.assert_called_once()


class KilledWorkerRecoveryTests(TransactionTestCase):
    def test_killed_subprocess_leaves_recoverable_lease(self):
        run = CronJobRun.objects.create(command_name='process_resume_queue', status='running')
        user = User.objects.create_user('killed-worker')
        jd = JobDescription.objects.create(owner=user, title='Engineer', content='Job')
        app = Application.objects.create(owner=user, job_description=jd,
            generation_status='generating', generation_worker=run)
        env = os.environ.copy()
        for env_name, key in [('PGDATABASE', 'NAME'), ('PGUSER', 'USER'),
                              ('PGPASSWORD', 'PASSWORD'), ('PGHOST', 'HOST'), ('PGPORT', 'PORT')]:
            env[env_name] = str(connection.settings_dict[key])
        env['DJANGO_SETTINGS_MODULE'] = 'quickresume.settings'
        code = f"""
import django, time
django.setup()
from workers.services.lifecycle import worker_lease
with worker_lease({run.pk}, 'process_resume_queue'):
    print('READY', flush=True)
    time.sleep(60)
"""
        process = subprocess.Popen([sys.executable, '-c', code], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            ready, _, _ = select.select([process.stdout], [], [], 15)
            self.assertTrue(ready, 'Worker did not initialize its lease')
            self.assertEqual(process.stdout.readline().strip(), 'READY')
            process.kill()
            process.communicate(timeout=10)
            run.refresh_from_db()
            self.assertIsNotNone(run.worker_token)
            self.assertIsNotNone(run.heartbeat_at)
            self.assertEqual(recover_expired_workers(), [])
            CronJobRun.objects.filter(pk=run.pk).update(
                lease_expires_at=timezone.now() - datetime.timedelta(seconds=1))
            self.assertEqual(recover_expired_workers(), [run.pk])
            app.refresh_from_db()
            self.assertEqual(app.generation_status, 'failed')
            self.assertIn('Review existing results', app.generation_error)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)
