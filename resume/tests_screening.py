import json
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from govjobs.models import GovJobPosting
from resume.models import Application, JobDescription, ScreeningWorkspace
from resume.services.evidence import add_evidence
from resume.services.screening import ensure_workspace, add_criterion, save_answer, answer_issues, answer_length


class ScreeningTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user('screening-owner')
        self.other = User.objects.create_user('screening-other')
        self.jd = JobDescription.objects.create(owner=self.owner, title='Analyst', company='Ministry',
            content='Essential qualifications:\nExperience with Python.\nAsset qualifications:\nFrench language skills.', url='https://example.com/job')
        self.app = Application.objects.create(owner=self.owner, job_description=self.jd)
        self.evidence = add_evidence(self.owner, title='Python project', statement='Built a Python reporting tool.')
        self.client.force_login(self.owner)
        self.url = reverse('screening_workspace', args=[self.app.pk])

    def criterion(self, **changes):
        fields = dict(kind='essential', question='Describe your Python experience.\nGive examples.',
                      source_excerpt='Experience with Python.', limit=30, limit_unit='words')
        fields.update(changes)
        return add_criterion(self.owner, self.app.pk, **fields)

    def answer(self, criterion, **changes):
        fields = dict(expected_version=0, content='I built a Python reporting tool.', evidence_ids=[self.evidence.pk],
                      review_notes='Matches my documented project.', reviewed=True)
        fields.update(changes)
        return save_answer(self.owner, self.app.pk, criterion.pk, **fields)

    def test_frozen_source_and_exact_question_excerpt(self):
        row = self.criterion()
        source = row.workspace.source_snapshot['content']
        self.assertEqual(source[row.source_start:row.source_end], row.source_excerpt)
        self.assertEqual(row.question, 'Describe your Python experience.\nGive examples.')
        self.jd.content = 'Changed posting'
        self.jd.save()
        again = ensure_workspace(self.owner, self.app.pk)
        self.assertEqual(again.pk, row.workspace_id)
        self.assertEqual(again.source_snapshot['content'], source)
        response = self.client.get(self.url)
        self.assertContains(response, 'The job description has changed')
        self.assertContains(response, row.question)

    def test_essential_asset_and_missing_evidence_are_visible(self):
        essential = self.criterion()
        self.criterion(kind='asset', question='Describe French skills.', source_excerpt='French language skills.')
        self.answer(essential, content='', evidence_ids=[], review_notes='', reviewed=False)
        response = self.client.get(self.url)
        self.assertContains(response, 'Essential qualifications')
        self.assertContains(response, 'Asset qualifications')
        self.assertContains(response, 'Supporting evidence missing')
        self.assertContains(response, 'Answer missing')

    def test_invalid_excerpt_kind_and_limits_rejected(self):
        for changes in ({'source_excerpt': 'Invented requirement'}, {'kind': 'other'}, {'limit': 0},
                        {'limit': 100001}, {'limit_unit': 'bytes'}, {'question': ' '}):
            with self.assertRaises(ValidationError):
                self.criterion(**changes)

    def test_browser_newlines_match_frozen_posting(self):
        self.jd.content = 'First line\r\nSecond line'
        self.jd.save()
        row = self.criterion(source_excerpt='First line\r\nSecond line')
        self.assertEqual(row.source_excerpt, 'First line\nSecond line')
        self.assertNotContains(self.client.get(self.url), 'The job description has changed')

    def test_review_requires_text_evidence_notes_and_limit(self):
        row = self.criterion(limit=3)
        for changes in ({'content': ''}, {'evidence_ids': []}, {'review_notes': ''}, {}):
            with self.assertRaises(ValidationError):
                self.answer(row, **changes)
        draft = self.answer(row, reviewed=False)
        self.assertFalse(draft.reviewed)
        self.assertIn('Over the supplied length limit', answer_issues(row, draft, {self.evidence.pk}))

    def test_character_word_counts_and_unknown_limit(self):
        row = self.criterion(limit=5, limit_unit='characters')
        self.assertEqual(answer_length(row, 'é\r\n猫 a'), 5)
        self.answer(row, content='é\r\n猫 a')
        words = self.criterion(limit=3)
        self.assertEqual(answer_length(words, 'one\n two\tthree'), 3)
        unknown = self.criterion(limit=None)
        self.assertTrue(self.answer(unknown, content='word ' * 40).reviewed)

    def test_stale_edits_rejected_and_history_preserved(self):
        row = self.criterion()
        first = self.answer(row)
        second = self.answer(row, content='Different answer', expected_version=1, reviewed=False)
        with self.assertRaises(ValidationError):
            self.answer(row, content='Stale overwrite', expected_version=1)
        first.refresh_from_db()
        self.assertEqual(first.content, 'I built a Python reporting tool.')
        self.assertTrue(first.reviewed)
        self.assertEqual(second.number, 2)
        self.assertEqual(row.answers.count(), 2)

    def test_corrected_deleted_and_foreign_evidence(self):
        row = self.criterion()
        first = self.answer(row)
        add_evidence(self.owner, title='Correction', statement='Built a SQL reporting tool.', supersedes_id=self.evidence.pk)
        with self.assertRaises(ValidationError):
            self.answer(row, expected_version=1)
        self.assertIn('Evidence corrected or removed; review again', answer_issues(row, first, set()))
        self.assertContains(self.client.get(self.url), 'Evidence corrected or removed')
        foreign = add_evidence(self.other, title='Private fact', statement='Private')
        with self.assertRaises(ValidationError):
            self.answer(row, expected_version=1, evidence_ids=[foreign.pk])
        self.evidence.delete()
        first.refresh_from_db()
        self.assertEqual(first.evidence_snapshots[0]['statement'], 'Built a Python reporting tool.')

    def test_foreign_application_criterion_and_history_are_private(self):
        row = self.criterion()
        answer = self.answer(row)
        other_jd = JobDescription.objects.create(owner=self.other, title='Private', content='Private')
        other_app = Application.objects.create(owner=self.other, job_description=other_jd)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        with self.assertRaises(Application.DoesNotExist):
            ensure_workspace(self.other, self.app.pk)
        with self.assertRaises(ValidationError):
            save_answer(self.other, other_app.pk, row.pk, expected_version=1, content='Unauthorized', evidence_ids=[])
        self.assertEqual(self.client.get(reverse('screening_workspace', args=[other_app.pk]), {'answer': answer.pk}).status_code, 404)

    def test_stale_form_keeps_entered_text(self):
        row = self.criterion()
        self.answer(row)
        response = self.client.post(self.url, {'action': 'answer', 'criterion_id': row.pk, 'version': 0,
            'content': 'My unsaved answer', 'evidence': [self.evidence.pk]})
        self.assertContains(response, 'My unsaved answer')
        self.assertContains(response, 'changed in another window')
        self.assertEqual(row.answers.count(), 1)

    def test_add_and_answer_routes_preserve_questions(self):
        response = self.client.post(self.url, {'action': 'add', 'kind': 'essential',
            'question': 'Exact wording\nAnd instructions', 'source_excerpt': 'Experience with Python.',
            'limit': 100, 'limit_unit': 'characters'})
        self.assertRedirects(response, self.url)
        row = self.app.screening_workspace.criteria.get()
        response = self.client.post(self.url, {'action': 'answer', 'criterion_id': row.pk, 'version': 0,
            'content': 'Draft', 'evidence': [self.evidence.pk]})
        self.assertRedirects(response, self.url)
        row.refresh_from_db()
        self.assertEqual(row.question, 'Exact wording\nAnd instructions')
        self.assertEqual(row.limit, 100)
        self.assertFalse(self.app.submissions.exists())

    def test_review_is_not_prechecked_for_next_revision(self):
        row = self.criterion()
        self.answer(row)
        response = self.client.get(self.url)
        self.assertContains(response, 'Human reviewed with current linked evidence.')
        form = response.context['groups'][0]['rows'][0]['form']
        self.assertFalse(form['reviewed'].value())

    def test_government_import_preserves_listing_and_deadline_without_guessing_timezone(self):
        posting = GovJobPosting.objects.create(source='gc_jobs', external_id='screening-1', title='Inventory',
            department_or_ministry='Department', listing_type='inventory', description='Python experience',
            source_url='https://example.com/job', apply_by=datetime(2026, 10, 2, 3, 59, tzinfo=timezone.utc))
        response = self.client.post(reverse('govjobs_posting_import', args=[posting.pk]))
        self.assertEqual(response.status_code, 302)
        workspace = ScreeningWorkspace.objects.exclude(application=self.app).get()
        self.assertEqual(workspace.application.owner_id, self.owner.pk)
        self.assertEqual(workspace.source_snapshot['listing_type'], 'inventory')
        self.assertEqual(workspace.source_snapshot['deadline_display'], '2026-10-02 03:59 UTC')
        self.assertEqual(workspace.source_snapshot['source_timezone'], 'Not retained by import')
        posting.description = 'New scraper text'
        posting.save()
        workspace.refresh_from_db()
        self.assertIn('Python experience', workspace.source_snapshot['content'])

    def test_source_deadline_metadata_is_frozen_on_import(self):
        from govjobs.services.parsing import deadline_fields
        raw = 'Closing date: August 30, 2026 - 23:59, Pacific Time'
        posting = GovJobPosting.objects.create(source='gc_jobs', external_id='deadline-source',
            title='Analyst', description='Python experience', source_url='https://example.com/job',
            **deadline_fields(raw))
        self.client.post(reverse('govjobs_posting_import', args=[posting.pk]))
        workspace = ScreeningWorkspace.objects.exclude(application=self.app).get()
        self.assertEqual(workspace.source_snapshot['source_timezone'], 'Pacific Time')
        self.assertEqual(workspace.source_snapshot['deadline_metadata']['raw_text'], raw)
        self.assertIn(raw, workspace.application.job_description.content)
        posting.deadline_metadata = {}
        posting.save()
        workspace.refresh_from_db()
        self.assertEqual(workspace.source_snapshot['deadline_metadata']['raw_text'], raw)

    def test_backup_includes_only_owner_screening_records(self):
        from resume.services.data_export import build_export_zip
        row = self.criterion()
        self.answer(row)
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'backup.zip')
            for user, count in [(self.owner, 1), (self.other, 0)]:
                build_export_zip(user, path)
                with zipfile.ZipFile(path) as archive:
                    for name in ('screening_workspaces', 'screening_criteria', 'screening_answer_revisions'):
                        self.assertEqual(len(json.loads(archive.read(f'data/{name}.json'))), count)

    def test_archiving_is_reversible_preserves_history_and_rejects_stale_changes(self):
        from resume.services.screening import set_criterion_archived
        row = self.criterion()
        saved = self.answer(row)
        with self.assertRaises(ValidationError):
            set_criterion_archived(self.owner, self.app.pk, row.pk, expected_version=0, archived=True)
        response = self.client.post(self.url, {'action': 'archive', 'criterion_id': row.pk, 'version': 1})
        self.assertRedirects(response, self.url)
        row.refresh_from_db()
        self.assertIsNotNone(row.archived_at)
        with self.assertRaises(ValidationError):
            self.answer(row, expected_version=1)
        self.assertEqual(self.client.get(self.url, {'answer': saved.pk}).status_code, 200)
        response = self.client.post(self.url, {'action': 'restore', 'criterion_id': row.pk, 'version': 1})
        self.assertRedirects(response, self.url)
        row.refresh_from_db()
        self.assertIsNone(row.archived_at)
        self.assertEqual(row.answers.count(), 1)

    def test_answer_entered_before_archive_is_preserved_on_rejected_save(self):
        from resume.services.screening import set_criterion_archived
        row = self.criterion()
        set_criterion_archived(self.owner, self.app.pk, row.pk, expected_version=0, archived=True)
        response = self.client.post(self.url, {'action': 'answer', 'criterion_id': row.pk, 'version': 0,
            'content': 'Work written before question was archived', 'evidence': [self.evidence.pk]})
        self.assertContains(response, 'Work written before question was archived')
        self.assertContains(response, 'Unsaved answer')
        self.assertFalse(row.answers.exists())
