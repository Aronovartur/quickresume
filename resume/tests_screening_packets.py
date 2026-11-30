import io
import json
import zipfile

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from resume.models import TailoredResume, CoverLetter
from resume import tests_screening as screening_test_support
from resume.services.evidence import claims, review_claim, approve_claims, add_evidence
from resume.services.screening import ensure_workspace, set_criterion_archived
from resume.services.screening_packets import packet_choices, screening_packet_snapshot
from resume.services.packets import build_resume_packet, sha256
from resume.services.revisions import save_revision
from resume.services.cover_letters import approve_letter


class ScreeningPacketTests(TestCase):
    criterion = screening_test_support.ScreeningTests.criterion
    answer = screening_test_support.ScreeningTests.answer

    def setUp(self):
        screening_test_support.ScreeningTests.setUp(self)
        self.resume = TailoredResume.objects.create(owner=self.owner, application=self.app,
            content='Alex Chen\n## SUMMARY\nBuilt Python tools.', model_used='test')
        for row in claims(self.resume.content):
            review_claim(self.owner, self.resume.pk, version=1, line_number=row['number'], rationale='Private resume notes')
        approve_claims(self.owner, self.resume.pk, version=1)
        self.row = self.criterion()
        self.saved = self.answer(self.row, review_notes='PRIVATE REVIEW NOTES')
        self.workspace = ensure_workspace(self.owner, self.app.pk)
        self.export_url = reverse('export_screening_packet', args=[self.app.pk])

    def token(self):
        return packet_choices(self.owner, self.workspace)[0][0]

    def snapshot(self, **kwargs):
        return screening_packet_snapshot(self.owner, self.app.pk, token=kwargs.pop('token', self.token()), **kwargs)

    def test_packet_preserves_exact_form_copy_and_omits_private_material(self):
        metadata = {'raw_text': '2026-09-15', 'assumptions': 'Time not supplied; assumed 23:59.'}
        self.workspace.source_snapshot['deadline_metadata'] = metadata
        self.workspace.save()
        response = self.client.post(self.export_url, {'selection': self.token()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['screening']['deadline_metadata'], metadata)
            self.assertEqual(manifest['schema_version'], 3)
            self.assertEqual(manifest['packet_type'], 'screening_application')
            self.assertEqual(manifest['screening']['answers'][0]['answer_id'], self.saved.pk)
            index = json.loads(archive.read(next(n for n in archive.namelist() if n.endswith('-questions.json'))))
            entry = index['questions'][0]
            self.assertEqual(entry['question'], self.row.question)
            self.assertEqual(entry['limit'], 30)
            self.assertEqual(entry['limit_unit'], 'words')
            self.assertEqual(archive.read(entry['answer_file']).decode(), self.saved.content)
            self.assertEqual(entry['answer_sha256'], sha256(self.saved.content.encode()))
            for file in manifest['files']:
                self.assertEqual(file['sha256'], sha256(archive.read(file['name'])))
                if file['name'].endswith(('.txt', '.json')):
                    self.assertNotIn('PRIVATE REVIEW NOTES', archive.read(file['name']).decode())
            self.assertNotIn('evidence_snapshots', json.dumps(index))
        self.assertFalse(self.app.submissions.exists())

    def test_answer_question_and_archive_changes_invalidate_old_selection(self):
        token = self.token()
        self.answer(self.row, expected_version=1, content='New reviewed answer')
        with self.assertRaises(ValidationError):
            self.snapshot(token=token)
        token = self.token()
        extra = self.criterion(kind='asset')
        with self.assertRaises(ValidationError):
            self.snapshot(token=token)
        token = self.token()
        set_criterion_archived(self.owner, self.app.pk, extra.pk, expected_version=0, archived=True)
        with self.assertRaises(ValidationError):
            self.snapshot(token=token)

    def test_unreviewed_over_limit_and_missing_evidence_block_export(self):
        self.answer(self.row, expected_version=1, reviewed=False)
        with self.assertRaises(ValidationError):
            self.snapshot()
        self.row.answers.filter(number=2).update(reviewed=True, content='word ' * 40)
        with self.assertRaises(ValidationError):
            self.snapshot()
        self.row.answers.filter(number=2).update(content='Within limit', evidence_snapshots=[])
        with self.assertRaises(ValidationError):
            self.snapshot()

    def test_corrected_evidence_and_source_changes_block_export(self):
        add_evidence(self.owner, title='Correction', statement='SQL tools', supersedes_id=self.evidence.pk)
        with self.assertRaises(ValidationError):
            self.snapshot()
        self.jd.content = 'New requirements'
        self.jd.save()
        with self.assertRaisesMessage(ValidationError, 'differs from the screening source'):
            self.snapshot()

    def test_invalid_signature_foreign_owner_and_get_rejected(self):
        self.assertEqual(self.client.get(self.export_url).status_code, 405)
        with self.assertRaises(ValidationError):
            self.snapshot(token='tampered')
        token = self.token()
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.export_url, {'selection': token}).status_code, 404)

    def test_resume_changes_invalidate_selection(self):
        token = self.token()
        save_revision(self.resume, content='Edited resume', notes='', expected_version=1)
        with self.assertRaises(ValidationError):
            self.snapshot(token=token)

    def test_optional_letter_requires_exact_pair_approval(self):
        with self.assertRaises(ValidationError):
            self.snapshot(include_letter=True)
        letter = CoverLetter.objects.create(tailored_resume=self.resume, content='Dear team,\n\nI built tools.', model_used='test')
        with self.assertRaises(ValidationError):
            self.snapshot(include_letter=True)
        approve_letter(self.owner, self.resume.pk, letter_id=letter.pk, version=1, resume_version=1, rationale='Checked')
        data, _ = build_resume_packet(self.snapshot(include_letter=True))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['cover_letter']['letter_id'], letter.pk)
            self.assertEqual(manifest['omitted'], [])

    def test_frozen_export_survives_later_answer_edit(self):
        snapshot = self.snapshot()
        self.answer(self.row, expected_version=1, content='Later answer', reviewed=False)
        data, _ = build_resume_packet(snapshot)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            index = json.loads(archive.read(next(n for n in archive.namelist() if n.endswith('-questions.json'))))
            self.assertEqual(index['questions'][0]['answer'], self.saved.content)

    def test_empty_active_set_and_corrupt_excerpt_rejected(self):
        self.row.source_start = 0
        self.row.save()
        with self.assertRaisesMessage(ValidationError, 'integrity'):
            self.snapshot()
        set_criterion_archived(self.owner, self.app.pk, self.row.pk, expected_version=1, archived=True)
        with self.assertRaisesMessage(ValidationError, 'at least one'):
            self.snapshot()

    def test_page_renders_export_selection(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Export reviewed screening packet')
        self.assertContains(response, f'Resume {self.resume.pk}')
