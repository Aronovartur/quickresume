"""Tests for the Govt Fit Scoring Model: the setting, the cached read, and the Assess entry points."""
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from govjobs.models import GovJobPosting, PostingAssessment
from govjobs.services import assessment, fit
from resume.models import APIUsage, AppSettings, MasterResume

User = get_user_model()
GC = GovJobPosting.SOURCE_GC_JOBS
MODEL = 'google/gemini-2.5-flash-lite'

DATA_JD = (
    'Essential qualifications: experience with Python, SQL and Tableau dashboards. '
    'You must have experience with data analysis, data modelling and reporting.'
)
UNRELATED_JD = 'Essential qualifications: a commercial driver licence and forklift certification.'
RESUME = 'Data analyst. Built Tableau dashboards in Python and SQL for reporting and data analysis.'
REPLY = 'FIT LEVEL: Moderate\nCRITICAL GAP: No evidence of people management.'


def make(external_id, title='Analyst', description=DATA_JD, **extra):
    return GovJobPosting.objects.create(
        source=GC, external_id=external_id, title=title, department_or_ministry='Dept',
        source_url='https://example.gc.ca/', description=description, **extra)


class FakeService:
    def __init__(self, reply=REPLY, fail=None):
        self.reply, self.fail, self.calls = reply, fail, []

    def assess_fit_level(self, resume, posting, model, **kwargs):
        self.calls.append((resume, posting, model))
        if self.fail:
            raise self.fail
        return {'content': self.reply, 'prompt_tokens': 3000, 'completion_tokens': 40, 'cost_usd': Decimal('0.0004')}


class AssessmentTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('assess-owner')
        self.master = MasterResume.objects.create(owner=self.user, name='Main', content=RESUME, is_default=True)
        AppSettings.set(assessment.SETTING_KEY, MODEL, user=self.user)


class AssessTests(AssessmentTestCase):
    def test_a_read_is_stored_and_the_spend_recorded(self):
        posting, service = make('1'), FakeService()
        result = assessment.assess(self.user, self.master, posting, service=service)
        self.assertEqual((result.fit_level, result.critical_gap, result.model_used),
                         ('moderate', 'No evidence of people management.', MODEL))
        self.assertEqual(service.calls[0][2], MODEL)
        usage = APIUsage.objects.get()
        self.assertEqual((usage.purpose, usage.model, usage.owner), ('govt_fit_scoring', MODEL, self.user))

    def test_no_model_means_no_call_and_no_fallback(self):
        AppSettings.set('utility_model', 'some/utility-model', user=self.user)
        AppSettings.set(assessment.SETTING_KEY, '  ', user=self.user)
        service = FakeService()
        with self.assertRaises(assessment.NotConfigured):
            assessment.assess(self.user, self.master, make('1'), service=service)
        self.assertEqual(service.calls, [])

    def test_a_posting_without_text_is_refused_before_any_call(self):
        posting = make('1', description='Note.', external_url='https://x.example/job')
        service = FakeService()
        with self.assertRaises(assessment.AssessmentError):
            assessment.assess(self.user, self.master, posting, service=service)
        self.assertEqual(service.calls, [])

    def test_an_unusable_reply_stores_nothing_but_the_spend_is_still_recorded(self):
        with self.assertRaises(assessment.AssessmentError):
            assessment.assess(self.user, self.master, make('1'), service=FakeService(reply='I think it is fine'))
        self.assertEqual(PostingAssessment.objects.count(), 0)
        self.assertEqual(APIUsage.objects.count(), 1)

    def test_an_already_imported_posting_is_not_read(self):
        posting, service = make('1', fed_to_quickresume=True), FakeService()
        with self.assertRaisesMessage(assessment.AssessmentError, 'already imported'):
            assessment.assess(self.user, self.master, posting, service=service)
        self.assertEqual(service.calls, [])


