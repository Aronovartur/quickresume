"""Tests for the unattended backfill of employer-hosted posting text.

No network and no real sleeping: fetch, clock and sleep are all injected.
"""
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from govjobs.models import GovJobPosting
from govjobs.services import backfill, external_jd

GC = GovJobPosting.SOURCE_GC_JOBS
TEXT = 'Posting text. ' * 30


def make(external_id, url='https://a.example/job/1', *, source=GC, is_active=True, **extra):
    return GovJobPosting.objects.create(
        source=source, external_id=external_id, title=f'Job {external_id}',
        department_or_ministry='Dept', source_url='https://example.gc.ca/',
        external_url=url, is_active=is_active, **extra,
    )


def stub(url, host=None):
    return SimpleNamespace(external_url=url, external_id=url)


class PlanTests(SimpleTestCase):
    def test_interleaves_hosts_so_one_employer_is_not_hit_back_to_back(self):
        rows = [stub(f'https://a.example/{i}') for i in range(3)] + [stub(f'https://b.example/{i}') for i in range(3)]
        order = [row.external_url for row in backfill.plan(rows, limit=10, per_host=10)]
        self.assertEqual(order, ['https://a.example/0', 'https://b.example/0', 'https://a.example/1',
                                 'https://b.example/1', 'https://a.example/2', 'https://b.example/2'])

    def test_caps_per_host_and_overall(self):
        rows = [stub(f'https://a.example/{i}') for i in range(10)] + [stub(f'https://b.example/{i}') for i in range(10)]
        self.assertEqual(len(backfill.plan(rows, limit=100, per_host=2)), 4)
        self.assertEqual(len(backfill.plan(rows, limit=3, per_host=10)), 3)

    def test_hosts_are_case_insensitive(self):
        rows = [stub('https://A.Example/1'), stub('https://a.example/2')]
        self.assertEqual(len(backfill.plan(rows, limit=10, per_host=1)), 1)


class HostThrottleTests(SimpleTestCase):
    def setUp(self):
        self.now = 100.0
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds

        self.throttle = backfill.HostThrottle(
            host_delay=(10, 10), global_delay=(1, 1), sleep=sleep, clock=lambda: self.now,
            uniform=lambda low, high: low)

    def test_first_request_does_not_wait(self):
        self.throttle.wait('a.example')
        self.assertEqual(self.slept, [])

    def test_same_host_waits_the_host_delay(self):
        self.throttle.mark('a.example')
        self.throttle.wait('a.example')
        self.assertEqual(self.slept, [10])

    def test_different_host_waits_only_the_global_delay(self):
        self.throttle.mark('a.example')
        self.throttle.wait('b.example')
        self.assertEqual(self.slept, [1])

    def test_time_already_elapsed_counts(self):
        self.throttle.mark('a.example')
        self.now += 7
        self.throttle.wait('a.example')
        self.assertEqual(self.slept, [3])


class NoWait:
    def wait(self, host):
        pass

    def mark(self, host):
        pass


class PendingPostingsTests(TestCase):
    def ids(self, **kwargs):
        return {p.external_id for p in backfill.pending_postings(**kwargs)}

    def test_selects_open_gc_rows_with_a_link_and_no_text(self):
        make('want')
        make('has-text', external_description=TEXT)
        make('no-link', url='')
        make('closed', is_active=False)
        make('ontario', source=GovJobPosting.SOURCE_GOJOBS_ON)
        self.assertEqual(self.ids(), {'want'})

    def test_include_closed(self):
        make('closed', is_active=False)
        self.assertEqual(self.ids(include_closed=True), {'closed'})

    def test_recent_failures_wait_and_exhausted_ones_stop(self):
        now = timezone.now()
        make('recent', external_fetch_attempts=1, external_fetch_attempted_at=now - timedelta(days=1))
        make('retry', external_fetch_attempts=1, external_fetch_attempted_at=now - backfill.RETRY_AFTER - timedelta(hours=1))
        make('exhausted', external_fetch_attempts=backfill.MAX_ATTEMPTS,
             external_fetch_attempted_at=now - timedelta(days=30))
        self.assertEqual(self.ids(), {'retry'})

    def test_never_tried_comes_before_retries(self):
        old = timezone.now() - timedelta(days=10)
        make('retry', external_fetch_attempts=1, external_fetch_attempted_at=old)
        make('fresh')
        self.assertEqual([p.external_id for p in backfill.pending_postings()], ['fresh', 'retry'])


