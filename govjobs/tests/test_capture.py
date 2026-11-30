import json

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from govjobs.models import GovJobPosting
from govjobs.services.capture import CaptureError, normalise

URL = '/govjobs/api/capture/'


def posting(**overrides):
    base = {
        'external_id': '231045',
        'title': 'Senior Policy Advisor',
        'organization': 'Ministry of Health',
        'division': 'Digital Health Branch',
        'city': 'Toronto',
        'region': 'Ontario',
        'job_term': '1 Permanent',
        'salary': '$1,376.86 - $1,687.87 Per Week',
        'category': '6A008',
        'language': 'English',
        'closing_date': '2026-09-15',
        'posted_on': '2026-08-18',
        'status': 'Application Screening',
        'description': 'Lead policy work.',
        'source_url': 'https://www.gojobs.gov.on.ca/Preview.aspx?JobID=231045',
    }
    base.update(overrides)
    return base


class NormaliseTests(TestCase):
    def test_maps_browser_keys_onto_model_fields(self):
        fields = normalise(posting())
        self.assertEqual(fields['department_or_ministry'], 'Ministry of Health')
        self.assertEqual(fields['language_requirement'], 'English')
        self.assertEqual(str(fields['salary_min']), '1376.86')
        self.assertEqual(fields['apply_by'].date().isoformat(), '2026-09-15')
        self.assertEqual(str(fields['posted_on']), '2026-08-18')
        self.assertEqual(fields['deadline_metadata']['raw_text'], '2026-09-15')

    def test_location_is_split_when_city_is_absent(self):
        fields = normalise(posting(city='', region='', location='Thunder Bay (Ontario)'))
        self.assertEqual((fields['city'], fields['region']), ('Thunder Bay', 'Ontario'))

    def test_source_url_is_derived_when_missing(self):
        fields = normalise(posting(source_url=''))
        self.assertTrue(fields['source_url'].endswith('Preview.aspx?JobID=231045'))

    def test_external_id_is_required(self):
        with self.assertRaises(CaptureError):
            normalise(posting(external_id=''))

    def test_external_id_must_be_numeric(self):
        # Guards the ID walk's Max(Cast(...)) resume logic, which assumes
        # every gojobs_on external_id parses as an integer.
        with self.assertRaises(CaptureError):
            normalise(posting(external_id='../../etc/passwd'))

    def test_title_is_required(self):
        with self.assertRaises(CaptureError):
            normalise(posting(title='   '))

    def test_unknown_keys_are_ignored(self):
        fields = normalise(posting(fed_to_quickresume=True, id=99, source='evil'))
        self.assertNotIn('fed_to_quickresume', fields)
        self.assertNotIn('id', fields)

    def test_unsupported_source_is_refused(self):
        with self.assertRaises(CaptureError):
            normalise(posting(), source='gc_jobs')

    def test_oversized_values_are_clipped(self):
        fields = normalise(posting(title='x' * 900, language='y' * 300))
        self.assertEqual(len(fields['title']), 500)
        self.assertEqual(len(fields['language_requirement']), 100)


@override_settings(LOCAL_MODE=True)
class CaptureEndpointTests(TestCase):
    def setUp(self):
        self.client = Client()

    def post(self, body):
        return self.client.post(URL, data=json.dumps(body), content_type='application/json')

    def test_captures_a_batch(self):
        response = self.post({'source': 'gojobs_on', 'postings': [posting(), posting(external_id='231046')]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['created'], 2)
        self.assertEqual(GovJobPosting.objects.count(), 2)

    def test_captures_a_single_posting_object(self):
        self.assertEqual(self.post(posting()).json()['created'], 1)

    def test_recapture_updates_instead_of_duplicating(self):
        self.post(posting())
        response = self.post(posting(title='Renamed'))
        self.assertEqual(response.json(), dict(response.json(), created=0, updated=1))
        self.assertEqual(GovJobPosting.objects.get().title, 'Renamed')

    def test_rows_land_with_the_right_source_and_are_queued_for_quickresume(self):
        self.post(posting())
        row = GovJobPosting.objects.get()
        self.assertEqual(row.source, GovJobPosting.SOURCE_GOJOBS_ON)
        self.assertFalse(row.fed_to_quickresume)

    def test_one_bad_posting_does_not_lose_the_good_ones(self):
        response = self.post({'postings': [posting(), posting(external_id='', title='Broken')]})
        body = response.json()
        self.assertEqual((body['created'], body['failed']), (1, 1))
        self.assertTrue(body['rejected'])

    def test_rejects_invalid_json(self):
        response = self.client.post(URL, data='{nope', content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_rejects_an_empty_batch(self):
        self.assertEqual(self.post({'postings': []}).status_code, 400)

    def test_rejects_an_oversized_batch(self):
        response = self.post({'postings': [posting(external_id=str(i)) for i in range(201)]})
        self.assertEqual(response.status_code, 400)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(URL).status_code, 405)


@override_settings(LOCAL_MODE=False)
class CaptureAuthTests(TestCase):
    def test_unauthenticated_request_is_refused(self):
        response = self.client.post(
            URL, data=json.dumps(posting()), content_type='application/json',
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(GovJobPosting.objects.count(), 0)

    def test_a_valid_push_token_authenticates(self):
        from django.contrib.auth import get_user_model
        from resume.models import JDPushToken

        user = get_user_model().objects.create_user(username='u', password='p')
        JDPushToken.objects.create(user=user, token='secret-token')

        response = self.client.post(
            URL, data=json.dumps(posting()), content_type='application/json',
            headers={'x-api-key': 'secret-token'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(GovJobPosting.objects.count(), 1)

    def test_a_wrong_token_is_refused(self):
        response = self.client.post(
            URL, data=json.dumps(posting()), content_type='application/json',
            headers={'x-api-key': 'nope'},
        )
        self.assertEqual(response.status_code, 401)


@override_settings(LOCAL_MODE=False)
class CaptureRateLimitTests(TestCase):
    # django-ratelimit's counters live in the process cache, not the DB —
    # clear it so counts from other tests in this process don't leak in.
    def setUp(self):
        cache.clear()

    def test_capture_is_rate_limited_per_ip(self):
        for _ in range(30):
            self.client.post(
                URL, data=json.dumps(posting()), content_type='application/json',
                headers={'x-api-key': 'nope'},
            )
        response = self.client.post(
            URL, data=json.dumps(posting()), content_type='application/json',
            headers={'x-api-key': 'nope'},
        )
        self.assertEqual(response.status_code, 403)
