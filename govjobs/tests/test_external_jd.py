"""Tests for the on-demand fetch of employer-hosted postings.

No network: the session is replaced throughout. The extraction tests use
hand-built pages because the point being tested is the heuristic, not any one
employer's markup.
"""
from unittest import mock

from django.test import SimpleTestCase

from govjobs.services import external_jd
from govjobs.services.external_jd import (
    ExternalFetchError, RobotsDisallowed, extract_description, fetch_description,
)

POSTING = """
<html><body>
  <nav><a href="/a">Home</a><a href="/b">Jobs</a><a href="/c">Profile</a></nav>
  <div id="content">
    <h1>Assistant Collection Manager</h1>
    <p>You will manage the mineralogy collection, including accessioning specimens
       and supervising the work of technicians across two sites.</p>
    <p>You have a graduate degree in earth sciences and at least five years of
       experience in collections management at a recognised institution.</p>
    <p>Bilingual (English and French) is essential for this position, and a
       security clearance at the reliability level will be required.</p>
  </div>
  <footer><a href="/x">Privacy</a></footer>
</body></html>
"""

# What a JS-rendered ATS serves a client that does not run scripts: a complete
# page of chrome and no posting at all.
CHROME_ONLY = """
<html><body>
  <div class="shell">
    <div>Skip to main content</div><div>Language</div><div>English</div>
    <div>Français</div><div>Access my profile</div><div>Jobs available now</div>
    <div>Social media</div><div>Terms and conditions</div><div>Privacy</div>
  </div>
</body></html>
"""


class Response:
    def __init__(self, text='', status_code=200, url='https://employer.example/job/1'):
        self.text = text
        self.status_code = status_code
        self.url = url
        self.history = []


class ExtractDescriptionTests(SimpleTestCase):
    def test_the_posting_body_is_recovered(self):
        text = extract_description(POSTING)
        self.assertIn('mineralogy collection', text)
        self.assertIn('graduate degree in earth sciences', text)
        self.assertIn('security clearance', text)

    def test_navigation_and_footer_are_left_out(self):
        text = extract_description(POSTING)
        for chrome in ('Home', 'Jobs', 'Profile', 'Privacy'):
            self.assertNotIn(chrome, text)

    def test_a_page_of_chrome_is_not_mistaken_for_a_posting(self):
        # Long enough to pass a length test, which is why length alone is not
        # the check.
        self.assertEqual(extract_description(CHROME_ONLY), '')

    def test_empty_input_is_not_an_error(self):
        self.assertEqual(extract_description(''), '')

    def test_output_is_capped(self):
        huge = '<html><body><div>' + ('word ' * 200 + 'A sentence long enough to count as prose in this page. ') * 400 + '</div></body></html>'
        self.assertLessEqual(len(extract_description(huge)), external_jd.MAX_DESCRIPTION_CHARS)


class FetchDescriptionTests(SimpleTestCase):
    def setUp(self):
        external_jd._robots_cache.clear()

    def _session(self, response, robots=''):
        session = mock.Mock()
        session.get.side_effect = lambda url, **kw: (
            Response(robots, 200 if robots else 404) if url.endswith('/robots.txt') else response
        )
        return session

    def test_a_posting_is_returned(self):
        session = self._session(Response(POSTING))
        self.assertIn('mineralogy collection',
                      fetch_description('https://employer.example/job/1', session))

    def test_no_url_is_refused_before_any_request(self):
        with self.assertRaises(ExternalFetchError):
            fetch_description('', self._session(Response(POSTING)))

    def test_robots_disallow_is_honoured(self):
        session = self._session(Response(POSTING), robots='User-agent: *\nDisallow: /job/')
        with self.assertRaises(RobotsDisallowed):
            fetch_description('https://employer.example/job/1', session)

    def test_a_missing_robots_txt_means_no_restriction(self):
        session = self._session(Response(POSTING))
        self.assertTrue(fetch_description('https://employer.example/job/1', session))

    def test_robots_is_fetched_once_per_host(self):
        session = self._session(Response(POSTING), robots='User-agent: *\nAllow: /')
        fetch_description('https://employer.example/job/1', session)
        fetch_description('https://employer.example/job/2', session)
        robots_calls = [c for c in session.get.call_args_list if c.args[0].endswith('/robots.txt')]
        self.assertEqual(len(robots_calls), 1)

    def test_an_expired_link_reports_rather_than_raising_something_odd(self):
        # The ordinary outcome for a Njoyn URL whose session token has lapsed.
        session = self._session(Response('', status_code=404))
        with self.assertRaises(ExternalFetchError):
            fetch_description('https://employer.example/job/1', session)

    def test_a_bot_challenge_is_reported_not_worked_around(self):
        challenge = Response('Radware Captcha ... why did this happen')
        with self.assertRaises(external_jd.BackOff):
            fetch_description('https://employer.example/job/1', self._session(challenge))

    def test_rate_limiting_and_unavailability_ask_a_bulk_caller_to_back_off(self):
        for status in (429, 503):
            with self.subTest(status=status), self.assertRaises(external_jd.BackOff):
                fetch_description('https://employer.example/job/1', self._session(Response('', status_code=status)))

    def test_a_page_with_no_posting_on_it_is_an_error_not_an_empty_string(self):
        # The caller keeps the hand-off note it already had.
        session = self._session(Response(CHROME_ONLY))
        with self.assertRaises(ExternalFetchError):
            fetch_description('https://employer.example/job/1', session)
