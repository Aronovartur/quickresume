"""Tests for the Remote Jobs pages, the fit/assessment services and the Background Work run queue."""
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from remotejobs.models import PostingAssessment, RemoteJobPosting, RemoteJobsRunRequest
from remotejobs.services import assessment, fit, pipeline
from resume.models import APIUsage, AppSettings, Application, JobDescription, MasterResume
from surveillance.management.commands.run_cron_job import _VALID_TARGET_COMMANDS
from surveillance.models import CronJobRun
from surveillance.services import job_runner
from workers.services import runner as worker_runner

User = get_user_model()
LIST_URL = '/remotejobs/'
SPAWN = 'surveillance.services.job_runner._spawn_subprocess'
MODEL = 'google/gemini-2.5-flash-lite'
DATA_JD = (
    'Essential qualifications: experience with Python, SQL and Tableau dashboards. '
    'You must have experience with data analysis, data modelling and reporting.'
)
RESUME = 'Data analyst. Built Tableau dashboards in Python and SQL for reporting and data analysis.'
REPLY = 'FIT LEVEL: Strong\nCRITICAL GAP: No people management.'


def make(external_id='1', **kwargs):
    defaults = {
        'title': f'Developer {external_id}', 'company_name': 'Acme', 'category': 'Software Development',
        'job_type': 'full_time', 'candidate_required_location': 'Worldwide', 'salary_raw': '$100k',
        'description': DATA_JD, 'source_url': f'https://remotive.com/remote-jobs/x/role-{external_id}',
    }
    defaults.update(kwargs)
    return RemoteJobPosting.objects.create(source=RemoteJobPosting.SOURCE_REMOTIVE, external_id=external_id, **defaults)


