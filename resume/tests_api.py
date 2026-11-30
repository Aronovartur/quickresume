from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from resume.models import Application, HarnessKey, HarnessUsage, JDPushToken, JobDescription, MasterResume


class HarnessApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('harness-user')
        self.ext_token = JDPushToken.objects.create(user=self.user, token='extension-token')
        self.token, self.raw_key = HarnessKey.issue(self.user)
        self.master = MasterResume.objects.create(owner=self.user, name='Main', content='x', is_default=True)
        self.other = User.objects.create_user('someone-else')
        self.auth = {'HTTP_X_API_KEY': self.raw_key}
        patchers = [
            patch('resume.views.run_fit_analysis'), patch('resume.views.run_fit_assessment'),
            patch('resume.views.infer_job_role'), patch('resume.views.infer_job_category'),
            patch('resume.views._watch_company_from_jd'),
            patch('resume.services.queue.launch_resume_queue_worker'),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def post(self, name, data, args=(), **extra):
        return self.client.post(reverse(name, args=args), data, content_type='application/json',
                                **{**self.auth, **extra})

    def test_requires_valid_key(self):
        self.assertEqual(self.client.get(reverse('api_me')).status_code, 401)
        self.assertEqual(self.client.get(reverse('api_me'), HTTP_X_API_KEY='nope').status_code, 401)
        self.assertEqual(self.client.get(reverse('api_me'), **self.auth).status_code, 200)

    def test_openapi_is_public(self):
        spec = self.client.get(reverse('api_openapi')).json()
        self.assertIn('/api/v1/applications', spec['paths'])

    def test_create_application_queues_generation_for_key_owner(self):
        users_before = User.objects.count()
        response = self.post('api_applications', {'title': 'Eng', 'company': 'Acme', 'job_description': 'Do things'})
        self.assertEqual(response.status_code, 201)
        application = Application.objects.get(pk=response.json()['id'])
        self.assertEqual(application.owner, self.user)
        self.assertEqual(application.master_resume, self.master)
        self.assertEqual(application.generation_status, 'queued')
        self.assertEqual(User.objects.count(), users_before)

    def test_create_is_idempotent_by_url(self):
        body = {'job_description': 'Do things', 'url': 'https://x.test/1'}
        first = self.post('api_applications', body).json()
        second = self.post('api_applications', body)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['id'], first['id'])
        self.assertFalse(second.json()['created'])
        self.assertEqual(Application.objects.count(), 1)

    def test_create_without_master_resume_errors_unless_opted_out(self):
        self.master.delete()
        self.assertEqual(self.post('api_applications', {'job_description': 'x'}).status_code, 400)
        response = self.post('api_applications', {'job_description': 'x', 'generate_resume': False})
        self.assertEqual(response.status_code, 201)

    def test_stage_move(self):
        app_id = self.post('api_applications', {'job_description': 'x', 'generate_resume': False}).json()['id']
        response = self.post('api_application_stage', {'stage': 'applied'}, args=[app_id])
        self.assertEqual(response.json()['stage'], 'applied')
        self.assertEqual(self.post('api_application_stage', {'stage': 'bogus'}, args=[app_id]).status_code, 400)

    def test_cannot_touch_other_users_application(self):
        jd = JobDescription.objects.create(owner=self.other, title='T', content='c')
        theirs = Application.objects.create(owner=self.other, job_description=jd)
        self.assertEqual(self.client.get(reverse('api_application_detail', args=[theirs.pk]), **self.auth).status_code, 404)
        self.assertEqual(self.post('api_application_stage', {'stage': 'applied'}, args=[theirs.pk]).status_code, 404)
        listing = self.client.get(reverse('api_applications'), **self.auth).json()
        self.assertEqual(listing['applications'], [])

    def test_note_and_detail(self):
        app_id = self.post('api_applications', {'job_description': 'x', 'generate_resume': False}).json()['id']
        self.assertEqual(self.post('api_application_note', {'content': 'called recruiter'}, args=[app_id]).status_code, 201)
        detail = self.client.get(reverse('api_application_detail', args=[app_id]), **self.auth).json()
        self.assertEqual(detail['notes'][0]['content'], 'called recruiter')


