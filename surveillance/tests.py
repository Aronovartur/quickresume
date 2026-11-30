import datetime
import io
import json
import os
import tempfile
from unittest.mock import Mock, call, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse

from resume.models import AppSettings
from surveillance.forms import CompanyEditForm, CompanyForm
from surveillance.models import Company, CompanyDiscoveryRequest, CronJobRun, Job
from surveillance.services import ashby, company_brave_lookup, company_discovery_prompt, job_runner, lever, perplexity
from workers.services import runner as worker_runner
from surveillance.services.ats_detect import (
    detect_ats_from_url,
    extract_ashby_org,
    extract_greenhouse_token,
    extract_lever_org,
)
from surveillance.services.brave_search import brave_search
from surveillance.services.comp_extract import classify_work_mode, extract_compensation
from surveillance.services.company_import import import_companies
from surveillance.services.custom_scraper import run_custom_scrape
from surveillance.services.html_text import html_to_text
from surveillance.services.company_discovery import (
    discover_company_from_result,
    extract_company_name,
    is_duplicate,
    is_non_company_result,
    load_dedup_state,
)
from surveillance.services.company_intake import (
    apply_ats_url,
    default_scrape_instructions,
    get_or_create_company,
    normalize_company_name,
    record_company_from_job_description,
    resolve_native_ats,
    usable_url,
)
from surveillance.services.retry import TransientAPIError


class AtsDetectTests(TestCase):
    def test_detects_known_ats_from_url(self):
        self.assertEqual(detect_ats_from_url('https://boards.greenhouse.io/mongodb'), 'Greenhouse')
        self.assertEqual(detect_ats_from_url('https://job-boards.greenhouse.io/mongodb'), 'Greenhouse')
        self.assertEqual(detect_ats_from_url('https://jobs.lever.co/ro'), 'Lever')
        self.assertEqual(detect_ats_from_url('https://jobs.ashbyhq.com/linear'), 'Ashby')
        self.assertEqual(detect_ats_from_url('https://acme.myworkdayjobs.com/careers'), 'Workday')
        self.assertEqual(detect_ats_from_url('https://acme.bamboohr.com/careers'), 'BambooHR')

    def test_unrecognized_or_blank_url_returns_empty_string(self):
        self.assertEqual(detect_ats_from_url('https://example.com/careers'), '')
        self.assertEqual(detect_ats_from_url(''), '')
        self.assertEqual(detect_ats_from_url(None), '')

    def test_token_extractors(self):
        self.assertEqual(extract_greenhouse_token('https://boards.greenhouse.io/mongodb/jobs/123'), 'mongodb')
        self.assertEqual(extract_lever_org('https://jobs.lever.co/ro'), 'ro')
        self.assertEqual(extract_ashby_org('https://jobs.ashbyhq.com/linear'), 'linear')

    def test_extractors_return_empty_for_wrong_ats(self):
        self.assertEqual(extract_greenhouse_token('https://jobs.lever.co/ro'), '')
        self.assertEqual(extract_lever_org('https://boards.greenhouse.io/mongodb'), '')
        self.assertEqual(extract_ashby_org(''), '')


class CompExtractTests(TestCase):
    def test_extracts_salary_range(self):
        result = extract_compensation('The base salary range for this role is $120,000 - $150,000 per year.')
        self.assertEqual(result['type'], 'salary')
        self.assertEqual(result['pay_min'], 120000)
        self.assertEqual(result['pay_max'], 150000)
        self.assertEqual(result['period'], 'year')
        self.assertEqual(result['currency'], 'USD')

    def test_extracts_hourly_range(self):
        result = extract_compensation('This position pays $23 to $27 per hour depending on experience.')
        self.assertEqual(result['type'], 'hourly')
        self.assertEqual(result['pay_min'], 23)
        self.assertEqual(result['pay_max'], 27)
        self.assertEqual(result['period'], 'hour')

    def test_extracts_k_suffix_range(self):
        result = extract_compensation('Salary: $90k - $110k annually')
        self.assertEqual(result['pay_min'], 90000)
        self.assertEqual(result['pay_max'], 110000)

    def test_does_not_multiply_by_suffix_from_an_unrelated_following_word(self):
        # Regression: "2,455,000 Manager" must not read as 2,455,000 * 1e6 —
        # the M in "Manager" isn't a suffix on the number before it. This
        # exact shape (a large pre-expanded number immediately followed by a
        # capital-M word) once produced a pay_max of 2.45 trillion, which
        # overflowed the pay_max DecimalField (max_digits=12) and 500'd
        # /surveillance/jobs/ on read.
        result = extract_compensation(
            'Salary range: $1,903,000 - $2,455,000 Manager will discuss further in the interview.'
        )
        self.assertIsNotNone(result['pay_max'])
        self.assertLess(result['pay_max'], 100_000_000)
        self.assertEqual(result['pay_max'], 2455000)

    def test_rejects_implausibly_large_amount(self):
        result = extract_compensation('Salary: $999,999,999,999 per year')
        self.assertIsNone(result['pay_min'])

    def test_does_not_mistake_401k_for_compensation(self):
        result = extract_compensation(
            'We offer a competitive 401(k) match. Salary is not specified for this role.'
        )
        self.assertNotEqual(result['pay_min'], 401)
        self.assertNotEqual(result['pay_max'], 401)

    def test_no_signal_returns_empty_result(self):
        result = extract_compensation('We are looking for a passionate engineer to join our team.')
        self.assertEqual(result['type'], '')
        self.assertIsNone(result['pay_min'])
        self.assertIsNone(result['pay_max'])

    def test_blank_input_returns_empty_result(self):
        result = extract_compensation('')
        self.assertEqual(result['type'], '')
        self.assertIsNone(result['pay_min'])

    def test_classify_work_mode(self):
        self.assertEqual(classify_work_mode('Remote (US)'), 'remote')
        self.assertEqual(classify_work_mode('New York, NY (Hybrid)'), 'hybrid')
        self.assertEqual(classify_work_mode('San Francisco, CA'), 'onsite')
        self.assertEqual(classify_work_mode(''), '')


class HtmlTextTests(TestCase):
    def test_empty_input_returns_empty_string(self):
        self.assertEqual(html_to_text(''), '')
        self.assertEqual(html_to_text(None), '')
        self.assertEqual(html_to_text('   '), '')

    def test_strips_tags_and_preserves_paragraph_breaks(self):
        html = (
            '<div><p><strong>The Company</strong></p>'
            '<p><span>Versaterm is a PE-backed SaaS company.</span>&nbsp;</p>'
            '<ul><li>Lead end-to-end implementation.</li>'
            '<li>Mentor junior specialists.</li></ul></div>'
        )
        text = html_to_text(html)
        self.assertNotIn('<', text)
        self.assertIn('The Company', text)
        self.assertIn('Versaterm is a PE-backed SaaS company.', text)
        lines = text.splitlines()
        self.assertIn('- Lead end-to-end implementation.', lines)
        self.assertIn('- Mentor junior specialists.', lines)

    def test_drops_script_and_style_content(self):
        html = '<div><script>track();</script><style>.a{color:red}</style><p>Real text.</p></div>'
        text = html_to_text(html)
        self.assertEqual(text, 'Real text.')

    def test_plain_text_input_is_returned_unmodified(self):
        self.assertEqual(html_to_text('Just plain text, no markup.'), 'Just plain text, no markup.')

    def test_markdown_headings_and_tight_bullets(self):
        html = '<p><strong>Requirements</strong></p><ul><li>One</li><li>Two</li></ul><h2>Perks</h2><p>Snacks</p>'
        self.assertEqual(
            html_to_text(html),
            '### Requirements\n\n- One\n- Two\n\n### Perks\n\nSnacks',
        )

    def test_entity_encoded_html_is_decoded_then_cleaned(self):
        # Greenhouse delivers its description HTML-escaped.
        text = html_to_text('&lt;p&gt;Hi &amp;amp; welcome&lt;/p&gt;&lt;ul&gt;&lt;li&gt;a&lt;/li&gt;&lt;/ul&gt;')
        self.assertEqual(text, 'Hi & welcome\n\n- a')

    def test_cleanup_is_idempotent(self):
        once = html_to_text('<h3>Role</h3><ul><li>a</li></ul><p>x</p>')
        self.assertEqual(html_to_text(once), once)

    def test_hyperlink_text_is_kept(self):
        html = '<p>See <a href="https://example.com">Public Services and Procurement Canada</a>.</p>'
        text = html_to_text(html)
        self.assertIn('Public Services and Procurement Canada', text)


class LeverAdapterTests(TestCase):
    @patch('surveillance.services.lever.requests.get')
    def test_fetch_lever_jobs_returns_list(self, mock_get):
        mock_get.return_value = Mock(status_code=200, json=lambda: [{'id': 'abc', 'text': 'Engineer'}])
        jobs = lever.fetch_lever_jobs('ro')
        self.assertEqual(jobs, [{'id': 'abc', 'text': 'Engineer'}])

    @patch('surveillance.services.lever.requests.get')
    def test_fetch_lever_jobs_raises_on_404(self, mock_get):
        mock_get.return_value = Mock(status_code=404)
        with self.assertRaises(lever.LeverOrgInvalid):
            lever.fetch_lever_jobs('nonexistent-org')

    @patch('surveillance.services.retry.time.sleep')
    @patch('surveillance.services.lever.requests.get')
    def test_fetch_lever_jobs_raises_transient_after_retries_exhausted(self, mock_get, mock_sleep):
        mock_get.return_value = Mock(status_code=429)
        with self.assertRaises(TransientAPIError):
            lever.fetch_lever_jobs('ro')


class AshbyAdapterTests(TestCase):
    @patch('surveillance.services.ashby.requests.post')
    def test_fetch_ashby_jobs_returns_list(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {'data': {'jobBoard': {'jobPostings': [{'id': 'xyz', 'title': 'Engineer'}]}}},
        )
        jobs = ashby.fetch_ashby_jobs('linear')
        self.assertEqual(jobs, [{'id': 'xyz', 'title': 'Engineer'}])

    @patch('surveillance.services.ashby.requests.post')
    def test_fetch_ashby_jobs_raises_when_board_missing(self, mock_post):
        mock_post.return_value = Mock(status_code=200, json=lambda: {'data': {'jobBoard': None}})
        with self.assertRaises(ashby.AshbyOrgInvalid):
            ashby.fetch_ashby_jobs('nonexistent-org')

    @patch('surveillance.services.ashby.requests.post')
    def test_fetch_ashby_job_description_returns_html(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=lambda: {'data': {'jobPosting': {'id': 'xyz', 'descriptionHtml': '<p>Hi</p>'}}},
        )
        description = ashby.fetch_ashby_job_description('linear', 'xyz')
        self.assertEqual(description, '<p>Hi</p>')


class JobRunnerTests(TestCase):
    def test_launch_job_rejects_unknown_command(self):
        with self.assertRaises(job_runner.UnknownCommandError):
            job_runner.launch_job('not_a_real_command')

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_job_creates_running_row_and_stores_pid(self, mock_popen):
        mock_popen.return_value = Mock(pid=12345)
        job_run = job_runner.launch_job('sync_lever_jobs')
        self.assertEqual(job_run.status, CronJobRun.STATUS_RUNNING)
        self.assertEqual(job_run.pid, 12345)
        self.assertEqual(job_run.command_name, 'sync_lever_jobs')

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_job_refuses_second_job_while_one_running(self, mock_popen):
        mock_popen.return_value = Mock(pid=111)
        job_runner.launch_job('sync_lever_jobs')
        with self.assertRaises(job_runner.JobAlreadyRunningError):
            job_runner.launch_job('sync_ashby_jobs')

    def test_progress_reporter_is_noop_without_job_run_id(self):
        reporter = worker_runner.ProgressReporter(None, 10)
        reporter.update(5, 'Acme')  # must not raise — no DB row to touch

    @patch('workers.services.runner.subprocess.Popen')
    def test_progress_reporter_updates_job_run_row(self, mock_popen):
        mock_popen.return_value = Mock(pid=222)
        job_run = job_runner.launch_job('sync_lever_jobs')
        reporter = worker_runner.ProgressReporter(job_run.id, 10)
        reporter.update(3, 'Acme Corp')
        job_run.refresh_from_db()
        self.assertEqual(job_run.current, 3)
        self.assertEqual(job_run.total, 10)
        self.assertEqual(job_run.current_label, 'Acme Corp')

    @patch('workers.services.runner.os.kill')
    @patch('workers.services.runner.subprocess.Popen')
    def test_stop_job_kills_process_and_marks_stopped(self, mock_popen, mock_kill):
        mock_popen.return_value = Mock(pid=333)
        job_run = job_runner.launch_job('sync_lever_jobs')
        worker_runner.stop_job(job_run)
        mock_kill.assert_called_once()
        job_run.refresh_from_db()
        self.assertEqual(job_run.status, CronJobRun.STATUS_STOPPED)
        self.assertIsNotNone(job_run.finished_at)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_company_discovery_creates_and_links_job_run(self, mock_popen):
        mock_popen.return_value = Mock(pid=444)
        discovery_request = CompanyDiscoveryRequest.objects.create(prompt='fintech startups in Austin')

        job_run = job_runner.launch_company_discovery(discovery_request)

        self.assertEqual(job_run.command_name, 'discover_companies_from_prompt')
        self.assertEqual(job_run.status, CronJobRun.STATUS_RUNNING)
        self.assertEqual(job_run.pid, 444)
        discovery_request.refresh_from_db()
        self.assertEqual(discovery_request.cron_job_run_id, job_run.id)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_company_discovery_links_request_before_spawning_subprocess(self, mock_popen):
        # Regression: the child process reads job_run.discovery_request as soon as
        # it starts, so the FK must already be committed by the time Popen runs —
        # not after, which would race a fast-starting child against this save().
        discovery_request = CompanyDiscoveryRequest.objects.create(prompt='fintech startups in Austin')

        def assert_already_linked(*args, **kwargs):
            discovery_request.refresh_from_db()
            self.assertIsNotNone(discovery_request.cron_job_run_id)
            return Mock(pid=555)

        mock_popen.side_effect = assert_already_linked

        job_runner.launch_company_discovery(discovery_request)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_company_discovery_refuses_while_another_job_running(self, mock_popen):
        mock_popen.return_value = Mock(pid=1)
        job_runner.launch_job('sync_lever_jobs')
        discovery_request = CompanyDiscoveryRequest.objects.create(prompt='fintech startups in Austin')

        with self.assertRaises(job_runner.JobAlreadyRunningError):
            job_runner.launch_company_discovery(discovery_request)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_job_is_not_blocked_by_a_running_batch_generate_resumes_job(self, mock_popen):
        # batch_generate_resumes is intentionally excluded from
        # EXCLUSIVE_COMMAND_NAMES — a per-user resume-generation subprocess
        # has no shared external rate limit or scraping target, so it must
        # not serialize against (or be serialized against by) pipeline runs.
        mock_popen.return_value = Mock(pid=1)
        CronJobRun.objects.create(command_name='batch_generate_resumes', status=CronJobRun.STATUS_RUNNING)

        job_run = job_runner.launch_job('sync_lever_jobs')  # must not raise

        self.assertEqual(job_run.status, CronJobRun.STATUS_RUNNING)

    @patch('workers.services.runner.subprocess.Popen')
    def test_launch_batch_resume_generation_is_not_blocked_by_a_running_pipeline_job(self, mock_popen):
        from resume.models import BatchResumeGenerationRequest

        mock_popen.return_value = Mock(pid=1)
        job_runner.launch_job('sync_lever_jobs')
        batch_request = BatchResumeGenerationRequest.objects.create(model_id='test/model', items=[])

        job_run = job_runner.launch_batch_resume_generation(batch_request)  # must not raise

        self.assertEqual(job_run.command_name, 'batch_generate_resumes')
        self.assertEqual(job_run.status, CronJobRun.STATUS_RUNNING)

    @patch('workers.services.runner.subprocess.Popen')
    def test_second_batch_generation_for_same_user_queues_behind_the_first(self, mock_popen):
        from django.contrib.auth.models import User
        from resume.models import BatchResumeGenerationRequest

        mock_popen.return_value = Mock(pid=1)
        user = User.objects.create_user('queuer')
        first = BatchResumeGenerationRequest.objects.create(owner=user, model_id='test/model', items=[])
        self.assertIsNotNone(job_runner.launch_batch_resume_generation(first, user=user))
        second = BatchResumeGenerationRequest.objects.create(owner=user, model_id='test/model', items=[])

        self.assertIsNone(job_runner.launch_batch_resume_generation(second, user=user))

        second.refresh_from_db()
        self.assertTrue(second.queued)
        self.assertIsNone(second.cron_job_run)
        self.assertEqual(mock_popen.call_count, 1)

    @patch('workers.services.runner.subprocess.Popen')
    def test_queued_batch_starts_when_predecessor_finishes(self, mock_popen):
        from django.contrib.auth.models import User
        from resume.models import BatchResumeGenerationRequest

        mock_popen.return_value = Mock(pid=1)
        user = User.objects.create_user('queuer2')
        first = BatchResumeGenerationRequest.objects.create(owner=user, model_id='m', items=[])
        run = job_runner.launch_batch_resume_generation(first, user=user)
        second = BatchResumeGenerationRequest.objects.create(owner=user, model_id='m', items=[])
        job_runner.launch_batch_resume_generation(second, user=user)
        CronJobRun.objects.filter(pk=run.pk).update(status=CronJobRun.STATUS_SUCCEEDED)

        started = job_runner.start_next_queued_batch(user)

        self.assertIsNotNone(started)
        second.refresh_from_db()
        self.assertFalse(second.queued)
        self.assertEqual(second.cron_job_run_id, started.pk)

    @patch('workers.services.runner.subprocess.Popen')
    def test_other_users_batch_generation_does_not_queue(self, mock_popen):
        from django.contrib.auth.models import User
        from resume.models import BatchResumeGenerationRequest

        mock_popen.return_value = Mock(pid=1)
        a, b = User.objects.create_user('ua'), User.objects.create_user('ub')
        job_runner.launch_batch_resume_generation(
            BatchResumeGenerationRequest.objects.create(owner=a, model_id='m', items=[]), user=a)
        run = job_runner.launch_batch_resume_generation(
            BatchResumeGenerationRequest.objects.create(owner=b, model_id='m', items=[]), user=b)
        self.assertEqual(run.status, CronJobRun.STATUS_RUNNING)


