from django.test import TestCase

from govjobs.models import GovJobPosting
from govjobs.services.handoff import mark_fed, requeue, unfed_postings


def make(external_id, source=GovJobPosting.SOURCE_GC_JOBS, **kwargs):
    return GovJobPosting.objects.create(
        source=source, external_id=external_id, title=f'Job {external_id}',
        department_or_ministry='Dept', source_url='https://example.gc.ca/', **kwargs
    )


class HandoffTests(TestCase):
    def test_new_postings_are_offered(self):
        make('1'), make('2')
        self.assertEqual(unfed_postings().count(), 2)

    def test_marking_removes_them_from_the_queue(self):
        first, second = make('1'), make('2')
        self.assertEqual(mark_fed([first]), 1)
        self.assertEqual(list(unfed_postings()), [second])

    def test_marking_accepts_a_queryset(self):
        make('1'), make('2')
        self.assertEqual(mark_fed(unfed_postings()), 2)
        self.assertEqual(unfed_postings().count(), 0)

    def test_marking_nothing_is_a_no_op(self):
        self.assertEqual(mark_fed([]), 0)

    def test_filter_by_source(self):
        make('1', source=GovJobPosting.SOURCE_GC_JOBS)
        make('1', source=GovJobPosting.SOURCE_GOJOBS_ON)
        self.assertEqual(unfed_postings(source=GovJobPosting.SOURCE_GOJOBS_ON).count(), 1)

    def test_limit(self):
        for i in range(5):
            make(str(i))
        self.assertEqual(len(unfed_postings(limit=2)), 2)

    def test_ordering_is_stable(self):
        first, second, third = make('1'), make('2'), make('3')
        self.assertEqual([p.id for p in unfed_postings()], [first.id, second.id, third.id])

    def test_requeue_offers_a_posting_again(self):
        posting = make('1')
        mark_fed([posting])
        self.assertEqual(requeue([posting]), 1)
        self.assertEqual(unfed_postings().count(), 1)
