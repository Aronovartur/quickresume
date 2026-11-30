import base64
from datetime import date, timedelta
from email import message_from_bytes
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, ApplicationLogEntry, GmailConnection, GmailUpdateProposal, JobDescription
from resume.services.gmail import GmailClient
from surveillance.models import Company

from .services.deletion_request import (
    draft_deletion_reminder, draft_deletion_request, guess_recipients, parse_addresses, registrable_domain,
    reminder_due_on,
)


class DeletionRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u', password='x', first_name='Ada', last_name='Lovelace')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd, stage='rejected')
        self.client.force_login(self.user)
        self.detail = reverse('application_detail', args=[self.application.pk])

    def test_draft_uses_application_facts_and_makes_no_external_calls(self):
        draft = draft_deletion_request(self.application, self.user)
        self.assertIn('Engineer', draft['subject'])
        for text in ('Acme', 'Engineer', 'Ada Lovelace', 'delete', 'apply fresh', 'Ontario', 'PIPEDA'):
            self.assertIn(text, draft['body'])
        self.assertNotIn('GDPR', draft['body'])
        self.assertEqual(draft['recipient'], '')

    def test_recipient_is_only_suggested_for_a_known_company_domain(self):
        Company.objects.create(name='Acme', website_url='https://www.acme.com')
        self.assertEqual(draft_deletion_request(self.application, self.user)['recipient'], 'privacy@acme.com')

    def test_card_shown_only_for_rejected_applications(self):
        self.assertContains(self.client.get(self.detail), 'Request Data Deletion')
        self.application.stage = 'applied'
        self.application.save()
        self.assertNotContains(self.client.get(self.detail), 'Request Data Deletion')

    def test_mark_sent_logs_once(self):
        url = reverse('analysis_deletion_request_sent', args=[self.application.pk])
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(ApplicationLogEntry.objects.filter(application=self.application).count(), 1)
        self.assertContains(self.client.get(self.detail), 'badge-green">Sent')

    def test_reminder_waits_30_days_then_appears(self):
        self.client.post(reverse('analysis_deletion_request_sent', args=[self.application.pk]))
        response = self.client.get(self.detail)
        self.assertContains(response, 'A firmer reminder will appear here on')
        self.assertNotContains(response, 'Privacy Commissioner')

        ApplicationLogEntry.objects.filter(application=self.application).update(
            created_at=timezone.now() - timedelta(days=31),
        )
        response = self.client.get(self.detail)
        self.assertNotContains(response, 'A firmer reminder will appear here on')
        self.assertContains(response, 'Reminder: no reply after 30 days')
        self.assertContains(response, 'Office of the Privacy Commissioner of Canada')

    def test_reminder_draft_mentions_original_date_and_role(self):
        draft = draft_deletion_reminder(self.application, self.user, date(2026, 10, 1))
        self.assertIn('October 1, 2026', draft['body'])
        self.assertIn('Engineer', draft['body'])
        self.assertIn('Acme', draft['body'])
        self.assertEqual(reminder_due_on(date(2026, 10, 1)), date(2026, 10, 31))

    def test_mark_sent_requires_ownership(self):
        other = User.objects.create_user('o', password='x')
        self.client.force_login(other)
        response = self.client.post(reverse('analysis_deletion_request_sent', args=[self.application.pk]))
        self.assertEqual(response.status_code, 404)


class RecipientGuessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('g', password='x')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=self.jd, stage='rejected')

    def test_stored_company_domain_gives_to_and_cc(self):
        Company.objects.create(name='Acme', website_url='https://www.acme.com')
        to, cc = guess_recipients(self.application)
        self.assertEqual(to, 'privacy@acme.com')
        self.assertEqual(cc, ['careers@acme.com'])

    def test_job_posting_host_is_used_only_when_it_is_the_company(self):
        self.jd.url = 'https://careers.acme.com/jobs/1'
        self.jd.save()
        self.assertEqual(guess_recipients(self.application)[0], 'privacy@acme.com')
        self.jd.url = 'https://boards.greenhouse.io/acme/jobs/1'
        self.jd.save()
        self.assertEqual(guess_recipients(self.application), ('', []))

    def proposal(self, sender, **extra):
        return GmailUpdateProposal.objects.create(
            owner=extra.pop('owner', self.user), email_address='me@gmail.com',
            gmail_message_id=sender, application=self.application, sender=sender,
            received_at=timezone.now(), **extra,
        )

    def test_rejection_email_sender_gives_the_domain(self):
        self.proposal('Acme Recruiting <no-reply@talent.mail.acme.com>', proposed_stage='rejected')
        self.assertEqual(guess_recipients(self.application), ('privacy@acme.com', ['careers@acme.com']))

    def test_sender_beats_stored_company_domain(self):
        Company.objects.create(name='Acme', website_url='https://acme-old.com')
        self.proposal('jobs@acme.com')
        self.assertEqual(guess_recipients(self.application)[0], 'privacy@acme.com')

    def test_hiring_platform_free_mail_and_unrelated_senders_are_ignored(self):
        for sender in ('no-reply@us.greenhouse-mail.io', 'Sam <sam.recruiter@gmail.com>',
                       'jobs@randomstaffing.com', 'garbage', ''):
            self.proposal(sender)
        self.assertEqual(guess_recipients(self.application), ('', []))

    def test_another_users_email_is_never_used(self):
        other = User.objects.create_user('stranger', password='x')
        self.proposal('jobs@acme.com', owner=other)
        self.assertEqual(guess_recipients(self.application), ('', []))

    def test_registrable_domain(self):
        self.assertEqual(registrable_domain('mail.talent.acme.com'), 'acme.com')
        self.assertEqual(registrable_domain('acme.com'), 'acme.com')
        self.assertEqual(registrable_domain('hr.acme.co.uk'), 'acme.co.uk')
        self.assertEqual(registrable_domain(''), '')

    def test_no_domain_guesses_nothing(self):
        self.assertEqual(guess_recipients(self.application), ('', []))

    def test_parse_addresses_dedupes_and_lowercases(self):
        self.assertEqual(parse_addresses('A@x.com, b@x.com; a@x.com\n'), ['a@x.com', 'b@x.com'])
        self.assertEqual(parse_addresses(''), [])

    def test_parse_addresses_rejects_a_typo_instead_of_dropping_it(self):
        with self.assertRaises(ValueError):
            parse_addresses('ok@x.com, not-an-email')


class SendDeletionRequestTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('s', password='x', first_name='Ada', last_name='Lovelace')
        jd = JobDescription.objects.create(owner=self.user, title='Engineer', company='Acme', content='JD')
        self.application = Application.objects.create(owner=self.user, job_description=jd, stage='rejected')
        GmailConnection.objects.create(
            user=self.user, email_address='ada@gmail.com', access_token='a', refresh_token='r',
            token_expires_at=timezone.now() + timedelta(hours=1),
        )
        self.client.force_login(self.user)
        self.detail = reverse('application_detail', args=[self.application.pk])
        self.send = reverse('analysis_deletion_request_send', args=[self.application.pk, 'request'])
        self.remind = reverse('analysis_deletion_request_send', args=[self.application.pk, 'reminder'])
        patcher = patch('analysis.views.GmailClient')
        self.gmail = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def log(self):
        return list(self.application.log_entries.values_list('content', flat=True))

    def test_send_uses_template_not_form_text_and_logs(self):
        self.client.post(self.send, {
            'to': 'Privacy@acme.com', 'cc': 'legal@acme.com, privacy@acme.com',
            'subject': 'INJECTED', 'body': 'INJECTED',
        })
        to, cc, subject, body = self.gmail.send_message.call_args.args
        self.assertEqual((to, cc), (['privacy@acme.com'], ['legal@acme.com']))
        self.assertIn('Engineer', subject)
        self.assertNotIn('INJECTED', subject + body)
        self.assertIn('Ada Lovelace', body)
        self.assertTrue(self.log()[0].startswith('Sent data deletion request to privacy@acme.com (cc: legal@acme.com)'))

    def test_second_send_is_refused(self):
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.assertEqual(self.gmail.send_message.call_count, 1)
        self.assertEqual(len(self.log()), 1)

    def test_failed_send_logs_nothing_and_can_be_retried(self):
        self.gmail.send_message.side_effect = RuntimeError('boom')
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.assertEqual(self.log(), [])
        self.gmail.send_message.side_effect = None
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.assertEqual(len(self.log()), 1)

    def test_bad_input_sends_nothing(self):
        for data in ({'to': ''}, {'to': 'nope'}, {'to': 'a@x.com', 'cc': 'b@x.com, oops'},
                     {'to': 'a@x.com', 'cc': 'b@x.com c@x.com d@x.com e@x.com f@x.com g@x.com'}):
            self.client.post(self.send, data)
        self.gmail.send_message.assert_not_called()
        self.assertEqual(self.log(), [])

    def test_no_gmail_connection_sends_nothing(self):
        GmailConnection.objects.all().delete()
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.gmail.send_message.assert_not_called()
        self.assertNotContains(self.client.get(self.detail), 'Send with Gmail')

    def test_only_owner_and_only_rejected_and_only_known_kinds(self):
        other = User.objects.create_user('o2', password='x')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.send, {'to': 'a@x.com'}).status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.post(reverse('analysis_deletion_request_send', args=[self.application.pk, 'x']),
                             {'to': 'a@x.com'}).status_code, 404)
        self.application.stage = 'applied'
        self.application.save()
        self.assertEqual(self.client.post(self.send, {'to': 'a@x.com'}).status_code, 404)
        self.gmail.send_message.assert_not_called()

    def test_reminder_needs_the_request_first_then_sends_once(self):
        self.client.post(self.remind, {'to': 'privacy@acme.com'})
        self.gmail.send_message.assert_not_called()
        self.client.post(self.send, {'to': 'privacy@acme.com'})
        self.client.post(self.remind, {'to': 'privacy@acme.com'})
        self.client.post(self.remind, {'to': 'privacy@acme.com'})
        self.assertEqual(self.gmail.send_message.call_count, 2)
        self.assertIn('Privacy Commissioner', self.gmail.send_message.call_args.args[3])
        self.assertEqual(sum(c.startswith('Sent data deletion reminder') for c in self.log()), 1)

    def test_card_offers_send_button_with_prefilled_guesses(self):
        Company.objects.create(name='Acme', website_url='https://acme.com')
        response = self.client.get(self.detail)
        self.assertContains(response, 'Send with Gmail')
        self.assertContains(response, 'value="privacy@acme.com"')
        self.assertContains(response, 'value="careers@acme.com"')


class GmailSendMessageTests(TestCase):
    def test_builds_raw_message_with_cc_and_posts_it(self):
        conn = GmailConnection(access_token='a', refresh_token='r', token_expires_at=timezone.now() + timedelta(hours=1))
        with patch('resume.services.gmail.requests.post') as post:
            post.return_value = MagicMock(ok=True, json=lambda: {'id': 'm1'})
            message_id = GmailClient(conn).send_message(['to@x.com'], ['cc@x.com'], 'Hi there', 'Body text')
        self.assertEqual(message_id, 'm1')
        self.assertTrue(post.call_args.args[0].endswith('/messages/send'))
        raw = base64.urlsafe_b64decode(post.call_args.kwargs['json']['raw'])
        parsed = message_from_bytes(raw)
        self.assertEqual((parsed['To'], parsed['Cc'], parsed['Subject']), ('to@x.com', 'cc@x.com', 'Hi there'))
        self.assertIn('Body text', parsed.get_payload())

    def test_http_error_raises_runtime_error(self):
        conn = GmailConnection(access_token='a', refresh_token='r', token_expires_at=timezone.now() + timedelta(hours=1))
        with patch('resume.services.gmail.requests.post') as post:
            post.return_value = MagicMock(ok=False, status_code=403, text='forbidden')
            with self.assertRaises(RuntimeError):
                GmailClient(conn).send_message(['to@x.com'], [], 'S', 'B')
