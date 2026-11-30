"""
The rule: a background run uses the credentials, resume and settings of the user who started it,
and never another account's (or the server's).

These are the checks that hold that rule in place for the Government JDs work and for the shared
runner it goes through.
"""
import os
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from govjobs.models import GovJobPosting, GovJobsRunRequest, PostingAssessment
from govjobs.services import assessment
from resume.models import APIUsage, AppSettings, MasterResume
from resume.services.openrouter import OpenRouterService
from surveillance.models import CronJobRun
from surveillance.services import job_runner, keys

User = get_user_model()
DATA_JD = 'Essential qualifications: experience with Python, SQL and Tableau dashboards and data analysis.'
REPLY = 'FIT LEVEL: Strong\nCRITICAL GAP: None identified'


class RecordingService:
    """Stands in for OpenRouterService and remembers whose key and resume it was given."""
    instances = []

    def __init__(self, user=None, api_key=None):
        self.user = user
        self.calls = []
        RecordingService.instances.append(self)

    def assess_fit_level(self, resume, posting, model, **kwargs):
        self.calls.append({'resume': resume, 'model': model})
        return {'content': REPLY, 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': Decimal('0.0001')}


class TwoUsersTestCase(TestCase):
    def setUp(self):
        RecordingService.instances = []
        self.alice = User.objects.create_user('alice')
        self.bob = User.objects.create_user('bob')
        self.alice_resume = MasterResume.objects.create(owner=self.alice, name='A', content='ALICE RESUME', is_default=True)
        self.bob_resume = MasterResume.objects.create(owner=self.bob, name='B', content='BOB RESUME', is_default=True)
        for user, key, model in ((self.alice, 'alice-key', 'alice/model'), (self.bob, 'bob-key', 'bob/model')):
            AppSettings.set('openrouter_api_key', key, user=user)
            AppSettings.set('govt_fit_model', model, user=user)
        self.posting = GovJobPosting.objects.create(
            source='gc_jobs', external_id='1', title='Analyst', department_or_ministry='Dept',
            source_url='https://example.gc.ca/', description=DATA_JD)

    def patched_service(self):
        return mock.patch('resume.services.openrouter.OpenRouterService', RecordingService)


class ServiceKeyResolutionTests(TwoUsersTestCase):
    def test_a_users_service_holds_their_own_key_and_nobody_elses(self):
        self.assertEqual(OpenRouterService(self.alice).api_key, 'alice-key')
        self.assertEqual(OpenRouterService(self.bob).api_key, 'bob-key')

    def test_a_user_without_a_key_gets_nothing_not_another_users_or_the_servers(self):
        carol = User.objects.create_user('carol')
        with mock.patch.dict(os.environ, {'OPENROUTER_API_KEY': 'server-key'}), self.settings(OPENROUTER_API_KEY='server-key'):
            self.assertEqual(OpenRouterService(carol).api_key, '')
            self.assertEqual(OpenRouterService(None).api_key, '')

    def test_there_is_no_function_that_pools_users_brave_keys(self):
        self.assertFalse(hasattr(keys, 'get_all_brave_search_api_keys'))

    def test_brave_and_perplexity_keys_are_per_user_with_no_fallback(self):
        AppSettings.set('brave_search_api_key', 'alice-brave', user=self.alice)
        carol = User.objects.create_user('carol')
        with self.settings(BRAVE_SEARCH_API_KEY='server-brave'):
            self.assertEqual(keys.get_brave_search_api_key(self.alice), 'alice-brave')
            self.assertEqual(keys.get_brave_search_api_key(carol), '')
            self.assertEqual(keys.get_brave_search_api_key(None), '')


class ModelReadIsolationTests(TwoUsersTestCase):
    def test_a_read_uses_the_askers_key_model_and_resume_only(self):
        with self.patched_service():
            assessment.assess(self.alice, self.alice_resume, self.posting)
        (service,) = RecordingService.instances
        self.assertEqual(service.user, self.alice)
        self.assertEqual(service.calls, [{'resume': 'ALICE RESUME', 'model': 'alice/model'}])
        usage = APIUsage.objects.get()
        self.assertEqual((usage.owner, usage.model), (self.alice, 'alice/model'))

    def test_another_accounts_resume_is_refused_before_any_call(self):
        with self.patched_service():
            with self.assertRaisesMessage(assessment.AssessmentError, 'does not belong'):
                assessment.assess(self.alice, self.bob_resume, self.posting)
        self.assertEqual(RecordingService.instances, [])
        self.assertEqual(APIUsage.objects.count(), 0)

    def test_one_users_read_is_private_to_them(self):
        with self.patched_service():
            assessment.assess(self.alice, self.alice_resume, self.posting)
        posting = GovJobPosting.objects.get(pk=self.posting.pk)
        assessment.attach_assessments([posting], self.bob)
        self.assertIsNone(posting.assessment)
        assessment.attach_assessments([posting], self.alice)
        self.assertEqual(posting.assessment.owner, self.alice)

    def test_one_users_read_does_not_use_up_anothers_one_read(self):
        with self.patched_service():
            assessment.assess(self.alice, self.alice_resume, self.posting)
            assessment.assess(self.bob, self.bob_resume, self.posting)
        self.assertEqual(PostingAssessment.objects.count(), 2)
        self.assertEqual({service.user for service in RecordingService.instances}, {self.alice, self.bob})
        with self.patched_service(), self.assertRaises(assessment.AlreadyAssessed):
            assessment.assess(self.bob, self.bob_resume, self.posting)

    def test_the_batch_list_for_one_user_ignores_what_another_has_read(self):
        from govjobs.models import PostingMatch
        for resume in (self.alice_resume, self.bob_resume):
            PostingMatch.objects.create(posting=self.posting, master_resume=resume, coverage=0.5, total_terms=4,
                                        matched_count=2, content_hash='x', master_updated_at=resume.updated_at)
        with self.patched_service():
            assessment.assess(self.alice, self.alice_resume, self.posting)
        self.assertEqual(assessment.top_candidates(self.alice_resume, 10), [])
        self.assertEqual([p.pk for p in assessment.top_candidates(self.bob_resume, 10)], [self.posting.pk])

    def test_the_pages_show_each_user_only_their_own_read(self):
        with self.patched_service():
            assessment.assess(self.alice, self.alice_resume, self.posting)
        self.client.force_login(self.bob)
        self.assertNotContains(self.client.get(reverse('govjobs_posting_list')), 'badge-green">Strong')
        self.assertContains(self.client.get(reverse('govjobs_posting_list')), 'Assess</button>')
        self.client.force_login(self.alice)
        self.assertContains(self.client.get(reverse('govjobs_posting_list')), '>Strong</span>')

    def test_posting_another_accounts_resume_id_reads_with_your_own_resume(self):
        self.client.force_login(self.alice)
        with self.patched_service():
            self.client.post(reverse('govjobs_posting_assess', args=[self.posting.pk]), {'resume': self.bob_resume.pk})
        (service,) = RecordingService.instances
        self.assertEqual((service.user, service.calls[0]['resume']), (self.alice, 'ALICE RESUME'))


class RunOwnershipTests(TwoUsersTestCase):
    def test_a_run_cannot_be_started_as_a_different_user_than_its_owner(self):
        run = GovJobsRunRequest.objects.create(owner=self.alice, steps=['score'])
        with mock.patch('surveillance.services.job_runner._spawn_subprocess') as spawn:
            with self.assertRaises(ValueError):
                job_runner.launch_govjobs_run(run, user=self.bob)
        spawn.assert_not_called()
        self.assertEqual(CronJobRun.objects.count(), 0)

    def test_a_queued_run_starts_with_its_owners_credentials_not_the_finishing_runs(self):
        CronJobRun.objects.create(command_name='run_govjobs_steps', status='succeeded', triggered_by=self.alice)
        waiting = GovJobsRunRequest.objects.create(owner=self.bob, steps=['score'], queued=True)
        with mock.patch('surveillance.services.job_runner._spawn_subprocess') as spawn, \
                self.captureOnCommitCallbacks(execute=True):
            job = job_runner.start_next_queued_govjobs()
        self.assertEqual(job.triggered_by, self.bob)
        self.assertEqual(spawn.call_args.args[1], self.bob)
        waiting.refresh_from_db()
        self.assertEqual(waiting.cron_job_run, job)

    def test_the_worker_refuses_a_run_started_by_someone_other_than_its_owner(self):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=self.bob)
        GovJobsRunRequest.objects.create(owner=self.alice, steps=['assess'], cron_job_run=job)
        with mock.patch('govjobs.management.commands.run_govjobs_steps.call_command') as steps:
            with self.assertRaisesMessage(CommandError, 'not started by the user'):
                call_command('run_govjobs_steps', job_run_id=job.pk)
        steps.assert_not_called()

    def test_each_step_is_run_for_the_owner_by_name(self):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=self.alice)
        GovJobsRunRequest.objects.create(owner=self.alice, steps=['score', 'assess'], cron_job_run=job)
        with mock.patch('govjobs.management.commands.run_govjobs_steps.call_command') as steps:
            call_command('run_govjobs_steps', job_run_id=job.pk)
        for call in steps.call_args_list:
            if call.args[0] in ('score_postings', 'assess_postings'):
                self.assertEqual(call.args[call.args.index('--username') + 1], 'alice')
        self.assertEqual([c.args[0] for c in steps.call_args_list], ['score_postings', 'assess_postings'])


