"""Tests for the expiry decision in scrape_gc_jobs.

Closing postings is the one thing this command does that can destroy the
board, and it decides on evidence that is easy to get wrong: a walk that
ended early looks exactly like a walk that found a shrinking board. Every
test below is a case where it must refuse.

No network: iter_listings and the client are both replaced.
"""
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from govjobs.models import GovJobPosting
from govjobs.services.http import SiteUnavailable

SOURCE = GovJobPosting.SOURCE_GC_JOBS


def row(external_id):
    return {
        'external_id': external_id,
        'title': f'Job {external_id}',
        'source_url': f'https://example.gc.ca/page1800?poster={external_id}',
        'apply_by': None,
        'closing_raw': 'Closing date: 2026-09-30',
        'has_detail': True,
        'department_or_ministry': 'Treasury Board',
        'division': '',
        'location_raw': 'Ottawa (Ontario)',
        'language_requirement': 'English essential',
        'salary_raw': '',
    }


class FakeClient:
    def __init__(self, public_count=2):
        self.public_count = public_count


class ExpiryDecisionTests(TestCase):
    def setUp(self):
        self.stale = GovJobPosting.objects.create(
            source=SOURCE, external_id='999', title='Gone Tomorrow',
            department_or_ministry='Dept', source_url='https://example.gc.ca/',
        )

    def run_scrape(self, rows, *, public_count=2, raises=None, **options):
        def fake_iter(client, max_pages=None):
            for item in rows:
                yield item
            if raises:
                raise raises

        out = StringIO()
        with mock.patch('govjobs.management.commands.scrape_gc_jobs.gc_jobs.GCJobsClient',
                        return_value=FakeClient(public_count)), \
             mock.patch('govjobs.management.commands.scrape_gc_jobs.gc_jobs.iter_listings',
                        side_effect=fake_iter):
            call_command('scrape_gc_jobs', skip_details=True, stdout=out, **options)
        self.stale.refresh_from_db()
        return out.getvalue()

    def test_a_complete_walk_closes_what_it_did_not_find(self):
        output = self.run_scrape([row('1'), row('2')])
        self.assertFalse(self.stale.is_active)
        self.assertIn('1 closed', output)

    def test_a_walk_short_of_the_boards_own_count_closes_nothing(self):
        # The dangerous case: the run completed without error, so nothing else
        # signals that it stopped short. Only the board's stated count does.
        output = self.run_scrape([row('1')], public_count=400)
        self.assertTrue(self.stale.is_active)
        self.assertIn('Only 1 of the 400 postings', output)

    def test_an_unreadable_count_closes_nothing(self):
        self.run_scrape([row('1'), row('2')], public_count=None)
        self.assertTrue(self.stale.is_active)

    def test_a_run_that_died_partway_closes_nothing(self):
        # The maintenance window is caught and reported as a clean early exit,
        # which is precisely why it needs its own guard here.
        self.run_scrape([row('1'), row('2')], raises=SiteUnavailable('maintenance'))
        self.assertTrue(self.stale.is_active)

    def test_a_dry_run_closes_nothing(self):
        self.run_scrape([row('1'), row('2')], dry_run=True)
        self.assertTrue(self.stale.is_active)

    def test_a_limited_run_closes_nothing(self):
        self.run_scrape([row('1'), row('2')], limit=1, public_count=1)
        self.assertTrue(self.stale.is_active)

    def test_a_page_capped_run_closes_nothing(self):
        self.run_scrape([row('1'), row('2')], max_pages=1)
        self.assertTrue(self.stale.is_active)

    def test_a_posting_still_on_the_board_survives_the_sweep(self):
        kept = GovJobPosting.objects.create(
            source=SOURCE, external_id='1', title='Still Here',
            department_or_ministry='Dept', source_url='https://example.gc.ca/',
        )
        self.run_scrape([row('1'), row('2')])
        kept.refresh_from_db()
        self.assertTrue(kept.is_active)
        self.assertIsNotNone(kept.last_seen_at)
