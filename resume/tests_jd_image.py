from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from resume.models import APIUsage, AppSettings

URL = 'resume.services.jd_image.OpenRouterService'


def png(name='a.png'):
    return SimpleUploadedFile(name, b'\x89PNG\r\n\x1a\nfake', content_type='image/png')


def reply(content):
    return {'content': content, 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0}


@override_settings(LOCAL_MODE=False)
class JdFromImagesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('jd-image')
        self.client.force_login(self.user)
        self.url = reverse('job_description_from_images')

    def post(self, *files):
        return self.client.post(self.url, {'images': list(files)})

    def test_returns_fields_and_records_usage(self):
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.return_value = reply(
                '```json\n{"title": "Engineer", "company": "Acme", "content": "Build things"}\n```')
            r = self.post(png(), png('b.png'))
        data = r.json()
        self.assertEqual((data['title'], data['company'], data['content']), ('Engineer', 'Acme', 'Build things'))
        messages = svc.return_value.call_messages.call_args_list[0][0][0]
        self.assertEqual(sum(p['type'] == 'image_url' for p in messages[0]['content']), 2)
        self.assertEqual(APIUsage.objects.filter(purpose='jd_image_extraction').count(), 1)

    def test_proofread_applies_only_exact_small_fixes(self):
        ocr = '{"title": "T", "company": "C", "content": "We need a rnanager with 5 years. Apply today."}'
        fixes = ('{"sensible": true, "notes": "", "corrections": ['
                 '{"from": "rnanager", "to": "manager", "reason": "rn/m"},'
                 '{"from": "not in text", "to": "x"},'
                 '{"from": "Apply today.", "to": "' + 'y' * 200 + '"}]}')
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.side_effect = [reply(ocr), reply(fixes)]
            data = self.post(png()).json()
        self.assertEqual(data['content'], 'We need a manager with 5 years. Apply today.')
        self.assertEqual(data['raw_content'], 'We need a rnanager with 5 years. Apply today.')
        self.assertEqual([a['from'] for a in data['check']['applied']], ['rnanager'])
        self.assertEqual(set(APIUsage.objects.values_list('purpose', flat=True)),
                         {'jd_image_extraction', 'jd_image_proofread'})

    def test_proofread_failure_keeps_raw_ocr(self):
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.side_effect = [reply('{"content": "Hello"}'), RuntimeError('down')]
            data = self.post(png()).json()
        self.assertEqual((data['content'], data['check']), ('Hello', None))

    def test_proofread_can_be_switched_off_and_flags_garbled_text(self):
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.return_value = reply('{"content": "Hello"}')
            self.client.post(self.url, {'images': [png()], 'check': '0'})
            self.assertEqual(svc.return_value.call_messages.call_count, 1)
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.side_effect = [
                reply('{"content": "Hel"}'), reply('{"sensible": false, "notes": "Text looks cut off.", "corrections": []}')]
            data = self.post(png()).json()
        self.assertFalse(data['check']['sensible'])

    def test_uses_configured_vision_model(self):
        AppSettings.set('vision_model', 'google/gemini-2.5-flash', user=self.user)
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.return_value = reply('{"content": "x"}')
            self.post(png())
        self.assertEqual(svc.return_value.call_messages.call_args_list[0][0][1], 'google/gemini-2.5-flash')

    def test_plain_text_reply_becomes_content(self):
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.return_value = reply('Just text, no json')
            self.assertEqual(self.post(png()).json()['content'], 'Just text, no json')

    def test_errors(self):
        self.assertEqual(self.post().status_code, 400)
        self.assertEqual(self.post(*[png() for _ in range(7)]).status_code, 400)
        bad = SimpleUploadedFile('a.txt', b'hi', content_type='text/plain')
        self.assertEqual(self.post(bad).status_code, 400)
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.return_value = reply('{"title": "", "company": "", "content": ""}')
            r = self.post(png())
        self.assertEqual(r.status_code, 400)
        self.assertIn('job posting', r.json()['error'])

    def test_provider_failure_is_reported_not_raised(self):
        with mock.patch(URL) as svc:
            svc.return_value.call_messages.side_effect = RuntimeError('OpenRouter API error: nope')
            r = self.post(png())
        self.assertEqual((r.status_code, r.json()['error']), (400, 'OpenRouter API error: nope'))

    def test_get_not_allowed_and_login_required(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.post(png()).status_code, 302)

    def test_form_shows_scan_ui(self):
        r = self.client.get(reverse('job_description_create'))
        self.assertContains(r, 'capture="environment"')
