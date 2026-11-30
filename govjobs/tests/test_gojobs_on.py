"""Parser tests for the Ontario Public Service board.

The fixtures here are synthetic, unlike the GC Jobs ones. gojobs.gov.on.ca sits
behind Radware Bot Manager and serves a CAPTCHA to non-browser clients, so no
live Preview.aspx response could be captured to test against without defeating
that protection. These fixtures encode the board's documented label set in the
three markup shapes the parser handles; treat them as a specification of the
parser's behaviour, not as proof the labels match production. Re-check
_FIELD_ALIASES against a real page once legitimate access exists.
"""
from decimal import Decimal

from django.test import SimpleTestCase

from govjobs.services import gojobs_on
from govjobs.services.gojobs_on import JobNotCurrent, parse_preview, to_posting_fields

DL_MARKUP = """
<html><body>
  <h1>Senior Policy Advisor</h1>
  <dl>
    <dt>Job ID</dt><dd>231045</dd>
    <dt>Organization</dt><dd>Ministry of Health</dd>
    <dt>Division</dt><dd>Digital Health Branch</dd>
    <dt>City</dt><dd>Toronto</dd>
    <dt>Region</dt><dd>Ontario</dd>
    <dt>Job Term</dt><dd>1 Permanent</dd>
    <dt>Salary</dt><dd>$1,376.86 - $1,687.87 Per Week</dd>
    <dt>Job Code</dt><dd>6A008 - Policy06</dd>
    <dt>Language of Position</dt><dd>English</dd>
    <dt>Posted on</dt><dd>2026-08-18</dd>
    <dt>Closing Date</dt><dd>2026-09-15</dd>
    <dt>Job Status</dt><dd>Application Screening</dd>
  </dl>
  <div class="job-description"><p>Lead policy work.</p><p>Advise the ministry.</p></div>
</body></html>
"""

TABLE_MARKUP = """
<html><body>
  <h1>Records Clerk</h1>
  <table>
    <tr><th>Job ID</th><td>231046</td></tr>
    <tr><th>Organization</th><td>Ministry of Transportation</td></tr>
    <tr><th>City</th><td>Ottawa</td></tr>
    <tr><th>Salary</th><td>$28.50 per hour</td></tr>
  </table>
</body></html>
"""

INLINE_MARKUP = """
<html><body>
  <h1>Field Inspector</h1>
  <p><strong>Job ID:</strong> 231047</p>
  <p><strong>Organization:</strong> Ministry of Labour</p>
  <p><strong>Location:</strong> Thunder Bay (Ontario)</p>
  <p><strong>Salary:</strong> $65,000 to $78,000</p>
</body></html>
"""

NOT_CURRENT_MARKUP = "<html><body><p>We're sorry but this job is not current.</p></body></html>"


class ParsePreviewTests(SimpleTestCase):
    def test_definition_list_markup(self):
        parsed = parse_preview(DL_MARKUP, 231045)
        self.assertEqual(parsed['title'], 'Senior Policy Advisor')
        self.assertEqual(parsed['department_or_ministry'], 'Ministry of Health')
        self.assertEqual(parsed['division'], 'Digital Health Branch')
        self.assertEqual(parsed['city'], 'Toronto')
        self.assertEqual(parsed['job_term'], '1 Permanent')
        self.assertEqual(parsed['status'], 'Application Screening')

    def test_table_markup(self):
        parsed = parse_preview(TABLE_MARKUP, 231046)
        self.assertEqual(parsed['department_or_ministry'], 'Ministry of Transportation')
        self.assertEqual(parsed['city'], 'Ottawa')

    def test_inline_strong_label_markup(self):
        parsed = parse_preview(INLINE_MARKUP, 231047)
        self.assertEqual(parsed['department_or_ministry'], 'Ministry of Labour')
        self.assertEqual(parsed['location_raw'], 'Thunder Bay (Ontario)')

    def test_expired_posting_raises_rather_than_producing_an_empty_row(self):
        with self.assertRaises(JobNotCurrent):
            parse_preview(NOT_CURRENT_MARKUP, 999999)

    def test_external_id_comes_from_the_requested_job_id(self):
        # The walk knows which ID it asked for; the page's own label is not
        # allowed to overwrite that with something inconsistent.
        parsed = parse_preview(DL_MARKUP, 231045)
        self.assertEqual(parsed['external_id'], '231045')
        self.assertEqual(parsed['source_url'], 'https://www.gojobs.gov.on.ca/Preview.aspx?JobID=231045')


class ToPostingFieldsTests(SimpleTestCase):
    def test_typed_columns(self):
        fields = to_posting_fields(parse_preview(DL_MARKUP, 231045))
        self.assertEqual(fields['salary_min'], Decimal('1376.86'))
        self.assertEqual(fields['salary_max'], Decimal('1687.87'))
        self.assertEqual(fields['apply_by'].date().isoformat(), '2026-09-15')
        self.assertEqual(str(fields['posted_on']), '2026-08-18')
        self.assertEqual(fields['category'], '6A008 - Policy06')

    def test_location_falls_back_to_the_combined_field(self):
        fields = to_posting_fields(parse_preview(INLINE_MARKUP, 231047))
        self.assertEqual(fields['city'], 'Thunder Bay')
        self.assertEqual(fields['region'], 'Ontario')

    def test_explicit_city_and_region_are_preferred(self):
        fields = to_posting_fields(parse_preview(DL_MARKUP, 231045))
        self.assertEqual((fields['city'], fields['region']), ('Toronto', 'Ontario'))


class ScrapeRangeTests(SimpleTestCase):
    """The ID walk's stopping rule, exercised without touching the network."""


    def test_walk_stops_after_consecutive_misses(self):
        attempted = []

        def fake_fetch(session, job_id):
            attempted.append(job_id)
            return NOT_CURRENT_MARKUP

        original_fetch, original_sleep = gojobs_on.fetch_preview, gojobs_on.polite_sleep
        gojobs_on.fetch_preview, gojobs_on.polite_sleep = fake_fetch, lambda *a, **k: None
        try:
            results = list(gojobs_on.scrape_range(None, 1000, 500, stop_after_misses=5))
        finally:
            gojobs_on.fetch_preview, gojobs_on.polite_sleep = original_fetch, original_sleep

        self.assertEqual(results, [])
        self.assertEqual(len(attempted), 5)

    def test_a_hit_resets_the_miss_counter(self):
        def fake_fetch(session, job_id):
            return DL_MARKUP if job_id in (1002, 1005) else NOT_CURRENT_MARKUP

        original_fetch, original_sleep = gojobs_on.fetch_preview, gojobs_on.polite_sleep
        gojobs_on.fetch_preview, gojobs_on.polite_sleep = fake_fetch, lambda *a, **k: None
        try:
            results = list(gojobs_on.scrape_range(None, 1000, 50, stop_after_misses=3))
        finally:
            gojobs_on.fetch_preview, gojobs_on.polite_sleep = original_fetch, original_sleep

        self.assertEqual([job_id for job_id, _ in results], [1002, 1005])
