from django.contrib.auth import get_user_model
from unittest import mock

from django.test import TestCase, override_settings

from govjobs.models import GovJobPosting
from govjobs.services import external_jd, listing_type

LIST_URL = '/govjobs/'


def make(external_id='1', source=GovJobPosting.SOURCE_GC_JOBS, **kwargs):
    defaults = {
        'title': f'Analyst {external_id}',
        'department_or_ministry': 'Treasury Board',
        'city': 'Ottawa',
        'region': 'Ontario',
        'salary_raw': '$81,970 to $95,295',
        'description': 'Do the work.',
        'source_url': f'https://example.gc.ca/p?poster={external_id}',
    }
    defaults.update(kwargs)
    return GovJobPosting.objects.create(source=source, external_id=external_id, **defaults)


class GovernmentJDViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='u', password='p')
        self.client.force_login(self.user)

    def test_list_renders_and_is_named_government_jds(self):
        make('1')
        response = self.client.get(LIST_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Government JDs')
        self.assertContains(response, 'Analyst 1')

    @override_settings(LOCAL_MODE=False)
    def test_list_requires_login(self):
        # LOCAL_MODE auto-authenticates anonymous requests, so the gate is only
        # observable with it off — which is how a deployed instance runs.
        self.client.logout()
        response = self.client.get(LIST_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    @override_settings(LOCAL_MODE=False)
    def test_import_requires_login(self):
        posting = make('1')
        self.client.logout()
        response = self.client.post(f'/govjobs/{posting.pk}/import/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response.url)

    def test_empty_state(self):
        response = self.client.get(LIST_URL)
        self.assertContains(response, 'No government postings yet')

    def test_filter_by_source(self):
        make('1', source=GovJobPosting.SOURCE_GC_JOBS, title='Federal Role')
        make('2', source=GovJobPosting.SOURCE_GOJOBS_ON, title='Ontario Role')

        federal = self.client.get(LIST_URL, {'source': 'gc_jobs'})
        self.assertContains(federal, 'Federal Role')
        self.assertNotContains(federal, 'Ontario Role')

        ontario = self.client.get(LIST_URL, {'source': 'gojobs_on'})
        self.assertContains(ontario, 'Ontario Role')
        self.assertNotContains(ontario, 'Federal Role')

    def test_an_unknown_source_filter_is_ignored_rather_than_erroring(self):
        make('1', title='Federal Role')
        response = self.client.get(LIST_URL, {'source': 'nonsense'})
        self.assertContains(response, 'Federal Role')

    def test_search_matches_title_and_organisation(self):
        make('1', title='Policy Advisor', department_or_ministry='Ministry of Health')
        make('2', title='Carpenter', department_or_ministry='Parks Canada')

        by_title = self.client.get(LIST_URL, {'q': 'policy'})
        self.assertContains(by_title, 'Policy Advisor')
        self.assertNotContains(by_title, 'Carpenter')

        by_org = self.client.get(LIST_URL, {'q': 'parks'})
        self.assertContains(by_org, 'Carpenter')

    def test_filter_by_import_status(self):
        make('1', title='Untouched', fed_to_quickresume=False)
        make('2', title='Already Imported', fed_to_quickresume=True)

        new = self.client.get(LIST_URL, {'status': 'new'})
        self.assertContains(new, 'Untouched')
        self.assertNotContains(new, 'Already Imported')

        imported = self.client.get(LIST_URL, {'status': 'imported'})
        self.assertContains(imported, 'Already Imported')
        self.assertNotContains(imported, 'Untouched')

    def test_pagination_splits_large_result_sets(self):
        for i in range(60):
            make(str(i))
        response = self.client.get(LIST_URL)
        self.assertEqual(len(response.context['postings']), 50)
        self.assertTrue(response.context['page_obj'].has_next)
        self.assertEqual(response.context['page_obj'].paginator.count, 60)

    def test_detail_page(self):
        posting = make('1', title='Senior Policy Advisor')
        response = self.client.get(f'/govjobs/{posting.pk}/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Senior Policy Advisor')
        self.assertContains(response, 'Do the work.')

    def test_detail_404_for_a_missing_posting(self):
        self.assertEqual(self.client.get('/govjobs/999999/').status_code, 404)


class ListingKindFilterTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='k', password='p')
        self.client.force_login(self.user)
        make('1', title='Real Vacancy')
        make('2', title='Standing Programme',
             listing_type=listing_type.ONGOING_RECRUITMENT)

    def test_the_kind_is_visible_without_opening_the_posting(self):
        response = self.client.get(LIST_URL)
        self.assertContains(response, 'Ongoing recruitment')

    def test_filtering_to_one_kind(self):
        response = self.client.get(LIST_URL, {'kind': listing_type.ONGOING_RECRUITMENT})
        self.assertContains(response, 'Standing Programme')
        self.assertNotContains(response, 'Real Vacancy')

    def test_an_unknown_kind_is_ignored_rather_than_erroring(self):
        response = self.client.get(LIST_URL, {'kind': 'nonsense'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Real Vacancy')
        self.assertContains(response, 'Standing Programme')


class ImportToJobDescriptionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='u', password='p')
        self.client.force_login(self.user)

    def test_import_creates_a_private_job_description_and_application(self):
        from resume.models import Application, JobDescription

        posting = make('1', title='Policy Advisor', department_or_ministry='Ministry of Health')
        response = self.client.post(f'/govjobs/{posting.pk}/import/')

        jd = JobDescription.objects.get()
        self.assertEqual(jd.owner, self.user)
        self.assertEqual(jd.title, 'Policy Advisor')
        self.assertEqual(jd.company, 'Ministry of Health')
        self.assertTrue(Application.objects.filter(job_description=jd).exists())
        self.assertEqual(response.status_code, 302)
        self.assertIn(f'jd={jd.pk}', response.url)

    def test_imported_body_carries_the_typed_columns_not_just_the_description(self):
        from resume.models import JobDescription

        posting = make('1', salary_raw='$81,970 to $95,295', language_requirement='English essential')
        self.client.post(f'/govjobs/{posting.pk}/import/')

        content = JobDescription.objects.get().content
        self.assertIn('Salary: $81,970 to $95,295', content)
        self.assertIn('Language requirement: English essential', content)
        self.assertIn('Do the work.', content)

    def test_import_marks_the_posting_as_fed(self):
        posting = make('1')
        self.client.post(f'/govjobs/{posting.pk}/import/')
        posting.refresh_from_db()
        self.assertTrue(posting.fed_to_quickresume)

    def test_the_posting_itself_is_not_consumed_by_importing(self):
        # The shared posting stays browsable; only a copy is taken.
        posting = make('1')
        self.client.post(f'/govjobs/{posting.pk}/import/')
        self.assertEqual(GovJobPosting.objects.count(), 1)

    def test_import_is_post_only(self):
        posting = make('1')
        self.assertEqual(self.client.get(f'/govjobs/{posting.pk}/import/').status_code, 405)

    def test_government_postings_stay_out_of_the_normal_jd_list(self):
        from resume.models import JobDescription

        make('1')
        self.assertEqual(JobDescription.objects.count(), 0)
        response = self.client.get('/job-descriptions/')
        self.assertContains(response, 'No job descriptions yet')


class ExternalDescriptionOnImportTests(TestCase):
    """The employer-hosted posting is fetched when the user pulls the JD in —
    one page, because a person asked for that posting."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='e', password='p')
        self.client.force_login(self.user)
        self.posting = make('1', title='Coat Check Attendant')
        GovJobPosting.objects.filter(pk=self.posting.pk).update(
            external_url='https://employer.example/job/1',
            description="This posting is hosted on the employing organisation's own site.",
        )
        self.posting.refresh_from_db()

    def _import(self, **patch):
        with mock.patch('govjobs.views.external_jd.fetch_description', **patch) as fetcher:
            response = self.client.post(f'/govjobs/{self.posting.pk}/import/')
        self.posting.refresh_from_db()
        return response, fetcher

    def test_the_posting_text_is_fetched_and_lands_in_the_job_description(self):
        from resume.models import JobDescription

        self._import(return_value='Manage the mineralogy collection. Five years experience.')
        self.assertIn('mineralogy collection', JobDescription.objects.get().content)

    def test_it_is_cached_on_the_posting_so_a_second_import_does_not_refetch(self):
        self._import(return_value='Manage the mineralogy collection.')
        self.assertEqual(self.posting.external_description, 'Manage the mineralogy collection.')

        _, fetcher = self._import(return_value='should not be called')
        fetcher.assert_not_called()

    def test_a_failed_fetch_still_produces_a_usable_job_description(self):
        from resume.models import JobDescription

        response, _ = self._import(side_effect=external_jd.ExternalFetchError('404'))
        self.assertEqual(response.status_code, 302)
        jd = JobDescription.objects.get()
        self.assertEqual(jd.title, 'Coat Check Attendant')
        self.assertIn('https://employer.example/job/1', jd.content)

    def test_robots_disallowed_is_reported_without_failing_the_import(self):
        from resume.models import JobDescription

        self._import(side_effect=external_jd.RobotsDisallowed('robots.txt says no'))
        self.assertEqual(JobDescription.objects.count(), 1)
        self.assertEqual(self.posting.external_description, '')

    def test_an_ordinary_posting_is_never_fetched(self):
        GovJobPosting.objects.filter(pk=self.posting.pk).update(external_url='')
        _, fetcher = self._import(return_value='nope')
        fetcher.assert_not_called()

    def test_a_scrape_cannot_overwrite_the_fetched_text(self):
        # The scraper writes `description` (the hand-off note); the fetched
        # posting lives in its own column precisely so a later run cannot
        # clobber it.
        from govjobs.services.ingest import RunStats, upsert

        self._import(return_value='Manage the mineralogy collection.')
        upsert(self.posting.source, {
            'external_id': self.posting.external_id,
            'title': self.posting.title,
            'description': "This posting is hosted on the employing organisation's own site.",
        }, RunStats(self.posting.source), known_ids=set())
        self.posting.refresh_from_db()
        self.assertEqual(self.posting.external_description, 'Manage the mineralogy collection.')


class ClosingDateTimezoneTests(TestCase):
    """The project renders in UTC (settings.TIME_ZONE = 'UTC'), but these
    boards state deadlines as 23:59 local. Rendered in UTC that becomes the
    NEXT day — which reads as a whole extra day to apply."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='u', password='p')
        self.client.force_login(self.user)

    def _posting_closing_at_2359_eastern(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return make('1', title='Deadline Job', apply_by=datetime(
            2026, 8, 30, 23, 59, tzinfo=ZoneInfo('America/Toronto'),
        ))

    def test_list_shows_the_eastern_date_not_the_utc_one(self):
        self._posting_closing_at_2359_eastern()
        response = self.client.get(LIST_URL)
        self.assertContains(response, 'Aug 30, 2026')
        self.assertNotContains(response, 'Aug 31, 2026')

    def test_detail_shows_the_eastern_date_not_the_utc_one(self):
        posting = self._posting_closing_at_2359_eastern()
        response = self.client.get(f'/govjobs/{posting.pk}/')
        self.assertContains(response, 'Aug 30, 2026')
        self.assertNotContains(response, 'Aug 31, 2026')

    def test_imported_jd_body_states_the_eastern_deadline(self):
        from resume.models import JobDescription

        posting = self._posting_closing_at_2359_eastern()
        self.client.post(f'/govjobs/{posting.pk}/import/')
        content = JobDescription.objects.get().content
        self.assertIn('Closing date: 2026-08-30 23:59', content)

    def test_pacific_deadline_keeps_source_calendar_day_everywhere(self):
        from govjobs.services.parsing import deadline_fields
        from resume.models import JobDescription
        posting = make('1', **deadline_fields('August 30, 2026 - 23:59, Pacific Time'))
        for url in (LIST_URL, f'/govjobs/{posting.pk}/'):
            response = self.client.get(url)
            self.assertContains(response, 'Aug 30, 2026')
            self.assertNotContains(response, 'Aug 31, 2026')
        self.client.post(f'/govjobs/{posting.pk}/import/')
        self.assertIn('Closing date: 2026-08-30 23:59 PDT', JobDescription.objects.get().content)

    def test_a_posting_with_no_deadline_renders_a_dash(self):
        posting = make('1', apply_by=None)
        self.assertEqual(self.client.get(f'/govjobs/{posting.pk}/').status_code, 200)
        self.assertEqual(self.client.get(LIST_URL).status_code, 200)
