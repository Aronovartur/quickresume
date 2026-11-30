from django.test import SimpleTestCase

from .services.sankey import application_path, compute_flows, compute_sankey


class ApplicationPathTests(SimpleTestCase):
    def test_drafting_stages_are_not_drawn(self):
        self.assertEqual(application_path('saved', []), [])
        self.assertEqual(application_path('resume_ready', ['saved']), [])

    def test_active_application_ends_in_progress(self):
        self.assertEqual(application_path('applied', ['saved']), ['applied', 'open'])

    def test_rejected_after_interview_keeps_visited_stages(self):
        path = application_path('rejected', ['applied', 'phone_screen', 'interview'])
        self.assertEqual(path, ['applied', 'phone_screen', 'interview', 'rejected'])

    def test_skipped_stage_is_not_invented(self):
        path = application_path('ghosted', ['applied', 'interview'])
        self.assertEqual(path, ['applied', 'interview', 'ghosted'])

    def test_no_history_uses_current_stage(self):
        self.assertEqual(application_path('interview', []), ['applied', 'interview', 'open'])

    def test_offer_is_a_sink(self):
        self.assertEqual(application_path('offer', ['applied']), ['applied', 'offer'])

    def test_ghosted_straight_from_applied(self):
        self.assertEqual(application_path('ghosted', ['applied']), ['applied', 'ghosted'])


class SankeyLayoutTests(SimpleTestCase):
    def test_flows_sum_paths(self):
        nodes, links = compute_flows([['applied', 'rejected'], ['applied', 'open']])
        self.assertEqual(nodes['applied'], 2)
        self.assertEqual(links[('applied', 'rejected')], 1)

    def test_empty_yields_none(self):
        self.assertIsNone(compute_sankey([], []))

    def test_layout_conserves_flow_and_stays_in_bounds(self):
        apps = [(1, 'rejected'), (2, 'ghosted'), (3, 'applied'), (4, 'offer')]
        events = [(1, 'applied', 'phone_screen'), (4, 'interview', 'offer')]
        result = compute_sankey(apps, events)
        applied = next(n for n in result['nodes'] if n['key'] == 'applied')
        self.assertEqual(applied['count'], 4)
        self.assertEqual(sum(l['value'] for l in result['links'] if l['source'] == 'Applied'), 4)
        for node in result['nodes']:
            self.assertGreaterEqual(node['y'], 0)
            self.assertLessEqual(node['y'] + node['h'], result['height'])


from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Application, JobDescription


class ManualTailoringTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('tailor', password='pw')
        self.client.force_login(self.user)
        self.manual = self._app('Manual role', manual=True, stage='rejected')
        self.ai = self._app('AI role', stage='applied')

    def _app(self, title, manual=False, stage='applied', owner=None):
        jd = JobDescription.objects.create(owner=owner or self.user, title=title, content='x')
        return Application.objects.create(
            owner=owner or self.user, job_description=jd, stage=stage, manually_tailored=manual)

    def test_unset_by_default(self):
        self.assertFalse(self.ai.manually_tailored)

    def test_toggle_on_and_off(self):
        url = reverse('application_set_manual_tailoring', args=[self.ai.pk])
        self.assertEqual(self.client.post(url, {'manually_tailored': '1'}).status_code, 200)
        self.ai.refresh_from_db()
        self.assertTrue(self.ai.manually_tailored)
        self.client.post(url, {})
        self.ai.refresh_from_db()
        self.assertFalse(self.ai.manually_tailored)

    def test_cannot_toggle_another_users_application(self):
        other = User.objects.create_user('other', password='pw')
        theirs = self._app('Theirs', owner=other)
        response = self.client.post(
            reverse('application_set_manual_tailoring', args=[theirs.pk]), {'manually_tailored': '1'})
        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertFalse(theirs.manually_tailored)

    def test_flow_filter_splits_applications(self):
        def counts(value):
            response = self.client.get(reverse('application_board'), {'tailoring': value})
            return response.context['flow_count'], {n['key'] for n in response.context['sankey']['nodes']}
        self.assertEqual(counts('all')[0], 2)
        self.assertEqual(counts('manual'), (1, {'applied', 'rejected'}))
        self.assertEqual(counts('ai'), (1, {'applied', 'open'}))
        self.assertEqual(counts('bogus')[0], 2)

    def test_detail_page_shows_checkbox(self):
        response = self.client.get(reverse('application_detail', args=[self.manual.pk]))
        self.assertContains(response, 'Mostly manually tailored')
