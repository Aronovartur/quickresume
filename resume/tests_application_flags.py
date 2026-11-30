import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, JobDescription
from resume.services.application_flags import compute_application_flags
from resume.services.applications import transition_application


class ApplicationFlagTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('candidate')

    def _app(self, title, company='Acme', stage='saved', days_ago=None):
        jd = JobDescription.objects.create(owner=self.user, title=title, company=company, content=title)
        app = Application.objects.create(owner=self.user, job_description=jd, stage=stage)
        if days_ago is not None:
            when = timezone.now() - datetime.timedelta(days=days_ago)
            Application.objects.filter(pk=app.pk).update(stage_changed_at=when)
            app.refresh_from_db()
        return app

    def _flags(self, app):
        apps = Application.objects.filter(owner=self.user).select_related('job_description')
        return {f['key']: f for f in compute_application_flags(apps)[app.pk]}

    def test_applied_windows_use_smallest_bucket(self):
        target = self._app('New role')
        self._app('Old', stage='applied', days_ago=45)
        self.assertIn('2 months', self._flags(target)['applied_recently']['label'])
        self._app('Newer', stage='applied', days_ago=5)
        self.assertIn('1 month', self._flags(target)['applied_recently']['label'])

    def test_company_match_is_normalized_and_ignores_self_and_old(self):
        target = self._app('New role', company=' ACME ')
        self._app('Ancient', stage='applied', days_ago=200)
        self._app('Other co', company='Globex', stage='applied', days_ago=3)
        self.assertEqual(self._flags(target), {})
        self.assertEqual(self._flags(self._app('Solo', company='Initech', stage='applied', days_ago=1)), {})

    def test_recent_rejection_and_duplicate(self):
        target = self._app('New role')
        rejected = self._app('Rejected', stage='applied')
        transition_application(rejected, 'rejected', source='manual', queue_rejection_analysis=False)
        target.job_description.possible_duplicate_of = rejected.job_description
        target.job_description.save()
        flags = self._flags(target)
        self.assertEqual(set(flags), {'duplicate', 'applied_recently', 'rejected_recently'})

    def test_board_renders_flags(self):
        self._app('Old', stage='applied', days_ago=10)
        self._app('New role')
        self.client.force_login(self.user)
        response = self.client.get(reverse('application_board'))
        self.assertContains(response, 'Applied here')


class DeleteDuplicatesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('dup')
        self.client.force_login(self.user)

    def _jd(self, title, stage='saved'):
        jd = JobDescription.objects.create(owner=self.user, title=title, company='Acme', content=title)
        Application.objects.create(owner=self.user, job_description=jd, stage=stage)
        return jd

    def test_removes_most_recent_and_keeps_oldest_and_in_progress(self):
        old = self._jd('old')
        newer = self._jd('newer')
        newest = self._jd('newest')
        applied = self._jd('applied', stage='applied')
        for jd, target in ((newer, old), (newest, newer), (applied, old)):
            jd.possible_duplicate_of = target
            jd.save()
        response = self.client.post(reverse('job_description_delete_duplicates'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            set(JobDescription.objects.values_list('title', flat=True)), {'old', 'applied'},
        )
