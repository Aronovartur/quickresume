import io
import json
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from resume.models import AppSettings, Application, CoverLetter, CoverLetterApproval, JobDescription, MasterResume, TailoredResume
from resume.services.cover_letters import letter_state, save_letter, approve_letter, render_letter_pdf
from resume.services.evidence import add_evidence, approve_claims, claims, review_claim
from resume.services.revisions import save_revision


class CoverLetterRevisionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('letter-owner')
        self.other = User.objects.create_user('letter-other')
        jd = JobDescription.objects.create(owner=self.owner, title='Engineer', company='Example', content='Build tools')
        app = Application.objects.create(owner=self.owner, job_description=jd)
        master = MasterResume.objects.create(owner=self.owner, name='Source', content='Alex')
        self.resume = TailoredResume.objects.create(owner=self.owner, application=app, master_resume=master,
            content='Alex Chen\n## SUMMARY\nBuilt tools.', model_used='test')
        self.letter = CoverLetter.objects.create(tailored_resume=self.resume, content='Dear team,\nI built tools.',
            model_used='test', pdf_file='cover_letters/legacy.pdf')
        self.client.force_login(self.owner)
        self.url = reverse('cover_letter_editor', args=[self.resume.pk])

    def save(self, content='Dear team,\nI built better tools.', **kwargs):
        return save_letter(self.owner, self.resume.pk, content=content, expected_letter_id=self.letter.pk,
                           expected_version=kwargs.pop('version', 1), resume_version=kwargs.pop('resume_version', 1), **kwargs)

    def approve_resume(self, evidence=None):
        self.resume.refresh_from_db()
        for row in claims(self.resume.content):
            review_claim(self.owner, self.resume.pk, version=self.resume.revision_number,
                         line_number=row['number'], rationale='Checked source', evidence_id=evidence.pk if evidence else None)
        approve_claims(self.owner, self.resume.pk, version=self.resume.revision_number)

    def approve(self, **kwargs):
        return approve_letter(self.owner, self.resume.pk, letter_id=self.letter.pk,
                              version=kwargs.get('version', 1), resume_version=kwargs.get('resume_version', 1),
                              rationale=kwargs.get('rationale', 'Checked contact details and claims against source.'))

    def test_edit_preserves_legacy_and_invalidates_pdf(self):
        revision = self.save()
        old = self.letter.revisions.get(number=1)
        self.assertEqual(old.content, self.letter.content)
        self.assertEqual(old.pdf_file.name, 'cover_letters/legacy.pdf')
        self.assertFalse(old.pdf_verified)
        self.assertIsNone(old.source_resume_revision_id)
        self.assertEqual(revision.number, 2)
        self.assertEqual(revision.source_resume_revision.number, 1)
        self.letter.refresh_from_db()
        self.assertFalse(self.letter.pdf_file)
        self.assertIsNone(self.letter.pdf_revision_number)

    def test_stale_letter_resume_and_recreated_letter_reject_save(self):
        self.save()
        with self.assertRaises(ValidationError):
            self.save('stale')
        save_revision(self.resume, content='New resume', notes='', expected_version=1)
        with self.assertRaises(ValidationError):
            self.save('stale', version=2)
        old_id = self.letter.pk
        self.letter.delete()
        self.letter = CoverLetter.objects.create(tailored_resume=self.resume, content='new', model_used='test')
        with self.assertRaises(ValidationError):
            save_letter(self.owner, self.resume.pk, content='stale', expected_letter_id=old_id,
                        expected_version=1, resume_version=2)
        self.letter.refresh_from_db()
        self.assertEqual(self.letter.content, 'new')

    def test_approval_requires_resume_review_and_notes_and_is_immutable(self):
        with self.assertRaises(ValidationError):
            self.approve()
        self.approve_resume()
        with self.assertRaises(ValidationError):
            self.approve(rationale=' ')
        original = self.approve()
        repeated = self.approve(rationale='replacement')
        self.assertEqual(original.pk, repeated.pk)
        self.assertEqual(original.rationale, repeated.rationale)
        self.save()
        self.assertFalse(self.letter.revisions.get(number=2).approvals.exists())
        self.assertTrue(CoverLetterApproval.objects.filter(pk=original.pk).exists())

    def test_resume_edit_requires_new_pair_approval(self):
        self.approve_resume()
        old = self.approve()
        save_revision(self.resume, content='Alex Chen\nBuilt reliable tools.', notes='', expected_version=1)
        with self.assertRaises(ValidationError):
            self.approve()
        response = self.client.get(self.url)
        self.assertIsNone(response.context['approval'])
        self.approve_resume()
        new = self.approve(resume_version=2)
        self.assertNotEqual(old.pk, new.pk)

    def test_corrected_evidence_invalidates_display_and_new_approval(self):
        evidence = add_evidence(self.owner, title='Name', statement='Alex Chen')
        self.approve_resume(evidence)
        self.approve()
        add_evidence(self.owner, title='Corrected name', statement='Alex Cheng', supersedes_id=evidence.pk)
        response = self.client.get(self.url)
        self.assertTrue(response.context['approval_issue'])
        with self.assertRaises(ValidationError):
            self.approve()

    def test_owner_scope_history_and_unsaved_approval(self):
        self.save()
        response = self.client.get(self.url, {'revision': 1})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['historical'])
        self.assertContains(response, self.letter.content)
        response = self.client.post(self.url, {'letter_id': self.letter.pk, 'version': 2, 'resume_version': 1,
            'content': 'unsaved text', 'rationale': 'Checked', 'action': 'approve'})
        self.assertContains(response, 'Save your edits')
        self.assertFalse(CoverLetterApproval.objects.exists())
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        with self.assertRaises(TailoredResume.DoesNotExist):
            letter_state(self.other, self.resume.pk)

    def test_conflicting_editor_preserves_entered_text(self):
        self.save()
        response = self.client.post(self.url, {'letter_id': self.letter.pk, 'version': 1, 'resume_version': 1,
            'content': 'My unsaved effort', 'action': 'save'})
        self.assertContains(response, 'My unsaved effort')
        self.assertContains(response, 'changed in another window')
        self.letter.refresh_from_db()
        self.assertNotEqual(self.letter.content, 'My unsaved effort')

    def test_restore_text_creates_new_revision_and_noop_preserves_number(self):
        old = self.letter.content
        self.save()
        restored = self.save(old, version=2)
        self.assertEqual(restored.number, 3)
        same = self.save(old, version=3)
        self.assertEqual(same.pk, restored.pk)

    def test_render_does_not_attach_old_pdf_to_new_edit(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            def render_and_edit(content, path, **kwargs):
                Path(path).write_bytes(b'%PDF fixture')
                self.save()
            with patch('resume.services.pdf_generator.generate_cover_letter_pdf', side_effect=render_and_edit):
                render_letter_pdf(self.owner, self.resume.pk, letter_id=self.letter.pk, version=1)
            self.letter.refresh_from_db()
            self.assertFalse(self.letter.pdf_file)
            self.assertTrue(self.letter.revisions.get(number=1).pdf_verified)

    def test_render_current_letter_binds_pdf_and_download_does_not_submit(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            render_letter_pdf(self.owner, self.resume.pk, letter_id=self.letter.pk, version=1)
            self.letter.refresh_from_db()
            self.assertEqual(self.letter.pdf_revision_number, 1)
            response = self.client.get(reverse('download_cover_letter', args=[self.resume.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF'))
            self.assertFalse(self.resume.application.submissions.exists())

    def test_new_manual_letter_and_missing_history(self):
        self.letter.delete()
        self.assertEqual(self.client.get(self.url, {'revision': 1}).status_code, 404)
        response = self.client.post(self.url, {'version': 0, 'resume_version': 1, 'content': 'New letter', 'action': 'save'})
        self.assertRedirects(response, self.url)
        letter = CoverLetter.objects.get(tailored_resume=self.resume)
        self.assertEqual(letter.revision_number, 1)
        self.assertEqual(letter.revisions.get().origin, 'edit')

    def test_out_of_band_change_rejected(self):
        letter_state(self.owner, self.resume.pk)
        CoverLetter.objects.filter(pk=self.letter.pk).update(content='corrupt')
        with self.assertRaises(ValidationError):
            self.save()

    def test_export_contains_private_revision_and_approval_history(self):
        from resume.services.data_export import build_export_zip
        self.approve_resume()
        approval = self.approve()
        self.save()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'backup.zip')
            build_export_zip(self.owner, path)
            with zipfile.ZipFile(path) as archive:
                revisions = json.loads(archive.read('data/cover_letter_revisions.json'))
                self.assertEqual(len(revisions), 2)
                approvals = json.loads(archive.read('data/cover_letter_approvals.json'))
                self.assertEqual(approvals[0]['id'], approval.pk)
            build_export_zip(self.other, path)
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(json.loads(archive.read('data/cover_letter_revisions.json')), [])

    def test_history_pdf_owner_scope_and_preserved_download(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            render_letter_pdf(self.owner, self.resume.pk, letter_id=self.letter.pk, version=1)
            self.save()
            url = reverse('cover_letter_revision_pdf', args=[self.resume.pk, 1])
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(b''.join(response.streaming_content).startswith(b'%PDF'))
            self.client.force_login(self.other)
            self.assertEqual(self.client.get(url).status_code, 404)

    @patch('resume.views.OpenRouterService')
    def test_generation_preserves_history_and_snapshots_inputs(self, service):
        service.return_value.generate_cover_letter.return_value = {
            'content': 'Dear team,\nGenerated new letter.', 'prompt_tokens': 10, 'completion_tokens': 20, 'cost_usd': 0}
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            response = self.client.post(reverse('generate_cover_letter', args=[self.resume.pk]), {'model_id': 'test/model'})
        self.assertEqual(response.status_code, 302)
        self.letter.refresh_from_db()
        self.assertEqual(self.letter.revision_number, 2)
        generated = self.letter.revisions.get(number=2)
        self.assertEqual(generated.generation_inputs['resume_content'], self.resume.content)
        self.assertEqual(generated.generation_inputs['model'], 'test/model')
        self.assertEqual(self.letter.revisions.get(number=1).content, 'Dear team,\nI built tools.')

    @patch('resume.views.OpenRouterService')
    def test_generation_conflict_returns_recoverable_text_without_overwrite(self, service):
        def generate(**kwargs):
            self.save('Newer manual draft')
            return {'content': 'Paid generated result', 'prompt_tokens': 10, 'completion_tokens': 20, 'cost_usd': 0}
        service.return_value.generate_cover_letter.side_effect = generate
        response = self.client.post(reverse('generate_cover_letter', args=[self.resume.pk]), {'model_id': 'test/model'})
        self.assertContains(response, 'Paid generated result', status_code=409)
        self.letter.refresh_from_db()
        self.assertEqual(self.letter.content, 'Newer manual draft')

    def test_browser_crlf_does_not_prevent_review_of_unchanged_letter(self):
        self.approve_resume()
        response = self.client.post(self.url, {'letter_id': self.letter.pk, 'version': 1, 'resume_version': 1,
            'content': self.letter.content.replace('\n', '\r\n'), 'rationale': 'Checked source', 'action': 'approve'})
        self.assertRedirects(response, self.url)
        self.assertEqual(CoverLetterApproval.objects.count(), 1)

    @patch('resume.cover_letter_views.render_letter_pdf', side_effect=RuntimeError('Renderer unavailable'))
    def test_editor_render_failure_preserves_draft_and_shows_next_action(self, render_pdf):
        response = self.client.post(self.url, {'letter_id': self.letter.pk, 'version': 1, 'resume_version': 1,
            'content': self.letter.content, 'action': 'pdf'})
        self.assertContains(response, 'The saved letter is preserved')
        self.letter.refresh_from_db()
        self.assertEqual(self.letter.revision_number, 1)


class CoverLetterUsesPrimaryModelTests(TestCase):
    """Cover letters come from the primary model, never the utility model."""

    setUp = CoverLetterRevisionTests.setUp

    def _generate(self, service, **post):
        service.return_value.generate_cover_letter.return_value = {
            'content': 'Dear team, New.', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0}
        with tempfile.TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            return self.client.post(reverse('generate_cover_letter', args=[self.resume.pk]), post)

    @patch('resume.views.OpenRouterService')
    def test_uses_the_primary_model_even_when_a_utility_model_is_set(self, service):
        AppSettings.set('default_model', 'main/model', user=self.owner)
        AppSettings.set('utility_model', 'cheap/utility', user=self.owner)

        self._generate(service)

        self.assertEqual(service.return_value.generate_cover_letter.call_args.kwargs['model_id'], 'main/model')
        self.letter.refresh_from_db()
        self.assertEqual(self.letter.revisions.get(number=2).generation_inputs['model'], 'main/model')

    @patch('resume.views.OpenRouterService')
    def test_does_not_fall_back_to_the_utility_model_when_no_primary_is_set(self, service):
        AppSettings.set('default_model', '', user=self.owner)
        AppSettings.set('utility_model', 'cheap/utility', user=self.owner)

        self._generate(service)

        service.return_value.generate_cover_letter.assert_not_called()


class CoverLetterPromptTests(TestCase):
    """The prompt is the product here: pin the parts that make a letter sound human."""

    def _messages(self, **kwargs):
        from unittest.mock import patch as _patch
        from resume.services.openrouter import OpenRouterService
        service = OpenRouterService.__new__(OpenRouterService)
        with _patch.object(OpenRouterService, '_call_model', return_value={
                'content': 'x', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0}) as call:
            service.generate_cover_letter('RESUME', 'JD', 'm', company_name='Acme', job_title='Analyst', **kwargs)
        return call.call_args.args[0], call.call_args.kwargs

    def test_standard_prompt_asks_for_a_short_plain_recruiter_letter(self):
        (system, user), options = self._messages()
        prompt = user['content']

        self.assertIn('Three short paragraphs', prompt)
        self.assertIn('180 to 250 words', prompt)
        self.assertIn('recruiter', prompt)
        self.assertIn('Best regards,', prompt)           # closing the renderer styles as a sign-off
        self.assertNotIn('expert', system['content'].lower())
        self.assertGreaterEqual(options['temperature'], 0.5)

    def test_voice_rules_ban_stock_ai_wording_and_invention(self):
        (_, user), _ = self._messages()
        prompt = user['content']

        for banned in ('I am writing to', 'passionate', 'leverage', 'proven track record', 'delve',
                       'No em dashes', 'rhetorical questions'):
            self.assertIn(banned, prompt)
        self.assertIn('do not invent', prompt.lower())
        self.assertIn('missing qualifications', prompt)

    def test_government_variant_keeps_its_structure_and_the_same_voice(self):
        (_, user), _ = self._messages(is_government_job=True)
        prompt = user['content']

        self.assertIn('Exactly 4 short paragraphs', prompt)
        self.assertIn('essential qualifications', prompt)
        self.assertIn('Voice and honesty rules', prompt)

    def test_candidate_background_is_included_when_given(self):
        (_, user), _ = self._messages(user_story='Ex-teacher turned analyst')

        self.assertIn('CANDIDATE BACKGROUND:\nEx-teacher turned analyst', user['content'])
