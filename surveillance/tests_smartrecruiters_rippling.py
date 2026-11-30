from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from surveillance.models import Company, CronJobRun, Job
from surveillance.services import rippling, smartrecruiters
from surveillance.services.ats_detect import detect_ats_from_url, extract_rippling_org, extract_smartrecruiters_org
from surveillance.services.company_intake import resolve_native_ats
from surveillance.services.retry import TransientAPIError


def _response(status=200, payload=None):
    response = Mock(status_code=status)
    response.json.return_value = payload
    response.raise_for_status.side_effect = None if status < 400 else RuntimeError(f'HTTP {status}')
    return response


class UrlParsingTests(SimpleTestCase):
    def test_smartrecruiters_identifier_from_board_and_posting_urls(self):
        self.assertEqual(detect_ats_from_url('https://jobs.smartrecruiters.com/ServiceNow'), 'SmartRecruiters')
        self.assertEqual(detect_ats_from_url('https://careers.smartrecruiters.com/ServiceNow'), 'SmartRecruiters')
        self.assertEqual(extract_smartrecruiters_org('https://jobs.smartrecruiters.com/ServiceNow/744000158402034-staff-ml'), 'ServiceNow')
        self.assertEqual(extract_smartrecruiters_org('https://careers.smartrecruiters.com/BoschGroup/'), 'BoschGroup')
        self.assertEqual(extract_smartrecruiters_org('https://example.com/ServiceNow'), '')

    def test_rippling_slug_skips_a_locale_prefix(self):
        self.assertEqual(detect_ats_from_url('https://ats.rippling.com/rippling/jobs'), 'Rippling')
        self.assertEqual(extract_rippling_org('https://ats.rippling.com/rippling/jobs'), 'rippling')
        self.assertEqual(extract_rippling_org('https://ats.rippling.com/rippling/jobs/ef0b7266-678c'), 'rippling')
        self.assertEqual(extract_rippling_org('https://ats.rippling.com/en-GB/acme-corp/jobs'), 'acme-corp')
        self.assertEqual(extract_rippling_org('https://example.com/rippling/jobs'), '')

    def test_resolve_native_ats_returns_token_and_board_url(self):
        self.assertEqual(
            resolve_native_ats('https://jobs.smartrecruiters.com/ServiceNow/7440'),
            ('SmartRecruiters', 'ServiceNow', 'https://jobs.smartrecruiters.com/ServiceNow'),
        )
        self.assertEqual(
            resolve_native_ats('https://ats.rippling.com/en-GB/acme/jobs'),
            ('Rippling', 'acme', 'https://ats.rippling.com/acme/jobs'),
        )


class SmartRecruitersApiTests(SimpleTestCase):
    def test_pages_are_fetched_until_the_reported_total(self):
        pages = [
            _response(payload={'totalFound': 3, 'content': [{'id': '1'}, {'id': '2'}]}),
            _response(payload={'totalFound': 3, 'content': [{'id': '3'}]}),
        ]
        with patch.object(smartrecruiters.requests, 'get', side_effect=pages) as get:
            jobs = smartrecruiters.fetch_smartrecruiters_jobs('Acme')
        self.assertEqual([j['id'] for j in jobs], ['1', '2', '3'])
        self.assertEqual([c.kwargs['params']['offset'] for c in get.call_args_list], [0, 2])

    def test_unknown_company_is_an_empty_board(self):
        with patch.object(smartrecruiters.requests, 'get', return_value=_response(payload={'totalFound': 0, 'content': []})):
            self.assertEqual(smartrecruiters.fetch_smartrecruiters_jobs('nope'), [])

    def test_404_is_invalid_and_server_errors_are_transient(self):
        with patch.object(smartrecruiters.requests, 'get', return_value=_response(404)):
            with self.assertRaises(smartrecruiters.SmartRecruitersCompanyInvalid):
                smartrecruiters.fetch_smartrecruiters_jobs('nope')
        with patch.object(smartrecruiters.requests, 'get', return_value=_response(503)), \
                patch('surveillance.services.retry.time.sleep'):
            with self.assertRaises(TransientAPIError):
                smartrecruiters.fetch_smartrecruiters_jobs('Acme')


