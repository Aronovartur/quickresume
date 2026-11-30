"""Tests for purge_stale_postings.

Only the (closed AND unimported) intersection may ever be deleted. Every
other quadrant - open+unimported, open+imported, closed+imported - must
survive no matter how the command is run.
"""
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from govjobs.models import GovJobPosting

SOURCE = GovJobPosting.SOURCE_GC_JOBS


def make(external_id, *, is_active, fed_to_quickresume):
    return GovJobPosting.objects.create(
        source=SOURCE, external_id=external_id, title=f'Job {external_id}',
        department_or_ministry='Dept', source_url='https://example.gc.ca/',
        is_active=is_active, fed_to_quickresume=fed_to_quickresume,
    )


class PurgeStalePostingsTests(TestCase):
    def setUp(self):
        self.closed_unfed = make('1', is_active=False, fed_to_quickresume=False)
        self.open_unfed = make('2', is_active=True, fed_to_quickresume=False)
        self.open_fed = make('3', is_active=True, fed_to_quickresume=True)
        self.closed_fed = make('4', is_active=False, fed_to_quickresume=True)

    def test_deletes_only_closed_and_unimported(self):
        out = StringIO()
        call_command('purge_stale_postings', stdout=out)

        remaining = set(GovJobPosting.objects.values_list('external_id', flat=True))
        self.assertEqual(remaining, {'2', '3', '4'})
        self.assertIn('Deleted 1', out.getvalue())

    def test_dry_run_deletes_nothing(self):
        out = StringIO()
        call_command('purge_stale_postings', dry_run=True, stdout=out)

        self.assertEqual(GovJobPosting.objects.count(), 4)
        self.assertIn('Would delete 1', out.getvalue())

    def test_nothing_to_delete_reports_zero(self):
        GovJobPosting.objects.filter(external_id='1').delete()
        out = StringIO()
        call_command('purge_stale_postings', stdout=out)

        self.assertEqual(GovJobPosting.objects.count(), 3)
        self.assertIn('Deleted 0', out.getvalue())
