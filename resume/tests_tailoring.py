import json
import tempfile
import zipfile
from pathlib import Path
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from resume.models import Application, JobDescription, MasterResume, TailoredResume, ResumeClaimApproval, ResumeSectionProposal
from resume.services.data_export import build_export_zip
from resume.services.evidence import add_evidence
from resume.services.revisions import ensure_revision, save_revision
from resume.services.tailoring import sections, propose_section, decide_section


class TailoringTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('tailoring')
        self.other = User.objects.create_user('tailoring-other')
        self.master = MasterResume.objects.create(owner=self.owner, name='Source', content='Current source')
        self.jd = JobDescription.objects.create(owner=self.owner, title='Engineer', content='Current job')
        self.app = Application.objects.create(owner=self.owner, job_description=self.jd)
        self.content = 'Jane — Montréal\n\n## SUMMARY\nOriginal summary\n\n## EXPERIENCE\n### Acme\n- Original bullet\n\n## SKILLS\nPython\n'
        self.resume = TailoredResume.objects.create(owner=self.owner, master_resume=self.master, application=self.app,
            content=self.content, model_used='test', notes='Keep notes', ats_score=90, qa_status='passed',
            pdf_file='resumes/test.pdf', pdf_revision_number=1,
            generation_inputs={'master_resume': {'content': 'Captured source'}, 'job_description': {'content': 'Captured job'}})
        self.client.force_login(self.owner)

    def propose(self, **kwargs):
        values = dict(version=1, section_index=1, replacement='## SUMMARY\nImproved summary\n\n', rationale='Highlights the relevant experience.')
        values.update(kwargs)
        return propose_section(self.owner, self.resume.pk, **values)

    def decide(self, proposal, action='accept', version=1):
        return decide_section(self.owner, self.resume.pk, proposal.pk, version=version, action=action)

    def test_sections_roundtrip_duplicate_headings_and_crlf(self):
        for content in (self.content, '## SKILLS\r\nPython\r\n## SKILLS\r\nSQL', '', 'Plain text only'):
            rows = sections(content)
            self.assertEqual(''.join(row['text'] for row in rows), content)
            for row in rows:
                self.assertEqual(content[row['start']:row['end']], row['text'])
        self.assertEqual(len(sections('## A\na\n### Employer\nb\n## A\nc')), 2)

    def test_proposal_does_not_change_draft(self):
        proposal = self.propose()
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, self.content)
        self.assertEqual(self.resume.revision_number, 1)
        self.assertEqual(proposal.status, 'pending')

    def test_accept_preserves_surrounding_text_and_invalidates_checks(self):
        baseline = ensure_revision(self.resume)
        ResumeClaimApproval.objects.create(revision=baseline)
        proposal = self.propose()
        self.decide(proposal)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, self.content[:proposal.start] + proposal.replacement + self.content[proposal.end:])
        self.assertEqual(self.resume.revision_number, 2)
        self.assertEqual(self.resume.notes, 'Keep notes')
        self.assertIsNone(self.resume.ats_score)
        self.assertEqual(self.resume.qa_status, '')
        self.assertTrue(self.resume.pdf_is_stale)
        self.assertFalse(ResumeClaimApproval.objects.filter(revision__tailored_resume=self.resume, revision__number=2).exists())

    def test_reject_and_duplicate_decisions_are_idempotent(self):
        proposal = self.propose()
        self.decide(proposal, 'reject')
        self.decide(proposal, 'reject')
        with self.assertRaises(ValidationError):
            self.decide(proposal)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.revision_number, 1)
        proposal = self.propose()
        self.decide(proposal)
        self.decide(proposal)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.revision_number, 2)

    def test_undo_creates_revision_and_retains_audit(self):
        proposal = self.propose()
        self.decide(proposal)
        self.decide(proposal, 'undo', 2)
        self.decide(proposal, 'undo', 2)
        self.resume.refresh_from_db()
        proposal.refresh_from_db()
        self.assertEqual(self.resume.content, self.content)
        self.assertEqual(self.resume.revision_number, 3)
        self.assertEqual(proposal.status, 'undone')
        self.assertEqual(proposal.result_revision.number, 2)

    def test_stale_proposals_and_undo_do_not_overwrite_later_changes(self):
        proposal = self.propose()
        other = self.propose(section_index=1, replacement='## SUMMARY\nCompeting summary\n\n')
        self.decide(proposal)
        with self.assertRaises(ValidationError):
            self.decide(other, version=2)
        with self.assertRaises(ValidationError):
            self.propose()
        save_revision(self.resume, content='Newer user edit', notes='Updated notes', expected_version=2)
        with self.assertRaises(ValidationError):
            self.decide(proposal, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Newer user edit')

    def test_invalid_empty_and_unchanged_proposals_rejected(self):
        for changes in ({'section_index': 999}, {'rationale': ' '}, {'replacement': sections(self.content)[1]['text']}):
            with self.assertRaises(ValidationError):
                self.propose(**changes)
        save_revision(self.resume, content='Only section', notes='', expected_version=1)
        with self.assertRaises(ValidationError):
            self.propose(version=2, section_index=0, replacement='')

    def test_section_removal_and_boundary_newline(self):
        proposal = self.propose(replacement='## SUMMARY\nNo trailing newline')
        self.assertTrue(proposal.replacement.endswith('\n'))
        self.decide(proposal)
        proposal = self.propose(version=2, replacement='')
        self.decide(proposal, version=2)
        self.resume.refresh_from_db()
        self.assertNotIn('## SUMMARY', self.resume.content)
        self.assertIn('## EXPERIENCE', self.resume.content)

    def test_evidence_snapshot_and_correction_blocks_accept(self):
        evidence = add_evidence(self.owner, title='Achievement', statement='Led a team')
        proposal = self.propose(evidence_ids=[evidence.pk])
        add_evidence(self.owner, title='Corrected', statement='Supported a team', supersedes_id=evidence.pk)
        self.assertEqual(proposal.evidence[0]['statement'], 'Led a team')
        with self.assertRaises(ValidationError):
            self.decide(proposal)
        foreign = add_evidence(self.other, title='Private', statement='Other facts')
        with self.assertRaises(ValidationError):
            self.propose(evidence_ids=[foreign.pk])

    def test_editor_uses_captured_inputs_and_owner_boundaries(self):
        url = reverse('tailoring_editor', args=[self.resume.pk])
        response = self.client.get(url)
        self.assertContains(response, 'Captured source')
        self.assertContains(response, 'Captured job')
        self.assertNotContains(response, 'Current source')
        proposal = self.propose()
        decision = reverse('tailoring_decision', args=[self.resume.pk, proposal.pk])
        self.assertEqual(self.client.get(decision).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(decision, {'version': 1, 'action': 'accept'}).status_code, 404)

    def test_post_workflow_and_invalid_version_preserves_draft(self):
        url = reverse('tailoring_editor', args=[self.resume.pk])
        self.assertEqual(self.client.post(url, {'version': 1, 'section_index': 1, 'replacement': '## SUMMARY\nNew', 'rationale': 'Relevant'}).status_code, 302)
        proposal = ResumeSectionProposal.objects.get()
        decision = reverse('tailoring_decision', args=[self.resume.pk, proposal.pk])
        self.client.post(decision, {'version': 'bad', 'action': 'accept'})
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, self.content)
        self.client.post(decision, {'version': 1, 'action': 'accept'})
        self.assertContains(self.client.get(url), 'Undo this change')

    def test_export_contains_proposal_and_decision(self):
        proposal = self.propose()
        self.decide(proposal)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'export.zip'
            build_export_zip(self.owner, path)
            with zipfile.ZipFile(path) as archive:
                rows = json.loads(archive.read('data/section_proposals.json'))
                self.assertEqual(rows[0]['status'], 'accepted')
                self.assertEqual(rows[0]['replacement'], proposal.replacement)

    def test_independent_proposals_accept_and_undo_in_any_order(self):
        summary = self.propose(replacement='## SUMMARY\nMuch longer improved summary text\n\n')
        skills = self.propose(section_index=3, replacement='## SKILLS\nPython, SQL\n')
        self.decide(summary)
        self.decide(skills, version=2)
        self.resume.refresh_from_db()
        skills.refresh_from_db()
        self.assertEqual(skills.accepted_base_revision.number, 2)
        self.assertNotEqual(skills.applied_start, skills.start)
        self.assertIn('Much longer improved summary', self.resume.content)
        self.assertIn('Python, SQL', self.resume.content)
        self.decide(summary, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertIn('Original summary', self.resume.content)
        self.assertIn('Python, SQL', self.resume.content)
        self.decide(skills, 'undo', 4)
        self.resume.refresh_from_db()
        skills.refresh_from_db()
        self.assertEqual(self.resume.content, self.content)
        self.assertEqual(skills.undo_revision.number, 5)

    def test_relocated_proposal_undo_preserves_newer_content_not_original_document(self):
        summary = self.propose()
        changed = self.content.replace('Jane — Montréal', 'Jane Doe — Toronto, Ontario')
        save_revision(self.resume, content=changed, notes='Current notes', expected_version=1)
        self.decide(summary, version=2)
        self.decide(summary, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, changed)
        self.assertEqual(self.resume.notes, 'Current notes')

    def test_undo_rejects_edits_inside_applied_section(self):
        proposal = self.propose()
        self.decide(proposal)
        self.resume.refresh_from_db()
        changed = self.resume.content.replace('Improved summary', 'User corrected summary')
        save_revision(self.resume, content=changed, notes='', expected_version=2)
        with self.assertRaises(ValidationError):
            self.decide(proposal, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, changed)

    def test_duplicate_headings_require_exact_document_match(self):
        from resume.services.tailoring import unchanged_span, sections
        original = 'Jane\n## SKILLS\nPython\n## SKILLS\nSQL\n'
        row = sections(original)[1]
        self.assertIsNotNone(unchanged_span(original, original, row['start'], row['end']))
        self.assertIsNone(unchanged_span(original, original.replace('Jane', 'Jane Doe'), row['start'], row['end']))
        unique = 'Jane\n## SKILLS\nPython\n'
        row = sections(unique)[1]
        self.assertIsNone(unchanged_span(unique, original, row['start'], row['end']))

    def test_section_reordering_and_new_section_preserve_exact_other_text(self):
        proposal = self.propose()
        rows = sections(self.content)
        rearranged = rows[0]['text'] + rows[3]['text'] + '## PROJECTS\nA tool\n' + rows[1]['text'] + rows[2]['text']
        save_revision(self.resume, content=rearranged, notes='', expected_version=1)
        self.decide(proposal, version=2)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, rearranged.replace(rows[1]['text'], proposal.replacement))
        self.decide(proposal, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, rearranged)

    def test_deleted_section_undo_blocks_after_other_edits(self):
        proposal = self.propose(replacement='')
        self.decide(proposal)
        self.resume.refresh_from_db()
        changed = self.resume.content.replace('Python', 'Python, SQL')
        save_revision(self.resume, content=changed, notes='', expected_version=2)
        with self.assertRaises(ValidationError):
            self.decide(proposal, 'undo', 3)

    def test_old_browser_version_still_blocks_independent_accept(self):
        summary = self.propose()
        skills = self.propose(section_index=3, replacement='## SKILLS\nSQL\n')
        self.decide(summary)
        with self.assertRaises(ValidationError):
            self.decide(skills, version=1)
        self.decide(skills, version=2)

    def test_editor_offers_independent_accept_and_undo(self):
        summary = self.propose()
        skills = self.propose(section_index=3, replacement='## SKILLS\nSQL\n')
        self.decide(summary)
        response = self.client.get(reverse('tailoring_editor', args=[self.resume.pk]))
        self.assertContains(response, 'The target section is unchanged.')
        self.assertContains(response, 'Accept change')
        self.decide(skills, version=2)
        self.assertContains(self.client.get(reverse('tailoring_editor', args=[self.resume.pk])), 'Undo this change', count=2)

    def test_legacy_accepted_proposal_undo_uses_original_offset(self):
        proposal = self.propose()
        self.decide(proposal)
        ResumeSectionProposal.objects.filter(pk=proposal.pk).update(applied_start=None, accepted_base_revision=None)
        self.resume.refresh_from_db()
        changed = self.resume.content.replace('Python', 'Python, SQL')
        save_revision(self.resume, content=changed, notes='', expected_version=2)
        self.decide(proposal, 'undo', 3)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, self.content.replace('Python', 'Python, SQL'))

    def test_lone_carriage_return_does_not_merge_following_section(self):
        proposal = self.propose(replacement='## SUMMARY\nNew summary\r')
        self.assertTrue(proposal.replacement.endswith('\r\n'))
        self.decide(proposal)
        self.resume.refresh_from_db()
        self.assertEqual(len(sections(self.resume.content)), 4)
