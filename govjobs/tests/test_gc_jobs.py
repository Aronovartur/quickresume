"""Parser tests for GC Jobs, run against HTML captured from the live site.

The fixtures in tests/fixtures are real responses (a results fragment trimmed
to four rows, and one full detail page), so these tests fail if the site's
markup moves under us.
"""
from decimal import Decimal
from pathlib import Path

from django.test import SimpleTestCase

from govjobs.services import gc_jobs, listing_type

FIXTURES = Path(__file__).parent / 'fixtures'


def _fixture(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


class ParseListingTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.html = _fixture('gc_results_page1.html')
        cls.rows = gc_jobs.parse_listing(cls.html)

    def test_finds_every_result_row(self):
        self.assertEqual(len(self.rows), 4)

    def test_skips_the_tab_link_which_also_matches_searchresult(self):
        # <li class="searchResultTabSelected"> contains "searchResult" too, but
        # links to page2440 rather than a posting.
        self.assertTrue(all(r['external_id'].isdigit() for r in self.rows))

    def test_external_id_and_url(self):
        row = self.rows[0]
        self.assertEqual(row['external_id'], '2453304')
        self.assertTrue(row['source_url'].endswith('page1800?poster=2453304'))

    def test_title(self):
        self.assertEqual(self.rows[0]['title'], 'Audit Professional – IT Audit')

    def test_wrapped_organisation_does_not_swallow_the_location(self):
        # This row's organisation wraps onto a second line ("- Audit Services"),
        # which a positional parser would read as the location.
        row = self.rows[0]
        self.assertEqual(row['department_or_ministry'], 'Office of the Auditor General of Canada')
        self.assertEqual(row['division'], 'Audit Services')
        self.assertEqual(row['location_raw'], 'Ottawa (Ontario), Montréal Island (Québec)')

    def test_single_line_organisation(self):
        row = self.rows[1]
        self.assertEqual(row['department_or_ministry'], 'Canadian Forces Non-Public Funds')
        self.assertEqual(row['division'], '')
        self.assertEqual(row['location_raw'], 'Esquimalt (British Columbia)')

    def test_language_and_salary(self):
        self.assertEqual(self.rows[1]['language_requirement'], 'Bilingual - non-imperative')
        self.assertEqual(self.rows[1]['salary_raw'], '$19.92 to $19.93 per hour')

    def test_closing_date(self):
        self.assertEqual(self.rows[0]['apply_by'].date().isoformat(), '2026-08-30')

    def test_total_pages_and_public_count(self):
        self.assertEqual(gc_jobs.parse_total_pages(self.html), 20)
        self.assertEqual(gc_jobs.parse_public_count(self.html), 399)

    def test_page_count_is_bounded(self):
        self.assertEqual(gc_jobs.parse_total_pages('no pager here'), 1)


class StudentProgrammeRowTests(SimpleTestCase):
    """Rows that link to the student recruitment site instead of page1800.

    Four of these ride in the public result set. Requiring a page1800 link
    dropped every one of them, and nothing in the run summary said so — the
    fixture is the real markup, captured from page 20 alongside the tab header
    that must still be skipped.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rows = gc_jobs.parse_listing(_fixture('gc_results_student_row.html'))

    def test_the_row_is_captured_and_the_tab_header_is_not(self):
        self.assertEqual(len(self.rows), 1)

    def test_the_id_is_namespaced_away_from_page1800_ids(self):
        # poster=1 on the student site is not poster=1 on the job site, and
        # both would otherwise land on the same (source, external_id).
        self.assertEqual(self.rows[0]['external_id'], 'fswep-1')

    def test_the_url_points_at_the_student_site_not_a_detail_page(self):
        url = self.rows[0]['source_url']
        self.assertIn('/srs-sre/', url)
        self.assertNotIn('page1800', url)

    def test_the_row_is_marked_as_having_no_detail_page_to_fetch(self):
        # Building a page1800 URL out of this id would fetch someone else's
        # posting, so the scraper has to know not to try.
        self.assertFalse(self.rows[0]['has_detail'])

    def test_the_listing_fields_still_parse(self):
        row = self.rows[0]
        self.assertEqual(row['title'], 'ONGOING STUDENT RECRUITMENT')
        self.assertEqual(row['department_or_ministry'], 'All organizations')
        self.assertEqual(row['closing_raw'], 'Closing date: N/A')
        self.assertIsNone(row['apply_by'])

    def test_it_is_classified_as_ongoing_recruitment_not_a_vacancy(self):
        fields = gc_jobs.to_posting_fields(self.rows[0])
        self.assertEqual(fields['listing_type'], listing_type.ONGOING_RECRUITMENT)


class ParseDetailTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.detail = gc_jobs.parse_detail(_fixture('gc_detail_2453304.html'), '2453304')

    def test_title_and_organisation(self):
        self.assertEqual(self.detail['title'], 'Audit Professional – IT Audit')
        self.assertEqual(self.detail['department_or_ministry'], 'Office of the Auditor General of Canada')
        self.assertEqual(self.detail['division'], 'Audit Services')

    def test_labelled_fields(self):
        self.assertEqual(self.detail['reference_number'], 'AUD26J-176819-000025')
        self.assertEqual(self.detail['selection_process_number'], '2026-AUD-G-OTT-EA-211')
        self.assertEqual(self.detail['category'], 'AP-01')
        self.assertEqual(self.detail['salary_raw'], '$81,970 to $95,295')

    def test_multi_line_location_is_flattened(self):
        self.assertEqual(self.detail['location_raw'], 'Ottawa (Ontario), Montréal Island (Québec)')

    def test_closing_date_uses_the_stated_timezone(self):
        self.assertIn('Vancouver', str(self.detail['apply_by'].tzinfo))

    def test_description_carries_the_posting_body(self):
        description = self.detail['description']
        self.assertIn('Duties', description)
        self.assertIn('Work environment', description)
        self.assertIn('IT audit', description)

    def test_the_qualifications_half_of_the_page_is_captured(self):
        # These sections carry no <b> labels, so the label-driven parse skipped
        # every one of them — which was most of what a resume is tailored
        # against, on a page already being fetched.
        description = self.detail['description']
        for heading in ('Essential qualifications', 'Asset qualifications',
                        'Language requirements', 'Conditions of employment',
                        'Operational requirements'):
            self.assertIn(heading, description)

    def test_the_actual_requirements_are_in_the_text(self):
        description = self.detail['description']
        for requirement in ('Graduate degree', 'CISA', 'CISSP', 'PeopleSoft',
                            'Bilingual - Imperative (BBB/BBB)',
                            'Reliability Status security clearance'):
            self.assertIn(requirement, description)

    def test_a_label_is_not_glued_onto_its_body(self):
        # text_content() alone yields "DutiesAs an Audit Professional", which a
        # tokenizer reads as one word and no resume can ever match.
        self.assertNotIn('DutiesAs', self.detail['description'])
        self.assertIn('Duties\n', self.detail['description'])

    def test_employer_policy_sections_are_not_stored(self):
        # Identical on every posting; they describe the employer, not the job.
        description = self.detail['description']
        self.assertNotIn('Equity, diversity and inclusion', description)
        self.assertNotIn('Our commitment', description)


class ToPostingFieldsTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.row = gc_jobs.parse_listing(_fixture('gc_results_page1.html'))[0]
        cls.detail = gc_jobs.parse_detail(_fixture('gc_detail_2453304.html'), '2453304')

    def test_merged_row_is_complete(self):
        fields = gc_jobs.to_posting_fields(self.row, self.detail)
        self.assertEqual(fields['city'], 'Ottawa')
        self.assertEqual(fields['region'], 'Ontario')
        self.assertEqual(fields['salary_min'], Decimal('81970'))
        self.assertEqual(fields['salary_max'], Decimal('95295'))
        self.assertEqual(fields['category'], 'AP-01')
        # Comes from the listing; the detail page states it in prose instead.
        self.assertEqual(fields['language_requirement'], 'Bilingual - imperative')

    def test_detail_wins_over_listing(self):
        row = dict(self.row, salary_raw='$1 to $2')
        fields = gc_jobs.to_posting_fields(row, self.detail)
        self.assertEqual(fields['salary_raw'], '$81,970 to $95,295')

    def test_listing_alone_still_produces_a_usable_row(self):
        fields = gc_jobs.to_posting_fields(self.row, None)
        self.assertEqual(fields['title'], 'Audit Professional – IT Audit')
        self.assertEqual(fields['city'], 'Ottawa')
        self.assertEqual(fields['salary_max'], Decimal('95295'))

    def test_identifiers_lead_the_description(self):
        fields = gc_jobs.to_posting_fields(self.row, self.detail)
        self.assertTrue(fields['description'].startswith('Reference number: AUD26J-176819-000025'))

    def test_status_is_left_blank_rather_than_repurposed(self):
        self.assertEqual(gc_jobs.to_posting_fields(self.row, self.detail)['status'], '')

    def test_values_fit_their_columns(self):
        row = dict(self.row, title='x' * 900, language_requirement='y' * 400)
        fields = gc_jobs.to_posting_fields(row, None)
        self.assertEqual(len(fields['title']), 500)
        self.assertEqual(len(fields['language_requirement']), 100)


class ExternallyHostedTests(SimpleTestCase):
    """Some employers advertise via GC Jobs but host the posting themselves;
    page1800 then serves a hand-off notice instead of the job."""

    INTERSTITIAL = (
        '<html><body><h1>You will leave the GC Jobs Web site</h1>'
        '<p>The job opportunity you have selected requires the Public Service '
        'Commission (PSC) to transfer you to the hiring organization\'s Web site.</p>'
        '</body></html>'
    )

    def test_interstitial_is_recognised_rather_than_parsed_as_a_job(self):
        with self.assertRaises(gc_jobs.ExternallyHostedPosting):
            gc_jobs.parse_detail(self.INTERSTITIAL, '2453683')

    def test_french_interstitial_is_recognised(self):
        html = '<html><body><h1>Vous quitterez le site Web des Emplois GC</h1></body></html>'
        with self.assertRaises(gc_jobs.ExternallyHostedPosting):
            gc_jobs.parse_detail(html, '2453683')

    def test_a_real_detail_page_is_not_mistaken_for_the_interstitial(self):
        detail = gc_jobs.parse_detail(_fixture('gc_detail_2453304.html'), '2453304')
        self.assertEqual(detail['title'], 'Audit Professional – IT Audit')


class SessionRecoveryTests(SimpleTestCase):
    """PSRS sessions expire after 60 minutes idle, which a long run can cross.
    The client re-handshakes once — and only once, so a persistently broken
    session surfaces as an error instead of looping."""

    LOST = '<html><body><h2>Lost Connection</h2></body></html>'
    GOOD = '<html><body><li class="searchResult"><div><strong>' \
           '<a href="/psrs-srfp/applicant/page1800?poster=99">Analyst</a></strong></div></li></body></html>'

    def _client_with(self, responses):
        """responses: a list consumed one per fetch() call."""
        calls = []

        class _Resp:
            def __init__(self, text):
                self.text = text

        def fake_fetch(session, url, params=None, referer=None, **kwargs):
            calls.append((url, dict(params or {})))
            return _Resp(responses.pop(0))

        client = gc_jobs.GCJobsClient(session=object())
        return client, fake_fetch, calls

    def _patched(self, fake_fetch, fn):
        original_fetch, original_sleep = gc_jobs.fetch, gc_jobs.polite_sleep
        gc_jobs.fetch, gc_jobs.polite_sleep = fake_fetch, lambda *a, **k: None
        try:
            return fn()
        finally:
            gc_jobs.fetch, gc_jobs.polite_sleep = original_fetch, original_sleep

    def test_expired_session_is_re_established_once_and_succeeds(self):
        # page fetch -> lost; then prime, handshake, and the retried page fetch.
        # establish (2), the stale page fetch (1), re-establish (2), the retry (1)
        client, fake_fetch, calls = self._client_with(
            [self.GOOD, self.GOOD, self.LOST, self.GOOD, self.GOOD, self.GOOD]
        )
        self._patched(fake_fetch, client.establish)
        html = self._patched(fake_fetch, lambda: client.fragment(3))
        self.assertIn('poster=99', html)

    def test_a_persistently_lost_session_raises_instead_of_recursing(self):
        client, fake_fetch, _ = self._client_with([self.GOOD, self.GOOD] + [self.LOST] * 20)
        self._patched(fake_fetch, client.establish)
        with self.assertRaises(gc_jobs.GCJobsError):
            self._patched(fake_fetch, lambda: client.fragment(2))

    def test_handshake_sends_the_flag_that_establishes_the_session(self):
        client, fake_fetch, calls = self._client_with([self.GOOD, self.GOOD])
        self._patched(fake_fetch, client.establish)
        self.assertEqual(calls[1][1].get('isInitialNetworkCheck'), 1)

    def test_pagination_puts_requestedpage_on_the_fragment_request(self):
        client, fake_fetch, calls = self._client_with([self.GOOD, self.GOOD, self.GOOD])
        self._patched(fake_fetch, client.establish)
        self._patched(fake_fetch, lambda: client.fragment(4))
        self.assertEqual(calls[-1][1].get('requestedPage'), 4)
        self.assertEqual(calls[-1][1].get('fromPage'), 3)
        self.assertEqual(calls[-1][1].get('isSecondPartOfPage'), 1)


class AdvisoryNoteTests(SimpleTestCase):
    def test_a_note_after_the_organisation_is_not_read_as_part_of_it(self):
        html = '''<li class="searchResult"><div><strong>
          <a href="/psrs-srfp/applicant/page1800?poster=1">Administrative Support</a></strong></div>
          <div class="tableCell">Closing date: 2026-08-31<br>Royal Canadian Mounted Police<br>
          *Applicants are encouraged to apply ONLY if they can relocate.<br>Regina (Saskatchewan)</div>
          <div class="tableCell">English essential<br>$57,217 to $61,761</div></li>'''
        row = gc_jobs.parse_listing(html)[0]
        self.assertEqual(row['department_or_ministry'], 'Royal Canadian Mounted Police')
        self.assertEqual(row['location_raw'], 'Regina (Saskatchewan)')