class FakeService:
    def __init__(self, reply=REPLY):
        self.reply, self.calls = reply, []

    def assess_fit_level(self, resume, posting, model, **kwargs):
        self.calls.append(model)
        return {'content': self.reply, 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': Decimal('0.0001')}


class ViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u', password='p')
        self.client.force_login(self.user)

    def test_list_renders_with_attribution_to_remotive(self):
        make('1')
        response = self.client.get(LIST_URL)
        self.assertContains(response, 'Remote Jobs')
        self.assertContains(response, 'Developer 1')
        self.assertContains(response, 'https://remotive.com/remote-jobs/x/role-1')
        self.assertContains(response, 'Job data provided by')

    def test_detail_links_back_to_remotive(self):
        posting = make('1')
        response = self.client.get(f'{LIST_URL}{posting.pk}/')
        self.assertContains(response, posting.source_url)
        self.assertContains(response, 'View on Remotive')

    def test_description_html_is_never_rendered(self):
        posting = make('1', description_html='<script>alert(1)</script>', description='Plain <b>text</b>')
        response = self.client.get(f'{LIST_URL}{posting.pk}/')
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertContains(response, 'Plain &lt;b&gt;text&lt;/b&gt;')

    @override_settings(LOCAL_MODE=False)
    def test_pages_require_login(self):
        posting = make('1')
        self.client.logout()
        for method, url in (('get', LIST_URL), ('post', f'{LIST_URL}{posting.pk}/import/')):
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/accounts/login/', response.url)

    def test_empty_state(self):
        self.assertContains(self.client.get(LIST_URL), 'No remote postings yet')

    def test_filters(self):
        make('1', title='Python Role', category='Software Development')
        make('2', title='Sales Role', category='Sales', job_type='contract')
        make('3', title='Old Role', is_active=False, fed_to_quickresume=True)
        self.assertNotContains(self.client.get(LIST_URL, {'q': 'python'}), 'Sales Role')
        self.assertNotContains(self.client.get(LIST_URL, {'category': 'Sales'}), 'Python Role')
        self.assertNotContains(self.client.get(LIST_URL, {'job_type': 'contract'}), 'Python Role')
        self.assertNotContains(self.client.get(LIST_URL, {'state': 'open'}), 'Old Role')
        self.assertContains(self.client.get(LIST_URL, {'status': 'imported'}), 'Old Role')
        self.assertNotContains(self.client.get(LIST_URL, {'status': 'imported'}), 'Python Role')

    def test_import_creates_a_private_jd_and_marks_the_posting(self):
        posting = make('1', tags=['python'])
        response = self.client.post(f'{LIST_URL}{posting.pk}/import/')
        jd = JobDescription.objects.get(owner=self.user)
        self.assertRedirects(response, f'/generate/?jd={jd.pk}', fetch_redirect_response=False)
        self.assertEqual((jd.title, jd.company, jd.url), (posting.title, 'Acme', posting.source_url))
        self.assertIn('Source: Remotive', jd.content)
        self.assertIn(DATA_JD, jd.content)
        self.assertTrue(Application.objects.filter(job_description=jd, owner=self.user).exists())
        posting.refresh_from_db()
        self.assertTrue(posting.fed_to_quickresume)

    def test_import_requires_post(self):
        posting = make('1')
        self.assertEqual(self.client.get(f'{LIST_URL}{posting.pk}/import/').status_code, 405)

    def test_best_fit_sort_and_the_fit_column(self):
        MasterResume.objects.create(owner=self.user, name='Main', content=RESUME, is_default=True)
        make('1', title='Driver', description='Essential: a commercial driver licence and forklift certification.')
        make('2', title='Data', description=DATA_JD)
        response = self.client.get(LIST_URL, {'sort': 'fit'})
        titles = [p.title for p in response.context['postings']]
        self.assertEqual(titles, ['Data', 'Driver'])
        self.assertContains(response, 'keyword')


class AssessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('assess-owner')
        self.master = MasterResume.objects.create(owner=self.user, name='Main', content=RESUME, is_default=True)
        AppSettings.set(assessment.SETTING_KEY, MODEL, user=self.user)

    def test_a_read_is_stored_once_and_the_spend_recorded(self):
        posting, service = make('1'), FakeService()
        result = assessment.assess(self.user, self.master, posting, service=service)
        self.assertEqual((result.fit_level, result.critical_gap), ('strong', 'No people management.'))
        usage = APIUsage.objects.get()
        self.assertEqual((usage.purpose, usage.model), ('remote_fit_scoring', MODEL))
        with self.assertRaises(assessment.AlreadyAssessed):
            assessment.assess(self.user, self.master, posting, service=service)
        self.assertEqual(len(service.calls), 1)

    def test_no_model_means_no_call(self):
        AppSettings.set(assessment.SETTING_KEY, ' ', user=self.user)
        service = FakeService()
        with self.assertRaises(assessment.NotConfigured):
            assessment.assess(self.user, self.master, make('1'), service=service)
        self.assertEqual(service.calls, [])

    def test_no_description_imported_or_foreign_resume_are_refused_before_any_call(self):
        service = FakeService()
        other = User.objects.create_user('other')
        foreign = MasterResume.objects.create(owner=other, name='Theirs', content=RESUME)
        for posting, master in ((make('1', description=''), self.master),
                                (make('2', fed_to_quickresume=True), self.master),
                                (make('3'), foreign)):
            with self.assertRaises(assessment.AssessmentError):
                assessment.assess(self.user, master, posting, service=service)
        self.assertEqual(service.calls, [])

    def test_an_unusable_reply_stores_nothing_but_keeps_the_spend(self):
        with self.assertRaises(assessment.AssessmentError):
            assessment.assess(self.user, self.master, make('1'), service=FakeService(reply='fine, I guess'))
        self.assertEqual(PostingAssessment.objects.count(), 0)
        self.assertEqual(APIUsage.objects.count(), 1)

    def test_reads_are_private_to_their_owner(self):
        posting = make('1')
        assessment.assess(self.user, self.master, posting, service=FakeService())
        other = User.objects.create_user('other')
        assessment.attach_assessments([posting], other)
        self.assertIsNone(posting.assessment)

    def test_the_view_assesses_and_redirects_back(self):
        posting = make('1')
        self.client.force_login(self.user)
        with mock.patch('resume.services.openrouter.OpenRouterService', return_value=FakeService()):
            response = self.client.post(
                reverse('remotejobs_posting_assess', args=[posting.pk]),
                {'resume': self.master.pk, 'next': '/remotejobs/?q=x'},
            )
        self.assertRedirects(response, '/remotejobs/?q=x', fetch_redirect_response=False)
        self.assertEqual(PostingAssessment.objects.get().fit_level, 'strong')

    def test_the_view_refuses_an_offsite_redirect(self):
        posting = make('1')
        self.client.force_login(self.user)
        with mock.patch('resume.services.openrouter.OpenRouterService', return_value=FakeService()):
            response = self.client.post(
                reverse('remotejobs_posting_assess', args=[posting.pk]),
                {'resume': self.master.pk, 'next': 'https://evil.example/'},
            )
        self.assertRedirects(response, f'/remotejobs/{posting.pk}/', fetch_redirect_response=False)

    def test_top_candidates_takes_best_fits_not_read_or_imported(self):
        good, middling, imported = make('1'), make('2', description='Python role.'), make('3', fed_to_quickresume=True)
        fit.score_postings([good, middling, imported], self.master)
        assessment.assess(self.user, self.master, middling, service=FakeService())
        chosen = assessment.top_candidates(self.master, 10)
        self.assertEqual([p.pk for p in chosen], [good.pk])

    def test_assess_command_dry_run_calls_nothing(self):
        make('1')
        out = StringIO()
        with mock.patch('resume.services.openrouter.OpenRouterService') as svc:
            call_command('assess_remote_jobs', '--username', 'assess-owner', '--dry-run', stdout=out)
        svc.assert_not_called()
        self.assertIn('would read 1', out.getvalue())

    def test_assess_command_needs_a_model(self):
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        with self.assertRaises(CommandError):
            call_command('assess_remote_jobs', '--username', 'assess-owner', stdout=StringIO())

    def test_score_command_scores_open_postings(self):
        make('1'), make('2', is_active=False)
        call_command('score_remote_jobs', '--username', 'assess-owner', stdout=StringIO())
        self.assertEqual(self.master.remote_posting_matches.count(), 1)


class PipelineTests(SimpleTestCase):
    def test_steps_run_in_pipeline_order(self):
        self.assertEqual(pipeline.ordered(['assess', 'fetch', 'score']), ['fetch', 'score', 'assess'])
        self.assertEqual(pipeline.ordered(['score', 'rm -rf', 'score']), ['score'])

    def test_only_the_paid_steps_start_off(self):
        self.assertEqual([s.key for s in pipeline.STEPS if not s.default_on], ['enrich', 'assess'])

    def test_the_worker_command_is_whitelisted(self):
        self.assertIn('run_remotejobs_steps', _VALID_TARGET_COMMANDS)


class RunQueueTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('runner')
        self.other = User.objects.create_user('someone-else')

    def request_for(self, user=None, steps=('fetch', 'score'), **extra):
        return RemoteJobsRunRequest.objects.create(owner=user or self.user, steps=list(steps), **extra)

    def launch(self, run_request):
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            job = job_runner.launch_remotejobs_run(run_request, user=run_request.owner)
        return job, spawn

    def test_defaults_and_remembered_steps_are_per_user(self):
        self.assertEqual(pipeline.remembered_steps(self.user), ['fetch', 'companies', 'score'])
        pipeline.remember_steps(self.user, ['score'])
        self.assertEqual(pipeline.remembered_steps(self.user), ['score'])
        self.assertEqual(pipeline.remembered_steps(self.other), ['fetch', 'companies', 'score'])

    def test_an_idle_queue_starts_the_run(self):
        run = self.request_for()
        job, spawn = self.launch(run)
        run.refresh_from_db()
        self.assertEqual((job.command_name, run.cron_job_run_id, run.queued), ('run_remotejobs_steps', job.pk, False))
        spawn.assert_called_once()

    def test_a_run_in_progress_makes_the_next_wait_but_government_runs_do_not_block(self):
        CronJobRun.objects.create(command_name='run_govjobs_steps', status='running')
        self.assertIsNotNone(self.launch(self.request_for())[0])
        CronJobRun.objects.create(command_name='run_remotejobs_steps', status='running')
        run = self.request_for(user=self.other)
        job, spawn = self.launch(run)
        run.refresh_from_db()
        self.assertEqual((job, run.queued), (None, True))
        spawn.assert_not_called()

    def test_stopping_the_running_job_hands_on_to_the_next(self):
        job, _ = self.launch(self.request_for())
        waiting = self.request_for(user=self.other)
        self.launch(waiting)
        with mock.patch(SPAWN) as spawn, self.captureOnCommitCallbacks(execute=True):
            worker_runner.stop_job(job)
        waiting.refresh_from_db()
        self.assertIsNotNone(waiting.cron_job_run_id)
        spawn.assert_called_once()

    def test_a_run_can_only_be_started_by_its_owner(self):
        with self.assertRaises(ValueError):
            job_runner.launch_remotejobs_run(self.request_for(), user=self.other)

    def test_worker_runs_steps_in_order_and_records_outcomes(self):
        job = CronJobRun.objects.create(command_name='run_remotejobs_steps', status='running', triggered_by=self.user)
        run = self.request_for(steps=['score', 'fetch'], cron_job_run=job)
        calls = []

        def fake(name, *args, **kwargs):
            calls.append(name)
            kwargs['stdout'].write(f'{name}: summary\n')

        with mock.patch('remotejobs.management.commands.run_remotejobs_steps.call_command', side_effect=fake):
            call_command('run_remotejobs_steps', job_run_id=job.pk)
        run.refresh_from_db()
        self.assertEqual(calls, ['fetch_remote_jobs', 'score_remote_jobs'])
        self.assertEqual([r['status'] for r in run.results], ['done', 'done'])

    def test_a_failing_step_does_not_stop_later_ones_but_fails_the_run(self):
        job = CronJobRun.objects.create(command_name='run_remotejobs_steps', status='running', triggered_by=self.user)
        run = self.request_for(cron_job_run=job)

        def fake(name, *args, **kwargs):
            if name == 'fetch_remote_jobs':
                raise CommandError('Remotive down')

        with mock.patch('remotejobs.management.commands.run_remotejobs_steps.call_command', side_effect=fake):
            with self.assertRaises(CommandError):
                call_command('run_remotejobs_steps', job_run_id=job.pk)
        run.refresh_from_db()
        self.assertEqual([r['status'] for r in run.results], ['failed', 'done'])

    def test_a_job_started_by_someone_else_is_refused(self):
        job = CronJobRun.objects.create(command_name='run_remotejobs_steps', status='running', triggered_by=self.other)
        self.request_for(cron_job_run=job)
        with mock.patch('remotejobs.management.commands.run_remotejobs_steps.call_command') as steps:
            with self.assertRaises(CommandError):
                call_command('run_remotejobs_steps', job_run_id=job.pk)
        steps.assert_not_called()

    def test_queue_run_view_and_background_work_card(self):
        self.client.force_login(self.user)
        with mock.patch(SPAWN), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse('remotejobs_run_queue'), {'steps': ['score', 'fetch']})
        self.assertRedirects(response, reverse('background_work'), fetch_redirect_response=False)
        self.assertEqual(RemoteJobsRunRequest.objects.get().steps, ['fetch', 'score'])
        page = self.client.get(reverse('background_work'))
        self.assertContains(page, 'Remote Jobs refresh')

    def test_assess_step_is_dropped_without_a_model(self):
        self.client.force_login(self.user)
        with mock.patch(SPAWN), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('remotejobs_run_queue'), {'steps': ['fetch', 'assess']})
        self.assertEqual(RemoteJobsRunRequest.objects.get().steps, ['fetch'])

    def test_cancel_removes_only_my_waiting_runs(self):
        self.client.force_login(self.user)
        mine = self.request_for(queued=True)
        theirs = self.request_for(user=self.other, queued=True)
        self.client.post(reverse('remotejobs_run_cancel', args=[mine.pk]))
        self.assertFalse(RemoteJobsRunRequest.objects.filter(pk=mine.pk).exists())
        self.assertEqual(self.client.post(reverse('remotejobs_run_cancel', args=[theirs.pk])).status_code, 404)
