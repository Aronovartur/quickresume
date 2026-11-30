"""Tests for feeding surveillance Companies from Remotive postings."""
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from remotejobs.models import RemoteJobPosting, RemoteJobsRunRequest
from remotejobs.services import companies, pipeline
from resume.models import AppSettings
from surveillance.models import Company

User = get_user_model()


def post(external_id, company='Acme', html='<p>Apply now</p>', **extra):
    return RemoteJobPosting.objects.create(
        source=RemoteJobPosting.SOURCE_REMOTIVE, external_id=str(external_id), title=f'Role {external_id}',
        company_name=company, description_html=html, description='x',
        source_url=f'https://remotive.com/remote-jobs/x/{external_id}', **extra)


class LinkTests(SimpleTestCase):
    def test_extracts_unique_http_links_in_order(self):
        html = ('<a href="https://a.example/1">a</a> <a href="mailto:x@y.z">m</a> '
                '<a href=" https://b.example ">b</a> <a href="https://a.example/1">dup</a><a>none</a>')
        self.assertEqual(companies.extract_links(html), ['https://a.example/1', 'https://b.example'])

    def test_only_ats_links_are_kept(self):
        html = '<a href="https://acme.com/about">site</a><a href="https://jobs.ashbyhq.com/acme/123">apply</a>'
        self.assertEqual(companies.ats_links(html), ['https://jobs.ashbyhq.com/acme/123'])

    def test_bad_markup_gives_no_links(self):
        self.assertEqual(companies.extract_links(''), [])
        self.assertEqual(companies.extract_links(None), [])

    def test_placeholder_and_blank_names_are_dropped(self):
        for raw in ('', '  ', 'Confidential', 'STEALTH Startup', 'N/A', None):
            self.assertEqual(companies.clean_company_name(raw), '', raw)
        self.assertEqual(companies.clean_company_name('  Acme   Corp '), 'Acme Corp')


class SyncCompaniesTests(TestCase):
    def test_new_companies_are_created_pending_once_each(self):
        post(1, 'Acme'), post(2, 'Acme'), post(3, 'Globex')
        stats = companies.sync_companies()
        self.assertEqual((stats.seen, stats.created, stats.existing), (2, 2, 0))
        self.assertEqual(set(Company.objects.values_list('name', flat=True)), {'Acme', 'Globex'})
        self.assertEqual(set(Company.objects.values_list('enrichment_status', flat=True)), {Company.STATUS_PENDING})

    def test_name_variants_match_an_existing_company_instead_of_duplicating(self):
        existing = Company.objects.create(name='Acme, Inc.')
        post(1, 'Acme Corp')
        stats = companies.sync_companies()
        self.assertEqual((stats.created, stats.existing), (0, 1))
        self.assertEqual(list(Company.objects.values_list('pk', flat=True)), [existing.pk])

    def test_running_twice_adds_nothing_new(self):
        post(1, 'Acme')
        companies.sync_companies()
        self.assertEqual(companies.sync_companies().created, 0)
        self.assertEqual(Company.objects.count(), 1)

    def test_placeholder_companies_are_skipped(self):
        post(1, 'Confidential'), post(2, '')
        stats = companies.sync_companies()
        self.assertEqual((stats.created, stats.skipped), (0, 2))
        self.assertEqual(Company.objects.count(), 0)

    def test_closed_postings_do_not_create_companies(self):
        post(1, 'Gone', is_active=False)
        self.assertEqual(companies.sync_companies().created, 0)

    def test_a_native_ats_apply_link_promotes_the_company(self):
        post(1, 'Lemon', html='<a href="https://jobs.ashbyhq.com/lemon-io/4dc7dd66">Apply</a>')
        stats = companies.sync_companies()
        company = Company.objects.get(name='Lemon')
        self.assertEqual(stats.ats_found, 1)
        self.assertEqual((company.enrichment_status, company.ats_type), (Company.STATUS_ENRICHED, 'Ashby'))
        self.assertEqual(company.careers_url, 'https://jobs.ashbyhq.com/lemon-io')

    def test_the_ats_can_come_from_any_of_the_companys_postings(self):
        post(1, 'Acme', html='<p>no links</p>')
        post(2, 'Acme', html='<a href="https://boards.greenhouse.io/acme/jobs/9">Apply</a>')
        companies.sync_companies()
        company = Company.objects.get(name='Acme')
        self.assertEqual((company.ats_type, company.greenhouse_token), ('Greenhouse', 'acme'))

    def test_enriched_and_locked_companies_are_left_alone(self):
        enriched = Company.objects.create(name='Done', enrichment_status=Company.STATUS_ENRICHED,
                                          careers_url='https://old.example/careers', ats_type='Lever')
        locked = Company.objects.create(name='Locked', is_locked=True)
        link = '<a href="https://jobs.ashbyhq.com/x/1">Apply</a>'
        post(1, 'Done', html=link), post(2, 'Locked', html=link)
        stats = companies.sync_companies()
        enriched.refresh_from_db(), locked.refresh_from_db()
        self.assertEqual(stats.ats_found, 0)
        self.assertEqual((enriched.ats_type, enriched.careers_url), ('Lever', 'https://old.example/careers'))
        self.assertEqual((locked.ats_type, locked.careers_url, locked.enrichment_status), ('', '', Company.STATUS_PENDING))

    def test_a_pending_company_with_a_different_ats_is_not_overwritten(self):
        Company.objects.create(name='Acme', ats_type='Lever')
        post(1, 'Acme', html='<a href="https://jobs.ashbyhq.com/acme/1">Apply</a>')
        companies.sync_companies()
        self.assertEqual(Company.objects.get(name='Acme').ats_type, 'Lever')

    def test_command_reports_and_dry_run_writes_nothing(self):
        post(1, 'Acme')
        out = StringIO()
        call_command('sync_remote_companies', '--dry-run', stdout=out)
        self.assertIn('Would add 1 of 1', out.getvalue())
        self.assertEqual(Company.objects.count(), 0)
        out = StringIO()
        call_command('sync_remote_companies', stdout=out)
        self.assertIn('1 new', out.getvalue())
        self.assertEqual(Company.objects.count(), 1)


class EnrichCompaniesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('enricher')
        AppSettings.set('brave_search_api_key', 'key', user=self.user)

    def run_cmd(self, *args, **kwargs):
        out = StringIO()
        call_command('enrich_remote_companies', '--username', 'enricher', *args, stdout=out, **kwargs)
        return out.getvalue()

    def test_only_pending_unlocked_remotive_companies_are_candidates(self):
        for name in ('Pending', 'Flagged', 'Enriched', 'Locked', 'Unrelated'):
            post(name, name)
        Company.objects.create(name='Pending')
        Company.objects.create(name='Flagged', enrichment_status=Company.STATUS_FLAGGED)
        Company.objects.create(name='Enriched', enrichment_status=Company.STATUS_ENRICHED)
        Company.objects.create(name='Locked', is_locked=True)
        Company.objects.create(name='Unrelated')
        RemoteJobPosting.objects.filter(external_id='Unrelated').update(is_active=False)
        names = {c.name for c in companies.enrichment_candidates()}
        self.assertEqual(names, {'Pending', 'Flagged'})

    def test_dry_run_calls_nothing(self):
        post(1, 'Acme')
        Company.objects.create(name='Acme')
        with mock.patch('remotejobs.management.commands.enrich_remote_companies.run_bulk_enrichment') as bulk:
            out = self.run_cmd('--dry-run')
        bulk.assert_not_called()
        self.assertIn('would look up: Acme', out)

    def test_needs_a_brave_key_and_a_sane_limit(self):
        post(1, 'Acme')
        Company.objects.create(name='Acme')
        AppSettings.set('brave_search_api_key', '', user=self.user)
        with self.assertRaises(CommandError):
            self.run_cmd()
        with self.assertRaises(CommandError):
            self.run_cmd('--limit', '0')

    def test_runs_the_existing_brave_lookup_on_the_candidates_with_the_users_key(self):
        post(1, 'Acme'), post(2, 'Globex')
        Company.objects.create(name='Acme'), Company.objects.create(name='Globex')
        result = {'processed': 2, 'enriched': 1, 'no_data': 1, 'failed': 0, 'stopped_early': False}
        with mock.patch('remotejobs.management.commands.enrich_remote_companies.run_bulk_enrichment',
                        return_value=result) as bulk:
            out = self.run_cmd('--limit', '5')
        self.assertEqual({c.name for c in bulk.call_args.args[0]}, {'Acme', 'Globex'})
        self.assertEqual(bulk.call_args.kwargs['user'], self.user)
        self.assertIn('2 attempted, 1 enriched', out)

    def test_limit_caps_the_batch(self):
        for n in range(4):
            post(n, f'Co{n}')
            Company.objects.create(name=f'Co{n}')
        self.assertEqual(len(list(companies.enrichment_candidates(limit=2))), 2)


class PipelineWiringTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('runner')

    def test_free_company_step_is_on_by_default_and_the_paid_ones_are_off(self):
        self.assertEqual(pipeline.remembered_steps(self.user), ['fetch', 'companies', 'score'])
        self.assertEqual([s.key for s in pipeline.STEPS if not s.default_on], ['enrich', 'assess'])

    def test_order_puts_companies_right_after_fetch(self):
        self.assertEqual(pipeline.ordered(['assess', 'score', 'enrich', 'companies', 'fetch']),
                         ['fetch', 'companies', 'enrich', 'score', 'assess'])

    def test_enrich_is_unavailable_without_a_brave_key(self):
        step = pipeline.BY_KEY['enrich']
        self.assertIn('Brave', pipeline.unavailable_reason(step, self.user))
        AppSettings.set('brave_search_api_key', 'key', user=self.user)
        self.assertEqual(pipeline.unavailable_reason(step, self.user), '')

    def test_enrich_arguments_are_bounded(self):
        user = mock.Mock(**{'get_username.return_value': 'me'})
        self.assertEqual(pipeline.BY_KEY['enrich'].arguments(user), ['--username', 'me', '--limit', str(pipeline.ENRICH_LIMIT)])

    def test_queue_run_drops_enrich_without_a_key_but_keeps_it_with_one(self):
        self.client.force_login(self.user)
        spawn = 'surveillance.services.job_runner._spawn_subprocess'
        with mock.patch(spawn), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('remotejobs_run_queue'), {'steps': ['fetch', 'enrich']})
        self.assertEqual(RemoteJobsRunRequest.objects.get().steps, ['fetch'])
        RemoteJobsRunRequest.objects.all().delete()
        AppSettings.set('brave_search_api_key', 'key', user=self.user)
        with mock.patch(spawn), self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('remotejobs_run_queue'), {'steps': ['fetch', 'enrich']})
        self.assertEqual(RemoteJobsRunRequest.objects.get().steps, ['fetch', 'enrich'])