class SmartRecruitersSyncTests(TestCase):
    LIST = [{
        'id': '744000158402034', 'name': 'Staff ML Engineer', 'releasedDate': '2026-10-28T23:06:45.530Z',
        'location': {'city': 'Toronto', 'region': 'ONTARIO', 'country': 'ca',
                     'remote': False, 'hybrid': True, 'fullLocation': 'Toronto, ONTARIO, Canada'},
    }]
    DETAIL = {
        'postingUrl': 'https://jobs.smartrecruiters.com/Acme/744000158402034-staff-ml-engineer',
        'jobAd': {'sections': {
            'companyDescription': {'text': '<p>About Acme boilerplate</p>'},
            'jobDescription': {'text': '<p>Build things. Salary: $150,000 - $180,000 per year</p>'},
            'qualifications': {'text': '<ul><li>Python</li></ul>'},
            'additionalInformation': {'text': ''},
        }},
    }

    def _company(self, **kwargs):
        return Company.objects.create(
            name='Acme', careers_url='https://jobs.smartrecruiters.com/Acme', ats_type='SmartRecruiters',
            enrichment_status=Company.STATUS_ENRICHED, city='Toronto', province='Ontario', **kwargs,
        )

    def _sync(self, **options):
        with patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_job_detail', return_value=self.DETAIL):
            call_command('sync_smartrecruiters_jobs', **options)

    def test_sync_upserts_jobs_with_description_pay_and_posted_date(self):
        company = self._company()
        self._sync()
        job = Job.objects.get(company=company)
        self.assertEqual(job.source, Job.SOURCE_SMARTRECRUITERS)
        self.assertEqual(job.external_id, '744000158402034')
        self.assertEqual(job.title, 'Staff ML Engineer')
        self.assertEqual(job.location, 'Toronto, ONTARIO, Canada')
        self.assertTrue(job.location_matches_company)
        self.assertEqual(job.work_mode, 'hybrid')
        self.assertEqual(job.url, self.DETAIL['postingUrl'])
        self.assertIn('Build things', job.content)
        self.assertIn('Python', job.content)
        self.assertNotIn('boilerplate', job.content)
        self.assertEqual(job.pay_min, 150000)
        self.assertEqual(job.pay_max, 180000)
        self.assertEqual(job.posted_at.year, 2026)

    def test_location_drops_empty_segments(self):
        from surveillance.management.commands.sync_smartrecruiters_jobs import _location_name
        self.assertEqual(_location_name({'location': {'fullLocation': 'São Paulo, , Brazil'}}), 'São Paulo, Brazil')
        self.assertEqual(_location_name({'location': {'city': 'Oslo', 'country': 'no'}}), 'Oslo, no')
        self.assertEqual(_location_name({}), '')

    def test_skip_descriptions_keeps_what_is_already_stored(self):
        company = self._company()
        self._sync()
        with patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_job_detail') as detail, \
                patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_jobs', return_value=self.LIST):
            call_command('sync_smartrecruiters_jobs', skip_descriptions=True)
        detail.assert_not_called()
        job = Job.objects.get(company=company)
        self.assertIn('Build things', job.content)
        self.assertEqual(job.pay_min, 150000)

    def test_a_job_that_left_the_board_is_closed(self):
        company = self._company()
        gone = Job.objects.create(
            company=company, source=Job.SOURCE_SMARTRECRUITERS, external_id='old', title='Old role',
        )
        self._sync()
        gone.refresh_from_db()
        self.assertIsNotNone(gone.closed_at)
        self.assertIsNone(Job.objects.get(external_id='744000158402034').closed_at)

    def test_404_flags_the_company(self):
        company = self._company()
        with patch(
            'surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_jobs',
            side_effect=smartrecruiters.SmartRecruitersCompanyInvalid('Acme'),
        ):
            call_command('sync_smartrecruiters_jobs')
        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)

    def test_two_empty_scrapes_flag_the_company(self):
        company = self._company()
        with patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_jobs', return_value=[]):
            call_command('sync_smartrecruiters_jobs')
            company.refresh_from_db()
            self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
            call_command('sync_smartrecruiters_jobs')
        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)

    def test_scrape_company_command_runs_the_native_sync(self):
        company = self._company()
        run = CronJobRun.objects.create(command_name='scrape_company', target_company=company)
        with patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_smartrecruiters_jobs.fetch_smartrecruiters_job_detail', return_value=self.DETAIL):
            call_command('scrape_company', job_run_id=run.pk)
        self.assertEqual(Job.objects.filter(company=company).count(), 1)

    def test_quick_edit_recognises_the_board_and_enriches(self):
        user = User.objects.create_user('u', password='pw')
        self.client.force_login(user)
        company = Company.objects.create(name='Acme')
        with patch('surveillance.views.launch_company_scrape') as launch:
            response = self.client.post(
                reverse('surveillance_company_set_careers_url', args=[company.pk]),
                {'careers_url': 'jobs.smartrecruiters.com/Acme'},
            )
        self.assertEqual(response.status_code, 302)
        company.refresh_from_db()
        self.assertEqual(company.ats_type, 'SmartRecruiters')
        self.assertEqual(company.enrichment_status, Company.STATUS_ENRICHED)
        launch.assert_called_once()


