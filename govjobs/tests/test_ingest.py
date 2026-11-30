from django.test import TestCase

from govjobs.models import GovJobPosting
from govjobs.services.ingest import RunStats, close_unseen, existing_ids, upsert

SOURCE = GovJobPosting.SOURCE_GC_JOBS


def fields(external_id='1', **overrides):
    base = {
        'external_id': external_id,
        'title': 'Analyst',
        'department_or_ministry': 'Treasury Board',
        'source_url': 'https://example.gc.ca/page1800?poster=1',
        'description': '',
    }
    base.update(overrides)
    return base


class UpsertTests(TestCase):
    def test_insert_counts_as_new_and_inserted(self):
        stats = RunStats(SOURCE)
        upsert(SOURCE, fields(), stats, known_ids=set())
        self.assertEqual((stats.new, stats.inserted, stats.updated, stats.failed), (1, 1, 0, 0))
        self.assertEqual(GovJobPosting.objects.count(), 1)

    def test_second_run_updates_rather_than_duplicating(self):
        upsert(SOURCE, fields(), RunStats(SOURCE), known_ids=set())
        stats = RunStats(SOURCE)
        upsert(SOURCE, fields(title='Senior Analyst'), stats, known_ids=existing_ids(SOURCE))
        self.assertEqual(GovJobPosting.objects.count(), 1)
        self.assertEqual(GovJobPosting.objects.get().title, 'Senior Analyst')
        self.assertEqual((stats.new, stats.inserted, stats.updated), (0, 0, 1))

    def test_same_external_id_under_a_different_source_is_a_separate_posting(self):
        stats = RunStats(SOURCE)
        upsert(SOURCE, fields('7'), stats, known_ids=set())
        upsert(GovJobPosting.SOURCE_GOJOBS_ON, fields('7'), stats, known_ids=set())
        self.assertEqual(GovJobPosting.objects.count(), 2)

    def test_missing_external_id_is_counted_and_skipped(self):
        stats = RunStats(SOURCE)
        broken = fields()
        del broken['external_id']
        self.assertIsNone(upsert(SOURCE, broken, stats, known_ids=set()))
        self.assertEqual((stats.failed, GovJobPosting.objects.count()), (1, 0))

    def test_a_failed_write_does_not_abort_the_run(self):
        stats = RunStats(SOURCE)
        # apply_by is a datetime column; a string that isn't one fails at write
        # time, and the run has to survive it.
        upsert(SOURCE, fields('1', apply_by='not a datetime'), stats, known_ids=set())
        upsert(SOURCE, fields('2'), stats, known_ids=set())
        self.assertEqual(stats.failed, 1)
        self.assertEqual(stats.inserted, 1)
        self.assertEqual(GovJobPosting.objects.count(), 1)

    def test_known_ids_is_updated_so_a_repeat_within_one_run_is_not_new_twice(self):
        stats = RunStats(SOURCE)
        known = set()
        upsert(SOURCE, fields('5'), stats, known_ids=known)
        upsert(SOURCE, fields('5'), stats, known_ids=known)
        self.assertEqual(stats.new, 1)

    def test_summary_line_shape(self):
        stats = RunStats(SOURCE)
        stats.discovered, stats.new, stats.inserted, stats.failed = 399, 41, 40, 1
        stats.closed = 12
        self.assertEqual(
            stats.summary(),
            'gc_jobs: 399 discovered, 41 new, 40 inserted, 12 closed, 1 failed',
        )


class HandoffFlagTests(TestCase):
    def test_new_postings_start_unfed(self):
        upsert(SOURCE, fields(), RunStats(SOURCE), known_ids=set())
        self.assertFalse(GovJobPosting.objects.get().fed_to_quickresume)

    def test_rescraping_does_not_reset_the_handoff_flag(self):
        # QuickResume flips this flag; a later scrape refreshing the posting
        # must not hand the same row back a second time.
        upsert(SOURCE, fields(), RunStats(SOURCE), known_ids=set())
        GovJobPosting.objects.update(fed_to_quickresume=True)
        upsert(SOURCE, fields(title='Updated'), RunStats(SOURCE), known_ids=existing_ids(SOURCE))
        posting = GovJobPosting.objects.get()
        self.assertEqual(posting.title, 'Updated')
        self.assertTrue(posting.fed_to_quickresume)


class ExpirySweepTests(TestCase):
    """close_unseen is the one operation here that can destroy a board, so the
    tests are mostly about the cases where it must refuse."""

    def _make(self, external_id, source=SOURCE, is_active=True):
        return GovJobPosting.objects.create(
            source=source, external_id=external_id, title=f'Job {external_id}',
            department_or_ministry='Dept', source_url='https://example.gc.ca/',
            is_active=is_active,
        )

    def test_a_posting_the_walk_did_not_find_is_closed(self):
        self._make('1')
        gone = self._make('2')
        self.assertEqual(close_unseen(SOURCE, {'1'}), 1)
        gone.refresh_from_db()
        self.assertFalse(gone.is_active)

    def test_a_posting_the_walk_found_stays_open(self):
        kept = self._make('1')
        close_unseen(SOURCE, {'1'})
        kept.refresh_from_db()
        self.assertTrue(kept.is_active)

    def test_an_empty_walk_closes_nothing(self):
        # Discovering nothing is what a broken run looks like, not an empty
        # board, and from here the two are indistinguishable.
        kept = self._make('1')
        self.assertEqual(close_unseen(SOURCE, set()), 0)
        kept.refresh_from_db()
        self.assertTrue(kept.is_active)

    def test_the_other_source_is_untouched(self):
        ontario = self._make('1', source=GovJobPosting.SOURCE_GOJOBS_ON)
        close_unseen(SOURCE, {'999'})
        ontario.refresh_from_db()
        self.assertTrue(ontario.is_active)

    def test_already_closed_postings_are_not_counted_again(self):
        self._make('2', is_active=False)
        self.assertEqual(close_unseen(SOURCE, {'1'}), 0)

    def test_the_count_lands_on_the_run_stats(self):
        self._make('2')
        stats = RunStats(SOURCE)
        close_unseen(SOURCE, {'1'}, stats)
        self.assertEqual(stats.closed, 1)
        self.assertIn('1 closed', stats.summary())

    def test_a_posting_that_comes_back_is_reopened_by_an_ordinary_write(self):
        # No separate sweep for this: being written at all is proof it is on
        # the board again.
        self._make('1', is_active=False)
        upsert(SOURCE, fields(external_id='1'), RunStats(SOURCE), known_ids=set())
        posting = GovJobPosting.objects.get(source=SOURCE, external_id='1')
        self.assertTrue(posting.is_active)
        self.assertIsNotNone(posting.last_seen_at)