class OnceOnlyTests(AssessmentTestCase):
    """A posting gets one read per user, ever: nothing about the resume, text or model brings a second."""

    def setUp(self):
        super().setUp()
        self.posting = make('1')
        self.service = FakeService()
        assessment.assess(self.user, self.master, self.posting, service=self.service)

    def assess_again(self):
        again = FakeService()
        with self.assertRaises(assessment.AlreadyAssessed) as caught:
            assessment.assess(self.user, self.master, GovJobPosting.objects.get(pk=self.posting.pk), service=again)
        self.assertEqual(again.calls, [])  # refused before any model call
        return caught.exception.assessment

    def test_asking_again_makes_no_call_and_returns_the_stored_read(self):
        self.assertEqual(self.assess_again().fit_level, 'moderate')
        self.assertEqual(len(self.service.calls), 1)
        self.assertEqual(APIUsage.objects.count(), 1)

    def test_editing_the_resume_does_not_bring_a_second_read(self):
        self.master.content += ' Also Kubernetes.'
        self.master.save()
        self.assess_again()

    def test_changing_the_posting_text_does_not_bring_a_second_read(self):
        GovJobPosting.objects.filter(pk=self.posting.pk).update(description=UNRELATED_JD)
        self.assess_again()

    def test_changing_the_model_does_not_bring_a_second_read(self):
        AppSettings.set(assessment.SETTING_KEY, 'other/model', user=self.user)
        self.assess_again()

    def test_a_different_resume_does_not_bring_a_second_read(self):
        other = MasterResume.objects.create(owner=self.user, name='Other', content='forklift')
        again = FakeService()
        with self.assertRaises(assessment.AlreadyAssessed):
            assessment.assess(self.user, other, self.posting, service=again)
        self.assertEqual(again.calls, [])

    def test_deleting_the_resume_keeps_the_read_so_it_cannot_be_bought_twice(self):
        self.master.delete()
        stored = PostingAssessment.objects.get(posting=self.posting)
        self.assertIsNone(stored.master_resume)

    def test_the_database_refuses_a_second_row(self):
        from django.db import IntegrityError, transaction
        with self.assertRaises(IntegrityError), transaction.atomic():
            PostingAssessment.objects.create(
                posting=self.posting, owner=self.user, master_resume=self.master, fit_level='weak', model_used=MODEL)

    def test_attach_assessments_shows_the_stored_read_whatever_has_changed_since(self):
        AppSettings.set(assessment.SETTING_KEY, 'other/model', user=self.user)
        posting = GovJobPosting.objects.get(pk=self.posting.pk)
        assessment.attach_assessments([posting], self.user)
        self.assertEqual(posting.assessment.fit_level, 'moderate')


class SelectionTests(AssessmentTestCase):
    def pick(self, limit=10, **kwargs):
        postings = list(GovJobPosting.objects.all())
        fit.score_postings(postings, self.master, budget=len(postings))
        return [p.external_id for p in assessment.top_candidates(self.master, limit, **kwargs)]

    def test_best_keyword_fit_first_skipping_the_unreadable_closed_and_imported(self):
        make('low', description=UNRELATED_JD + ' ' + DATA_JD.split('.')[0][:20])
        make('high')
        make('hosted', description='Note.', external_url='https://x.example/job')
        make('closed', is_active=False)
        make('imported', fed_to_quickresume=True)
        picked = self.pick()
        self.assertEqual(picked[0], 'high')
        for skipped in ('hosted', 'closed', 'imported'):
            self.assertNotIn(skipped, picked)
        self.assertIn('closed', self.pick(include_closed=True))

    def test_limit_and_postings_that_were_already_read(self):
        for i in range(4):
            make(str(i))
        self.assertEqual(len(self.pick(limit=2)), 2)
        assessment.assess(self.user, self.master, GovJobPosting.objects.get(external_id='0'), service=FakeService())
        self.assertNotIn('0', self.pick())


