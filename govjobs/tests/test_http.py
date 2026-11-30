from django.test import SimpleTestCase

from govjobs.services.http import BotChallengeBlocked, check_not_challenged


class _Response:
    def __init__(self, url, text='<html><body>ok</body></html>', history=()):
        self.url = url
        self.text = text
        self.history = list(history)


class ChallengeDetectionTests(SimpleTestCase):
    """A bot-detection interstitial answers 200, so it has to be spotted by
    shape rather than status — otherwise the parser reads the challenge page as
    if it were a job posting and writes nonsense."""

    def test_clean_response_passes(self):
        check_not_challenged(_Response('https://www.gojobs.gov.on.ca/Preview.aspx?JobID=1'))

    def test_redirect_to_challenge_host_is_caught(self):
        response = _Response(
            'https://validate.perfdrive.com/?ssa=abc',
            history=[_Response('https://www.gojobs.gov.on.ca/Preview.aspx?JobID=1')],
        )
        with self.assertRaises(BotChallengeBlocked):
            check_not_challenged(response)

    def test_challenge_host_anywhere_in_the_redirect_chain_is_caught(self):
        response = _Response(
            'https://www.gojobs.gov.on.ca/Preview.aspx',
            history=[_Response('https://validate.perfdrive.com/?ssa=abc')],
        )
        with self.assertRaises(BotChallengeBlocked):
            check_not_challenged(response)

    def test_challenge_body_served_under_the_original_url_is_caught(self):
        response = _Response(
            'https://www.gojobs.gov.on.ca/Preview.aspx',
            text='<html><title>Radware Captcha Page</title></html>',
        )
        with self.assertRaises(BotChallengeBlocked):
            check_not_challenged(response)

    def test_a_lookalike_hostname_is_not_treated_as_the_challenge_host(self):
        check_not_challenged(_Response('https://notvalidate.perfdrive.com.example.org/'))