class CronDashboardScopeTests(TestCase):
    """
    The Cron Jobs page is a shared, multi-user ops view for pipeline
    commands. Now that batch_generate_resumes jobs run independently (see
    JobRunnerTests), they must stay off this page entirely - otherwise a
    user's private resume-generation activity would leak into a shared
    dashboard, and its "running" banner/polling would report the wrong job.
    """

    def setUp(self):
        user = User.objects.create_user(username='jane', password='password-for-jane')
        self.client.force_login(user)

    def test_dashboard_running_banner_ignores_resume_generation_jobs(self):
        CronJobRun.objects.create(command_name='batch_generate_resumes', status=CronJobRun.STATUS_RUNNING)

        response = self.client.get(reverse('surveillance_cron_dashboard'))

        self.assertIsNone(response.context['running_job'])

    def test_dashboard_history_excludes_resume_generation_jobs(self):
        CronJobRun.objects.create(command_name='batch_generate_resumes', status=CronJobRun.STATUS_SUCCEEDED)

        response = self.client.get(reverse('surveillance_cron_dashboard'))

        self.assertNotIn('batch_generate_resumes', [r.command_name for r in response.context['recent_runs']])

    def test_cron_status_ignores_resume_generation_jobs(self):
        CronJobRun.objects.create(command_name='batch_generate_resumes', status=CronJobRun.STATUS_RUNNING)

        response = self.client.get(reverse('surveillance_cron_status'))

        self.assertEqual(response.json(), {'running': False})


class CompanyDiscoveryTests(TestCase):
    def test_is_non_company_result_flags_listicles_and_articles(self):
        self.assertTrue(is_non_company_result({'title': '10 Best PropTech Companies in Toronto', 'url': 'https://example.com/'}))
        self.assertTrue(is_non_company_result({'title': 'Top 10 SaaS Alternatives', 'url': 'https://example.com/'}))
        self.assertTrue(is_non_company_result({'title': 'Acme Software', 'url': 'https://example.com/blog/acme-review'}))

    def test_is_non_company_result_flags_excluded_directory_domains(self):
        self.assertTrue(is_non_company_result({'title': 'Some Thread', 'url': 'https://reddit.com/r/saas/1'}))
        self.assertTrue(is_non_company_result({'title': 'Acme Corp Software', 'url': 'https://www.g2.com/products/acme'}))

    def test_is_non_company_result_keeps_plausible_homepages(self):
        self.assertFalse(is_non_company_result({
            'title': 'Acme Software | Property Management Platform',
            'url': 'https://acmesoftware.com/',
        }))
        self.assertFalse(is_non_company_result({'title': 'BestBuy Careers', 'url': 'https://bestbuy.com/careers'}))

    def test_extract_company_name_splits_on_separator(self):
        self.assertEqual(
            extract_company_name('Acme Software | Property Management Platform', 'https://acmesoftware.com/'),
            'Acme Software',
        )
        self.assertEqual(extract_company_name('Acme Corp - Careers', 'https://acmecorp.com/careers'), 'Acme Corp')

    def test_extract_company_name_falls_back_to_domain(self):
        long_tagline = 'The best way to manage your entire property portfolio from one dashboard'
        self.assertEqual(extract_company_name(long_tagline, 'https://www.get-acme.io/'), 'Get Acme')
        self.assertEqual(extract_company_name('', 'https://www.get-acme.io/'), 'Get Acme')

    def test_is_duplicate_matches_name_or_domain(self):
        # seen_names holds normalized name_keys, so 'Acme Corp' is 'acme'.
        seen_names = {'acme'}
        seen_domains = {'acme.com'}
        self.assertTrue(is_duplicate('Acme Corp', 'other.com', seen_names, seen_domains))
        self.assertTrue(is_duplicate('Other Name', 'acme.com', seen_names, seen_domains))
        self.assertFalse(is_duplicate('New Co', 'newco.com', seen_names, seen_domains))

    def test_is_duplicate_matches_across_legal_suffix_variants(self):
        seen_names = {'acme'}
        for variant in ('Acme, Inc.', 'ACME Corporation', 'Acme Ltd', 'acme'):
            self.assertTrue(
                is_duplicate(variant, '', seen_names, set()),
                f'{variant!r} should dedupe against an existing "Acme"',
            )
        # ...but a genuinely different company that merely starts the same
        # must still get through.
        self.assertFalse(is_duplicate('Acme Software', '', seen_names, set()))

    def test_discover_company_from_result_creates_pending_company(self):
        seen_names, seen_domains = set(), set()
        result = {'title': 'Acme Software | Property Management Platform', 'url': 'https://acmesoftware.com/'}

        outcome, company, _detail = discover_company_from_result(result, 'Toronto', seen_names, seen_domains)

        self.assertEqual(outcome, 'created')
        self.assertEqual(company.name, 'Acme Software')
        self.assertEqual(company.city, 'Toronto')
        self.assertEqual(company.website_url, 'https://acmesoftware.com/')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)

    def test_discover_company_from_result_skips_duplicates(self):
        seen_names, seen_domains = set(), set()
        result = {'title': 'Acme Software | Property Management Platform', 'url': 'https://acmesoftware.com/'}
        discover_company_from_result(result, 'Toronto', seen_names, seen_domains)

        outcome, company, _detail = discover_company_from_result(
            {'title': 'Acme Software - Careers', 'url': 'https://acmesoftware.com/careers'},
            'Toronto', seen_names, seen_domains,
        )

        self.assertEqual(outcome, 'duplicate')
        self.assertIsNone(company)
        self.assertEqual(Company.objects.count(), 1)

    def test_discover_company_from_result_dry_run_creates_nothing(self):
        seen_names, seen_domains = set(), set()
        result = {'title': 'Acme Software | Property Management Platform', 'url': 'https://acmesoftware.com/'}

        outcome, company, _detail = discover_company_from_result(
            result, 'Toronto', seen_names, seen_domains, dry_run=True,
        )

        self.assertEqual(outcome, 'created')
        self.assertIsNone(company)
        self.assertEqual(Company.objects.count(), 0)
        self.assertIn('acme software', seen_names)


class CompanyDiscoveryPromptTests(TestCase):
    @patch('resume.services.openrouter.OpenRouterService')
    def test_generate_search_queries_parses_and_dedupes(self, mock_service_cls):
        mock_service_cls.return_value = Mock(ask=Mock(return_value={
            'content': '["fintech startups Austin", "fintech startups Austin", "Austin fintech companies"]',
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0,
        }))

        queries = company_discovery_prompt.generate_search_queries('fintech startups in Austin')

        self.assertEqual(queries, ['fintech startups Austin', 'Austin fintech companies'])

    @patch('resume.services.openrouter.OpenRouterService')
    def test_generate_search_queries_raises_on_non_json(self, mock_service_cls):
        mock_service_cls.return_value = Mock(ask=Mock(return_value={
            'content': 'not json', 'prompt_tokens': 0, 'completion_tokens': 0, 'cost_usd': 0,
        }))

        with self.assertRaises(company_discovery_prompt.CompanyDiscoveryError):
            company_discovery_prompt.generate_search_queries('anything')

    def test_amalgamate_search_results_dedupes_by_url_and_truncates_description(self):
        search_log = [
            {'query': 'q1', 'results': [
                {'title': 'A', 'url': 'https://a.com', 'description': 'x' * 300},
                {'title': 'B', 'url': 'https://b.com', 'description': 'y'},
            ]},
            {'query': 'q2', 'results': [
                {'title': 'A dup', 'url': 'https://a.com', 'description': 'z'},
                {'title': 'C', 'url': 'https://c.com', 'description': 'w'},
            ]},
        ]

        amalgamated = company_discovery_prompt.amalgamate_search_results(search_log)

        self.assertEqual([r['url'] for r in amalgamated], ['https://a.com', 'https://b.com', 'https://c.com'])
        self.assertEqual(len(amalgamated[0]['description']), 200)

    def test_amalgamate_search_results_respects_max_results(self):
        search_log = [{'query': 'q', 'results': [
            {'title': f'T{i}', 'url': f'https://site{i}.com', 'description': ''} for i in range(10)
        ]}]

        amalgamated = company_discovery_prompt.amalgamate_search_results(search_log, max_results=3)

        self.assertEqual(len(amalgamated), 3)

    @patch('resume.services.openrouter.OpenRouterService')
    def test_discover_companies_via_deepseek_parses_response(self, mock_service_cls):
        mock_service_cls.return_value = Mock(ask=Mock(return_value={
            'content': (
                '[{"name": "Acme Fintech", "website_url": "https://acmefintech.com", '
                '"city": "Austin", "reason": "fintech startup in Austin"}]'
            ),
            'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0,
        }))

        discovered = company_discovery_prompt.discover_companies_via_deepseek(
            'fintech startups in Austin',
            [{'title': 'Acme', 'url': 'https://acmefintech.com', 'description': 'fintech'}],
        )

        self.assertEqual(len(discovered), 1)
        self.assertEqual(discovered[0]['name'], 'Acme Fintech')
        self.assertEqual(discovered[0]['website_url'], 'https://acmefintech.com')

    def test_discover_companies_via_deepseek_skips_call_for_empty_pool(self):
        # No OpenRouterService mock — an empty candidate pool must short-circuit
        # before any model call is attempted.
        self.assertEqual(company_discovery_prompt.discover_companies_via_deepseek('anything', []), [])

    def test_create_company_from_discovery_creates_pending_company(self):
        seen_names, seen_domains = set(), set()
        item = {
            'name': 'Acme Fintech', 'website_url': 'https://acmefintech.com',
            'city': 'Austin', 'reason': 'fintech startup in Austin',
        }

        outcome, company, _detail = company_discovery_prompt.create_company_from_discovery(item, seen_names, seen_domains)

        self.assertEqual(outcome, 'created')
        self.assertEqual(company.name, 'Acme Fintech')
        self.assertEqual(company.description, 'fintech startup in Austin')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)

    def test_create_company_from_discovery_skips_existing_duplicate_name(self):
        Company.objects.create(name='Acme Fintech')
        seen_names, seen_domains = load_dedup_state()
        item = {'name': 'Acme Fintech', 'website_url': 'https://acmefintech.com', 'city': '', 'reason': ''}

        outcome, company, _detail = company_discovery_prompt.create_company_from_discovery(item, seen_names, seen_domains)

        self.assertEqual(outcome, 'duplicate')
        self.assertIsNone(company)
        self.assertEqual(Company.objects.count(), 1)

    @patch('surveillance.services.brave_search.brave_search')
    def test_run_single_search_query_uses_brave_by_default(self, mock_brave):
        mock_brave.return_value = [{'title': 'Acme', 'url': 'https://acme.com', 'description': 'x'}]

        record = company_discovery_prompt.run_single_search_query('acme companies')

        self.assertEqual(record['source'], 'brave')
        self.assertEqual(record['result_count'], 1)
        mock_brave.assert_called_once()

    @patch('surveillance.services.brave_search.brave_search')
    def test_run_single_search_query_trims_results_to_known_fields(self, mock_brave):
        # Brave's raw result payload carries extra metadata (e.g. a
        # breadcrumb-style meta_url.path) that isn't title/url/description
        # and isn't read anywhere downstream — it must not survive into the
        # stored record, since unusual characters in exactly this kind of
        # field are what broke prod DB writes.
        mock_brave.return_value = [{
            'title': 'Acme',
            'url': 'https://acme.com',
            'description': 'x',
            'meta_url': {'path': '› careers › acme'},
            'age': '3 days ago',
            'language': 'en',
        }]

        record = company_discovery_prompt.run_single_search_query('acme companies')

        self.assertEqual(
            record['results'],
            [{'title': 'Acme', 'url': 'https://acme.com', 'description': 'x'}],
        )

    @patch('surveillance.services.perplexity.perplexity_search')
    def test_run_single_search_query_uses_perplexity_when_requested(self, mock_perplexity):
        mock_perplexity.return_value = [{'title': '', 'url': 'https://acme.com', 'description': 'x'}]

        record = company_discovery_prompt.run_single_search_query('acme companies', use_perplexity=True)

        self.assertEqual(record['source'], 'perplexity')
        mock_perplexity.assert_called_once()

    @patch('surveillance.services.brave_search.brave_search')
    def test_run_single_search_query_records_error_on_transient_failure(self, mock_brave):
        mock_brave.side_effect = TransientAPIError('rate limited')

        record = company_discovery_prompt.run_single_search_query('acme companies')

        self.assertEqual(record['result_count'], 0)
        self.assertEqual(record['results'], [])
        self.assertIn('rate limited', record['error'])

    @patch('surveillance.services.brave_search.brave_search')
    @patch('resume.services.openrouter.OpenRouterService')
    def test_run_discovery_pipeline_end_to_end(self, mock_service_cls, mock_brave):
        # Proves the consolidated orchestrator (query gen -> search ->
        # amalgamate -> DeepSeek match -> create) is wired the same way the
        # management command used to do it inline, now that the whole
        # sequence lives in run_discovery_pipeline() instead.
        mock_service_cls.return_value = Mock(ask=Mock(side_effect=[
            {
                'content': '["fintech startups Toronto"]',
                'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0,
            },
            {
                'content': (
                    '[{"name": "Acme Fintech", "website_url": "https://acmefintech.com", '
                    '"city": "Toronto", "reason": "fintech startup"}]'
                ),
                'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0,
            },
        ]))
        mock_brave.return_value = [
            {'title': 'Acme Fintech', 'url': 'https://acmefintech.com', 'description': 'A fintech company'},
        ]

        request_obj = CompanyDiscoveryRequest.objects.create(prompt='fintech startups in Toronto')
        echoed = []

        result = company_discovery_prompt.run_discovery_pipeline(
            request_obj, echo=lambda message, level='info': echoed.append((level, message)),
        )

        request_obj.refresh_from_db()
        self.assertEqual(result['duplicate_count'], 0)
        self.assertEqual([c.name for c in result['created']], ['Acme Fintech'])
        self.assertEqual(request_obj.generated_queries, ['fintech startups Toronto'])
        self.assertEqual(len(request_obj.search_log), 1)
        self.assertEqual(request_obj.discovered_payload[0]['name'], 'Acme Fintech')
        self.assertEqual(list(request_obj.created_companies.values_list('name', flat=True)), ['Acme Fintech'])
        self.assertTrue(any(level == 'success' for level, _msg in echoed))


