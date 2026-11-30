"""Propose-then-approve master resume edits: the chat and agent can suggest, only the owner applies."""
import json

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from advisor.models import AdvisorSession, AgentConnection, MasterResumeEdit
from advisor.services import resume_edits, tools
from resume.models import MasterResume

User = get_user_model()
RESUME = 'Summary\nBuilt things.\n\nExperience\n- Led a team of 5.\n- Cut costs by 10%.\n'


class Base(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('owner')
        self.other = User.objects.create_user('other')
        self.master = MasterResume.objects.create(owner=self.user, name='Main', content=RESUME)
        self.edits = [{'find': 'Led a team of 5.', 'replace': 'Led and mentored a team of 5.'}]

    def propose(self, **kwargs):
        args = dict(owner=self.user, master_resume_id=self.master.pk, edits=self.edits,
                    rationale='clearer', source='Advisor chat')
        args.update(kwargs)
        return resume_edits.propose(**args)


class ServiceTests(Base):
    def test_propose_does_not_change_resume(self):
        proposal = self.propose()
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)
        self.assertEqual(proposal.status, 'pending')

    def test_find_must_exist_exactly_once(self):
        with self.assertRaises(resume_edits.EditError):
            self.propose(edits=[{'find': 'not there', 'replace': 'x'}])
        self.master.content = RESUME + '- Led a team of 5.\n'
        self.master.save()
        with self.assertRaises(resume_edits.EditError):
            self.propose()

    def test_validation(self):
        for bad in ([], 'x', [{'find': '', 'replace': 'x'}],
                    [{'find': 'Built things.', 'replace': 'Built things.'}],
                    [{'find': 'Built things.', 'replace': 'x', 'extra': 1}],
                    [{'find': 5, 'replace': 'x'}],
                    [{'find': 'Built things.', 'replace': 'x'}] * 11):
            with self.assertRaises(resume_edits.EditError, msg=bad):
                self.propose(edits=bad)

    def test_other_users_resume_is_not_found(self):
        with self.assertRaises(resume_edits.EditError):
            self.propose(owner=self.other)

    def test_pending_cap(self):
        for _ in range(MasterResumeEdit.MAX_PENDING_PER_OWNER):
            self.propose()
        with self.assertRaises(resume_edits.EditError):
            self.propose()

    def test_approve_applies_and_undo_restores(self):
        proposal = self.propose()
        _, applied = resume_edits.approve(proposal)
        self.assertTrue(applied)
        self.master.refresh_from_db()
        self.assertIn('Led and mentored a team of 5.', self.master.content)
        resume_edits.undo(proposal)
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)

    def test_approve_twice_is_refused(self):
        proposal = self.propose()
        resume_edits.approve(proposal)
        with self.assertRaises(resume_edits.EditError):
            resume_edits.approve(proposal)

    def test_stale_proposal_is_not_applied(self):
        proposal = self.propose()
        self.master.content = 'Completely rewritten resume'
        self.master.save()
        _, applied = resume_edits.approve(proposal)
        self.assertFalse(applied)
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, 'Completely rewritten resume')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'stale')

    def test_undo_refused_after_later_change(self):
        proposal = self.propose()
        resume_edits.approve(proposal)
        self.master.refresh_from_db()
        self.master.content += 'more'
        self.master.save()
        with self.assertRaises(resume_edits.EditError):
            resume_edits.undo(proposal)

    def test_reject_leaves_resume(self):
        proposal = self.propose()
        resume_edits.reject(proposal)
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)


