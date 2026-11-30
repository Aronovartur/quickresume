import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

from docx import Document
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from resume.models import Application, CoverLetter, JobDescription, MasterResume, TailoredResume, ResumeClaimApproval
from resume.services.cover_letters import approve_letter, save_letter
from resume.services.evidence import add_evidence, approve_claims, claims, review_claim
from resume.services.packets import application_packet_snapshot, build_resume_packet, sha256
from resume.services.cover_letter_documents import cover_letter_blocks, cover_letter_docx, cover_letter_plain_text
from resume.services.revisions import save_revision

SAMPLE = Path(__file__).parent / 'fixtures' / 'cover_letter_packet_sample.txt'


class ApplicationPacketTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('application-packet-owner')
        self.other = User.objects.create_user('application-packet-other')
        jd = JobDescription.objects.create(owner=self.owner, title='Engineer', company='Example', content='Build tools')
        self.app = Application.objects.create(owner=self.owner, job_description=jd)
        master = MasterResume.objects.create(owner=self.owner, name='Source', content='Private original source')
        self.resume = TailoredResume.objects.create(owner=self.owner, application=self.app, master_resume=master,
            content='Alex Chen\nMontréal | alex.chen@example.com\n## SUMMARY\nBuilt tools.', model_used='test')
        self.letter = CoverLetter.objects.create(tailored_resume=self.resume, content=SAMPLE.read_text(),
            model_used='test', pdf_file='cover_letters/missing.pdf')
        self.client.force_login(self.owner)
        self.url = reverse('export_application_packet', args=[self.resume.pk])
        self.fields = {'version': 1, 'letter_id': self.letter.pk, 'letter_version': 1}

    def approve_resume(self, evidence=None):
        self.resume.refresh_from_db()
        if ResumeClaimApproval.objects.filter(revision__tailored_resume=self.resume, revision__number=self.resume.revision_number).exists():
            return
        for row in claims(self.resume.content):
            review_claim(self.owner, self.resume.pk, version=self.resume.revision_number, line_number=row['number'],
                         rationale='Private source rationale', evidence_id=evidence.pk if evidence else None)
        approve_claims(self.owner, self.resume.pk, version=self.resume.revision_number)

    def approve_pair(self):
        self.approve_resume()
        return approve_letter(self.owner, self.resume.pk, letter_id=self.letter.pk, version=1,
                              resume_version=self.resume.revision_number, rationale='Private human review notes')

    def snapshot(self, **changes):
        fields = dict(self.fields, **changes)
        return application_packet_snapshot(self.owner, self.resume.pk, **fields)

    def test_complete_packet_files_identity_hashes_and_no_submission(self):
        approval = self.approve_pair()
        old_stage = self.app.stage
        response = self.client.post(self.url, self.fields)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertIn(f'letter-{self.letter.pk}-r1', response['Content-Disposition'])
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(len(archive.namelist()), 7)
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['schema_version'], 2)
            self.assertEqual(manifest['packet_type'], 'application')
            self.assertEqual(manifest['omitted'], [])
            self.assertEqual(manifest['cover_letter']['approval_id'], approval.pk)
            self.assertEqual(manifest['cover_letter']['approved_resume_revision_id'], manifest['revision_id'])
            self.assertEqual(manifest['cover_letter']['content_sha256'], sha256(self.letter.content.encode()))
            self.assertNotIn('Private', json.dumps(manifest))
            self.assertNotIn('content', manifest['cover_letter'])
            for entry in manifest['files']:
                self.assertEqual(sha256(archive.read(entry['name'])), entry['sha256'])
                self.assertEqual(len(archive.read(entry['name'])), entry['bytes'])
            text = archive.read(next(n for n in archive.namelist() if 'cover-letter' in n and n.endswith('.txt'))).decode()
            self.assertEqual(text, cover_letter_plain_text(cover_letter_blocks(self.letter.content)))
            self.assertNotIn('RE: Engineer', text)
            self.assertEqual(text.count('Hiring Manager'), 1)
        self.app.refresh_from_db()
        self.letter.refresh_from_db()
        self.assertEqual(self.app.stage, old_stage)
        self.assertFalse(self.app.submissions.exists())
        self.assertEqual(self.letter.pdf_file.name, 'cover_letters/missing.pdf')

    def test_unapproved_or_mismatched_pair_and_versions_block_export(self):
        self.approve_resume()
        with self.assertRaises(ValidationError):
            self.snapshot()
        self.approve_pair()
        for change in ({'version': 2}, {'letter_version': 2}, {'letter_id': self.letter.pk + 1}):
            with self.assertRaises(ValidationError):
                self.snapshot(**change)
        save_revision(self.resume, content='Alex Chen\nNew summary', notes='', expected_version=1)
        self.approve_resume()
        with self.assertRaises(ValidationError):
            self.snapshot(version=2)

    def test_letter_edit_requires_new_pair_review(self):
        self.approve_pair()
        save_letter(self.owner, self.resume.pk, content='Changed letter', expected_letter_id=self.letter.pk,
                    expected_version=1, resume_version=1)
        with self.assertRaises(ValidationError):
            self.snapshot(letter_version=2)

    def test_snapshot_survives_edits_to_both_documents(self):
        self.approve_pair()
        snapshot = self.snapshot()
        save_letter(self.owner, self.resume.pk, content='New unapproved letter', expected_letter_id=self.letter.pk,
                    expected_version=1, resume_version=1)
        save_revision(self.resume, content='New unapproved resume', notes='', expected_version=1)
        data, _ = build_resume_packet(snapshot)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if name.endswith('.txt'):
                    self.assertNotIn('New unapproved', archive.read(name).decode())
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['cover_letter']['revision_number'], 1)
            self.assertEqual(manifest['revision_number'], 1)

    def test_corrected_evidence_and_letter_corruption_block_export(self):
        evidence = add_evidence(self.owner, title='Name', statement='Alex Chen')
        self.approve_resume(evidence)
        approve_letter(self.owner, self.resume.pk, letter_id=self.letter.pk, version=1, resume_version=1, rationale='Confirmed')
        add_evidence(self.owner, title='Correction', statement='Alex Cheng', supersedes_id=evidence.pk)
        with self.assertRaises(ValidationError):
            self.snapshot()

    def test_corrupted_letter_content_or_hash_blocks_packet(self):
        self.approve_pair()
        self.letter.revisions.filter(number=1).update(content_hash='0' * 64)
        with self.assertRaises(ValidationError):
            self.snapshot()
        self.letter.revisions.filter(number=1).update(content_hash=sha256(self.letter.content.encode()))
        CoverLetter.objects.filter(pk=self.letter.pk).update(content='Out of band edit')
        with self.assertRaises(ValidationError):
            self.snapshot()

    def test_route_is_private_post_only_and_never_silently_omits_letter(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.url, {'version': 1}).status_code, 400)
        response = self.client.post(self.url, self.fields)
        self.assertRedirects(response, reverse('cover_letter_editor', args=[self.resume.pk]))
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, self.fields).status_code, 404)

    def test_wrong_letter_pdf_fails_entire_packet(self):
        self.approve_pair()
        from resume.services.pdf_generator import generate_cover_letter_pdf
        def wrong(content, path, **kwargs):
            generate_cover_letter_pdf('Wrong letter', path, **kwargs)
        with patch('resume.services.packets.generate_cover_letter_pdf', side_effect=wrong):
            response = self.client.post(self.url, self.fields)
        self.assertRedirects(response, reverse('cover_letter_editor', args=[self.resume.pk]))

    def test_shared_parser_preserves_inline_formatting_and_signature_lines(self):
        content = 'Dear team,\n\nI built **C++** & *SQL* tools.\n\nSincerely,\nAlex Chen\nalex@example.com'
        blocks = cover_letter_blocks(content)
        document = Document(io.BytesIO(cover_letter_docx(blocks)))
        self.assertEqual([p.text for p in document.paragraphs], [b['text'] for b in blocks])
        self.assertIn('Sincerely,\nAlex Chen\nalex@example.com', cover_letter_plain_text(blocks))
        self.assertTrue(any(r.bold for p in document.paragraphs for r in p.runs))
        self.assertTrue(any(r.italic for p in document.paragraphs for r in p.runs))
        self.assertFalse(document.tables)

    def test_export_button_only_on_current_approved_pair(self):
        url = reverse('cover_letter_editor', args=[self.resume.pk])
        self.assertNotContains(self.client.get(url), 'Export approved application packet')
        self.approve_pair()
        self.assertContains(self.client.get(url), 'Export approved application packet')
        save_letter(self.owner, self.resume.pk, content='Unapproved edit', expected_letter_id=self.letter.pk,
                    expected_version=1, resume_version=1)
        self.assertNotContains(self.client.get(url), 'Export approved application packet')

    def test_two_page_letter_preserves_order_across_all_formats(self):
        content = SAMPLE.with_name('cover_letter_packet_long_sample.txt').read_text()
        CoverLetter.objects.filter(pk=self.letter.pk).update(content=content)
        self.letter.refresh_from_db()
        self.approve_pair()
        data, _ = build_resume_packet(self.snapshot())
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertGreaterEqual(manifest['checks']['cover_letter']['pdf_pages'], 2)
            document = Document(io.BytesIO(archive.read(next(n for n in archive.namelist() if 'cover-letter' in n and n.endswith('.docx')))))
            self.assertEqual([p.text for p in document.paragraphs], [b['text'] for b in cover_letter_blocks(content)])

    def test_foreign_letter_and_deleted_recreated_letter_block_export(self):
        self.approve_pair()
        foreign_jd = JobDescription.objects.create(owner=self.other, title='Private job', content='Private')
        foreign_app = Application.objects.create(owner=self.other, job_description=foreign_jd)
        foreign_resume = TailoredResume.objects.create(owner=self.other, application=foreign_app, content='Private', model_used='test')
        foreign_letter = CoverLetter.objects.create(tailored_resume=foreign_resume, content='Private', model_used='test')
        with self.assertRaises(ValidationError):
            self.snapshot(letter_id=foreign_letter.pk)
        self.letter.delete()
        CoverLetter.objects.create(tailored_resume=self.resume, content='Replacement letter', model_used='test')
        with self.assertRaises(ValidationError):
            self.snapshot()