class RipplingApiTests(SimpleTestCase):
    def test_404_is_invalid_and_non_list_is_empty(self):
        with patch.object(rippling.requests, 'get', return_value=_response(404)):
            with self.assertRaises(rippling.RipplingBoardInvalid):
                rippling.fetch_rippling_jobs('nope')
        with patch.object(rippling.requests, 'get', return_value=_response(payload={'unexpected': True})):
            self.assertEqual(rippling.fetch_rippling_jobs('acme'), [])

    def test_detail_is_requested_by_uuid(self):
        with patch.object(rippling.requests, 'get', return_value=_response(payload={'uuid': 'u1'})) as get:
            self.assertEqual(rippling.fetch_rippling_job_detail('acme', 'u1'), {'uuid': 'u1'})
        self.assertTrue(get.call_args.args[0].endswith('/board/acme/jobs/u1'))


class RipplingSyncTests(TestCase):
    LIST = [{
        'uuid': 'ef0b7266', 'name': ' Account Executive (Remote) ', 'url': 'https://ats.rippling.com/acme/jobs/ef0b7266',
        'workLocation': {'label': 'Remote (US)'},
    }]
    DETAIL = {
        'workLocations': ['Remote (US)', 'AR'],
        'createdOn': '2026-10-06T16:36:07.947000-07:00',
        'description': {'company': '<p>About us</p>', 'role': '<p>Sell the product.</p>'},
        'payRangeDetails': [{
            'location': 'US', 'currency': 'USD', 'frequency': 'YEAR', 'rangeStart': 215000.0, 'rangeEnd': 250000.0,
        }],
    }

    def _company(self):
        return Company.objects.create(
            name='Acme', careers_url='https://ats.rippling.com/acme/jobs', ats_type='Rippling',
            enrichment_status=Company.STATUS_ENRICHED,
        )

    def _sync(self, **options):
        with patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_job_detail', return_value=self.DETAIL):
            call_command('sync_rippling_jobs', **options)

    def test_sync_upserts_jobs_with_description_and_structured_pay(self):
        company = self._company()
        self._sync()
        job = Job.objects.get(company=company)
        self.assertEqual(job.source, Job.SOURCE_RIPPLING)
        self.assertEqual(job.external_id, 'ef0b7266')
        self.assertEqual(job.title, 'Account Executive (Remote)')
        self.assertEqual(job.location, 'Remote (US) / AR')
        self.assertEqual(job.work_mode, 'remote')
        self.assertEqual(job.url, 'https://ats.rippling.com/acme/jobs/ef0b7266')
        self.assertIn('Sell the product', job.content)
        self.assertNotIn('About us', job.content)
        self.assertEqual((job.pay_min, job.pay_max, job.pay_currency, job.pay_period), (215000, 250000, 'USD', 'year'))
        self.assertEqual(job.posted_at.year, 2026)

    def test_skip_descriptions_keeps_what_is_already_stored(self):
        company = self._company()
        self._sync()
        with patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_job_detail') as detail, \
                patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_jobs', return_value=self.LIST):
            call_command('sync_rippling_jobs', skip_descriptions=True)
        detail.assert_not_called()
        job = Job.objects.get(company=company)
        self.assertIn('Sell the product', job.content)
        self.assertEqual(job.pay_min, 215000)

    def test_failed_detail_fetch_keeps_the_job_and_its_stored_description(self):
        company = self._company()
        self._sync()
        with patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_jobs', return_value=self.LIST), \
                patch('surveillance.management.commands.sync_rippling_jobs.fetch_rippling_job_detail', side_effect=TransientAPIError('boom')):
            call_command('sync_rippling_jobs')
        job = Job.objects.get(company=company)
        self.assertIn('Sell the product', job.content)
        self.assertIsNone(job.closed_at)

    def test_404_flags_the_company(self):
        company = self._company()
        with patch(
            'surveillance.management.commands.sync_rippling_jobs.fetch_rippling_jobs',
            side_effect=rippling.RipplingBoardInvalid('acme'),
        ):
            call_command('sync_rippling_jobs')
        company.refresh_from_db()
        self.assertEqual(company.enrichment_status, Company.STATUS_FLAGGED)

    def test_new_syncs_are_offered_on_the_manual_jobs_page_and_stay_keyless(self):
        from surveillance.services.job_runner import AVAILABLE_COMMANDS
        names = {name for name, _label, _help in AVAILABLE_COMMANDS}
        self.assertLessEqual({'sync_smartrecruiters_jobs', 'sync_rippling_jobs'}, names)
        import importlib
        for name in ('sync_smartrecruiters_jobs', 'sync_rippling_jobs'):
            text = open(importlib.import_module(f'surveillance.management.commands.{name}').__file__, encoding='utf-8').read()
            for line in (l for l in text.splitlines() if l.lstrip().startswith(('import ', 'from '))):
                for paid in ('openrouter', 'brave', 'custom_scraper', 'perplexity', 'company_discovery'):
                    self.assertNotIn(paid, line.lower())


