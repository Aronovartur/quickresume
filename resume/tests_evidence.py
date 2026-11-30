import json
import tempfile
import zipfile
from pathlib import Path

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from resume.models import Application, CandidateEvidence, JobDescription, MasterResume, ResumeClaimApproval, TailoredResume
from resume.services.data_export import build_export_zip
from resume.services.evidence import add_evidence, approve_claims, claims, review_claim
from resume.services.revisions import save_revision


class EvidenceTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('evidence-owner')
        self.other = User.objects.create_user('evidence-other')
        self.master = MasterResume.objects.create(owner=self.owner, name='Source', content='Led team of 5.\nPython')
        jd = JobDescription.objects.create(owner=self.owner, title='Developer', content='Python')
        app = Application.objects.create(owner=self.owner, job_description=jd)
        self.resume = TailoredResume.objects.create(owner=self.owner, application=app, master_resume=self.master,
            content='## EXPERIENCE\n- Led team of 5.\n@@ 2020–2024\nCertified engineer', model_used='test')
        self.client.force_login(self.owner)

    def evidence(self, **kwargs):
        return add_evidence(self.owner, title='Leadership', statement='Led team of 5.', **kwargs)

    def review(self, number=2, **kwargs):
        return review_claim(self.owner, self.resume.pk, version=1, line_number=number, rationale='Checked entire claim against my records.', **kwargs)

    def review_all(self):
        for row in claims(self.resume.content):
            self.review(row['number'])

    def test_source_span_survives_source_edit_and_delete(self):
        evidence = self.evidence(master_id=self.master.pk, quote='team of 5.')
        self.master.content = 'Changed'
        self.master.save()
        self.master.delete()
        evidence.refresh_from_db()
        source = evidence.source
        self.assertEqual(source['content'][source['start']:source['end']], 'team of 5.')
        self.assertEqual(len(source['hash']), 64)

    def test_source_must_match_and_belong_to_owner(self):
        for owner, quote in [(self.owner, 'invented'), (self.other, 'team of 5.')]:
            with self.assertRaises(ValidationError):
                add_evidence(owner, title='Title', statement='Fact', master_id=self.master.pk, quote=quote)
        self.assertFalse(CandidateEvidence.objects.exists())

    def test_correction_preserves_review_snapshot_and_blocks_approval(self):
        item = self.evidence()
        self.review_all()
        self.review(evidence_id=item.pk)
        replacement = self.evidence(supersedes_id=item.pk)
        review = self.resume.revisions.get(number=1).claim_reviews.get(line_number=2)
        self.assertEqual(review.evidence_snapshot['id'], item.pk)
        with self.assertRaises(ValidationError):
            approve_claims(self.owner, self.resume.pk, version=1)
        with self.assertRaises(ValidationError):
            self.review(evidence_id=item.pk)
        with self.assertRaises(ValidationError):
            self.evidence(supersedes_id=item.pk)
        self.review(evidence_id=replacement.pk)
        approve_claims(self.owner, self.resume.pk, version=1)

    def test_missing_claims_and_empty_resume_cannot_be_approved(self):
        self.review()
        with self.assertRaises(ValidationError):
            approve_claims(self.owner, self.resume.pk, version=1)
        save_revision(self.resume, content='## HEADING', notes='', expected_version=1)
        with self.assertRaises(ValidationError):
            approve_claims(self.owner, self.resume.pk, version=2)

    def test_approval_frozen_idempotent_and_new_revision_unapproved(self):
        self.review_all()
        first = approve_claims(self.owner, self.resume.pk, version=1)
        self.assertEqual(first.pk, approve_claims(self.owner, self.resume.pk, version=1).pk)
        with self.assertRaises(ValidationError):
            self.review()
        revised = save_revision(self.resume, content='New claim', notes='', expected_version=1)
        self.assertFalse(ResumeClaimApproval.objects.filter(revision=revised).exists())
        self.assertEqual(revised.claim_reviews.count(), 0)
        with self.assertRaises(ValidationError):
            self.review()
        with self.assertRaises(ValidationError):
            approve_claims(self.owner, self.resume.pk, version=1)

    def test_review_requires_real_line_and_rationale(self):
        for line, reason in [(1, 'heading'), (999, 'missing'), (2, ' ')]:
            with self.assertRaises(ValidationError):
                review_claim(self.owner, self.resume.pk, version=1, line_number=line, rationale=reason)

    def test_foreign_evidence_rejected(self):
        item = add_evidence(self.other, title='Private', statement='Secret')
        with self.assertRaises(ValidationError):
            self.review(evidence_id=item.pk)
        with self.assertRaises(ValidationError):
            self.evidence(supersedes_id=item.pk)
        self.assertNotContains(self.client.get(reverse('evidence_library')), 'Secret')
        self.assertNotContains(self.client.get(reverse('claim_review', args=[self.resume.pk])), 'Private')

    def test_review_pages_owner_scoped_and_malformed_post_safe(self):
        url = reverse('claim_review', args=[self.resume.pk])
        self.assertEqual(self.client.post(url, {'version': 'bad', 'action': 'approve'}).status_code, 302)
        self.assertFalse(ResumeClaimApproval.objects.exists())
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {'action': 'approve', 'version': 1}).status_code, 404)

    def test_hints_include_dates_credentials_and_missing_metrics(self):
        rows = claims('## SUMMARY\n### Acme | Engineer\n@@ 2020–2024\nCertified specialist\n- Improved onboarding')
        self.assertEqual(len(rows), 4)
        self.assertIn('number and date', rows[1]['hints'][0])
        self.assertIn('credential', rows[2]['hints'][0])
        self.assertIn('keep this qualitative', rows[3]['hints'][0])

    def test_library_form_and_review_workflow(self):
        response = self.client.post(reverse('evidence_library'), {'title': 'Skill', 'statement': 'Python', 'master': self.master.pk, 'quote': 'Python'})
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get(reverse('evidence_library')), 'Python')
        url = reverse('claim_review', args=[self.resume.pk])
        self.assertContains(self.client.get(url), '3 claims unreviewed')
        for number in (2, 3, 4):
            self.client.post(url, {'action': 'review', 'version': 1, 'line_number': number, 'rationale': 'Confirmed from records'})
        self.client.post(url, {'action': 'approve', 'version': 1})
        self.assertContains(self.client.get(url), 'Human review approved')

    def test_historical_reviews_remain_readable(self):
        self.review_all()
        approve_claims(self.owner, self.resume.pk, version=1)
        save_revision(self.resume, content='New draft', notes='', expected_version=1)
        url = reverse('claim_review', args=[self.resume.pk])
        response = self.client.get(url, {'revision': 1})
        self.assertContains(response, 'Historical revision')
        self.assertContains(response, 'Human review approved')
        self.assertNotContains(response, 'Save human review')
        self.assertContains(self.client.get(url), '1 claims unreviewed')
        self.assertEqual(self.client.get(url, {'revision': 'bad'}).status_code, 404)

    def test_corrected_evidence_warning_after_approval(self):
        item = self.evidence()
        self.review_all()
        self.review(evidence_id=item.pk)
        approve_claims(self.owner, self.resume.pk, version=1)
        self.evidence(supersedes_id=item.pk)
        self.assertContains(self.client.get(reverse('claim_review', args=[self.resume.pk])), 'Linked evidence has been corrected')

    def test_export_includes_only_owned_evidence_reviews_and_approvals(self):
        self.evidence()
        add_evidence(self.other, title='Private', statement='Secret')
        self.review_all()
        approve_claims(self.owner, self.resume.pk, version=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'export.zip'
            build_export_zip(self.owner, path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(len(json.loads(archive.read('data/candidate_evidence.json'))), 1)
                self.assertEqual(len(json.loads(archive.read('data/claim_reviews.json'))), 3)
                self.assertEqual(len(json.loads(archive.read('data/claim_approvals.json'))), 1)


class EvidenceCoverageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('coverage-owner')
        self.other = User.objects.create_user('coverage-other')
        self.jd = JobDescription.objects.create(
            owner=self.owner, title='Support Lead',
            content='Requirements\nPython scripting. Python automation. Zendesk administration. Zendesk macros.')
        self.client.force_login(self.owner)

    def test_covered_and_gap_terms_use_only_current_owner_evidence(self):
        from resume.services.evidence_coverage import evidence_coverage
        old = add_evidence(self.owner, title='Scripts', statement='Wrote Python scripts for weekly reports for 4 analysts.')
        new = add_evidence(self.owner, title='Scripts', statement='Wrote Python tools for 4 analysts.', supersedes_id=old.pk)
        add_evidence(self.other, title='Zendesk', statement='Administered Zendesk for 40 agents.')
        result = evidence_coverage(self.owner, self.jd)
        by_term = {row['term']: row for row in result['rows']}
        self.assertEqual(by_term['python']['evidence'], [new])
        self.assertEqual(by_term['zendesk']['evidence'], [])
        self.assertEqual({r['term'] for r in result['rows'] if r['evidence']}, {'python', 'scripting'})

    def test_view_is_owner_scoped(self):
        url = reverse('jd_evidence_coverage', args=[self.jd.pk])
        self.assertContains(self.client.get(url), 'No proof yet')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)


class ApplicationDetailResumeCardTests(TestCase):
    def test_card_shows_assessment_and_download_for_each_resume(self):
        from django.core.files.base import ContentFile
        owner = User.objects.create_user('card-owner')
        self.client.force_login(owner)
        master = MasterResume.objects.create(owner=owner, name='M', content='x')
        jd = JobDescription.objects.create(owner=owner, title='Dev', content='Python')
        app = Application.objects.create(owner=owner, job_description=jd)
        with_pdf = TailoredResume.objects.create(owner=owner, application=app, master_resume=master,
                                                 content='a', model_used='m', assessment='Strong match on Python.')
        with_pdf.pdf_file.save('r.pdf', ContentFile(b'%PDF'), save=False)
        with_pdf.pdf_revision_number = with_pdf.revision_number
        with_pdf.save()
        TailoredResume.objects.create(owner=owner, application=app, master_resume=master, content='b', model_used='m')
        response = self.client.get(reverse('application_detail', args=[app.pk]))
        self.assertContains(response, 'Strong match on Python.')
        self.assertContains(response, reverse('download_pdf', args=[with_pdf.pk]))
        self.assertContains(response, 'Fit assessment', count=1)


class QuickSubmitTests(TestCase):
    def setUp(self):
        from django.core.files.base import ContentFile
        self.owner = User.objects.create_user('quick-owner')
        self.client.force_login(self.owner)
        master = MasterResume.objects.create(owner=self.owner, name='M', content='x')
        jd = JobDescription.objects.create(owner=self.owner, title='Dev', content='Python', url='https://example.com/job')
        self.app = Application.objects.create(owner=self.owner, job_description=jd, stage='resume_ready')
        self.old = TailoredResume.objects.create(owner=self.owner, application=self.app, master_resume=master, content='old', model_used='m')
        self.new = TailoredResume.objects.create(owner=self.owner, application=self.app, master_resume=master, content='new', model_used='m')
        self.new.pdf_file.save('r.pdf', ContentFile(b'%PDF-new'), save=False)
        self.new.pdf_revision_number = self.new.revision_number
        self.new.save()
        self.url = reverse('application_quick_submit', args=[self.app.pk])

    def test_records_newest_resume_advances_stage_and_returns_links(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['job_url'], 'https://example.com/job')
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'applied')
        submission = self.app.submissions.get()
        self.assertEqual(submission.resume_id, self.new.pk)
        download = self.client.get(data['download_url'])
        self.assertEqual(b''.join(download.streaming_content), b'%PDF-new')

    def test_missing_pdf_is_a_clear_error_and_changes_nothing(self):
        self.new.pdf_file.delete(save=True)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 400)
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'resume_ready')
        self.assertFalse(self.app.submissions.exists())

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
