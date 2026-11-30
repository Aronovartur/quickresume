"""Tests for the Remotive client/normaliser, the write path and the fetch command."""
from datetime import timedelta
from io import StringIO
from unittest import mock

import requests
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from remotejobs.models import RemoteJobPosting
from remotejobs.services import remotive
from remotejobs.services.ingest import RunStats, close_unseen, upsert

SOURCE = RemoteJobPosting.SOURCE_REMOTIVE


def api_job(job_id=1, **extra):
    job = {
        'id': job_id,
        'url': f'https://remotive.com/remote-jobs/software-development/role-{job_id}',
        'title': f'Developer {job_id}',
        'company_name': 'Acme ',
        'company_logo': f'https://remotive.com/job/{job_id}/logo',
        'category': 'Software Development',
        'tags': ['python', ' docker ', ''],
        'job_type': 'full_time',
        'publication_date': '2026-10-29T18:22:41',
        'candidate_required_location': 'Worldwide',
        'salary': '$100k',
        'description': '<p>Build <b>things</b>.</p><ul><li>Python</li><li>SQL</li></ul><script>x()</script>',
    }
    job.update(extra)
    return job


class HtmlToTextTests(SimpleTestCase):
    def test_paragraphs_and_lists_keep_their_breaks_and_scripts_are_dropped(self):
        text = remotive.html_to_text(api_job()['description'])
        self.assertEqual(text, 'Build things.\n- Python\n- SQL')

    def test_empty_and_plain_input(self):
        self.assertEqual(remotive.html_to_text(''), '')
        self.assertEqual(remotive.html_to_text('just text'), 'just text')


class NormaliseTests(SimpleTestCase):
    def test_maps_and_cleans_the_fields(self):
        fields = remotive.normalise(api_job(7))
        self.assertEqual(fields['external_id'], '7')
        self.assertEqual(fields['company_name'], 'Acme')
        self.assertEqual(fields['tags'], ['python', 'docker'])
        self.assertEqual(fields['source_url'], api_job(7)['url'])
        self.assertEqual(fields['published_at'].isoformat(), '2026-10-29T18:22:41+00:00')
        self.assertIn('<p>', fields['description_html'])
        self.assertNotIn('<p>', fields['description'])

    def test_a_job_without_the_remotive_url_is_refused(self):
        # The terms require a link back, so a posting that cannot be attributed is not stored.
        with self.assertRaises(remotive.PostingError):
            remotive.normalise(api_job(url=''))

    def test_missing_id_or_title_is_refused(self):
        with self.assertRaises(remotive.PostingError):
            remotive.normalise(api_job(id=None))
        with self.assertRaises(remotive.PostingError):
            remotive.normalise(api_job(title=' '))
        with self.assertRaises(remotive.PostingError):
            remotive.normalise('nope')

    def test_bad_dates_become_none(self):
        self.assertIsNone(remotive.normalise(api_job(publication_date='soon'))['published_at'])


class FetchJobsTests(SimpleTestCase):
    def response(self, status=200, payload=None, json_error=False):
        resp = mock.Mock(status_code=status)
        if json_error:
            resp.json.side_effect = ValueError('bad')
        else:
            resp.json.return_value = payload
        return resp

    def test_returns_the_jobs_list_and_sends_only_requested_filters(self):
        session = mock.Mock()
        session.get.return_value = self.response(payload={'jobs': [api_job()]})
        jobs = remotive.fetch_jobs(category='sales', session=session)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(session.get.call_args.kwargs['params'], {'category': 'sales'})

    def test_failures_become_remotive_errors(self):
        session = mock.Mock()
        session.get.side_effect = requests.ConnectionError('down')
        with self.assertRaises(remotive.RemotiveError):
            remotive.fetch_jobs(session=session)
        for resp in (self.response(status=429), self.response(status=500),
                     self.response(json_error=True), self.response(payload={'nope': 1})):
            session.get.side_effect, session.get.return_value = None, resp
            with self.assertRaises(remotive.RemotiveError):
                remotive.fetch_jobs(session=session)