class CompanyBraveLookupTests(TestCase):
    def setUp(self):
        # Real throttling logic still runs (proves it doesn't crash / still
        # spaces calls out), it just doesn't actually block wall-clock time.
        patcher = patch('surveillance.services.company_brave_lookup.time.sleep')
        patcher.start()
        self.addCleanup(patcher.stop)

    def _brave_response(self, content, prompt_tokens=10, completion_tokens=5, status_code=200):
        return Mock(
            status_code=status_code,
            json=lambda: {
                'choices': [{'message': {'content': content}}],
                'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens},
            },
        )

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key', return_value='fake-key')
    @patch('surveillance.services.company_brave_lookup.requests.post')
    def test_call_brave_answers_parses_content_and_usage(self, mock_post, _mock_key):
        mock_post.return_value = self._brave_response('hello', prompt_tokens=7, completion_tokens=3)

        content, prompt_tokens, completion_tokens = company_brave_lookup._call_brave_answers('a question')

        self.assertEqual(content, 'hello')
        self.assertEqual((prompt_tokens, completion_tokens), (7, 3))
        # Real API requires the key in this exact header (verified against the live endpoint).
        self.assertEqual(mock_post.call_args.kwargs['headers']['X-Subscription-Token'], 'fake-key')

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key')
    @patch('surveillance.services.company_brave_lookup.requests.post')
    def test_enrich_company_via_brave_resolves_key_for_the_calling_user(self, mock_post, mock_get_key):
        # Regression: get_brave_search_api_key(user=None) can only ever see the
        # BRAVE_SEARCH_API_KEY env var, never a key saved on the Settings page
        # (which is stored per-user) — every call in this file must thread the
        # real user through, all the way from enrich_company_via_brave down to
        # the actual HTTP call, or a user with a Settings-page key gets a false
        # "no key configured" even though they configured one correctly.
        user = User.objects.create_user(username='alice')
        mock_get_key.return_value = 'alices-key'
        mock_post.return_value = self._brave_response(
            '{"website_url": "", "careers_url": "", "ats_type": "", "description": ""}',
        )
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company, user=user)

        mock_get_key.assert_called_once_with(user)

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key', return_value='fake-key')
    @patch('surveillance.services.company_brave_lookup.requests.post')
    def test_call_brave_answers_raises_clear_error_when_plan_not_subscribed(self, mock_post, _mock_key):
        # Regression: this is the exact error a Search-only key gets back from the
        # real endpoint — Answers is a separate paid plan, not an add-on. Must not
        # surface as a bare, confusing "HTTP 400".
        mock_post.return_value = Mock(
            status_code=400,
            json=lambda: {'error': {'code': 'OPTION_NOT_IN_PLAN', 'detail': 'The option is not subscribed in the plan.'}},
            text='...',
        )

        with self.assertRaises(RuntimeError) as ctx:
            company_brave_lookup._call_brave_answers('a question')

        self.assertIn('separate plan', str(ctx.exception))

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key', return_value='')
    def test_call_brave_answers_raises_when_no_key_configured(self, _mock_key):
        with self.assertRaises(RuntimeError):
            company_brave_lookup._call_brave_answers('a question')

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key', return_value='fake-key')
    @patch('surveillance.services.company_brave_lookup.requests.post')
    def test_call_brave_answers_raises_transient_on_429(self, mock_post, _mock_key):
        mock_post.return_value = Mock(status_code=429, text='rate limited')

        with self.assertRaises(TransientAPIError):
            company_brave_lookup._call_brave_answers('a question')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_lookup_company_via_brave_trusts_url_over_self_reported_ats(self, mock_call):
        # Brave's answer self-reports "Lever" but the URL is a Greenhouse board —
        # the URL must win, same rule company_llm_lookup.py used to apply.
        mock_call.return_value = (
            '{"website_url": "https://acme.com", "careers_url": '
            '"https://boards.greenhouse.io/acme", "ats_type": "Lever", '
            '"description": "Acme makes widgets."}',
            10, 5,
        )

        result = company_brave_lookup.lookup_company_via_brave('Acme')

        self.assertEqual(result['ats_type'], 'Greenhouse')
        self.assertEqual(result['careers_url'], 'https://boards.greenhouse.io/acme')
        self.assertEqual(result['description'], 'Acme makes widgets.')
        self.assertGreater(result['cost_usd'], 0)

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_lookup_company_via_brave_raises_on_non_json(self, mock_call):
        mock_call.return_value = ('not json', 0, 0)

        with self.assertRaises(company_brave_lookup.CompanyLookupError):
            company_brave_lookup.lookup_company_via_brave('Acme')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_lookup_company_via_brave_wraps_call_failures(self, mock_call):
        mock_call.side_effect = RuntimeError('not on the Answers plan')

        with self.assertRaises(company_brave_lookup.CompanyLookupError):
            company_brave_lookup.lookup_company_via_brave('Acme')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_enrich_company_via_brave_resolves_greenhouse_token_and_enriches(self, mock_call):
        mock_call.return_value = (
            '{"website_url": "https://acme.com", "careers_url": '
            '"https://boards.greenhouse.io/acme", "ats_type": "Greenhouse", '
            '"description": "Acme makes widgets."}',
            10, 5,
        )
        company = Company.objects.create(name='Acme')

        result = company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.greenhouse_token, 'acme')
        self.assertEqual(company.careers_url, 'https://boards.greenhouse.io/acme')
        self.assertEqual(company.description, 'Acme makes widgets.')
        self.assertIsNotNone(company.llm_enriched_at)
        self.assertEqual(result['ats_type'], 'Greenhouse')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_enrich_company_via_brave_flags_when_no_token_found(self, mock_call):
        mock_call.return_value = ('{"website_url": "", "careers_url": "", "ats_type": "", "description": ""}', 10, 5)
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)
        self.assertEqual(company.enrichment_attempts, 1)

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_enrich_company_via_brave_escalates_to_manual_review_after_max_attempts(self, mock_call):
        mock_call.return_value = ('{"website_url": "", "careers_url": "", "ats_type": "", "description": ""}', 10, 5)
        company = Company.objects.create(
            name='Acme',
            enrichment_status=Company.STATUS_FLAGGED,
            enrichment_attempts=company_brave_lookup.MAX_ENRICHMENT_ATTEMPTS - 1,
        )

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_MANUAL_REVIEW)
        self.assertEqual(company.enrichment_attempts, company_brave_lookup.MAX_ENRICHMENT_ATTEMPTS)

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_run_bulk_enrichment_counts_and_continues_past_a_failed_lookup(self, mock_call):
        good = Company.objects.create(name='Acme')
        bad = Company.objects.create(name='Globex')
        mock_call.side_effect = [
            ('{"website_url": "https://acme.com", "careers_url": "", "ats_type": "", "description": ""}', 1, 1),
            RuntimeError('not on the Answers plan'),
        ]

        stats = company_brave_lookup.run_bulk_enrichment(
            Company.objects.filter(pk__in=[good.pk, bad.pk]).order_by('pk'),
        )

        self.assertEqual(
            stats,
            {'processed': 2, 'enriched': 1, 'no_data': 0, 'failed': 1, 'stopped_early': False},
        )

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_run_bulk_enrichment_stops_the_run_when_the_brave_quota_is_gone(self, mock_call):
        good = Company.objects.create(name='Acme')
        Company.objects.create(name='Globex')
        Company.objects.create(name='Initech')
        mock_call.side_effect = [
            (
                '{"website_url": "https://acme.com", "careers_url": "https://acme.com/careers", '
                '"ats_type": "", "description": ""}',
                1, 1,
            ),
            company_brave_lookup.BraveQuotaExceededError('Brave Answers usage limit exceeded'),
        ]

        stats = company_brave_lookup.run_bulk_enrichment(Company.objects.all().order_by('pk'))

        # The quota company and everything after it are left untouched for a
        # later run rather than each making its own doomed request.
        self.assertEqual(mock_call.call_count, 2)
        self.assertTrue(stats['stopped_early'])
        self.assertEqual(stats['processed'], 1)
        self.assertEqual(stats['enriched'], 1)
        self.assertEqual(stats['failed'], 0)
        good.refresh_from_db()
        self.assertEqual(good.enrichment_status, Company.STATUS_ENRICHED)

    @patch('surveillance.services.company_brave_lookup.get_brave_search_api_key', return_value='fake-key')
    @patch('surveillance.services.company_brave_lookup.requests.post')
    def test_brave_402_raises_a_quota_error_naming_the_limit(self, mock_post, _mock_key):
        mock_post.return_value = Mock(status_code=402, text='', json=lambda: {
            'error': {
                'status': 402, 'detail': 'Usage limit exceeded.', 'code': 'USAGE_LIMIT_EXCEEDED',
                'meta': {'current_spend': 1.51, 'usage_limit': 1.0, 'usage_limit_type': 'monthly'},
            },
        })

        with self.assertRaises(company_brave_lookup.BraveQuotaExceededError) as ctx:
            company_brave_lookup.lookup_company_via_brave('Acme')

        self.assertIn('$1.51', str(ctx.exception))
        self.assertIn('$1.00 monthly limit', str(ctx.exception))
        # Not retried: a spend cap will not clear itself between attempts.
        self.assertEqual(mock_post.call_count, 1)

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_a_refusal_answer_is_reported_as_a_refusal_not_bad_json(self, mock_call):
        mock_call.return_value = (
            'I cannot provide real-time web research or access current external sources.', 5, 5,
        )

        with self.assertRaises(company_brave_lookup.CompanyLookupError) as ctx:
            company_brave_lookup.lookup_company_via_brave('Blair AI')

        self.assertIn('declined to research', str(ctx.exception))


class PerplexitySearchTests(TestCase):
    @patch('surveillance.services.perplexity.get_perplexity_api_key', return_value='fake-key')
    @patch('surveillance.services.perplexity.requests.post')
    def test_perplexity_search_returns_brave_compatible_shape(self, mock_post, _mock_key):
        mock_post.return_value = Mock(status_code=200, json=lambda: {
            'choices': [{'message': {'content': 'A grounded answer about fintech startups.'}}],
            'citations': ['https://acme.com', 'https://beta.com'],
        })

        results = perplexity.perplexity_search('fintech startups austin', count=10)

        self.assertEqual([r['url'] for r in results], ['https://acme.com', 'https://beta.com'])
        self.assertEqual(results[0]['title'], '')
        self.assertIn('fintech', results[0]['description'])

    @patch('surveillance.services.perplexity.get_perplexity_api_key', return_value='')
    def test_perplexity_search_raises_without_api_key(self, _mock_key):
        with self.assertRaises(RuntimeError):
            perplexity.perplexity_search('anything')