class HarnessAbuseControlTests(HarnessApiTests):
    def make_app(self):
        return self.post('api_applications', {'job_description': 'x', 'generate_resume': False}).json()['id']

    def test_second_generation_within_window_suspends_harness_only(self):
        first = self.post('api_applications', {'job_description': 'one'})
        self.assertEqual(first.status_code, 201)
        second = self.post('api_applications', {'job_description': 'two'})
        self.assertEqual(second.status_code, 403)
        self.assertEqual(second.json()['code'], 'harness_suspended')
        self.assertEqual(Application.objects.count(), 1)  # nothing created for the blocked call
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.suspended_at)
        self.assertTrue(HarnessUsage.objects.filter(user=self.user, kind='suspension').exists())

    def test_suspended_key_blocked_everywhere_but_extension_still_works(self):
        self.post('api_applications', {'job_description': 'one'})
        self.post('api_applications', {'job_description': 'two'})
        self.assertEqual(self.client.get(reverse('api_me'), **self.auth).status_code, 403)
        self.assertEqual(self.client.get(reverse('api_applications'), **self.auth).status_code, 403)
        push = self.client.post(
            reverse('job_description_push'), data='{"title": "T", "content": "c"}',
            content_type='application/json', HTTP_X_API_KEY='extension-token',
        )
        self.assertEqual(push.status_code, 201)

    def test_generation_allowed_again_after_window(self):
        from datetime import timedelta
        from django.utils import timezone
        self.post('api_applications', {'job_description': 'one'})
        HarnessUsage.objects.filter(kind='generation').update(created_at=timezone.now() - timedelta(minutes=6))
        self.assertEqual(self.post('api_applications', {'job_description': 'two'}).status_code, 201)

    def test_validation_failure_does_not_consume_the_slot(self):
        self.assertEqual(self.post('api_applications', {'job_description': ''}).status_code, 400)
        self.assertEqual(self.post('api_applications', {'job_description': 'ok'}).status_code, 201)

    def test_regenerate_counts_as_generation(self):
        app_id = self.make_app()
        self.assertEqual(self.post('api_application_generate', {}, args=[app_id]).status_code, 202)
        app = Application.objects.get(pk=app_id)
        app.generation_status = ''
        app.save()
        self.assertEqual(self.post('api_application_generate', {}, args=[app_id]).status_code, 403)

    def test_regenerating_key_does_not_clear_suspension_but_override_does(self):
        self.post('api_applications', {'job_description': 'one'})
        self.post('api_applications', {'job_description': 'two'})
        self.client.force_login(self.user)
        self.client.post(reverse('regenerate_jd_push_token'))
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.suspended_at)
        key = self.raw_key
        # An API key alone cannot clear it; only the logged-in owner can.
        self.client.logout()
        self.client.post(reverse('harness_reenable'), HTTP_X_API_KEY=key)
        self.token.refresh_from_db()
        self.assertIsNotNone(self.token.suspended_at)
        self.client.force_login(self.user)
        self.client.post(reverse('harness_reenable'))
        self.token.refresh_from_db()
        self.assertIsNone(self.token.suspended_at)
        self.assertEqual(self.client.get(reverse('api_me'), HTTP_X_API_KEY=key).status_code, 200)


class HarnessKeySeparationTests(HarnessApiTests):
    def test_extension_token_does_not_work_on_harness_api(self):
        response = self.client.get(reverse('api_me'), HTTP_X_API_KEY='extension-token')
        self.assertEqual(response.status_code, 401)

    @override_settings(LOCAL_MODE=False)
    def test_harness_key_does_not_work_on_extension_push(self):
        response = self.client.post(
            reverse('job_description_push'), data='{"title": "T"}',
            content_type='application/json', **self.auth,
        )
        self.assertEqual(response.status_code, 401)

    def test_key_is_stored_hashed(self):
        self.assertNotIn(self.raw_key, self.token.key_hash)
        self.assertEqual(self.token.key_hash, HarnessKey.hash_key(self.raw_key))
        self.assertTrue(self.raw_key.startswith('qrh_'))

    def test_rotation_invalidates_old_key_and_clears_suspension(self):
        old = self.raw_key
        self.post('api_applications', {'job_description': 'one'})
        self.post('api_applications', {'job_description': 'two'})
        _, new = HarnessKey.issue(self.user)
        self.assertEqual(self.client.get(reverse('api_me'), HTTP_X_API_KEY=old).status_code, 401)
        self.assertEqual(self.client.get(reverse('api_me'), HTTP_X_API_KEY=new).status_code, 200)

    def test_issue_and_revoke_views_require_session(self):
        self.client.logout()
        self.client.post(reverse('harness_key_revoke'), **self.auth)
        self.assertTrue(HarnessKey.objects.filter(user=self.user).exists())
        self.client.force_login(self.user)
        self.client.post(reverse('harness_key_revoke'))
        self.assertFalse(HarnessKey.objects.filter(user=self.user).exists())