class IngestTests(TestCase):
    def test_upsert_creates_then_updates_and_never_resets_the_handoff_flag(self):
        stats = RunStats(SOURCE)
        posting = upsert(SOURCE, remotive.normalise(api_job(1)), stats)
        RemoteJobPosting.objects.filter(pk=posting.pk).update(fed_to_quickresume=True)
        upsert(SOURCE, remotive.normalise(api_job(1, title='Renamed')), stats)
        posting.refresh_from_db()
        self.assertEqual((stats.inserted, stats.updated), (1, 1))
        self.assertEqual((posting.title, posting.fed_to_quickresume), ('Renamed', True))

    def test_a_returning_posting_is_reopened(self):
        stats = RunStats(SOURCE)
        posting = upsert(SOURCE, remotive.normalise(api_job(1)), stats)
        RemoteJobPosting.objects.filter(pk=posting.pk).update(is_active=False)
        upsert(SOURCE, remotive.normalise(api_job(1)), stats)
        posting.refresh_from_db()
        self.assertTrue(posting.is_active)

    def test_close_unseen_closes_the_rest_and_refuses_an_empty_walk(self):
        stats = RunStats(SOURCE)
        for n in (1, 2):
            upsert(SOURCE, remotive.normalise(api_job(n)), stats)
        self.assertEqual(close_unseen(SOURCE, set()), 0)
        self.assertEqual(RemoteJobPosting.objects.filter(is_active=True).count(), 2)
        self.assertEqual(close_unseen(SOURCE, {'1'}, stats), 1)
        self.assertEqual(list(RemoteJobPosting.objects.filter(is_active=False).values_list('external_id', flat=True)), ['2'])


class FetchCommandTests(TestCase):
    def run_fetch(self, jobs, **options):
        out = StringIO()
        with mock.patch('remotejobs.management.commands.fetch_remote_jobs.remotive.fetch_jobs', return_value=jobs) as fetch:
            call_command('fetch_remote_jobs', stdout=out, **options)
        return out.getvalue(), fetch

    def test_inserts_and_closes_what_a_complete_fetch_no_longer_lists(self):
        self.run_fetch([api_job(1), api_job(2)])
        self.run_fetch([api_job(1)], force=True)
        self.assertEqual(RemoteJobPosting.objects.get(external_id='1').is_active, True)
        self.assertEqual(RemoteJobPosting.objects.get(external_id='2').is_active, False)

    def test_a_filtered_fetch_never_closes_anything(self):
        self.run_fetch([api_job(1), api_job(2)])
        self.run_fetch([api_job(1)], force=True, category='sales')
        self.assertEqual(RemoteJobPosting.objects.filter(is_active=False).count(), 0)

    def test_a_recent_fetch_is_skipped_to_respect_the_daily_limit(self):
        self.run_fetch([api_job(1)])
        out, fetch = self.run_fetch([api_job(2)])
        fetch.assert_not_called()
        self.assertIn('Skipped', out)
        self.assertEqual(RemoteJobPosting.objects.count(), 1)

    def test_an_old_fetch_does_not_block_a_new_one(self):
        self.run_fetch([api_job(1)])
        RemoteJobPosting.objects.update(last_seen_at=timezone.now() - timedelta(hours=7))
        _, fetch = self.run_fetch([api_job(1)])
        fetch.assert_called_once()

    def test_dry_run_writes_nothing(self):
        self.run_fetch([api_job(1)], dry_run=True)
        self.assertEqual(RemoteJobPosting.objects.count(), 0)

    def test_an_unusable_job_is_counted_not_fatal(self):
        out, _ = self.run_fetch([api_job(1), api_job(2, url='')])
        self.assertEqual(RemoteJobPosting.objects.count(), 1)
        self.assertIn('1 failed', out)

    def test_an_api_failure_fails_the_command(self):
        with mock.patch('remotejobs.management.commands.fetch_remote_jobs.remotive.fetch_jobs',
                        side_effect=remotive.RemotiveError('down')):
            with self.assertRaises(CommandError):
                call_command('fetch_remote_jobs', stdout=StringIO())

    def test_purge_removes_only_closed_unimported_rows(self):
        self.run_fetch([api_job(1), api_job(2), api_job(3)])
        RemoteJobPosting.objects.filter(external_id__in=['1', '2']).update(is_active=False)
        RemoteJobPosting.objects.filter(external_id='2').update(fed_to_quickresume=True)
        call_command('purge_stale_remote_jobs', stdout=StringIO())
        self.assertEqual(sorted(RemoteJobPosting.objects.values_list('external_id', flat=True)), ['2', '3'])