class AssessManyTests(AssessmentTestCase):
    def test_stops_after_consecutive_failures_instead_of_paying_for_a_broken_model(self):
        postings = [make(str(i)) for i in range(6)]
        service = FakeService(fail=RuntimeError('401 unauthorized'))
        with self.assertLogs('govjobs', level='ERROR'):
            stats = assessment.assess_many(self.user, self.master, postings, service=service)
        self.assertEqual(len(service.calls), assessment.MAX_CONSECUTIVE_FAILURES)
        self.assertTrue(stats.stopped_early)
        self.assertEqual((stats.assessed, stats.failed), (0, 3))

    def test_a_success_resets_the_failure_count(self):
        postings = [make(str(i)) for i in range(5)]
        replies = iter([RuntimeError('x'), RuntimeError('x'), None, RuntimeError('x'), RuntimeError('x')])

        class Flaky(FakeService):
            def assess_fit_level(self, *args, **kwargs):
                outcome = next(replies)
                if outcome:
                    raise outcome
                return super().assess_fit_level(*args, **kwargs)

        with self.assertLogs('govjobs', level='ERROR'):
            stats = assessment.assess_many(self.user, self.master, postings, service=Flaky())
        self.assertFalse(stats.stopped_early)
        self.assertEqual((stats.assessed, stats.failed), (1, 4))


class AlreadyReadInABatchTests(AssessmentTestCase):
    def test_a_posting_read_since_the_list_was_made_is_skipped_without_a_call_or_a_failure(self):
        posting = make('1')
        assessment.assess(self.user, self.master, posting, service=FakeService())
        service = FakeService()
        stats = assessment.assess_many(self.user, self.master, [posting], service=service)
        self.assertEqual((stats.assessed, stats.failed, service.calls), (0, 0, []))


class SettingTests(AssessmentTestCase):
    def test_the_field_is_saved_from_the_settings_page(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse('settings'), {'govt_fit_model': ' x/new-model '})
        self.assertRedirects(response, reverse('settings'))
        self.assertEqual(AppSettings.get('govt_fit_model', '', user=self.user), 'x/new-model')

    def test_the_field_is_shown_on_the_settings_page(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse('settings'))
        self.assertContains(response, 'Govt Fit Scoring Model')
        self.assertContains(response, MODEL)