class BackfillTests(TestCase):
    def run_backfill(self, fetch, rows=None):
        rows = rows if rows is not None else list(backfill.pending_postings())
        stats = backfill.backfill(rows, throttle=NoWait(), fetch=fetch, session=object())
        return stats

    def test_success_stores_the_text_and_clears_the_error(self):
        posting = make('1', external_fetch_error='old failure', external_fetch_attempts=1)
        stats = self.run_backfill(lambda url, session=None: TEXT)
        posting.refresh_from_db()
        self.assertEqual(posting.external_description, TEXT)
        self.assertEqual((posting.external_fetch_attempts, posting.external_fetch_error), (2, ''))
        self.assertIsNotNone(posting.external_fetch_attempted_at)
        self.assertEqual((stats.fetched, stats.failed), (1, 0))

    def test_failure_is_recorded_and_does_not_stop_the_run(self):
        first, second = make('1', 'https://a.example/1'), make('2', 'https://b.example/2')

        def fetch(url, session=None):
            if 'a.example' in url:
                raise external_jd.ExternalFetchError('nothing that reads as a posting')
            return TEXT

        stats = self.run_backfill(fetch, [first, second])
        first.refresh_from_db(), second.refresh_from_db()
        self.assertEqual((first.external_description, first.external_fetch_attempts), ('', 1))
        self.assertIn('nothing that reads', first.external_fetch_error)
        self.assertEqual(second.external_description, TEXT)
        self.assertEqual((stats.fetched, stats.failed), (1, 1))

    def test_an_unexpected_error_costs_only_that_posting(self):
        first, second = make('1', 'https://a.example/1'), make('2', 'https://b.example/2')

        def fetch(url, session=None):
            if 'a.example' in url:
                raise ValueError('odd markup')
            return TEXT

        with self.assertLogs('govjobs', level='ERROR'):
            stats = self.run_backfill(fetch, [first, second])
        self.assertEqual((stats.fetched, stats.failed), (1, 1))

    def test_robots_disallowed_is_not_asked_again(self):
        posting = make('1')
        self.run_backfill(mock.Mock(side_effect=external_jd.RobotsDisallowed('robots.txt disallows')))
        posting.refresh_from_db()
        self.assertEqual(posting.external_fetch_attempts, backfill.MAX_ATTEMPTS)
        self.assertEqual(list(backfill.pending_postings(now=timezone.now() + timedelta(days=60))), [])

    def test_backoff_stops_that_host_for_the_rest_of_the_run_only(self):
        a1, a2, b1 = make('a1', 'https://a.example/1'), make('a2', 'https://a.example/2'), make('b1', 'https://b.example/1')
        calls = []

        def fetch(url, session=None):
            calls.append(url)
            if 'a.example' in url:
                raise external_jd.BackOff('destination served a bot challenge')
            return TEXT

        with self.assertLogs('govjobs', level='WARNING'):
            stats = self.run_backfill(fetch, [a1, a2, b1])
        self.assertEqual(calls, ['https://a.example/1', 'https://b.example/1'])
        self.assertEqual((stats.fetched, stats.failed, stats.skipped), (1, 1, 1))
        self.assertEqual(stats.backed_off, {'a.example'})
        a2.refresh_from_db()
        self.assertEqual(a2.external_fetch_attempts, 0)  # skipped, not counted against it

    def test_does_not_overwrite_text_stored_mid_run(self):
        posting = make('1')

        def fetch(url, session=None):
            GovJobPosting.objects.filter(pk=posting.pk).update(external_description='imported by hand')
            return TEXT

        self.run_backfill(fetch, [posting])
        posting.refresh_from_db()
        self.assertEqual(posting.external_description, 'imported by hand')


class CommandTests(TestCase):
    def call(self, *args):
        out = StringIO()
        call_command('backfill_external_descriptions', *args, stdout=out)
        return out.getvalue()

    def test_dry_run_makes_no_request_and_writes_nothing(self):
        posting = make('1')
        with mock.patch('govjobs.services.external_jd.fetch_description') as fetch:
            output = self.call('--dry-run')
        fetch.assert_not_called()
        self.assertIn('would fetch 1', output)
        posting.refresh_from_db()
        self.assertEqual(posting.external_fetch_attempts, 0)

    def test_runs_and_reports(self):
        posting = make('1')
        with mock.patch('govjobs.services.backfill.HostThrottle', return_value=NoWait()), \
                mock.patch('govjobs.services.external_jd.fetch_description', return_value=TEXT):
            output = self.call('--limit', '5')
        posting.refresh_from_db()
        self.assertEqual(posting.external_description, TEXT)
        self.assertIn('1 eligible, 1 attempted, 1 fetched, 0 failed', output)

    def test_limit_is_respected(self):
        for i in range(5):
            make(str(i), f'https://h{i}.example/job')
        with mock.patch('govjobs.services.backfill.HostThrottle', return_value=NoWait()), \
                mock.patch('govjobs.services.external_jd.fetch_description', return_value=TEXT) as fetch:
            self.call('--limit', '2')
        self.assertEqual(fetch.call_count, 2)

    def test_refuses_an_impolite_delay(self):
        with self.assertRaisesMessage(CommandError, 'at least'):
            self.call('--min-delay', '0.5')
        with self.assertRaisesMessage(CommandError, 'smaller'):
            self.call('--min-delay', '10', '--max-delay', '5')