class SharedKeyApiKeyIsolationTests(TestCase):
    """Same rule as resume.tests.OpenRouterServiceApiKeyIsolationTests, for
    the two other per-user, Settings-page-configurable API keys:
    get_brave_search_api_key/get_perplexity_api_key resolve one specific
    user's own key or nothing — never the operator's shared env key,
    regardless of the user argument, including None. A genuinely user-less
    caller (the bare enrich_description management command, or
    enrich_companies_via_brave's unattended-cron path) that wants the
    operator's own key reads it from os.environ itself and passes it
    explicitly as brave_search/perplexity's api_key= override instead.
    """

    def setUp(self):
        self.user = User.objects.create_user(username='erin', password='password-for-erin')

    def test_brave_key_real_user_without_own_key_does_not_use_shared_env_key(self):
        from surveillance.services.keys import get_brave_search_api_key
        with self.settings(BRAVE_SEARCH_API_KEY='shared-owner-key'):
            self.assertEqual(get_brave_search_api_key(self.user), '')

    def test_brave_key_real_user_with_own_key_uses_it(self):
        from surveillance.services.keys import get_brave_search_api_key
        AppSettings.set('brave_search_api_key', 'erins-own-key', user=self.user)
        with self.settings(BRAVE_SEARCH_API_KEY='shared-owner-key'):
            self.assertEqual(get_brave_search_api_key(self.user), 'erins-own-key')

    def test_brave_key_no_user_context_does_not_use_shared_env_key_either(self):
        from surveillance.services.keys import get_brave_search_api_key
        with self.settings(BRAVE_SEARCH_API_KEY='shared-owner-key'):
            self.assertEqual(get_brave_search_api_key(None), '')

    def test_perplexity_key_real_user_without_own_key_does_not_use_shared_env_key(self):
        from surveillance.services.keys import get_perplexity_api_key
        with self.settings(PERPLEXITY_API_KEY='shared-owner-key'):
            self.assertEqual(get_perplexity_api_key(self.user), '')

    def test_perplexity_key_real_user_with_own_key_uses_it(self):
        from surveillance.services.keys import get_perplexity_api_key
        AppSettings.set('perplexity_api_key', 'erins-own-key', user=self.user)
        with self.settings(PERPLEXITY_API_KEY='shared-owner-key'):
            self.assertEqual(get_perplexity_api_key(self.user), 'erins-own-key')

    def test_perplexity_key_no_user_context_does_not_use_shared_env_key_either(self):
        from surveillance.services.keys import get_perplexity_api_key
        with self.settings(PERPLEXITY_API_KEY='shared-owner-key'):
            self.assertEqual(get_perplexity_api_key(None), '')

    @patch('surveillance.services.perplexity.requests.post')
    def test_perplexity_explicit_api_key_bypasses_user_resolution(self, mock_post):
        # How a genuinely user-less caller (enrich_description) opts in to
        # the operator's own key: reads it itself, passes it explicitly —
        # never inferred from user=None.
        mock_post.return_value = Mock(status_code=200, json=lambda: {
            'choices': [{'message': {'content': 'A description.'}}], 'citations': [],
        })
        with self.settings(PERPLEXITY_API_KEY=''):
            perplexity.fetch_company_description('Acme', 'https://acme.com', api_key='explicit-key')
        self.assertEqual(mock_post.call_args.kwargs['headers']['Authorization'], 'Bearer explicit-key')

    @patch('surveillance.services.brave_search.brave_search')
    def test_prompt_discovery_threads_calling_user_into_brave_search(self, mock_brave_search):
        # Regression: run_single_search_query used to accept `user` but drop
        # it before calling brave_search/perplexity_search, so a user's own
        # Settings-page key was never used in the prompt-driven discovery
        # pipeline — every run silently used the shared env key instead.
        mock_brave_search.return_value = []

        company_discovery_prompt.run_single_search_query('acme startups', use_perplexity=False, user=self.user)

        self.assertEqual(mock_brave_search.call_args.kwargs.get('user'), self.user)

    @patch('surveillance.services.perplexity.perplexity_search')
    def test_prompt_discovery_threads_calling_user_into_perplexity_search(self, mock_perplexity_search):
        mock_perplexity_search.return_value = []

        company_discovery_prompt.run_single_search_query('acme startups', use_perplexity=True, user=self.user)

        self.assertEqual(mock_perplexity_search.call_args.kwargs.get('user'), self.user)


class GetBraveKeyTests(TestCase):
    @patch('surveillance.services.brave_search.requests.get')
    def test_brave_search_explicit_api_key_overrides_normal_resolution(self, mock_get):
        mock_get.return_value = Mock(status_code=200, json=lambda: {'web': {'results': []}})

        with self.settings(BRAVE_SEARCH_API_KEY=''):
            brave_search('query', api_key='explicit-key')

        self.assertEqual(mock_get.call_args.kwargs['headers']['X-Subscription-Token'], 'explicit-key')


class DiscoverCompaniesOwnKeyTests(TestCase):
    """A discovery run is billed to the user who started it, and never to anyone else's key."""

    def setUp(self):
        self.alice = User.objects.create_user(username='alice')
        self.bob = User.objects.create_user(username='bob')
        AppSettings.set('brave_search_api_key', 'alice-key', user=self.alice)
        AppSettings.set('brave_search_api_key', 'bob-key', user=self.bob)

        tmp = tempfile.NamedTemporaryFile(suffix='.jsonl', delete=False)
        tmp.close()
        self.output_path = tmp.name
        self.addCleanup(lambda: os.path.exists(self.output_path) and os.remove(self.output_path))

    def run_as(self, user, **kwargs):
        job = CronJobRun.objects.create(command_name='discover_companies', triggered_by=user)
        call_command('discover_companies', limit=4, dry_run=True, output=self.output_path, job_run_id=job.pk, **kwargs)

    @patch('surveillance.management.commands.discover_companies.time.sleep')
    @patch('surveillance.management.commands.discover_companies.brave_search')
    def test_every_query_uses_the_starting_users_key_only(self, mock_brave_search, _mock_sleep):
        mock_brave_search.return_value = []

        with self.settings(BRAVE_SEARCH_API_KEY='server-key'):
            self.run_as(self.alice)

        used_keys = {call.kwargs['api_key'] for call in mock_brave_search.call_args_list}
        self.assertEqual(used_keys, {'alice-key'})
        self.assertEqual(len(mock_brave_search.call_args_list), 4)

    @patch('surveillance.management.commands.discover_companies.time.sleep')
    @patch('surveillance.management.commands.discover_companies.brave_search')
    def test_a_user_without_a_key_is_refused_even_when_others_and_the_server_have_one(self, mock_brave_search, _mock_sleep):
        carol = User.objects.create_user(username='carol')

        with self.settings(BRAVE_SEARCH_API_KEY='server-key'):
            with self.assertRaisesMessage(CommandError, 'your Settings page'):
                self.run_as(carol)

        mock_brave_search.assert_not_called()

    @patch('surveillance.management.commands.discover_companies.brave_search')
    def test_a_bare_shell_or_cron_run_is_refused(self, mock_brave_search):
        with self.settings(BRAVE_SEARCH_API_KEY='server-key'):
            with self.assertRaises(CommandError):
                call_command('discover_companies', limit=1, dry_run=True, output=self.output_path)
        mock_brave_search.assert_not_called()

    @patch('surveillance.management.commands.discover_companies.time.sleep')
    @patch('surveillance.management.commands.discover_companies.brave_search')
    def test_a_key_that_fails_hard_ends_the_run_without_trying_another_users(self, mock_brave_search, _mock_sleep):
        mock_brave_search.side_effect = RuntimeError('Brave Search returned HTTP 401: invalid key')

        with self.assertRaises(CommandError):
            self.run_as(self.alice)

        self.assertEqual({c.kwargs['api_key'] for c in mock_brave_search.call_args_list}, {'alice-key'})
        self.assertEqual(len(mock_brave_search.call_args_list), 1)


class NormalizeCompanyNameTests(TestCase):
    def test_strips_legal_suffixes_and_punctuation(self):
        for raw in ('Acme', 'Acme Inc', 'Acme Inc.', 'Acme, Inc.', 'ACME Corp.',
                    'Acme Corporation', 'Acme Ltd', 'Acme Limited', 'Acme LLC',
                    'Acme  Co.', 'acme gmbh'):
            self.assertEqual(normalize_company_name(raw), 'acme', f'failed on {raw!r}')

    def test_strips_stacked_suffixes(self):
        self.assertEqual(normalize_company_name('Acme Co. Ltd.'), 'acme')

    def test_keeps_multi_word_brands_distinct(self):
        # "Acme Software" is not "Acme" — over-merging is the failure mode
        # that's hard to notice and hard to undo, so it must not happen.
        self.assertEqual(normalize_company_name('Acme Software'), 'acme software')
        self.assertNotEqual(
            normalize_company_name('Acme Software'), normalize_company_name('Acme Inc'),
        )

    def test_does_not_strip_brand_words_that_merely_look_corporate(self):
        # "Group"/"Holdings"/"Labs" are part of the brand often enough that
        # stripping them would merge genuinely different companies.
        self.assertEqual(normalize_company_name('Acme Group'), 'acme group')
        self.assertEqual(normalize_company_name('Acme Labs'), 'acme labs')

    def test_falls_back_when_suffix_stripping_would_empty_the_name(self):
        # A company literally named "Limited" keeps an identity rather than
        # collapsing to '' and colliding with every other degenerate name.
        self.assertEqual(normalize_company_name('Limited'), 'limited')

    def test_blank_and_none_return_empty_string(self):
        self.assertEqual(normalize_company_name(''), '')
        self.assertEqual(normalize_company_name(None), '')
        self.assertEqual(normalize_company_name('   '), '')

    def test_model_save_keeps_name_key_in_sync(self):
        company = Company.objects.create(name='Acme, Inc.')
        self.assertEqual(company.name_key, 'acme')

        company.name = 'Globex Corporation'
        company.save()
        company.refresh_from_db()
        self.assertEqual(company.name_key, 'globex')

    def test_save_with_update_fields_still_persists_a_changed_name_key(self):
        company = Company.objects.create(name='Acme')
        company.name = 'Globex'
        company.save(update_fields=['name'])

        company.refresh_from_db()
        self.assertEqual(company.name_key, 'globex')

    def test_save_with_update_fields_does_not_widen_an_unrelated_write(self):
        # The enrichment and scrape pipelines save two or three fields at a
        # time; a targeted save must stay targeted when the name is untouched.
        company = Company.objects.create(name='Acme')
        Company.objects.filter(pk=company.pk).update(city='Toronto')

        company.description = 'Widgets.'
        company.save(update_fields=['description'])

        company.refresh_from_db()
        self.assertEqual(company.description, 'Widgets.')
        self.assertEqual(company.city, 'Toronto')  # not clobbered by the stale in-memory value


class GetOrCreateCompanyTests(TestCase):
    def test_creates_a_new_company_with_its_name_key(self):
        company, created = get_or_create_company('Acme Corp.')

        self.assertTrue(created)
        self.assertEqual(company.name, 'Acme Corp.')
        self.assertEqual(company.name_key, 'acme')

    def test_matches_an_existing_company_across_suffix_variants(self):
        original, _ = get_or_create_company('Acme Corp.')

        for variant in ('Acme, Inc.', 'ACME', 'acme corporation'):
            company, created = get_or_create_company(variant)
            self.assertFalse(created, f'{variant!r} should have matched the existing company')
            self.assertEqual(company.pk, original.pk)

        self.assertEqual(Company.objects.count(), 1)

    def test_applies_defaults_only_when_creating(self):
        get_or_create_company('Acme', defaults={'city': 'Toronto'})
        company, created = get_or_create_company('Acme Inc', defaults={'city': 'Vancouver'})

        self.assertFalse(created)
        self.assertEqual(company.city, 'Toronto')

    def test_rejects_a_blank_name(self):
        with self.assertRaises(ValueError):
            get_or_create_company('   ')

    def test_returns_the_oldest_row_when_duplicates_predate_the_name_key(self):
        # Pre-existing data can already hold two rows that now share a key.
        # Resolution must be deterministic rather than depending on the
        # default ordering, so the same name never lands on two different rows.
        first = Company.objects.create(name='Acme Inc')
        Company.objects.create(name='Acme Corp')

        company, created = get_or_create_company('Acme')

        self.assertFalse(created)
        self.assertEqual(company.pk, first.pk)


class ResolveNativeAtsTests(TestCase):
    def test_reads_the_token_out_of_a_single_posting_url(self):
        # The whole point of step 1: a job description arrives with the URL
        # it was captured from, and that posting URL already names the board.
        self.assertEqual(
            resolve_native_ats('https://job-boards.greenhouse.io/acme/jobs/4012345'),
            ('Greenhouse', 'acme', 'https://job-boards.greenhouse.io/acme'),
        )
        self.assertEqual(
            resolve_native_ats('https://jobs.lever.co/acme/8f1c-4d2e-bb90'),
            ('Lever', 'acme', 'https://jobs.lever.co/acme'),
        )
        self.assertEqual(
            resolve_native_ats('https://jobs.ashbyhq.com/acme/1a2b3c'),
            ('Ashby', 'acme', 'https://jobs.ashbyhq.com/acme'),
        )

    def test_resolves_workday_to_its_cxs_endpoint(self):
        ats_type, token, board_url = resolve_native_ats(
            'https://acme.wd5.myworkdayjobs.com/en-US/AcmeCareers',
        )
        self.assertEqual(ats_type, 'Workday')
        self.assertEqual(token, 'https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/acmecareers/jobs')
        self.assertEqual(board_url, 'https://acme.wd5.myworkdayjobs.com/AcmeCareers')

    def test_known_ats_without_a_native_scraper_yields_no_token(self):
        self.assertEqual(
            resolve_native_ats('https://apply.workable.com/acme/j/ABC123/'),
            ('Workable', '', ''),
        )

    def test_unrecognized_and_blank_urls_yield_nothing(self):
        self.assertEqual(resolve_native_ats('https://acme.com/careers/engineer'), ('', '', ''))
        self.assertEqual(resolve_native_ats(''), ('', '', ''))

    def test_url_wins_over_a_conflicting_ats_hint(self):
        self.assertEqual(
            resolve_native_ats('https://jobs.lever.co/acme/123', ats_type='Greenhouse'),
            ('Lever', 'acme', 'https://jobs.lever.co/acme'),
        )


