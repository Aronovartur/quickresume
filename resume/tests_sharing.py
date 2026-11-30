import datetime

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from resume.models import MasterResume, MasterResumeShare
from resume.services.sharing import create_share


class MasterResumeShareTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('share-owner')
        self.other = User.objects.create_user('share-other')
        self.master = MasterResume.objects.create(
            owner=self.owner, name='Main', content='Jane Doe\n\n## SKILLS\n- Python <b>x</b>')

    def public(self, share):
        return self.client.get(reverse('shared_master_resume', args=[share.token]))

    def test_anonymous_can_read_live_link_without_login(self):
        share = create_share(self.master, 24)
        r = self.public(share)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Jane Doe')
        self.assertNotContains(r, '<b>x</b>')  # content is escaped
        self.assertIn('noindex', r['X-Robots-Tag'])
        share.refresh_from_db()
        self.assertEqual(share.view_count, 1)

    def test_expired_revoked_and_unknown_tokens_404(self):
        share = create_share(self.master, 1)
        MasterResumeShare.objects.filter(pk=share.pk).update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.assertEqual(self.public(share).status_code, 404)
        live = create_share(self.master, 1)
        live.revoked_at = timezone.now()
        live.save()
        self.assertEqual(self.public(live).status_code, 404)
        self.assertEqual(self.client.get(reverse('shared_master_resume', args=['nope'])).status_code, 404)

    def test_invalid_durations_rejected(self):
        for bad in (0, -5, 24 * 365 + 1):
            with self.assertRaises(ValueError):
                create_share(self.master, bad)

    def test_owner_creates_with_preset_and_custom_hours(self):
        self.client.force_login(self.owner)
        url = reverse('master_resume_share_create', args=[self.master.pk])
        self.client.post(url, {'hours': '168'})
        self.client.post(url, {'hours': '24', 'custom_hours': '48'})
        spans = sorted(round((s.expires_at - s.created_at).total_seconds() / 3600) for s in self.master.shares.all())
        self.assertEqual(spans, [48, 168])
        self.client.post(url, {'hours': '24', 'custom_hours': 'abc'})
        self.assertEqual(self.master.shares.count(), 2)

    def test_management_page_shows_url_and_qr(self):
        share = create_share(self.master, 24)
        self.client.force_login(self.owner)
        r = self.client.get(reverse('master_resume_shares', args=[self.master.pk]))
        self.assertContains(r, f'/shared/resume/{share.token}/')
        self.assertContains(r, '<svg')

    @override_settings(PUBLIC_BASE_URL='https://resume.example.com')
    def test_public_base_url_used_for_links(self):
        share = create_share(self.master, 24)
        self.client.force_login(self.owner)
        r = self.client.get(reverse('master_resume_shares', args=[self.master.pk]))
        self.assertContains(r, f'https://resume.example.com/shared/resume/{share.token}/')

    def test_other_users_cannot_manage_or_revoke(self):
        share = create_share(self.master, 24)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('master_resume_shares', args=[self.master.pk])).status_code, 404)
        self.client.post(reverse('master_resume_share_revoke', args=[self.master.pk, share.pk]))
        share.refresh_from_db()
        self.assertIsNone(share.revoked_at)

    def test_owner_revoke_kills_link(self):
        share = create_share(self.master, 24)
        self.client.force_login(self.owner)
        self.client.post(reverse('master_resume_share_revoke', args=[self.master.pk, share.pk]))
        self.client.logout()
        self.assertEqual(self.public(share).status_code, 404)

    @override_settings(LOCAL_MODE=False)
    def test_management_requires_login(self):
        r = self.client.get(reverse('master_resume_shares', args=[self.master.pk]))
        self.assertEqual(r.status_code, 302)


class JobDescriptionShareTests(TestCase):
    def setUp(self):
        from resume.models import JobDescription
        self.owner = User.objects.create_user('jd-owner')
        self.other = User.objects.create_user('jd-other')
        self.jd = JobDescription.objects.create(
            owner=self.owner, title='Backend Engineer', company='Acme', content='Build <b>things</b>')

    def public(self, share):
        return self.client.get(reverse('shared_job_description', args=[share.token]))

    def test_anonymous_can_read_and_content_is_escaped(self):
        from resume.services.jd_sharing import create_share as make
        share = make(self.jd)
        r = self.public(share)
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Backend Engineer')
        self.assertNotContains(r, '<b>things</b>')
        self.assertIn('noindex', r['X-Robots-Tag'])
        share.refresh_from_db()
        self.assertEqual(share.view_count, 1)

    def test_expired_revoked_unknown_404(self):
        import uuid
        from resume.models import JobDescriptionShare
        from resume.services.jd_sharing import create_share as make
        share = make(self.jd, 1)
        JobDescriptionShare.objects.filter(pk=share.pk).update(expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.assertEqual(self.public(share).status_code, 404)
        live = make(self.jd)
        live.revoked_at = timezone.now()
        live.save()
        self.assertEqual(self.public(live).status_code, 404)
        self.assertEqual(self.client.get(reverse('shared_job_description', args=[uuid.uuid4()])).status_code, 404)

    def test_only_owner_can_manage(self):
        from resume.services.jd_sharing import create_share as make
        share = make(self.jd)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('job_description_shares', args=[self.jd.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('job_description_share_create', args=[self.jd.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('job_description_share_revoke', args=[self.jd.pk, share.pk])).status_code, 404)
        self.client.force_login(self.owner)
        self.client.post(reverse('job_description_share_create', args=[self.jd.pk]))
        self.assertEqual(self.jd.shares.count(), 2)
        self.client.post(reverse('job_description_share_revoke', args=[self.jd.pk, share.pk]))
        share.refresh_from_db()
        self.assertFalse(share.is_active)
