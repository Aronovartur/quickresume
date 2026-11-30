import json

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from resume.models import Application, JobDescription
from resume.services.jd_bulk_import import JdImportError, parse_json_rows

User = get_user_model()


class BulkImportJdTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='jane', password='pw')
        self.client.force_login(self.user)
        self.url = reverse('job_description_bulk_import')

    def _post_file(self, payload):
        f = SimpleUploadedFile('jds.json', json.dumps(payload).encode(), content_type='application/json')
        return self.client.post(self.url, {'json_file': f})

    def test_imports_rows_and_creates_applications(self):
        resp = self._post_file([
            {'title': 'Backend Dev', 'company': 'Acme', 'content': 'Python', 'url': 'https://x.com/1'},
            {'title': 'Data Eng', 'content': 'SQL'},
        ])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(JobDescription.objects.filter(owner=self.user).count(), 2)
        self.assertEqual(Application.objects.filter(owner=self.user).count(), 2)

    def test_wrapped_object_and_pasted_text(self):
        text = json.dumps({'job_descriptions': [{'title': 'A', 'content': 'c'}]})
        self.client.post(self.url, {'json_text': text})
        self.assertEqual(JobDescription.objects.count(), 1)

    def test_skips_duplicate_urls_in_db_and_file(self):
        JobDescription.objects.create(owner=self.user, title='old', content='c', url='https://x.com/1')
        resp = self._post_file([
            {'title': 'dup db', 'content': 'c', 'url': 'https://X.com/1'},
            {'title': 'new', 'content': 'c', 'url': 'https://x.com/2'},
            {'title': 'dup file', 'content': 'c', 'url': 'https://x.com/2'},
        ])
        self.assertEqual(JobDescription.objects.count(), 2)
        self.assertEqual(resp.context['stats']['skipped_duplicates'], 2)

    def test_bad_rows_reported_good_rows_kept(self):
        resp = self._post_file([
            {'title': 'no content'},
            {'title': 'bad url', 'content': 'c', 'url': 'nope'},
            'not an object',
            {'title': 'ok', 'content': 'c'},
        ])
        self.assertEqual(JobDescription.objects.count(), 1)
        self.assertEqual(len(resp.context['stats']['errors']), 3)

    def test_other_users_urls_do_not_count_as_duplicates(self):
        other = User.objects.create_user(username='bob', password='pw')
        JobDescription.objects.create(owner=other, title='t', content='c', url='https://x.com/1')
        self._post_file([{'title': 'mine', 'content': 'c', 'url': 'https://x.com/1'}])
        self.assertEqual(JobDescription.objects.filter(owner=self.user).count(), 1)

    def test_invalid_document_shapes(self):
        for bad in ('not json', '{"a": 1}', '"str"'):
            with self.assertRaises(JdImportError):
                parse_json_rows(bad)
        with self.assertRaises(JdImportError):
            parse_json_rows(json.dumps([{}] * 501))

    def test_empty_form_rejected(self):
        resp = self.client.post(self.url, {})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(JobDescription.objects.count(), 0)