class ViewTests(Base):
    def setUp(self):
        super().setUp()
        self.client = Client()
        self.client.force_login(self.user)

    def test_page_lists_diff(self):
        self.propose()
        body = self.client.get(reverse('advisor_resume_edits')).content.decode()
        self.assertIn('Led and mentored a team of 5.', body)
        self.assertIn('Apply to resume', body)

    def test_approve_via_post(self):
        proposal = self.propose()
        self.client.post(reverse('advisor_resume_edit_decide', args=[proposal.pk, 'approve']))
        self.master.refresh_from_db()
        self.assertIn('mentored', self.master.content)

    def test_other_user_cannot_decide(self):
        proposal = self.propose()
        self.client.force_login(self.other)
        response = self.client.post(reverse('advisor_resume_edit_decide', args=[proposal.pk, 'approve']))
        self.assertEqual(response.status_code, 404)
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)

    def test_get_does_not_decide_and_unknown_action_404(self):
        proposal = self.propose()
        self.assertEqual(
            self.client.get(reverse('advisor_resume_edit_decide', args=[proposal.pk, 'approve'])).status_code, 405)
        self.assertEqual(
            self.client.post(reverse('advisor_resume_edit_decide', args=[proposal.pk, 'bogus'])).status_code, 404)


class ChatToolTests(Base):
    def setUp(self):
        super().setUp()
        self.session = AdvisorSession.objects.create(owner=self.user)

    def test_chat_tools_registered_and_propose_only(self):
        names = {s['function']['name'] for s in tools.TOOL_SCHEMAS}
        self.assertTrue({'get_master_resume', 'propose_master_resume_edit'} <= names)
        result = tools.dispatch_tool('propose_master_resume_edit', {
            'master_resume_id': self.master.pk, 'edits': self.edits}, self.session)
        self.assertEqual(result['status'], 'pending')
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)
        self.assertEqual(MasterResumeEdit.objects.get().source, 'Advisor chat')

    def test_chat_cannot_read_other_users_resume(self):
        theirs = MasterResume.objects.create(owner=self.other, name='X', content='OTHER SECRET')
        result = tools.dispatch_tool('get_master_resume', {'master_resume_id': theirs.pk}, self.session)
        self.assertIn('error', result)


class McpTests(Base):
    def call(self, key, name, arguments):
        response = Client().post('/mcp/', data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments}}),
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {key}')
        return response.json()['result']

    def test_scope_is_required_and_off_by_default(self):
        self.assertNotIn('resume', AgentConnection.DEFAULT_SCOPES)
        _, key = AgentConnection.issue(self.user, 'a', ['read', 'write', 'jobs', 'generate'])
        result = self.call(key, 'get_master_resume', {'master_resume_id': self.master.pk})
        self.assertTrue(result['isError'])
        self.assertNotIn('Led a team', json.dumps(result))

    def test_propose_through_mcp_needs_approval(self):
        _, key = AgentConnection.issue(self.user, 'laptop', ['resume'])
        read = self.call(key, 'get_master_resume', {'master_resume_id': self.master.pk})
        self.assertIn('Led a team of 5.', read['content'][0]['text'])
        result = self.call(key, 'propose_master_resume_edit', {
            'master_resume_id': self.master.pk, 'edits': self.edits, 'rationale': 'why'})
        self.assertFalse(result['isError'])
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, RESUME)
        proposal = MasterResumeEdit.objects.get()
        self.assertEqual(proposal.source, 'Agent "laptop"')
        self.assertEqual(proposal.status, 'pending')

    def test_other_users_resume_not_found(self):
        _, key = AgentConnection.issue(self.other, 'x', ['resume'])
        self.assertTrue(self.call(key, 'get_master_resume', {'master_resume_id': self.master.pk})['isError'])
        self.assertTrue(self.call(key, 'propose_master_resume_edit', {
            'master_resume_id': self.master.pk, 'edits': self.edits})['isError'])

    def test_invalid_edit_is_an_error_not_a_proposal(self):
        _, key = AgentConnection.issue(self.user, 'a', ['resume'])
        result = self.call(key, 'propose_master_resume_edit', {
            'master_resume_id': self.master.pk, 'edits': [{'find': 'nope', 'replace': 'x'}]})
        self.assertTrue(result['isError'])
        self.assertEqual(MasterResumeEdit.objects.count(), 0)