class ApplyAtsUrlTests(TestCase):
    def test_promotes_a_pending_company_straight_to_enriched(self):
        company = Company.objects.create(name='Acme')

        self.assertTrue(apply_ats_url(company, 'https://job-boards.greenhouse.io/acme/jobs/401'))

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.ats_type, 'Greenhouse')
        self.assertEqual(company.greenhouse_token, 'acme')
        self.assertEqual(company.careers_url, 'https://job-boards.greenhouse.io/acme')
        self.assertIsNotNone(company.last_enriched_at)

    def test_lever_and_ashby_enrich_without_a_greenhouse_token(self):
        for url, expected_ats in (
            ('https://jobs.lever.co/acme/1', 'Lever'),
            ('https://jobs.ashbyhq.com/globex/2', 'Ashby'),
        ):
            company = Company.objects.create(name=f'Co {expected_ats}')
            self.assertTrue(apply_ats_url(company, url))

            company.refresh_from_db()
            self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
            self.assertEqual(company.ats_type, expected_ats)
            self.assertEqual(company.greenhouse_token, '')

    def test_resets_the_failure_counters_it_supersedes(self):
        company = Company.objects.create(
            name='Acme',
            enrichment_status=Company.STATUS_FLAGGED,
            enrichment_attempts=2,
            consecutive_zero_scrapes=3,
        )

        apply_ats_url(company, 'https://jobs.lever.co/acme/1')

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.enrichment_attempts, 0)
        self.assertEqual(company.consecutive_zero_scrapes, 0)

    def test_records_ats_type_but_does_not_enrich_a_non_native_ats(self):
        company = Company.objects.create(name='Acme')

        self.assertFalse(apply_ats_url(company, 'https://apply.workable.com/acme/j/ABC/'))

        company.refresh_from_db()
        self.assertEqual(company.ats_type, 'Workable')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)
        # A posting URL is not a board URL, and there's no reliable rule to
        # walk one back to the other outside the native four — Brave
        # enrichment resolves it properly rather than us guessing here.
        self.assertEqual(company.careers_url, '')

    def test_leaves_an_already_enriched_company_alone(self):
        company = Company.objects.create(
            name='Acme',
            enrichment_status=Company.STATUS_ENRICHED,
            ats_type='Greenhouse',
            greenhouse_token='acme',
            careers_url='https://job-boards.greenhouse.io/acme',
        )

        self.assertFalse(apply_ats_url(company, 'https://jobs.lever.co/somethingelse/1'))

        company.refresh_from_db()
        self.assertEqual(company.ats_type, 'Greenhouse')
        self.assertEqual(company.careers_url, 'https://job-boards.greenhouse.io/acme')

    def test_does_not_overwrite_a_human_set_ats_type_or_careers_url(self):
        company = Company.objects.create(
            name='Acme', ats_type='Greenhouse', careers_url='https://acme.com/jobs',
        )

        # The URL says Lever but the company is marked Greenhouse — a
        # mismatched URL must not promote it under the wrong ATS.
        self.assertFalse(apply_ats_url(company, 'https://jobs.lever.co/acme/1'))

        company.refresh_from_db()
        self.assertEqual(company.ats_type, 'Greenhouse')
        self.assertEqual(company.careers_url, 'https://acme.com/jobs')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)

    def test_a_url_on_a_different_ats_touches_nothing(self):
        # Regression: the mismatch guard used to run after the field writes,
        # so a stray Lever link could write a Lever careers_url onto a
        # company marked Greenhouse — leaving the two contradicting each
        # other and the wrong sync command chasing it.
        company = Company.objects.create(name='Acme', ats_type='Greenhouse')

        self.assertFalse(apply_ats_url(company, 'https://jobs.lever.co/acme/1'))

        company.refresh_from_db()
        self.assertEqual(company.ats_type, 'Greenhouse')
        self.assertEqual(company.careers_url, '')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)

    def test_a_matching_ats_url_still_fills_a_blank_careers_url(self):
        company = Company.objects.create(name='Acme', ats_type='Lever')

        self.assertTrue(apply_ats_url(company, 'https://jobs.lever.co/acme/1'))

        company.refresh_from_db()
        self.assertEqual(company.careers_url, 'https://jobs.lever.co/acme')
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)

    def test_blank_url_is_a_no_op(self):
        company = Company.objects.create(name='Acme')
        self.assertFalse(apply_ats_url(company, ''))
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)


class RecordCompanyFromJobDescriptionTests(TestCase):
    def test_creates_a_pending_company_for_a_name_alone(self):
        company, created = record_company_from_job_description('Acme Corp.')

        self.assertTrue(created)
        self.assertEqual(company.name, 'Acme Corp.')
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)

    def test_creates_and_enriches_in_one_step_from_an_ats_posting_url(self):
        company, created = record_company_from_job_description(
            'Acme', job_url='https://jobs.ashbyhq.com/acme/1a2b',
        )

        self.assertTrue(created)
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.ats_type, 'Ashby')

    def test_a_second_job_description_upgrades_the_existing_company(self):
        first, _ = record_company_from_job_description('Acme Inc', job_url='https://acme.com/jobs/1')
        self.assertEqual(first.enrichment_status, Company.STATUS_PENDING)

        second, created = record_company_from_job_description(
            'ACME, Inc.', job_url='https://jobs.lever.co/acme/9',
        )

        self.assertFalse(created)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(Company.objects.count(), 1)
        self.assertEqual(second.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(second.ats_type, 'Lever')

    def test_blank_name_is_ignored(self):
        company, created = record_company_from_job_description('', job_url='https://x.com')

        self.assertIsNone(company)
        self.assertFalse(created)
        self.assertEqual(Company.objects.count(), 0)

    def test_seeds_city_on_creation_when_given(self):
        company, _ = record_company_from_job_description('Acme', city='Toronto')
        self.assertEqual(company.city, 'Toronto')


class WatchCompanyFromJobDescriptionTests(TestCase):
    """The resume-side hook both JD save paths (form + extension push) call."""

    def setUp(self):
        self.user = User.objects.create_user(username='jane')

    def _jd(self, **kwargs):
        from resume.models import JobDescription
        return JobDescription.objects.create(
            owner=self.user, title='Engineer', content='...', **kwargs,
        )

    def test_saving_a_job_description_adds_its_company_to_the_watch_list(self):
        from resume.views import _watch_company_from_jd

        _watch_company_from_jd(self._jd(company='Acme Corp.'))

        self.assertEqual(Company.objects.get().name, 'Acme Corp.')

    def test_takes_the_free_ats_identity_out_of_the_job_description_url(self):
        from resume.views import _watch_company_from_jd

        _watch_company_from_jd(self._jd(
            company='Acme', url='https://job-boards.greenhouse.io/acme/jobs/401',
        ))

        company = Company.objects.get()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.greenhouse_token, 'acme')

    def test_job_description_without_a_company_creates_nothing(self):
        from resume.views import _watch_company_from_jd

        _watch_company_from_jd(self._jd(company=''))

        self.assertEqual(Company.objects.count(), 0)

    def test_a_watch_list_failure_never_breaks_saving_the_job_description(self):
        from resume.views import _watch_company_from_jd

        with patch(
            'surveillance.services.company_intake.record_company_from_job_description',
            side_effect=RuntimeError('database on fire'),
        ):
            _watch_company_from_jd(self._jd(company='Acme'))  # must not raise

        self.assertEqual(Company.objects.count(), 0)


class EnrichmentOutcomeTests(TestCase):
    """
    Step 2's contract: "enriched" means "we now know how to scrape this
    company", reached either by a native ATS token or by a careers page
    handed to the custom AI scraper. Only a company with no careers page at
    all is a failure.
    """

    def _answer(self, careers_url='', ats_type='', website_url='https://acme.com'):
        return (
            json.dumps({
                'website_url': website_url,
                'careers_url': careers_url,
                'ats_type': ats_type,
                'description': 'Acme makes widgets.',
            }),
            10, 5,
        )

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_non_native_ats_is_enriched_onto_the_custom_scraper(self, mock_call):
        # Regression: a correctly-identified company on an ATS with no native
        # scraper (Workable here; SmartRecruiters was the original example
        # until it gained one) used to count as a failed lookup, march to
        # manual_review after three runs, and never be scraped by anything.
        mock_call.return_value = self._answer(
            careers_url='https://apply.workable.com/acme', ats_type='Workable',
        )
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.ats_type, 'Workable')
        self.assertEqual(company.enrichment_attempts, 0)
        # Seeded instructions are what make the custom scraper's queryset
        # (careers_url AND scrape_instructions) actually pick this company up.
        self.assertIn('Workable', company.scrape_instructions)
        self.assertTrue(
            Company.objects.exclude(careers_url='').exclude(scrape_instructions='')
            .filter(pk=company.pk).exists()
        )

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_careers_page_on_no_recognized_ats_is_still_enriched(self, mock_call):
        mock_call.return_value = self._answer(careers_url='https://acme.com/careers')
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertNotEqual(company.scrape_instructions, '')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_never_overwrites_hand_written_scrape_instructions(self, mock_call):
        mock_call.return_value = self._answer(careers_url='https://acme.com/careers')
        company = Company.objects.create(name='Acme', scrape_instructions='Only senior roles.')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.scrape_instructions, 'Only senior roles.')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_native_ats_does_not_get_scrape_instructions(self, mock_call):
        # A Greenhouse company is scraped through the API, not the AI
        # scraper — seeding instructions here would double-scrape it.
        mock_call.return_value = self._answer(
            careers_url='https://boards.greenhouse.io/acme', ats_type='Greenhouse',
        )
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.scrape_instructions, '')

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_no_careers_page_at_all_is_still_a_failure(self, mock_call):
        mock_call.return_value = self._answer()
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)
        self.assertEqual(company.enrichment_attempts, 1)


class SyncCommandTargetingTests(TestCase):
    @patch('surveillance.management.commands.sync_greenhouse_jobs.fetch_greenhouse_jobs')
    def test_greenhouse_sync_ignores_companies_on_other_ats(self, mock_fetch):
        # Regression: this command used to take every `enriched` company
        # regardless of ATS, call Greenhouse with their empty token, read the
        # 404 as a dead board, and flag companies the Lever/Ashby/Workday
        # syncs had just enriched — leaving them oscillating forever.
        mock_fetch.return_value = []
        greenhouse = Company.objects.create(
            name='Greenhouse Co', enrichment_status=Company.STATUS_ENRICHED,
            ats_type='Greenhouse', greenhouse_token='ghco',
        )
        lever = Company.objects.create(
            name='Lever Co', enrichment_status=Company.STATUS_ENRICHED, ats_type='Lever',
        )
        custom = Company.objects.create(
            name='Custom Co', enrichment_status=Company.STATUS_ENRICHED,
            ats_type='Workable', careers_url='https://apply.workable.com/acme',
            scrape_instructions='Extract roles.',
        )

        call_command('sync_greenhouse_jobs', stdout=io.StringIO())

        self.assertEqual(mock_fetch.call_args_list, [call('ghco')])
        for company in (lever, custom):
            company.refresh_from_db()
            self.assertEqual(
                company.enrichment_status, Company.STATUS_ENRICHED,
                f'{company.name} must not be flagged by the Greenhouse sync',
            )
        greenhouse.refresh_from_db()
        self.assertEqual(greenhouse.last_job_count, 0)

    @patch('surveillance.management.commands.sync_greenhouse_jobs.fetch_greenhouse_jobs')
    def test_greenhouse_sync_skips_an_enriched_company_with_no_token(self, mock_fetch):
        Company.objects.create(
            name='Tokenless', enrichment_status=Company.STATUS_ENRICHED, ats_type='Greenhouse',
        )

        call_command('sync_greenhouse_jobs', stdout=io.StringIO())

        mock_fetch.assert_not_called()


class CustomScrapeJobFieldTests(TestCase):
    @patch('surveillance.services.custom_scraper.scrape_jobs_with_ai')
    def test_custom_scraped_jobs_get_the_same_derived_fields_as_native_ones(self, mock_scrape):
        mock_scrape.return_value = (
            [{
                'title': 'Senior Engineer ($120,000 - $150,000 per year)',
                'url': 'https://acme.com/jobs/1',
                'location': 'Toronto, ON — Remote',
            }],
            {'content': '[]', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0},
        )
        company = Company.objects.create(
            name='Acme', city='Toronto', province='ON',
            careers_url='https://acme.com/careers', scrape_instructions='Extract roles.',
        )

        run_custom_scrape(company)

        job = Job.objects.get()
        self.assertEqual(job.source, Job.SOURCE_CUSTOM)
        self.assertEqual(job.work_mode, Job.WORK_MODE_REMOTE)
        self.assertTrue(job.location_matches_company)
        self.assertEqual(job.pay_min, 120000)
        self.assertEqual(job.pay_max, 150000)

        company.refresh_from_db()
        self.assertEqual(company.last_job_count, 1)
        self.assertEqual(company.consecutive_zero_scrapes, 0)

    @patch('surveillance.services.custom_scraper.scrape_jobs_with_ai')
    def test_a_job_with_no_pay_signal_stays_blank_rather_than_guessing(self, mock_scrape):
        mock_scrape.return_value = (
            [{'title': 'Engineer', 'url': 'https://acme.com/jobs/1', 'location': 'Berlin'}],
            {'content': '[]', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0.0},
        )
        company = Company.objects.create(
            name='Acme', careers_url='https://acme.com/careers', scrape_instructions='Extract.',
        )

        run_custom_scrape(company)

        job = Job.objects.get()
        self.assertIsNone(job.pay_min)
        self.assertEqual(job.pay_raw, '')
        self.assertEqual(job.compensation_type, '')
        # A stated location with no remote/hybrid wording is 'onsite' —
        # classify_work_mode only returns '' for no location at all.
        self.assertEqual(job.work_mode, Job.WORK_MODE_ONSITE)
        self.assertFalse(job.location_matches_company)


class CompanyImportOutcomeTests(TestCase):
    def _row(self, **overrides):
        row = {
            'company': 'Acme', 'city': 'Toronto, ON', 'detected_ats': '',
            'matched_url': '', 'matched_slug': '',
        }
        row.update(overrides)
        return row

    def test_native_ats_row_is_enriched_with_its_token(self):
        import_companies([self._row(
            detected_ats='greenhouse', matched_url='https://boards.greenhouse.io/acme',
            matched_slug='acme',
        )])

        company = Company.objects.get()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.greenhouse_token, 'acme')
        self.assertEqual(company.city, 'Toronto')
        self.assertEqual(company.province, 'ON')

    def test_non_native_ats_with_a_careers_url_goes_to_the_custom_scraper(self):
        import_companies([self._row(
            detected_ats='Workable', matched_url='https://apply.workable.com/acme',
        )])

        company = Company.objects.get()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertNotEqual(company.scrape_instructions, '')

    def test_row_with_no_careers_url_still_goes_to_manual_review(self):
        import_companies([self._row(detected_ats='iCIMS')])

        company = Company.objects.get()
        self.assertEqual(company.enrichment_status, Company.STATUS_MANUAL_REVIEW)
        self.assertEqual(company.scrape_instructions, '')

    def test_import_dedupes_against_an_existing_company_across_suffix_variants(self):
        existing = Company.objects.create(name='Acme Corp.')

        stats = import_companies([self._row(company='Acme, Inc.')])

        self.assertEqual(Company.objects.count(), 1)
        self.assertEqual(stats['updated'], 1)
        self.assertEqual(stats['created'], 0)
        self.assertEqual(Company.objects.get().pk, existing.pk)


class DefaultScrapeInstructionsTests(TestCase):
    def test_names_the_ats_when_known(self):
        self.assertIn('Workable', default_scrape_instructions('Workable'))

    def test_still_returns_usable_instructions_without_an_ats(self):
        instructions = default_scrape_instructions('')
        self.assertNotEqual(instructions, '')
        self.assertIn('careers page', instructions)


