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
from resume.models import Application, JobDescription, MasterResume, TailoredResume
from resume.services.evidence import add_evidence, approve_claims, claims, review_claim
from resume.services.packets import packet_snapshot, build_resume_packet, sha256
from resume.services.resume_documents import resume_blocks, resume_docx, resume_plain_text
from resume.services.revisions import save_revision

SAMPLE = Path(__file__).parent / 'fixtures' / 'packet_sample.txt'


class PacketTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('packet-owner')
        self.other = User.objects.create_user('packet-other')
        master = MasterResume.objects.create(owner=self.owner, name='Source', content='Private source')
        jd = JobDescription.objects.create(owner=self.owner, title='Engineer / Developer', company='Example Inc', content='Private job instructions')
        self.app = Application.objects.create(owner=self.owner, job_description=jd)
        self.content = 'Alex Chen\nMontréal | alex@example.com\n\n## SUMMARY\nBuilt **reliable** tools.\n\n## EXPERIENCE\n### Acme | Engineer\n@@ Montréal | 2020–2024\n%% Python, SQL\n- **Outcome:** Reduced time by 20%.\n'
        self.resume = TailoredResume.objects.create(owner=self.owner, master_resume=master, application=self.app,
            content=self.content, model_used='test', assessment='PRIVATE ASSESSMENT', notes='PRIVATE NOTES',
            pdf_file='resumes/nonexistent.pdf', pdf_revision_number=None)
        self.client.force_login(self.owner)

    def approve(self):
        for row in claims(self.content):
            review_claim(self.owner, self.resume.pk, version=1, line_number=row['number'], rationale='Human confirmation')
        approve_claims(self.owner, self.resume.pk, version=1)

    def test_unapproved_incomplete_stale_and_hash_mismatch_block_export(self):
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=1)
        self.approve()
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=2)
        revision = self.resume.revisions.get(number=1)
        revision.claim_reviews.filter(line_number=1).delete()
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=1)
        # Restore the missing review via the database only to exercise corruption detection.
        revision.claim_approval.delete()
        self.approve()
        revision.content_hash = '0' * 64
        revision.save(update_fields=['content_hash'])
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=1)

    def test_corrected_linked_evidence_blocks_previously_approved_packet(self):
        evidence = add_evidence(self.owner, title='Fact', statement='Alex Chen')
        for row in claims(self.content):
            review_claim(self.owner, self.resume.pk, version=1, line_number=row['number'], rationale='Confirmed', evidence_id=evidence.pk if row['number'] == 1 else None)
        approve_claims(self.owner, self.resume.pk, version=1)
        add_evidence(self.owner, title='Correction', statement='Alex Chen Jr', supersedes_id=evidence.pk)
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=1)

    def test_packet_formats_manifest_and_download_do_not_submit(self):
        self.approve()
        old_stage = self.app.stage
        response = self.client.post(reverse('export_resume_packet', args=[self.resume.pk]), {'version': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertIn('private', response['Cache-Control'])
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(len(archive.namelist()), 4)
            manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['revision_number'], 1)
            self.assertEqual(manifest['content_sha256'], sha256(self.content.encode()))
            self.assertEqual(manifest['omitted'], ['cover_letter'])
            for file in manifest['files']:
                data = archive.read(file['name'])
                self.assertEqual(sha256(data), file['sha256'])
                self.assertEqual(len(data), file['bytes'])
            word = Document(io.BytesIO(archive.read(next(name for name in archive.namelist() if name.endswith('.docx')))))
            self.assertEqual([p.text for p in word.paragraphs], [b['text'] for b in resume_blocks(self.content)])
            plain = archive.read(next(name for name in archive.namelist() if name.endswith('.txt'))).decode()
            self.assertIn('Tools used: Python, SQL', plain)
            self.assertNotIn('%%', plain)
            self.assertNotIn('PRIVATE', plain)
            self.assertNotIn('Private', json.dumps(manifest))
        self.app.refresh_from_db()
        self.resume.refresh_from_db()
        self.assertEqual(self.app.stage, old_stage)
        self.assertEqual(self.app.submissions.count(), 0)
        self.assertEqual(self.resume.pdf_file.name, 'resumes/nonexistent.pdf')

    def test_packet_uses_frozen_approved_snapshot_during_new_edit(self):
        self.approve()
        snapshot = packet_snapshot(self.owner, self.resume.pk, version=1)
        save_revision(self.resume, content='New unapproved content', notes='', expected_version=1)
        data, _ = build_resume_packet(snapshot)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(json.loads(archive.read('manifest.json'))['revision_number'], 1)
            plain = archive.read(next(name for name in archive.namelist() if name.endswith('.txt'))).decode()
            self.assertNotIn('New unapproved content', plain)
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=2)

    def test_export_route_owner_post_and_invalid_version(self):
        url = reverse('export_resume_packet', args=[self.resume.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {'version': 'bad'}).status_code, 400)
        self.assertRedirects(self.client.post(url, {'version': 1}), reverse('claim_review', args=[self.resume.pk]))
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {'version': 1}).status_code, 404)

    def test_rendering_failure_returns_no_partial_zip(self):
        self.approve()
        with patch('resume.packet_views.build_resume_packet', side_effect=RuntimeError('Renderer unavailable')):
            response = self.client.post(reverse('export_resume_packet', args=[self.resume.pk]), {'version': 1})
        self.assertEqual(response.status_code, 503)
        self.assertNotEqual(response['Content-Type'], 'application/zip')

    def test_pdf_text_mismatch_blocks_packet(self):
        self.approve()
        from resume.services.pdf_generator import generate_ats_resume_pdf
        def wrong_pdf(content, path):
            generate_ats_resume_pdf('Wrong candidate\n## SUMMARY\nWrong claims', path)
        with patch('resume.services.packets.generate_ats_resume_pdf', side_effect=wrong_pdf):
            with self.assertRaises(ValidationError):
                build_resume_packet(packet_snapshot(self.owner, self.resume.pk, version=1))

    def test_long_fixture_preserves_order_and_native_word_structure(self):
        content = SAMPLE.read_text()
        blocks = resume_blocks(content)
        document = Document(io.BytesIO(resume_docx(blocks)))
        self.assertEqual([p.text for p in document.paragraphs], [block['text'] for block in blocks])
        self.assertEqual(document.paragraphs[0].style.name, 'Title')
        self.assertTrue(any(p.style.name == 'List Bullet' for p in document.paragraphs))
        self.assertFalse(document.tables)
        self.assertEqual(document.sections[0].page_width.inches, 8.5)
        self.assertTrue(any(run.bold for p in document.paragraphs for run in p.runs))
        data, _ = build_resume_packet({'content': content, 'content_sha256': sha256(content.encode()),
            'resume_id': 1, 'revision_id': 1, 'revision_number': 1, 'approved_at': 'fixture',
            'job': {'id': 1, 'title': 'Developer', 'company': 'Example'}})
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            self.assertGreaterEqual(manifest['checks']['pdf_pages'], 2)

    def test_plain_text_uses_shared_parser_and_preserves_literal_characters(self):
        blocks = resume_blocks('Name & Co\n## Skills\n- **C++:** Python & SQL\n*Tools used: Git, Docker*')
        plain = resume_plain_text(blocks)
        self.assertIn('Name & Co', plain)
        self.assertIn('SKILLS', plain)
        self.assertIn('- C++: Python & SQL', plain)
        self.assertIn('Tools used: Git, Docker', plain)
        self.assertNotIn('**', plain)

    def test_out_of_band_content_change_cannot_reuse_approval(self):
        self.approve()
        TailoredResume.objects.filter(pk=self.resume.pk).update(content='Changed outside revision workflow')
        with self.assertRaises(ValidationError):
            packet_snapshot(self.owner, self.resume.pk, version=1)

    def test_word_title_has_no_inherited_decorative_border(self):
        from docx.oxml.ns import qn
        document = Document(io.BytesIO(resume_docx(resume_blocks(self.content))))
        self.assertFalse(list(document.styles['Title'].element.iter(qn('w:pBdr'))))