class JosiTargetCompaniesSampleTests(TestCase):
    def test_sample_list_imports_cleanly_and_is_safe_to_rerun(self):
        from pathlib import Path
        from django.conf import settings
        from surveillance.services.company_export_import import import_companies_json, parse_json_rows

        text = (Path(settings.BASE_DIR) / 'docs' / 'samples' / 'josi_target_companies.json').read_text(encoding='utf-8')
        rows = parse_json_rows(text)

        stats = import_companies_json(rows)
        self.assertEqual(stats['errors'], [])
        self.assertEqual(stats['created'] + stats['skipped_existing'], len(rows))
        self.assertEqual(Company.objects.count(), stats['created'])
        self.assertTrue(Company.objects.filter(name='Vercel').exists())
        self.assertEqual(
            Company.objects.get(name='Vercel').enrichment_status, Company.STATUS_PENDING,
        )

        again = import_companies_json(rows)
        self.assertEqual(again['created'], 0)
        self.assertEqual(again['skipped_existing'], len(rows))


class SemanticRankingTests(TestCase):
    """Embeddings are faked as 2-D vectors: dimension 0 = 'customer success', 1 = 'engineering'."""

    VECTORS = {
        'Customer success manager. Renewals and onboarding.': [1.0, 0.0],
        'Customer Success Lead': [0.9, 0.1],
        'Backend Engineer': [0.1, 0.9],
    }

    def setUp(self):
        from resume.models import AppSettings, MasterResume
        self.user = User.objects.create_user('jane', password='pw')
        AppSettings.objects.create(owner=self.user, key='ollama_base_url', value='http://localhost:11434')
        self.master = MasterResume.objects.create(
            owner=self.user, name='CSM', is_default=True, content='Customer success manager. Renewals and onboarding.',
        )
        company = Company.objects.create(name='Acme')
        self.csm = Job.objects.create(company=company, external_id='1', title='Customer Success Lead', content='')
        self.eng = Job.objects.create(company=company, external_id='2', title='Backend Engineer', content='')

    def _post(self, url, json=None, **kwargs):
        texts = json['input']
        known = {text.strip(): vec for text, vec in self.VECTORS.items()}
        response = Mock(status_code=200)
        response.json.return_value = {'embeddings': [known[t.strip()] for t in texts]}
        response.raise_for_status.return_value = None
        return response

    def _patched(self):
        return patch('surveillance.services.semantic_ranking.requests.post', side_effect=self._post)

    def test_embed_jobs_stores_unit_vectors_and_skips_current_ones(self):
        from surveillance.models import JobEmbedding
        from surveillance.services.semantic_ranking import embed_jobs
        with self._patched() as post:
            self.assertEqual(embed_jobs(self.user, Job.objects.all()), 2)
            self.assertEqual(embed_jobs(self.user, Job.objects.all()), 0)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args[0], 'http://localhost:11434/api/embed')
        self.assertEqual(post.call_args.kwargs['json']['model'], 'nomic-embed-text')
        vector = JobEmbedding.objects.get(job=self.csm).vector
        self.assertAlmostEqual(sum(x * x for x in vector), 1.0, places=3)

    def test_changed_posting_text_is_embedded_again(self):
        from surveillance.services.semantic_ranking import embed_jobs
        with self._patched():
            embed_jobs(self.user, Job.objects.all())
            self.eng.content = 'now with more words'
            self.eng.save()
            self.VECTORS['Backend Engineer\nnow with more words'] = [0.2, 0.8]
            self.assertEqual(embed_jobs(self.user, Job.objects.all()), 1)

    def test_closest_in_meaning_ranks_first_and_unembedded_sink(self):
        from surveillance.services.semantic_ranking import embed_jobs, rank_by_similarity
        with self._patched():
            embed_jobs(self.user, [self.eng, self.csm])
            other = Job.objects.create(company=self.csm.company, external_id='3', title='Brand new', content='')
            ordered, unembedded = rank_by_similarity(self.user, self.master, [self.eng, other, self.csm])
        self.assertEqual([j.pk for j in ordered], [self.csm.pk, self.eng.pk, other.pk])
        self.assertEqual(unembedded, 1)
        self.assertGreater(ordered[0].similarity, ordered[1].similarity)
        self.assertIsNone(ordered[2].similarity)

    def test_unconfigured_ollama_raises_a_readable_error(self):
        from resume.models import AppSettings
        from surveillance.services.semantic_ranking import EmbeddingError, embed_texts
        AppSettings.objects.filter(owner=self.user, key='ollama_base_url').delete()
        with self.assertRaisesMessage(EmbeddingError, 'Ollama server address'):
            embed_texts(self.user, ['x'])

    def test_job_list_sorts_by_meaning_and_survives_an_unreachable_server(self):
        from surveillance.services.semantic_ranking import embed_jobs
        self.client.force_login(self.user)
        with self._patched():
            embed_jobs(self.user, Job.objects.all())
            page = self.client.get(reverse('surveillance_job_list'), {'sort': 'semantic', 'location': ''})
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['semantic'])
        self.assertEqual([j.pk for j in page.context['page'].object_list][:2], [self.csm.pk, self.eng.pk])

        import requests
        with patch('surveillance.services.semantic_ranking.requests.post', side_effect=requests.ConnectionError):
            page = self.client.get(reverse('surveillance_job_list'), {'sort': 'semantic', 'location': ''})
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['semantic'])
        self.assertIn('Ollama embedding request failed', page.context['semantic_error'])

    def test_embed_jobs_command_needs_an_unambiguous_account(self):
        from django.core.management.base import CommandError
        User.objects.create_user('second', password='pw')
        with self.assertRaises(CommandError):
            call_command('embed_jobs')
        with self._patched():
            call_command('embed_jobs', username='jane')
        self.assertEqual(self.csm.embedding.model, 'nomic-embed-text')