class CompanyFormDuplicateGuardTests(TestCase):
    def test_rejects_a_name_that_normalizes_onto_an_existing_company(self):
        Company.objects.create(name='Acme Corp.')

        form = CompanyForm(data={'name': 'Acme, Inc.', 'city': '', 'province': '', 'website_url': ''})

        self.assertFalse(form.is_valid())
        self.assertIn('Acme Corp.', str(form.errors['name']))

    def test_accepts_a_genuinely_new_company(self):
        Company.objects.create(name='Acme Corp.')

        form = CompanyForm(data={'name': 'Acme Software', 'city': '', 'province': '', 'website_url': ''})

        self.assertTrue(form.is_valid(), form.errors)

    def test_editing_a_company_does_not_trip_on_its_own_name(self):
        company = Company.objects.create(name='Acme Corp.')

        form = CompanyEditForm(
            data={
                'name': 'Acme Corporation', 'city': '', 'province': '', 'website_url': '',
                'careers_url': '', 'ats_type': '', 'greenhouse_token': '', 'scrape_instructions': '',
            },
            instance=company,
        )

        self.assertTrue(form.is_valid(), form.errors)


class CompanyEditViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='pw-for-tests-2026')
        self.client.force_login(self.user)

    def _post(self, company, **fields):
        data = {
            'name': company.name, 'city': '', 'province': '', 'website_url': '',
            'careers_url': '', 'ats_type': '', 'greenhouse_token': '', 'scrape_instructions': '',
        }
        data.update(fields)
        # Changing careers_url starts a background scrape; never spawn a real one in tests.
        with patch('surveillance.views.launch_company_scrape') as launch:
            response = self.client.post(reverse('surveillance_company_edit', args=[company.pk]), data)
        self.launch = launch
        return response

    def test_hand_configured_custom_scraper_marks_the_company_enriched(self):
        # Otherwise it stays `pending` and the Brave enrichment queryset
        # spends a paid lookup on a company that's already sorted.
        company = Company.objects.create(name='Acme')

        self._post(
            company,
            careers_url='https://apply.workable.com/acme',
            ats_type='Workable',
            scrape_instructions='Only engineering roles.',
        )

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)

    def test_new_careers_url_without_instructions_seeds_them_and_scrapes(self):
        company = Company.objects.create(name='Acme')

        self._post(company, careers_url='https://apply.workable.com/acme', ats_type='Workable')

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertIn('Workable', company.scrape_instructions)
        self.launch.assert_called_once()

    def test_a_native_token_still_takes_precedence(self):
        company = Company.objects.create(name='Acme')

        self._post(
            company,
            careers_url='https://boards.greenhouse.io/acme',
            ats_type='Greenhouse',
            scrape_instructions='Ignored for a native ATS.',
        )

        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.greenhouse_token, 'acme')
        log = company.enrichment_logs.first()
        self.assertIn('Greenhouse', log.reason)


class CompanyBulkCreateViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='pw-for-tests-2026')
        self.client.force_login(self.user)

    def _post(self, names):
        return self.client.post(reverse('surveillance_company_bulk_create'), {'names': names})

    def test_dedupes_suffix_variants_within_one_paste(self):
        self._post('Acme Corp, Acme Inc., ACME, Globex')

        self.assertEqual(Company.objects.count(), 2)
        self.assertEqual(
            sorted(Company.objects.values_list('name_key', flat=True)), ['acme', 'globex'],
        )

    def test_dedupes_against_companies_already_on_the_list(self):
        Company.objects.create(name='Acme Corporation')

        # This box is comma-separated, so a name can't itself contain a
        # comma — "Acme Inc." is the spelling a user would paste here.
        self._post('Acme Inc., Globex')

        self.assertEqual(Company.objects.count(), 2)
        self.assertEqual(
            sorted(Company.objects.values_list('name_key', flat=True)), ['acme', 'globex'],
        )

    def test_bulk_created_rows_get_their_name_key(self):
        # bulk_create bypasses Company.save(), so a missed name_key here
        # would make the row invisible to every lookup that goes through it.
        self._post('Globex Ltd')

        company = Company.objects.get()
        self.assertEqual(company.name_key, 'globex')
        self.assertEqual(company.name, 'Globex Ltd')


class UsableUrlTests(TestCase):
    def test_accepts_ordinary_http_urls(self):
        self.assertEqual(usable_url('https://acme.com/careers'), 'https://acme.com/careers')
        self.assertEqual(usable_url('http://acme.com'), 'http://acme.com')

    def test_rejects_llm_filler_answers(self):
        for value in ('N/A', 'not found', 'unknown', 'none', '', None, '   '):
            self.assertEqual(usable_url(value), '', f'{value!r} should be rejected')

    def test_rejects_non_http_schemes(self):
        self.assertEqual(usable_url('ftp://acme.com/jobs'), '')
        self.assertEqual(usable_url('javascript:alert(1)'), '')

    def test_rejects_a_url_too_long_for_the_field(self):
        max_length = Company._meta.get_field('careers_url').max_length
        self.assertEqual(usable_url('https://acme.com/' + 'x' * max_length), '')


class EnrichmentUrlGuardTests(TestCase):
    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_a_filler_careers_url_is_treated_as_no_careers_page(self, mock_call):
        mock_call.return_value = (
            json.dumps({
                'website_url': 'https://acme.com', 'careers_url': 'N/A',
                'ats_type': '', 'description': 'Acme makes widgets.',
            }),
            10, 5,
        )
        company = Company.objects.create(name='Acme')

        company_brave_lookup.enrich_company_via_brave(company)

        company.refresh_from_db()
        self.assertEqual(company.careers_url, '')
        self.assertEqual(company.scrape_instructions, '')
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)

    @patch('surveillance.services.company_brave_lookup._call_brave_answers')
    def test_an_overlong_url_does_not_crash_the_batch(self, mock_call):
        # Regression: an oversized URL used to reach URLField directly and
        # raise a database error, taking down every company left in the run.
        long_url = 'https://acme.com/' + 'x' * 300
        mock_call.return_value = (
            json.dumps({
                'website_url': long_url, 'careers_url': long_url,
                'ats_type': '', 'description': '',
            }),
            10, 5,
        )
        good = Company.objects.create(name='Acme')
        after = Company.objects.create(name='Globex')

        stats = company_brave_lookup.run_bulk_enrichment(
            Company.objects.filter(pk__in=[good.pk, after.pk]).order_by('pk'),
        )

        self.assertEqual(stats['processed'], 2)
        self.assertEqual(stats['failed'], 0)
        good.refresh_from_db()
        self.assertEqual(good.careers_url, '')


class WatchCompaniesFromJdsCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane')

    def _jd(self, company, url=''):
        from resume.models import JobDescription
        return JobDescription.objects.create(
            owner=self.user, title='Engineer', content='...', company=company, url=url,
        )

    def test_backfills_companies_from_existing_job_descriptions(self):
        self._jd('Acme Corp.')
        self._jd('Globex', url='https://jobs.lever.co/globex/1')
        self._jd('')  # no company named — must be skipped, not error

        out = io.StringIO()
        call_command('watch_companies_from_jds', stdout=out)

        self.assertEqual(Company.objects.count(), 2)
        globex = Company.objects.get(name_key='globex')
        self.assertEqual(globex.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(globex.ats_type, 'Lever')
        self.assertIn('2 companies created', out.getvalue())

    def test_is_idempotent_and_dedupes_across_spellings(self):
        self._jd('Acme Corp.')
        self._jd('ACME, Inc.')

        call_command('watch_companies_from_jds', stdout=io.StringIO())
        call_command('watch_companies_from_jds', stdout=io.StringIO())

        self.assertEqual(Company.objects.count(), 1)

    def test_a_later_job_description_upgrades_an_existing_company(self):
        self._jd('Acme')
        call_command('watch_companies_from_jds', stdout=io.StringIO())
        self.assertEqual(Company.objects.get().enrichment_status, Company.STATUS_PENDING)

        self._jd('Acme Inc.', url='https://job-boards.greenhouse.io/acme/jobs/1')
        call_command('watch_companies_from_jds', stdout=io.StringIO())

        company = Company.objects.get()
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(company.greenhouse_token, 'acme')

    def test_respects_the_limit_flag(self):
        for i in range(3):
            self._jd(f'Company {i}')

        call_command('watch_companies_from_jds', limit=2, stdout=io.StringIO())

        self.assertEqual(Company.objects.count(), 2)

    def test_is_reachable_from_the_cron_jobs_page(self):
        self.assertIn(
            'watch_companies_from_jds',
            {name for name, _label, _help in job_runner.AVAILABLE_COMMANDS},
        )


class MigrateApplicationCompaniesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane')
        self.other = User.objects.create_user(username='sam')
        AppSettings.objects.create(owner=self.user, key='search_model', value='perplexity/sonar')
        AppSettings.objects.create(owner=self.user, key='openrouter_api_key', value='sk-test')

    def _application(self, company, owner=None, url=''):
        from resume.models import Application, JobDescription
        jd = JobDescription.objects.create(
            owner=owner or self.user, title='Engineer', content='...', company=company, url=url,
        )
        return Application.objects.create(owner=owner or self.user, job_description=jd)

    def _model_answer(self, **fields):
        payload = {'website_url': '', 'careers_url': '', 'ats_type': '', 'description': ''}
        payload.update(fields)
        return {'content': json.dumps(payload), 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.001}

    def test_find_missing_skips_listed_blank_and_other_users_companies(self):
        from surveillance.services.application_company_migration import find_missing_companies
        self._application('Acme Corp.')
        self._application('Globex')
        self._application('')
        self._application('Initech', owner=self.other)
        Company.objects.create(name='Acme')  # same name_key as "Acme Corp."

        self.assertEqual([c['name'] for c in find_missing_companies(self.user)], ['Globex'])

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_creates_and_fills_company_from_utility_model(self, ask):
        from resume.models import APIUsage
        from surveillance.services.application_company_migration import migrate_application_companies
        ask.return_value = self._model_answer(
            website_url='https://globex.com', careers_url='https://globex.com/careers',
            ats_type='Workable', description='Makes things.',
        )
        self._application('Globex')

        result = migrate_application_companies(self.user)

        self.assertEqual((result['created'], result['enriched'], result['failed']), (1, 1, 0))
        company = Company.objects.get(name_key='globex')
        self.assertEqual(company.website_url, 'https://globex.com')
        self.assertEqual(company.careers_url, 'https://globex.com/careers')
        self.assertEqual(company.description, 'Makes things.')
        self.assertIsNotNone(company.llm_enriched_at)
        # Recalled-from-memory URLs are never trusted enough to skip Brave verification.
        self.assertEqual(company.enrichment_status, Company.STATUS_PENDING)
        self.assertEqual(ask.call_args.args[1], 'perplexity/sonar')
        self.assertTrue(APIUsage.objects.filter(owner=self.user, purpose='surveillance_company_migration').exists())

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_native_ats_careers_url_promotes_to_enriched(self, ask):
        from surveillance.services.application_company_migration import migrate_application_companies
        ask.return_value = self._model_answer(careers_url='https://jobs.lever.co/globex', ats_type='Lever')
        self._application('Globex')

        migrate_application_companies(self.user)

        company = Company.objects.get(name_key='globex')
        self.assertEqual(company.ats_type, 'Lever')
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_posting_url_wins_over_model_and_junk_urls_are_dropped(self, ask):
        from surveillance.services.application_company_migration import migrate_application_companies
        ask.return_value = self._model_answer(careers_url='N/A', website_url='not a url', ats_type='Workday')
        self._application('Globex', url='https://jobs.lever.co/globex/abc')

        migrate_application_companies(self.user)

        company = Company.objects.get(name_key='globex')
        self.assertEqual(company.ats_type, 'Lever')
        self.assertEqual(company.website_url, '')

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_model_failure_still_creates_the_company(self, ask):
        from surveillance.services.application_company_migration import migrate_application_companies
        ask.side_effect = RuntimeError('boom')
        self._application('Globex')

        result = migrate_application_companies(self.user)

        self.assertEqual((result['created'], result['enriched'], result['failed']), (1, 0, 1))
        self.assertEqual(Company.objects.get(name_key='globex').enrichment_status, Company.STATUS_PENDING)

    def test_requires_a_search_or_utility_model(self):
        from surveillance.services.application_company_migration import (
            MigrationConfigError, migrate_application_companies,
        )
        AppSettings.objects.filter(owner=self.user, key='search_model').delete()
        with self.assertRaises(MigrationConfigError):
            migrate_application_companies(self.user)

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_falls_back_to_utility_model_when_no_search_model(self, ask):
        from surveillance.services.application_company_migration import migrate_application_companies
        AppSettings.objects.filter(owner=self.user, key='search_model').delete()
        AppSettings.objects.create(owner=self.user, key='utility_model', value='cheap/model')
        ask.return_value = self._model_answer()
        self._application('Globex')

        migrate_application_companies(self.user)

        self.assertEqual(ask.call_args.args[1], 'cheap/model')

    def test_settings_page_saves_search_model(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('settings'))
        self.assertContains(response, 'name="search_model"')
        form = response.context['form']
        data = {name: (field.initial or '') for name, field in form.fields.items() if field.initial}
        data.update(form.initial)
        data = {k: v for k, v in data.items() if v not in (False, None)}
        data.update({'form_type': 'settings', 'search_model': 'perplexity/sonar-pro'})
        self.client.post(reverse('settings'), data)
        self.assertEqual(AppSettings.get('search_model', '', user=self.user), 'perplexity/sonar-pro')

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_view_migrates_and_redirects(self, ask):
        ask.return_value = self._model_answer()
        self._application('Globex')
        self.client.force_login(self.user)

        response = self.client.post(reverse('surveillance_company_migrate_from_applications'))

        self.assertRedirects(response, reverse('surveillance_company_list'))
        self.assertTrue(Company.objects.filter(name_key='globex').exists())


class BambooHRAndCareersUrlTests(TestCase):
    LIST = [{
        'id': '42', 'jobOpeningName': 'Account Manager', 'location': {'city': 'Kingston', 'state': None},
        'atsLocation': {}, 'isRemote': None, 'locationType': '2',
    }]
    DETAIL = {'description': '<p>Great job</p>', 'compensation': '$80,000 - $90,000 per year'}

    def setUp(self):
        self.user = User.objects.create_user('u', password='pw')
        self.client.force_login(self.user)

    def test_detects_and_extracts_subdomain(self):
        from surveillance.services.ats_detect import extract_bamboohr_org
        self.assertEqual(detect_ats_from_url('https://acme.bamboohr.com/careers'), 'BambooHR')
        self.assertEqual(extract_bamboohr_org('https://Acme.bamboohr.com/careers/42'), 'acme')
        self.assertEqual(extract_bamboohr_org('https://www.bamboohr.com/careers/'), '')

    def test_sync_upserts_bamboohr_jobs(self):
        company = Company.objects.create(
            name='Acme', careers_url='https://acme.bamboohr.com/careers', ats_type='BambooHR',
            enrichment_status=Company.STATUS_ENRICHED,
        )
        with patch('surveillance.management.commands.sync_bamboohr_jobs.fetch_bamboohr_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_bamboohr_jobs.fetch_bamboohr_job_detail', return_value=self.DETAIL):
            call_command('sync_bamboohr_jobs')
        job = Job.objects.get(company=company)
        self.assertEqual(job.source, Job.SOURCE_BAMBOOHR)
        self.assertEqual(job.external_id, '42')
        self.assertEqual(job.location, 'Kingston')
        self.assertEqual(job.work_mode, 'hybrid')
        self.assertEqual(job.url, 'https://acme.bamboohr.com/careers/42')
        self.assertIn('Great job', job.content)
        self.assertEqual(job.pay_min, 80000)

    def test_quick_edit_sets_ats_enriches_and_launches_scrape(self):
        company = Company.objects.create(name='Acme', careers_url='https://jobs.lever.co/acme', ats_type='Lever')
        with patch('surveillance.views.launch_company_scrape') as launch:
            response = self.client.post(
                reverse('surveillance_company_set_careers_url', args=[company.pk]),
                {'careers_url': 'acme.bamboohr.com/careers'},
            )
        self.assertEqual(response.status_code, 302)
        company.refresh_from_db()
        self.assertEqual(company.careers_url, 'https://acme.bamboohr.com/careers')
        self.assertEqual(company.ats_type, 'BambooHR')
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        launch.assert_called_once()

    def test_quick_edit_unknown_site_seeds_custom_scraper(self):
        company = Company.objects.create(name='Acme')
        with patch('surveillance.views.launch_company_scrape'):
            self.client.post(
                reverse('surveillance_company_set_careers_url', args=[company.pk]),
                {'careers_url': 'https://acme.example/careers'},
            )
        company.refresh_from_db()
        self.assertEqual(company.ats_type, '')
        self.assertTrue(company.scrape_instructions)
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)

    def test_quick_edit_refused_when_locked_or_unchanged(self):
        locked = Company.objects.create(name='L', careers_url='https://a.example', is_locked=True)
        same = Company.objects.create(name='S', careers_url='https://b.example')
        with patch('surveillance.views.launch_company_scrape') as launch:
            self.client.post(reverse('surveillance_company_set_careers_url', args=[locked.pk]), {'careers_url': 'https://x.example'})
            self.client.post(reverse('surveillance_company_set_careers_url', args=[same.pk]), {'careers_url': 'https://b.example'})
        launch.assert_not_called()
        locked.refresh_from_db()
        self.assertEqual(locked.careers_url, 'https://a.example')

    def test_scrape_company_command_runs_native_sync(self):
        company = Company.objects.create(
            name='Acme', careers_url='https://acme.bamboohr.com/careers', ats_type='BambooHR',
            enrichment_status=Company.STATUS_ENRICHED,
        )
        run = CronJobRun.objects.create(command_name='scrape_company', target_company=company)
        with patch('surveillance.management.commands.sync_bamboohr_jobs.fetch_bamboohr_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_bamboohr_jobs.fetch_bamboohr_job_detail', return_value=self.DETAIL):
            call_command('scrape_company', job_run_id=run.pk)
        self.assertEqual(Job.objects.filter(company=company).count(), 1)


class CompanyDeleteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane')
        self.client.force_login(self.user)
        self.company = Company.objects.create(name='Acme')

    def _delete(self, company=None):
        return self.client.post(reverse('surveillance_company_delete', args=[(company or self.company).pk]))

    def test_deletes_company_and_its_jobs(self):
        Job.objects.create(company=self.company, title='Engineer', external_id='1')

        response = self._delete()

        self.assertRedirects(response, reverse('surveillance_company_list'))
        self.assertFalse(Company.objects.filter(pk=self.company.pk).exists())
        self.assertEqual(Job.objects.count(), 0)

    def test_refuses_a_locked_company(self):
        Company.objects.filter(pk=self.company.pk).update(is_locked=True)

        self._delete()

        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())

    def test_refuses_while_a_scrape_is_running(self):
        CronJobRun.objects.create(
            command_name='scrape_company', target_company=self.company, status=CronJobRun.STATUS_RUNNING,
        )

        self._delete()

        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())

    def test_get_is_not_allowed(self):
        response = self.client.get(reverse('surveillance_company_delete', args=[self.company.pk]))
        self.assertEqual(response.status_code, 405)
        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())

    def test_list_and_detail_pages_render_the_delete_button(self):
        url = reverse('surveillance_company_delete', args=[self.company.pk])
        self.assertContains(self.client.get(reverse('surveillance_company_list')), url)
        self.assertContains(self.client.get(reverse('surveillance_company_detail', args=[self.company.pk])), url)


class LlmCommandsAreManualOnlyTests(TestCase):
    """Commands that bill an API key must be started by that key's owner."""

    def setUp(self):
        self.user = User.objects.create_user(username='jane')

    def test_bare_runs_are_refused(self):
        for command in ('enrich_companies_via_brave', 'scrape_custom_careers'):
            with self.subTest(command=command), self.assertRaises(CommandError):
                call_command(command, stdout=io.StringIO())

    def test_run_with_no_triggering_user_is_refused(self):
        run = CronJobRun.objects.create(command_name='scrape_custom_careers')
        with self.assertRaises(CommandError):
            call_command('scrape_custom_careers', job_run_id=run.pk, stdout=io.StringIO())

    @patch('surveillance.management.commands.scrape_custom_careers.run_custom_scrape', return_value=[])
    def test_custom_scraper_bills_the_triggering_users_key(self, scrape):
        Company.objects.create(name='Acme', careers_url='https://acme.test/jobs', scrape_instructions='x')
        run = CronJobRun.objects.create(command_name='scrape_custom_careers', triggered_by=self.user)

        call_command('scrape_custom_careers', job_run_id=run.pk, stdout=io.StringIO())

        self.assertEqual(scrape.call_args.kwargs['user'], self.user)

    def test_only_keyless_native_syncs_are_safe_to_schedule(self):
        native = {'sync_greenhouse_jobs', 'sync_lever_jobs', 'sync_ashby_jobs', 'sync_bamboohr_jobs', 'sync_workday_jobs'}
        import importlib
        for name in native:
            source = importlib.import_module(f'surveillance.management.commands.{name}').__file__
            text = open(source, encoding='utf-8').read()
            imports = [line for line in text.splitlines() if line.lstrip().startswith(('import ', 'from '))]
            for line in imports:
                for paid in ('openrouter', 'brave', 'custom_scraper', 'perplexity', 'company_discovery'):
                    self.assertNotIn(paid, line.lower(), f'{name} imports a paid/LLM module: {line}')


class EnrichViaLlmTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane')
        AppSettings.objects.create(owner=self.user, key='search_model', value='perplexity/sonar')
        AppSettings.objects.create(owner=self.user, key='openrouter_api_key', value='sk-test')
        self.client.force_login(self.user)

    def _answer(self, **fields):
        payload = {'website_url': '', 'careers_url': '', 'ats_type': '', 'description': ''}
        payload.update(fields)
        return {'content': json.dumps(payload), 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0.001}

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_single_company_fills_blanks_only_and_uses_the_search_model(self, ask):
        ask.return_value = self._answer(
            website_url='https://other.example', careers_url='https://jobs.lever.co/acme', description='Makes things.',
        )
        company = Company.objects.create(name='Acme', website_url='https://acme.com')

        response = self.client.post(reverse('surveillance_company_enrich_llm_now', args=[company.pk]))

        self.assertRedirects(response, reverse('surveillance_company_detail', args=[company.pk]))
        company.refresh_from_db()
        self.assertEqual(company.website_url, 'https://acme.com')  # human value kept
        self.assertEqual(company.description, 'Makes things.')
        self.assertEqual(company.ats_type, 'Lever')
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        self.assertEqual(ask.call_args.args[1], 'perplexity/sonar')

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_locked_company_is_never_sent_to_the_model(self, ask):
        company = Company.objects.create(name='Acme', is_locked=True)

        self.client.post(reverse('surveillance_company_enrich_llm_now', args=[company.pk]))

        ask.assert_not_called()

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_bulk_targets_unlocked_pending_companies_without_a_careers_url(self, ask):
        ask.return_value = self._answer(description='x')
        wanted = Company.objects.create(name='Wanted')
        Company.objects.create(name='Has URL', careers_url='https://has.example/jobs')
        Company.objects.create(name='Locked', is_locked=True)
        Company.objects.create(name='Done', enrichment_status=Company.STATUS_ENRICHED)

        self.client.post(reverse('surveillance_company_enrich_llm_bulk'))

        self.assertEqual(ask.call_count, 1)
        self.assertEqual(Company.objects.get(pk=wanted.pk).description, 'x')

    @patch('resume.services.openrouter.OpenRouterService.ask')
    def test_without_a_key_nothing_is_called(self, ask):
        AppSettings.objects.filter(owner=self.user, key='openrouter_api_key').delete()
        Company.objects.create(name='Acme')

        self.client.post(reverse('surveillance_company_enrich_llm_bulk'))

        ask.assert_not_called()

    def test_buttons_render_and_get_is_rejected(self):
        company = Company.objects.create(name='Acme')
        self.assertContains(self.client.get(reverse('surveillance_company_list')), reverse('surveillance_company_enrich_llm_bulk'))
        self.assertContains(self.client.get(reverse('surveillance_company_detail', args=[company.pk])),
                            reverse('surveillance_company_enrich_llm_now', args=[company.pk]))
        self.assertEqual(self.client.get(reverse('surveillance_company_enrich_llm_bulk')).status_code, 405)


class JobListFilterAndRankTests(TestCase):
    def setUp(self):
        from resume.models import MasterResume
        self.user = User.objects.create_user(username='jane')
        self.client.force_login(self.user)
        self.company = Company.objects.create(name='Acme')
        self.master = MasterResume.objects.create(
            owner=self.user, name='CSM', is_default=True,
            content='Customer success manager. Salesforce, Gainsight, SQL, renewals, onboarding, churn reduction.',
        )

    def _job(self, title, location, content='', **kwargs):
        return Job.objects.create(
            company=self.company, title=title, location=location, content=content,
            external_id=f'{title}|{location}', **kwargs,
        )

    def _titles(self, response):
        return [job.title for job in response.context['page'].object_list]

    def test_defaults_to_canada_and_recognises_codes_cities_and_provinces(self):
        self._job('Toronto', 'Toronto')
        self._job('Remote Canada', 'Remote - Canada')
        self._job('BC code', 'Vancouver, BC')
        self._job('Province', 'Alberta')
        self._job('Code only', 'Remote, ON')
        self._job('US', 'New York, NY')
        self._job('Mexico', 'Remote - Mexico')
        self._job('Onsite', 'ON-SITE Dallas')
        self._job('Blank', '')
        self._job('Bare remote', 'Remote')

        titles = self._titles(self.client.get(reverse('surveillance_job_list')))

        self.assertEqual(
            sorted(titles), sorted(['Toronto', 'Remote Canada', 'BC code', 'Province', 'Code only']),
        )

    def test_empty_location_means_any_and_unknown_toggle_adds_blank_and_bare_remote(self):
        self._job('Toronto', 'Toronto')
        self._job('US', 'New York, NY')
        self._job('Blank', '')
        self._job('Bare remote', 'Remote')

        anywhere = self._titles(self.client.get(reverse('surveillance_job_list'), {'location': ''}))
        with_unknown = self._titles(self.client.get(
            reverse('surveillance_job_list'), {'location': 'canada', 'include_unknown': '1'},
        ))

        self.assertEqual(len(anywhere), 4)
        self.assertEqual(sorted(with_unknown), sorted(['Toronto', 'Blank', 'Bare remote']))

    def test_other_filters_combine_with_location(self):
        self._job('Remote Toronto', 'Toronto', work_mode=Job.WORK_MODE_REMOTE, source=Job.SOURCE_LEVER)
        self._job('Onsite Toronto', 'Toronto', work_mode=Job.WORK_MODE_ONSITE)
        self._job('Remote NYC', 'New York', work_mode=Job.WORK_MODE_REMOTE)

        response = self.client.get(reverse('surveillance_job_list'), {'work_mode': 'remote'})
        self.assertEqual(self._titles(response), ['Remote Toronto'])
        response = self.client.get(reverse('surveillance_job_list'), {'source': 'lever'})
        self.assertEqual(self._titles(response), ['Remote Toronto'])

    def test_text_search_matches_title_and_description(self):
        self._job('Account Executive', 'Toronto', content='Sell software to enterprises')
        self._job('Barista', 'Toronto', content='Make coffee')

        response = self.client.get(reverse('surveillance_job_list'), {'q': 'enterprises'})

        self.assertEqual(self._titles(response), ['Account Executive'])

    def test_ranking_orders_by_keyword_coverage_without_calling_a_model(self):
        self._job(
            'Poor fit', 'Toronto',
            'Requirements\n- Kubernetes, Terraform, Golang and distributed systems experience\n',
        )
        self._job(
            'Good fit', 'Toronto',
            'Requirements\n- Customer success, Salesforce, Gainsight, SQL, renewals and onboarding\n',
        )

        with patch('resume.services.openrouter.OpenRouterService.ask') as ask:
            response = self.client.get(reverse('surveillance_job_list'), {'sort': 'match'})

        self.assertEqual(self._titles(response)[0], 'Good fit')
        ask.assert_not_called()
        good, poor = response.context['page'].object_list
        self.assertGreater(good.match.coverage, poor.match.coverage)

    def test_scores_are_cached_and_refreshed_when_the_resume_changes(self):
        self._job('Fit', 'Toronto', 'Requirements\n- Salesforce, Gainsight, renewals\n')
        from surveillance.models import JobMatch

        self.client.get(reverse('surveillance_job_list'), {'sort': 'match'})
        self.assertEqual(JobMatch.objects.count(), 1)
        first = JobMatch.objects.get()

        with patch('resume.services.ats.jd.match.match_job_description') as scorer:
            self.client.get(reverse('surveillance_job_list'), {'sort': 'match'})
            scorer.assert_not_called()  # served from the cache

        self.master.content = 'Kubernetes engineer'
        self.master.save()
        self.client.get(reverse('surveillance_job_list'), {'sort': 'match'})
        refreshed = JobMatch.objects.get()
        self.assertEqual(refreshed.pk, first.pk)
        self.assertLess(refreshed.coverage, first.coverage)

    def test_no_master_resume_still_lists_jobs_without_a_match_column(self):
        self.master.delete()
        self._job('Toronto', 'Toronto')

        response = self.client.get(reverse('surveillance_job_list'), {'sort': 'match'})

        self.assertEqual(self._titles(response), ['Toronto'])
        self.assertIsNone(response.context['master'])

    def test_paginates(self):
        for i in range(55):
            self._job(f'Job {i}', 'Toronto')

        response = self.client.get(reverse('surveillance_job_list'))

        self.assertEqual(len(response.context['page'].object_list), 50)
        self.assertEqual(response.context['page'].paginator.num_pages, 2)