class SpawnedProcessEnvironmentTests(TwoUsersTestCase):
    def spawn_env(self, user):
        job = CronJobRun.objects.create(command_name='run_govjobs_steps', status='running', triggered_by=user)
        operator = {'OPENROUTER_API_KEY': 'server-or', 'BRAVE_SEARCH_API_KEY': 'server-brave',
                    'PERPLEXITY_API_KEY': 'server-pplx', 'UNRELATED': 'kept'}
        with mock.patch.dict(os.environ, operator), mock.patch('subprocess.Popen') as popen:
            popen.return_value.pid = 4242
            job_runner._spawn_subprocess(job, user)
        return popen.call_args.kwargs['env']

    def test_a_user_started_child_gets_that_users_keys_and_none_of_the_operators(self):
        AppSettings.set('brave_search_api_key', 'alice-brave', user=self.alice)
        env = self.spawn_env(self.alice)
        self.assertEqual(env['OPENROUTER_API_KEY'], 'alice-key')
        self.assertEqual(env['BRAVE_SEARCH_API_KEY'], 'alice-brave')
        self.assertNotIn('PERPLEXITY_API_KEY', env)  # alice has none; the server's must not stand in
        self.assertEqual(env['UNRELATED'], 'kept')
        self.assertNotIn('bob-key', env.values())

    def test_a_user_with_no_keys_gets_no_keys_rather_than_the_servers(self):
        carol = User.objects.create_user('carol')
        env = self.spawn_env(carol)
        for name in ('OPENROUTER_API_KEY', 'BRAVE_SEARCH_API_KEY', 'PERPLEXITY_API_KEY'):
            self.assertNotIn(name, env)

    def test_a_shared_system_job_keeps_the_operators_environment(self):
        job = CronJobRun.objects.create(command_name='sync_greenhouse_jobs', status='running')
        with mock.patch.dict(os.environ, {'OPENROUTER_API_KEY': 'server-or'}), mock.patch('subprocess.Popen') as popen:
            popen.return_value.pid = 1
            job_runner._spawn_subprocess(job, None)
        self.assertEqual(popen.call_args.kwargs['env']['OPENROUTER_API_KEY'], 'server-or')
