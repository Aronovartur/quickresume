import datetime
import io
import importlib
import json
import tempfile
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from advisor.services.tools import get_resume_jd_context
from analysis.services.post_mortem import build_messages
from resume.models import Application, CoverLetter, GmailConnection, JobDescription, MasterResume, TailoredResume
from resume.services.applications import record_submission, transition_application
from resume.services.data_export import build_export_zip
from resume.services.gmail import sync_gmail_for_user
from resume.models import AppSettings


class ApplicationHistoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('candidate')
        self.other = User.objects.create_user('other')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='Original JD')
        self.application = Application.objects.create(owner=self.user, job_description=self.jd, stage='resume_ready')
        self.resume = TailoredResume.objects.create(
            owner=self.user, application=self.application, content='Original resume', model_used='test/model',
            system_prompt='Original prompt',
        )
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.settings_override = override_settings(MEDIA_ROOT=self.media.name)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.resume.pdf_file.save('original.pdf', ContentFile(b'%PDF-original'))
        self.client.force_login(self.user)

    def record(self, **overrides):
        data = dict(actor=self.user, submitted_on=timezone.localdate(), destination='Employer portal',
                    confirmation_id=uuid.uuid4(), resume=self.resume)
        data.update(overrides)
        return record_submission(self.application, **data)

    def test_transition_records_actor_and_prior_state_without_inventing_history(self):
        event = transition_application(self.application, 'interview', source='manual', actor=self.user)
        self.assertEqual((event.from_stage, event.to_stage, event.actor_id), ('resume_ready', 'interview', self.user.pk))
        baseline = self.application.events.get(source='baseline')
        self.assertEqual(baseline.from_stage, '')
        self.assertIn('unknown', baseline.reason)
        self.assertFalse(self.application.submissions.exists())

    def test_migration_records_only_observed_state_for_existing_applications(self):
        migration = importlib.import_module('resume.migrations.0031_application_history_submissions')
        migration.record_existing_states(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        baseline = self.application.events.get()
        self.assertEqual(baseline.source, 'baseline')
        self.assertEqual(baseline.to_stage, 'resume_ready')
        self.assertEqual(baseline.from_stage, '')
        self.assertFalse(self.application.submissions.exists())

    def test_noop_does_not_record_an_event(self):
        self.assertIsNone(transition_application(self.application, 'resume_ready', source='manual', actor=self.user))
        self.assertFalse(self.application.events.exists())

    def test_stale_generation_cannot_regress_newer_stage(self):
        Application.objects.filter(pk=self.application.pk).update(stage='interview')
        event = transition_application(self.application, 'resume_ready', source='generation', expected_stage='saved')
        self.assertIsNone(event)
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'interview')

    def test_stage_correction_preserves_history(self):
        transition_application(self.application, 'interview', source='manual', actor=self.user)
        transition_application(self.application, 'applied', source='manual', actor=self.user)
        self.assertEqual(list(self.application.events.exclude(source='baseline').order_by('pk').values_list('to_stage', flat=True)), ['interview', 'applied'])

    def test_same_gmail_reference_cannot_replay_after_a_manual_correction(self):
        transition_application(self.application, 'interview', source='gmail', reference='message-1')
        transition_application(self.application, 'applied', source='manual', actor=self.user)
        self.assertIsNone(transition_application(self.application, 'interview', source='gmail', reference='message-1'))
        self.assertEqual(self.application.stage, 'applied')

    def test_actor_ownership_is_checked(self):
        with self.assertRaises(ValidationError):
            transition_application(self.application, 'interview', source='manual', actor=self.other)
        with self.assertRaises(ValidationError):
            self.record(actor=self.other)

    def test_confirmed_submission_preserves_packet_after_source_edit_and_delete(self):
        letter = CoverLetter.objects.create(tailored_resume=self.resume, content='Original letter', model_used='test/model')
        letter.pdf_file.save('letter.pdf', ContentFile(b'%PDF-letter'))
        submission = self.record(cover_letter=letter)
        self.resume.content = 'Edited resume'
        self.resume.save()
        self.resume.pdf_file.save('changed.pdf', ContentFile(b'%PDF-edited'))
        self.jd.content = 'Edited JD'
        self.jd.save()
        self.resume.delete()
        submission.refresh_from_db()
        self.assertIsNone(submission.resume_id)
        self.assertEqual(submission.snapshot['resume']['content'], 'Original resume')
        self.assertEqual(submission.snapshot['cover_letter']['content'], 'Original letter')
        self.assertEqual(submission.snapshot['job_description']['content'], 'Original JD')
        with submission.resume_pdf.open('rb') as pdf:
            self.assertEqual(pdf.read(), b'%PDF-original')
        with submission.cover_letter_pdf.open('rb') as pdf:
            self.assertEqual(pdf.read(), b'%PDF-letter')
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'applied')

    def test_repeated_confirmation_is_idempotent(self):
        token = uuid.uuid4()
        first = self.record(confirmation_id=token)
        second = self.record(confirmation_id=token)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(self.application.submissions.count(), 1)
        self.assertEqual(self.application.events.filter(source='submission').count(), 1)

    def test_recording_historical_submission_preserves_current_interview_stage(self):
        transition_application(self.application, 'interview', source='manual', actor=self.user)
        self.record(submitted_on=timezone.localdate() - datetime.timedelta(days=7))
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'interview')

    def test_external_or_unknown_document_is_explicit_and_not_replaced_with_latest_draft(self):
        self.record(resume=None)
        context = get_resume_jd_context(application_id=self.application.pk, session=SimpleNamespace(owner=self.user))
        self.assertIsNone(context['resume'])
        retrospective = build_messages(self.application)[1]['content']
        self.assertIn('Submitted resume version not recorded', retrospective)
        self.assertNotIn('Original resume', retrospective)

    def test_advisor_and_retrospective_use_submitted_material(self):
        self.record()
        TailoredResume.objects.create(owner=self.user, application=self.application, content='Later draft', model_used='test/model')
        context = get_resume_jd_context(application_id=self.application.pk, session=SimpleNamespace(owner=self.user))
        self.assertEqual(context['resume'], 'Original resume')
        self.assertEqual(context['context_source'], 'confirmed_submission')
        retrospective = build_messages(self.application)[1]['content']
        self.assertIn('Original resume', retrospective)
        self.assertNotIn('Later draft', retrospective)

    def test_missing_pdf_does_not_create_a_partial_submission(self):
        Path(self.resume.pdf_file.path).unlink()
        with self.assertRaisesMessage(ValidationError, 'missing'):
            self.record()
        self.assertFalse(self.application.submissions.exists())
        self.assertFalse(self.application.events.exists())

    def test_rollback_removes_copied_files_and_events(self):
        with patch('resume.services.applications.transition_application', side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):
                self.record()
        self.assertFalse(self.application.submissions.exists())
        self.assertFalse(self.application.events.exists())
        self.assertEqual(list(Path(self.media.name).glob('submissions/*.pdf')), [])

    def test_submission_form_is_explicit_and_repeat_post_does_not_duplicate(self):
        letter = CoverLetter.objects.create(tailored_resume=self.resume, content='Letter', model_used='test/model')
        url = reverse('application_submit', args=[self.application.pk])
        response = self.client.get(url)
        self.assertContains(response, f'Resume #{self.resume.pk}')
        self.assertContains(response, f'Cover letter #{letter.pk} for resume #{self.resume.pk}')
        self.assertFalse(self.application.submissions.exists())
        data = {'confirmation_id': response.context['form'].initial['confirmation_id'],
                'submitted_on': timezone.localdate().isoformat(), 'destination': 'Employer portal',
                'resume': self.resume.pk}
        for _ in range(2):
            self.assertRedirects(self.client.post(url, data), reverse('application_detail', args=[self.application.pk]))
        self.assertEqual(self.application.submissions.count(), 1)
        detail = self.client.get(reverse('application_detail', args=[self.application.pk]))
        self.assertContains(detail, 'Confirmed submissions')
        self.assertContains(detail, 'Submitted resume PDF')
        self.assertContains(detail, 'Stage history')

    def test_future_submission_and_foreign_resume_are_rejected(self):
        foreign_jd = JobDescription.objects.create(owner=self.other, title='Private', content='Private')
        foreign_app = Application.objects.create(owner=self.other, job_description=foreign_jd)
        foreign_resume = TailoredResume.objects.create(owner=self.other, application=foreign_app, content='Private', model_used='test/model')
        url = reverse('application_submit', args=[self.application.pk])
        for data in [
            {'submitted_on': (timezone.localdate() + datetime.timedelta(days=1)).isoformat(), 'resume': self.resume.pk},
            {'submitted_on': timezone.localdate().isoformat(), 'resume': foreign_resume.pk},
        ]:
            response = self.client.post(url, dict(data, confirmation_id=uuid.uuid4(), destination='Portal'))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context['form'].errors)
        self.assertFalse(self.application.submissions.exists())
        with self.assertRaises(ValidationError):
            self.record(resume=foreign_resume)

    def test_other_user_cannot_read_or_record_submission(self):
        submission = self.record()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse('submission_download', args=[submission.pk, 'resume'])).status_code, 404)
        url = reverse('application_submit', args=[self.application.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {}).status_code, 404)

    def test_owner_can_download_preserved_pdf_without_changing_stage(self):
        submission = self.record()
        transition_application(self.application, 'interview', source='manual', actor=self.user)
        response = self.client.get(reverse('submission_download', args=[submission.pk, 'resume']))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-original')
        self.application.refresh_from_db()
        self.assertEqual(self.application.stage, 'interview')

    def test_cover_letter_from_different_resume_cannot_be_attached(self):
        alternate = TailoredResume.objects.create(owner=self.user, application=self.application,
                                                  content='Alternate', model_used='test/model')
        letter = CoverLetter.objects.create(tailored_resume=alternate, content='Alternate letter', model_used='test/model')
        with self.assertRaises(ValidationError):
            self.record(cover_letter=letter)
        self.assertFalse(self.application.submissions.exists())

    def test_export_includes_preserved_submissions_and_history(self):
        self.record()
        dest = io.BytesIO()
        build_export_zip(self.user, dest)
        with zipfile.ZipFile(dest) as archive:
            submissions = json.loads(archive.read('data/submissions.json'))
            events = json.loads(archive.read('data/application_events.json'))
            self.assertEqual(len(submissions), 1)
            self.assertEqual(len(events), 2)
            self.assertEqual(archive.read(submissions[0]['resume_pdf']), b'%PDF-original')

    @patch('resume.services.gmail._classify_emails_batch')
    @patch('resume.services.gmail.GmailClient')
    def test_gmail_rejection_waits_for_review_before_history_and_analysis(self, client_class, classify):
        self.application.master_resume = MasterResume.objects.create(owner=self.user, name='Master', content='Source')
        self.application.save()
        GmailConnection.objects.create(user=self.user, refresh_token='test')
        AppSettings.set('gmail_auto_accept', '0', user=self.user)
        client = client_class.return_value
        client.list_message_ids.return_value = ['email-1']
        client.get_message.return_value = {'id': 'email-1', 'from': 'Acme recruiting', 'subject': 'Engineer application', 'internal_date': timezone.now()}
        classify.return_value = [{'application_id': self.application.pk, 'new_stage': 'rejected', 'summary': 'Not selected.'}]
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            counts = sync_gmail_for_user(self.user, 'test/model')
        from resume.models import GmailUpdateProposal
        proposal = GmailUpdateProposal.objects.get(owner=self.user)
        self.assertEqual(proposal.gmail_message_id, 'email-1')
        self.assertEqual(proposal.proposed_stage, 'rejected')
        self.assertEqual(counts['updated'], 0)
        self.assertEqual(counts['proposed'], 1)
        self.assertEqual(self.application.post_mortems.count(), 0)
        self.assertFalse(self.application.events.filter(source='gmail').exists())
        self.assertEqual(len(callbacks), 0)
