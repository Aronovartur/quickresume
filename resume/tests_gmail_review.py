from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, AppSettings, GmailConnection, GmailUpdateProposal, JobDescription
from resume.services.applications import transition_application
from resume.services.gmail import sync_gmail_for_user, GmailClient
from resume.services.gmail_review import accept_proposal, dismiss_proposal, undo_proposal


class GmailReviewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('review-owner')
        self.other = User.objects.create_user('review-other')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='Job')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd, stage='applied')
        self.connection = GmailConnection.objects.create(user=self.user, email_address='candidate@example.com', refresh_token='test')
        self.proposal = GmailUpdateProposal.objects.create(owner=self.user, email_address=self.connection.email_address,
            gmail_message_id='m1', application=self.app, suggested_application_id=self.app.pk,
            observed_stage='applied', proposed_stage='interview', summary='Interview invitation.',
            rationale='Recruiter offers interview times.', subject='Acme interview', received_at=timezone.now())
        self.client.force_login(self.user)

    def accept(self, stage='interview', regression=False):
        self.app.refresh_from_db()
        return accept_proposal(self.proposal.pk, self.user, self.app.pk, stage,
                               [self.app.stage, self.app.stage_changed_at.isoformat()], regression)

    @patch('resume.services.gmail._classify_emails_batch')
    @patch('resume.services.gmail.GmailClient')
    def test_sync_only_proposes_and_deduplicates_even_after_reconnect(self, client_cls, classify):
        AppSettings.set('gmail_auto_accept', '0', user=self.user)
        client = client_cls.return_value
        client.list_message_ids.return_value = ['new-message', 'new-message']
        client.get_message.return_value = {'id': 'new-message', 'from': 'Acme', 'subject': 'Engineer update', 'internal_date': timezone.now()}
        classify.return_value = [{'application_id': self.app.pk, 'new_stage': 'rejected', 'summary': 'Not selected.', 'reasoning': 'Employer declined.'}]
        counts = sync_gmail_for_user(self.user, 'test/model')
        self.assertEqual(counts['proposed'], 1)
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'applied')
        self.assertFalse(self.app.events.exists())
        client.move_to_label.assert_not_called()
        client.file_message.assert_not_called()
        self.connection.delete()
        GmailConnection.objects.create(user=self.user, email_address='candidate@example.com', refresh_token='reconnected')
        counts = sync_gmail_for_user(self.user, 'test/model')
        self.assertEqual(counts['proposed'], 0)
        self.assertEqual(GmailUpdateProposal.objects.count(), 2)

    @patch('resume.services.gmail._classify_emails_batch')
    @patch('resume.services.gmail.GmailClient')
    def test_sync_auto_accepts_forward_move_but_holds_regression(self, client_cls, classify):
        client = client_cls.return_value
        client.list_message_ids.return_value = ['fwd', 'back']
        client.get_message.side_effect = lambda mid: {'id': mid, 'from': 'Acme', 'subject': 'Engineer update', 'internal_date': timezone.now()}
        classify.return_value = [
            {'application_id': self.app.pk, 'new_stage': 'interview', 'summary': 'Interview.'},
            {'application_id': self.app.pk, 'new_stage': 'saved', 'summary': 'Odd.'},
        ]
        sync_gmail_for_user(self.user, 'test/model')
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'interview')
        self.assertEqual(GmailUpdateProposal.objects.get(gmail_message_id='fwd').status, 'accepted')
        self.assertEqual(GmailUpdateProposal.objects.get(gmail_message_id='back').status, 'pending')

    @patch('resume.services.gmail._classify_emails_batch')
    @patch('resume.services.gmail.GmailClient')
    def test_unmatched_message_waits_for_manual_match(self, client_cls, classify):
        client_cls.return_value.list_message_ids.return_value = ['unmatched']
        client_cls.return_value.get_message.return_value = {'id': 'unmatched', 'from': 'Acme', 'subject': 'Engineer update', 'internal_date': timezone.now()}
        classify.return_value = [{'application_id': 99999, 'new_stage': ['bad'], 'summary': None}]
        sync_gmail_for_user(self.user, 'test/model')
        proposal = GmailUpdateProposal.objects.get(gmail_message_id='unmatched')
        self.assertIsNone(proposal.application_id)
        self.assertEqual(proposal.status, 'pending')
        self.assertEqual(proposal.proposed_stage, '')

    def test_accept_and_duplicate_accept_preserve_one_event_and_log(self):
        first = self.accept()
        self.accept()
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'interview')
        self.assertEqual(self.app.events.filter(source='gmail').count(), 1)
        self.assertEqual(self.app.log_entries.count(), 1)
        self.assertEqual(first.accepted_event.actor_id, self.user.pk)
        self.assertEqual(first.accepted_stage, 'interview')

    def test_stale_approval_and_regression_require_review(self):
        old_state = [self.app.stage, self.app.stage_changed_at.isoformat()]
        transition_application(self.app, 'offer', source='manual', actor=self.user)
        with self.assertRaisesRegex(ValidationError, 'changed since'):
            accept_proposal(self.proposal.pk, self.user, self.app.pk, 'interview', old_state)
        with self.assertRaisesRegex(ValidationError, 'backwards'):
            self.accept()
        self.accept(regression=True)
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'interview')

    def test_undo_is_an_event_and_duplicate_undo_is_idempotent(self):
        accepted = self.accept()
        undone = undo_proposal(self.proposal.pk, self.user)
        undo_proposal(self.proposal.pk, self.user)
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'applied')
        self.assertEqual(self.app.events.filter(source='gmail').count(), 2)
        self.assertEqual(undone.undo_event.from_stage, 'interview')
        self.assertEqual(undone.undo_event.to_stage, accepted.accepted_event.from_stage)
        self.assertEqual(self.app.log_entries.count(), 1)

    def test_undo_refuses_newer_events_even_if_stage_returned_to_same_value(self):
        self.accept()
        transition_application(self.app, 'offer', source='manual', actor=self.user)
        transition_application(self.app, 'interview', source='manual', actor=self.user)
        with self.assertRaisesRegex(ValidationError, 'newer stage event'):
            undo_proposal(self.proposal.pk, self.user)

    def test_undo_back_to_rejected_does_not_launch_new_analysis(self):
        Application.objects.filter(pk=self.app.pk).update(stage='rejected')
        self.accept(regression=True)
        with patch('resume.services.applications.queue_analysis_for_application') as gap, patch(
            'resume.services.applications.queue_post_mortem_for_application') as retrospective:
            undo_proposal(self.proposal.pk, self.user)
            gap.assert_not_called()
            retrospective.assert_not_called()
        self.app.refresh_from_db()
        self.assertEqual(self.app.stage, 'rejected')

    def test_dismissed_proposal_cannot_be_accepted(self):
        dismiss_proposal(self.proposal.pk, self.user)
        with self.assertRaisesRegex(ValidationError, 'closed'):
            self.accept()
        self.assertFalse(self.app.events.exists())

    @patch('resume.services.gmail_review.GmailClient')
    def test_filing_is_off_by_default(self, gmail):
        with self.captureOnCommitCallbacks(execute=True), patch('resume.services.applications.launch_analysis_queue_worker'):
            self.accept(stage='rejected')
        gmail.assert_not_called()

    @patch('resume.services.gmail_review.GmailClient')
    def test_labeling_does_not_archive_unless_configured(self, gmail):
        AppSettings.set('gmail_label_rejections', '1', user=self.user)
        gmail.return_value.get_or_create_label.return_value = 'label-id'
        with self.captureOnCommitCallbacks(execute=True), patch('resume.services.applications.launch_analysis_queue_worker'):
            self.accept(stage='rejected')
            self.accept(stage='rejected')
        gmail.return_value.file_message.assert_called_once_with('m1', ['label-id'], archive=False)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.filing_status, 'completed')

    @patch('resume.services.gmail_review.GmailClient')
    def test_archive_does_not_create_label_and_failure_preserves_acceptance(self, gmail):
        AppSettings.set('gmail_archive_rejections', '1', user=self.user)
        gmail.return_value.file_message.side_effect = RuntimeError('Mailbox unavailable')
        with self.captureOnCommitCallbacks(execute=True), patch('resume.services.applications.launch_analysis_queue_worker'):
            self.accept(stage='rejected')
        gmail.return_value.get_or_create_label.assert_not_called()
        gmail.return_value.file_message.assert_called_once_with('m1', [], archive=True)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, 'accepted')
        self.assertEqual(self.proposal.filing_status, 'failed')

    def test_review_form_token_and_owner_boundaries(self):
        url = reverse('gmail_review_detail', args=[self.proposal.pk])
        page = self.client.get(url)
        token = page.context['form'].initial['state_token']
        data = {'application': self.app.pk, 'stage': 'interview', 'state_token': token}
        response = self.client.post(url, {**data, 'state_token': 'forged'})
        self.assertContains(response, 'Reload the page')
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, 'pending')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.assertNotContains(self.client.get(reverse('gmail_reviews')), 'Acme interview')
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.get(reverse('gmail_review_decision', args=[self.proposal.pk, 'undo'])).status_code, 405)

    @patch('resume.services.gmail.requests.post')
    def test_native_filing_payload_keeps_label_and_archive_independent(self, post):
        with patch.object(GmailClient, '_headers', return_value={}), patch.object(GmailClient, '_ensure_valid_token'):
            GmailClient(self.connection).file_message('m1', ['label'], archive=False)
        self.assertEqual(post.call_args.kwargs['json'], {'addLabelIds': ['label'], 'removeLabelIds': []})