class JobLifecycleParsingTests(TestCase):
    def test_parse_posted_at_handles_each_ats_format(self):
        from surveillance.services.job_lifecycle import parse_posted_at
        gh = parse_posted_at('2026-09-03T13:32:53-04:00')          # Greenhouse
        lever = parse_posted_at(1786469891368)                      # Lever, epoch ms
        ashby = parse_posted_at('2026-04-07T17:12:35.753+00:00')    # Ashby
        workday = parse_posted_at('2026-10-06')                     # Workday startDate
        zulu = parse_posted_at('2026-04-07T17:12:35Z')

        self.assertEqual((gh.year, gh.month, gh.day), (2026, 9, 3))
        self.assertEqual(lever.year, 2026)
        self.assertEqual((ashby.month, ashby.day), (4, 7))
        self.assertEqual((workday.year, workday.month, workday.day), (2026, 10, 6))
        self.assertIsNotNone(zulu.tzinfo)
        for junk in (None, '', 'soon', 'N/A'):
            self.assertIsNone(parse_posted_at(junk))

    def test_workday_relative_text_never_makes_an_old_job_look_newer(self):
        from django.utils import timezone
        from surveillance.services.job_lifecycle import parse_relative_posted
        now = timezone.now()

        self.assertEqual(parse_relative_posted('Posted Today', now), now)
        self.assertEqual((now - parse_relative_posted('Posted 3 Days Ago', now)).days, 3)
        self.assertEqual((now - parse_relative_posted('Posted 30+ Days Ago', now)).days, 30)
        self.assertIsNone(parse_relative_posted('', now))


class JobPostedAndClosedSyncTests(TestCase):
    @patch('surveillance.management.commands.sync_greenhouse_jobs.fetch_greenhouse_jobs')
    def test_greenhouse_stores_posted_date_closes_missing_and_reopens(self, fetch):
        company = Company.objects.create(
            name='Acme', enrichment_status=Company.STATUS_ENRICHED, ats_type='Greenhouse', greenhouse_token='acme',
        )

        def board(*ids):
            return [{'id': i, 'title': f'Job {i}', 'first_published': '2026-09-03T13:32:53-04:00',
                     'location': {'name': 'Toronto'}, 'content': '', 'absolute_url': f'https://x/{i}'} for i in ids]

        fetch.return_value = board(1, 2)
        call_command('sync_greenhouse_jobs', stdout=io.StringIO())
        job1 = Job.objects.get(external_id='1')
        self.assertEqual(job1.posted_at.day, 3)
        self.assertIsNone(job1.closed_at)

        fetch.return_value = board(1)          # job 2 disappeared from the board
        call_command('sync_greenhouse_jobs', stdout=io.StringIO())
        self.assertIsNotNone(Job.objects.get(external_id='2').closed_at)
        self.assertIsNone(Job.objects.get(external_id='1').closed_at)

        fetch.return_value = board(1, 2)       # and came back
        call_command('sync_greenhouse_jobs', stdout=io.StringIO())
        self.assertIsNone(Job.objects.get(external_id='2').closed_at)

    @patch('surveillance.management.commands.sync_greenhouse_jobs.fetch_greenhouse_jobs')
    def test_an_empty_board_does_not_close_everything(self, fetch):
        company = Company.objects.create(
            name='Acme', enrichment_status=Company.STATUS_ENRICHED, ats_type='Greenhouse', greenhouse_token='acme',
        )
        Job.objects.create(company=company, title='Keep', external_id='1', source=Job.SOURCE_GREENHOUSE)
        fetch.return_value = []

        call_command('sync_greenhouse_jobs', stdout=io.StringIO())

        self.assertIsNone(Job.objects.get(external_id='1').closed_at)

    @patch('surveillance.management.commands.sync_greenhouse_jobs.fetch_greenhouse_jobs')
    def test_a_missing_date_never_overwrites_a_known_one(self, fetch):
        company = Company.objects.create(
            name='Acme', enrichment_status=Company.STATUS_ENRICHED, ats_type='Greenhouse', greenhouse_token='acme',
        )
        fetch.return_value = [{'id': 1, 'title': 'J', 'first_published': '2026-09-03T13:32:53-04:00',
                               'location': {'name': 'Toronto'}, 'content': ''}]
        call_command('sync_greenhouse_jobs', stdout=io.StringIO())
        fetch.return_value = [{'id': 1, 'title': 'J', 'location': {'name': 'Toronto'}, 'content': ''}]

        call_command('sync_greenhouse_jobs', stdout=io.StringIO())

        self.assertEqual(Job.objects.get(external_id='1').posted_at.day, 3)

    @patch('surveillance.management.commands.sync_lever_jobs.fetch_lever_jobs')
    def test_lever_reads_created_at(self, fetch):
        Company.objects.create(
            name='Lev', enrichment_status=Company.STATUS_ENRICHED, ats_type='Lever',
            careers_url='https://jobs.lever.co/lev',
        )
        fetch.return_value = [{'id': 'abc', 'text': 'Eng', 'createdAt': 1786469891368,
                               'categories': {'location': 'Toronto'}, 'hostedUrl': 'https://x'}]

        call_command('sync_lever_jobs', stdout=io.StringIO())

        self.assertEqual(Job.objects.get(external_id='abc').posted_at.year, 2026)

    @patch('surveillance.management.commands.sync_ashby_jobs.fetch_ashby_published_dates')
    @patch('surveillance.management.commands.sync_ashby_jobs.fetch_ashby_job_description', return_value='')
    @patch('surveillance.management.commands.sync_ashby_jobs.fetch_ashby_jobs')
    def test_ashby_takes_dates_from_the_posting_api_by_id(self, fetch, _desc, dates):
        Company.objects.create(
            name='Ash', enrichment_status=Company.STATUS_ENRICHED, ats_type='Ashby',
            careers_url='https://jobs.ashbyhq.com/ash',
        )
        fetch.return_value = [{'id': 'u1', 'title': 'Eng', 'locationName': 'Toronto'},
                              {'id': 'u2', 'title': 'PM', 'locationName': 'Toronto'}]
        dates.return_value = {'u1': '2026-04-07T17:12:35.753+00:00'}

        call_command('sync_ashby_jobs', stdout=io.StringIO())

        self.assertEqual(Job.objects.get(external_id='u1').posted_at.month, 4)
        self.assertIsNone(Job.objects.get(external_id='u2').posted_at)  # unknown stays unknown

    @patch('surveillance.management.commands.sync_workday_jobs.fetch_workday_jobs')
    def test_workday_prefers_exact_start_date_over_relative_text(self, fetch):
        Company.objects.create(
            name='Wd', enrichment_status=Company.STATUS_ENRICHED, ats_type='Workday',
            careers_url='https://wd.wd5.myworkdayjobs.com/en-US/Careers',
        )
        fetch.return_value = [
            {'external_id': 'https://a/1', 'title': 'Eng', 'url': 'https://a/1', 'location': 'Toronto',
             'content': '', 'posted_on': 'Posted 30+ Days Ago', 'start_date': '2026-08-01'},
            {'external_id': 'https://a/2', 'title': 'PM', 'url': 'https://a/2', 'location': 'Toronto',
             'content': '', 'posted_on': 'Posted Today', 'start_date': ''},
        ]

        call_command('sync_workday_jobs', stdout=io.StringIO())

        self.assertEqual(Job.objects.get(external_id='https://a/1').posted_at.month, 8)
        self.assertIsNotNone(Job.objects.get(external_id='https://a/2').posted_at)


class JobListNewestFirstTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane')
        self.client.force_login(self.user)
        self.company = Company.objects.create(name='Acme')

    def _job(self, title, **kwargs):
        return Job.objects.create(
            company=self.company, title=title, location='Toronto', external_id=title, **kwargs,
        )

    def _titles(self, **params):
        response = self.client.get(reverse('surveillance_job_list'), params)
        return [job.title for job in response.context['page'].object_list]

    def test_newest_first_by_posted_date_falling_back_to_first_seen(self):
        from django.utils import timezone
        now = timezone.now()
        self._job('posted last week', posted_at=now - datetime.timedelta(days=7))
        self._job('posted yesterday', posted_at=now - datetime.timedelta(days=1))
        self._job('posted a year ago', posted_at=now - datetime.timedelta(days=365))
        self._job('no date, found just now')  # first_seen_at = now

        self.assertEqual(
            self._titles(),
            ['no date, found just now', 'posted yesterday', 'posted last week', 'posted a year ago'],
        )

    def test_a_job_found_recently_does_not_outrank_a_fresher_posting_by_last_seen(self):
        from django.utils import timezone
        old = self._job('old posting', posted_at=timezone.now() - datetime.timedelta(days=200))
        self._job('new posting', posted_at=timezone.now() - datetime.timedelta(days=2))
        old.save()  # touches last_seen_at, which must not matter

        self.assertEqual(self._titles(), ['new posting', 'old posting'])

    def test_max_age_filter_and_closed_jobs_hidden_by_default(self):
        from django.utils import timezone
        now = timezone.now()
        self._job('fresh', posted_at=now - datetime.timedelta(days=3))
        self._job('old', posted_at=now - datetime.timedelta(days=90))
        self._job('closed fresh', posted_at=now - datetime.timedelta(days=1), closed_at=now)

        self.assertEqual(self._titles(), ['fresh', 'old'])
        self.assertEqual(self._titles(max_age='30'), ['fresh'])
        self.assertEqual(self._titles(show_closed='1'), ['closed fresh', 'fresh', 'old'])

    def test_stale_means_old_per_the_employer_not_just_old_to_us(self):
        from django.utils import timezone
        now = timezone.now()
        old = self._job('old', posted_at=now - datetime.timedelta(days=90))
        undated = self._job('undated')
        Job.objects.filter(pk=undated.pk).update(first_seen_at=now - datetime.timedelta(days=400))
        undated.refresh_from_db()

        self.assertTrue(old.is_stale)
        self.assertFalse(undated.is_stale)

    def test_page_renders_posted_closed_and_stale_markers(self):
        from django.utils import timezone
        now = timezone.now()
        self._job('stale one', posted_at=now - datetime.timedelta(days=90))
        self._job('gone', posted_at=now - datetime.timedelta(days=5), closed_at=now)

        page = self.client.get(reverse('surveillance_job_list'), {'show_closed': '1'})

        self.assertContains(page, 'Stale')
        self.assertContains(page, 'Closed')
        self.assertContains(page, 'ago')


ZAFIN_HTML = (
    '<div class="content-intro"><p>Zafin is an AI platform company.</p>\n'
    '<p>Our portfolio includes <strong>Zafin AIOS</strong>, an agent platform.</p></div>'
    '<p><strong>What is the opportunity?</strong></p>\n'
    '<ul>\n<li>Deliver implementation of workstreams.</li>\n<li>Mentor junior team members.</li>\n</ul>'
)


class JobDescriptionRenderTests(TestCase):
    def render(self, content):
        from resume.services.jd_html import render_job_description
        return str(render_job_description(content))

    def test_html_is_rendered_as_formatting_not_shown_as_tags(self):
        html = self.render(ZAFIN_HTML)

        self.assertIn('<strong>Zafin AIOS</strong>', html)
        self.assertIn('<li>Deliver implementation of workstreams.</li>', html)
        self.assertNotIn('&lt;', html)
        self.assertNotIn('content-intro', html)  # attributes are stripped

    def test_entity_encoded_html_is_decoded_and_rendered(self):
        encoded = '&lt;p&gt;Hello &lt;strong&gt;world&lt;/strong&gt;&lt;/p&gt;'

        self.assertEqual(self.render(encoded), '<p>Hello <strong>world</strong></p>')

    def test_stored_markdownish_text_becomes_headings_lists_and_paragraphs(self):
        text = '### What will you do?\n\nWe build things.\nEvery day.\n\n- Ship code\n- Review code\n\n## About us\n\nHi'

        html = self.render(text)

        self.assertIn('<h4>What will you do?</h4>', html)
        self.assertIn('<p>We build things.<br>Every day.</p>', html)
        self.assertIn('<ul><li>Ship code</li><li>Review code</li></ul>', html)
        self.assertIn('<h3>About us</h3>', html)

    def test_scripts_handlers_and_unsafe_links_are_removed(self):
        hostile = (
            '<p onclick="steal()">Hi <script>alert(1)</script><style>p{}</style>'
            '<a href="javascript:alert(1)">bad</a> <a href="https://ok.example/x" onmouseover="x()">good</a>'
            '<img src=x onerror=alert(1)><iframe src="https://evil"></iframe><blink>b</blink></p>'
        )

        html = self.render(hostile)

        for forbidden in ('script', 'alert', 'onclick', 'onmouseover', 'onerror', 'iframe', 'javascript:', '<img', '<style'):
            self.assertNotIn(forbidden, html)
        self.assertIn('<a href="https://ok.example/x" target="_blank" rel="noopener noreferrer">good</a>', html)
        self.assertIn('bad', html)  # the text survives, the link doesn't
        self.assertIn('b', html)    # unknown tag unwrapped, text kept

    def test_plain_text_is_escaped(self):
        html = self.render('Need 5 < 10 years & strong <3 of SQL')

        self.assertIn('5 &lt; 10 years &amp; strong &lt;3 of SQL', html)

    def test_empty_content_renders_nothing(self):
        self.assertEqual(self.render(''), '')
        self.assertEqual(self.render(None), '')

    def test_job_detail_page_renders_the_posting_as_html(self):
        user = User.objects.create_user(username='jane')
        self.client.force_login(user)
        company = Company.objects.create(name='Zafin')
        job = Job.objects.create(company=company, title='Technical Consultant III', external_id='1', content=ZAFIN_HTML)

        page = self.client.get(reverse('surveillance_job_detail', args=[job.pk]))

        self.assertContains(page, '<strong>Zafin AIOS</strong>', html=False)
        self.assertContains(page, '<li>Mentor junior team members.</li>', html=False)
        self.assertNotContains(page, '&lt;div class=')
        self.assertNotContains(page, '&lt;strong&gt;')