class ViewTests(AssessmentTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.posting = make('1', title='Data Analyst')

    def post(self, **extra):
        return self.client.post(reverse('govjobs_posting_assess', args=[self.posting.pk]), extra)

    def assess_with(self, reply=REPLY):
        return mock.patch('resume.services.openrouter.OpenRouterService', return_value=FakeService(reply))

    def test_assess_stores_the_read_and_returns_to_the_page_asked_for(self):
        with self.assess_with():
            response = self.post(next='/govjobs/?sort=fit')
        self.assertRedirects(response, '/govjobs/?sort=fit', fetch_redirect_response=False)
        self.assertEqual(PostingAssessment.objects.get().fit_level, 'moderate')

    def test_an_offsite_next_is_ignored(self):
        with self.assess_with():
            response = self.post(next='https://evil.example/')
        self.assertRedirects(response, reverse('govjobs_posting_detail', args=[self.posting.pk]), fetch_redirect_response=False)

    def test_without_a_model_it_explains_and_calls_nothing(self):
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        with self.assess_with() as service:
            response = self.post(next='/govjobs/')
        service.assert_not_called()
        self.assertContains(self.client.get(response.url), 'Govt Fit Scoring Model')

    def test_a_failed_call_is_reported_not_raised(self):
        with mock.patch('resume.services.openrouter.OpenRouterService', return_value=FakeService(fail=RuntimeError('boom'))):
            with self.assertLogs('govjobs', level='ERROR'):
                response = self.post(next='/govjobs/')
        self.assertContains(self.client.get(response.url), 'The model call failed')

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse('govjobs_posting_assess', args=[self.posting.pk])).status_code, 405)

    def test_list_shows_the_reader_column_only_when_a_model_is_set(self):
        response = self.client.get(reverse('govjobs_posting_list'))
        self.assertContains(response, '<th title="Read by %s">Reader</th>' % MODEL, html=True)
        self.assertContains(response, 'Assess</button>')
        self.assertNotContains(response, 'Model fit reading is off')
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        self.assertNotContains(self.client.get(reverse('govjobs_posting_list')), 'Reader</th>')

    def test_without_a_model_the_feature_is_off_and_the_user_is_told_where_to_turn_it_on(self):
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        response = self.client.get(reverse('govjobs_posting_list'))
        self.assertContains(response, 'Model fit reading is off')
        self.assertContains(response, 'href="%s"' % reverse('settings'))
        self.assertNotContains(response, 'Assess</button>')
        self.assertNotContains(response, 'Reader</th>')
        detail = self.client.get(reverse('govjobs_posting_detail', args=[self.posting.pk]))
        self.assertContains(detail, 'Model fit reading is off')
        self.assertNotContains(detail, 'Assess with')

    def test_a_whitespace_only_setting_counts_as_not_set(self):
        AppSettings.set(assessment.SETTING_KEY, '   ', user=self.user)
        self.assertContains(self.client.get(reverse('govjobs_posting_list')), 'Model fit reading is off')

    def test_the_note_is_shown_even_without_a_master_resume_but_the_column_is_not(self):
        self.master.delete()
        response = self.client.get(reverse('govjobs_posting_list'))
        self.assertNotContains(response, 'Reader</th>')
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        self.assertContains(self.client.get(reverse('govjobs_posting_list')), 'Model fit reading is off')

    def test_list_shows_the_stored_read_with_the_gap_as_a_tooltip(self):
        assessment.assess(self.user, self.master, self.posting, service=FakeService())
        response = self.client.get(reverse('govjobs_posting_list'))
        self.assertContains(response, 'title="No evidence of people management."')
        self.assertContains(response, '>Moderate</span>')
        self.assertNotContains(response, 'Assess</button>')

    def test_detail_shows_fit_reader_and_gap(self):
        assessment.assess(self.user, self.master, self.posting, service=FakeService())
        response = self.client.get(reverse('govjobs_posting_detail', args=[self.posting.pk]))
        self.assertContains(response, 'keyword coverage')
        self.assertContains(response, 'No evidence of people management.')
        self.assertNotContains(response, 'Assess with')
        self.assertNotContains(response, 'Re-assess')

    def test_asking_twice_says_so_and_pays_once(self):
        with self.assess_with():
            self.post(next='/govjobs/')
        second = FakeService()
        with mock.patch('resume.services.openrouter.OpenRouterService', return_value=second):
            response = self.post(next='/govjobs/')
        self.assertEqual(second.calls, [])
        self.assertContains(self.client.get(response.url), 'Each posting is read once')
        self.assertEqual(APIUsage.objects.filter(purpose='govt_fit_scoring').count(), 1)

    def test_an_imported_posting_has_no_assess_button_and_the_post_is_refused(self):
        GovJobPosting.objects.filter(pk=self.posting.pk).update(fed_to_quickresume=True)
        listing = self.client.get(reverse('govjobs_posting_list'))
        self.assertNotContains(listing, 'Assess</button>')
        detail = self.client.get(reverse('govjobs_posting_detail', args=[self.posting.pk]))
        self.assertNotContains(detail, 'Assess with')
        with self.assess_with() as service:
            response = self.post(next='/govjobs/')
        service.assert_not_called()
        self.assertContains(self.client.get(response.url), 'already imported')

    def test_detail_prompts_for_a_model_when_none_is_set(self):
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        response = self.client.get(reverse('govjobs_posting_detail', args=[self.posting.pk]))
        self.assertContains(response, 'Model fit reading is off')


class CommandTests(AssessmentTestCase):
    def call(self, *args):
        out = StringIO()
        call_command('assess_postings', '--username', self.user.username, *args, stdout=out)
        return out.getvalue()

    def test_refuses_without_a_model(self):
        AppSettings.set(assessment.SETTING_KEY, '', user=self.user)
        with self.assertRaisesMessage(CommandError, 'No Govt Fit Scoring Model'):
            self.call()

    def test_dry_run_makes_no_calls(self):
        make('1')
        with mock.patch('resume.services.openrouter.OpenRouterService') as service:
            output = self.call('--dry-run')
        service.assert_not_called()
        self.assertIn('would read 1', output)
        self.assertEqual(PostingAssessment.objects.count(), 0)

    def test_reads_the_top_postings_and_reports(self):
        for i in range(3):
            make(str(i))
        with mock.patch('resume.services.openrouter.OpenRouterService', return_value=FakeService()):
            output = self.call('--top', '2')
        self.assertEqual(PostingAssessment.objects.count(), 2)
        self.assertIn('2 assessed, 0 failed', output)
        self.assertEqual(APIUsage.objects.filter(purpose='govt_fit_scoring').count(), 2)
