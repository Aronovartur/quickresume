from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from resume.models import Application, JobDescription, TailoredResume

User = get_user_model()


class DeleteUngeneratedJdTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='pw')
        self.client.force_login(self.user)

    def _jd(self, title, owner=None, stage='saved', status='', with_resume=False):
        owner = owner or self.user
        jd = JobDescription.objects.create(owner=owner, title=title, content='x')
        app, _ = Application.objects.get_or_create(job_description=jd, defaults={'owner': owner})
        Application.objects.filter(pk=app.pk).update(stage=stage, generation_status=status)
        if with_resume:
            TailoredResume.objects.create(owner=owner, application=app, content='r', model_used='m')
        return jd

    def test_deletes_only_saved_without_resume_and_not_in_flight(self):
        doomed = self._jd('doomed')
        self._jd('has resume', with_resume=True)
        self._jd('applied', stage='applied')
        self._jd('queued', status='queued')
        self._jd('generating', status='generating')
        other = User.objects.create_user(username='bob', password='pw')
        self._jd('not mine', owner=other)

        response = self.client.post(reverse('job_description_delete_ungenerated'))

        self.assertRedirects(response, reverse('job_description_list'))
        self.assertFalse(JobDescription.objects.filter(pk=doomed.pk).exists())
        self.assertEqual(
            set(JobDescription.objects.values_list('title', flat=True)),
            {'has resume', 'applied', 'queued', 'generating', 'not mine'},
        )

    def test_get_is_rejected(self):
        jd = self._jd('keep')
        self.assertEqual(self.client.get(reverse('job_description_delete_ungenerated')).status_code, 405)
        self.assertTrue(JobDescription.objects.filter(pk=jd.pk).exists())
