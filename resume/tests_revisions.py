import importlib
import io
import json
import tempfile
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.urls import reverse
from django.utils import timezone

from resume.models import Application, BatchResumeGenerationRequest, JobDescription, MasterResume, TailoredResume
from surveillance.models import CronJobRun
from resume.services.applications import record_submission
from resume.services.data_export import build_export_zip
from resume.services.generation import decode_pending_text, poll_and_finalize_openrouter_batch, prepare_tailored_resume_job, finalize_tailored_resume_job, run_pdf_qa, run_ats_report
from resume.services.revisions import RevisionConflict, attach_pdf, ensure_revision, save_revision


class ResumeRevisionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('candidate')
        self.other = User.objects.create_user('other')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='Source résumé — Montréal')
        self.jd = JobDescription.objects.create(owner=self.user, title='Engineer', content='Original job')
        self.app = Application.objects.create(owner=self.user, job_description=self.jd)
        self.resume = TailoredResume.objects.create(owner=self.user, master_resume=self.master, application=self.app,
                                                   content='Original draft', model_used='test/model', qa_status='passed', ats_score=90)
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.override = override_settings(MEDIA_ROOT=self.media.name)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.resume.pdf_file.save('legacy.pdf', ContentFile(b'%PDF-original'))
        self.client.force_login(self.user)

    def edit(self, content='Edited draft', version=1):
        return save_revision(self.resume, content=content, notes='note', expected_version=version)

    def test_edit_preserves_original_and_invalidates_cached_checks(self):
        revision = self.edit()
        self.resume.refresh_from_db()
        self.assertEqual(revision.number, 2)
        original = self.resume.revisions.get(number=1)
        self.assertEqual(original.content, 'Original draft')
        self.assertFalse(original.artifacts.get().verified)
        self.assertTrue(self.resume.pdf_is_stale)
        self.assertIsNone(self.resume.ats_score)
        self.assertEqual(self.resume.qa_status, '')

    def test_duplicate_save_does_not_duplicate_revision(self):
        self.edit()
        self.edit(version=2)
        self.assertEqual(self.resume.revisions.count(), 2)

    def test_admin_metadata_save_does_not_overwrite_a_concurrent_revision(self):
        from resume.admin import TailoredResumeAdmin
        self.edit()
        self.resume.notes = 'Admin note'
        TailoredResumeAdmin(TailoredResume, admin.site).save_model(
            SimpleNamespace(user=self.user), self.resume, SimpleNamespace(changed_data=['notes']), True,
        )
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Edited draft')
        self.assertEqual(self.resume.notes, 'Admin note')

    def test_stale_editor_cannot_overwrite_new_revision(self):
        self.edit()
        with self.assertRaises(RevisionConflict):
            self.edit('Stale editor text')
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Edited draft')

    def test_quick_edit_conflict_preserves_unsaved_text_in_response(self):
        self.edit()
        response = self.client.post(reverse('quick_save_resume_content', args=[self.resume.pk]),
                                    {'content': 'My unsaved draft', 'expected_version': 1})
        self.assertContains(response, 'My unsaved draft', status_code=409)
        self.assertContains(response, 'another window', status_code=409)

    def test_full_editor_creates_revision(self):
        response = self.client.post(reverse('tailored_resume_edit', args=[self.resume.pk]),
                                    {'content': 'Full editor text', 'notes': '', 'expected_version': 1})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.resume.revisions.get(number=2).content, 'Full editor text')

    def test_edit_without_version_does_not_overwrite(self):
        response = self.client.post(reverse('quick_save_resume_content', args=[self.resume.pk]), {'content': 'No token'})
        self.assertEqual(response.status_code, 409)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Original draft')

    def test_restore_appends_revision_and_leaves_submitted_packet_unchanged(self):
        submission = record_submission(self.app, actor=self.user, submitted_on=timezone.localdate(), destination='Portal',
                                       confirmation_id=uuid.uuid4(), resume=self.resume)
        self.edit()
        response = self.client.post(reverse('resume_restore', args=[self.resume.pk, 1]), {'expected_version': 2})
        self.assertEqual(response.status_code, 302)
        self.resume.refresh_from_db()
        self.assertEqual((self.resume.revision_number, self.resume.content), (3, 'Original draft'))
        self.assertEqual(self.resume.revisions.get(number=2).content, 'Edited draft')
        submission.refresh_from_db()
        self.assertEqual(submission.snapshot['resume']['content'], 'Original draft')
        self.assertTrue(self.resume.pdf_is_stale)

    def test_stale_pdf_cannot_be_downloaded_checked_or_submitted_as_current(self):
        self.edit()
        self.assertEqual(self.client.get(reverse('download_pdf', args=[self.resume.pk])).status_code, 409)
        with patch('resume.views.run_ats_report') as check:
            self.client.post(reverse('ats_run', args=[self.resume.pk]))
            check.assert_not_called()
        with self.assertRaisesMessage(ValidationError, 'out of date'):
            record_submission(self.app, actor=self.user, submitted_on=timezone.localdate(), destination='Portal',
                              confirmation_id=uuid.uuid4(), resume=self.resume)

    def test_history_download_preserves_original_bytes_and_is_private(self):
        self.edit()
        artifact = self.resume.revisions.get(number=1).artifacts.get()
        url = reverse('resume_artifact_download', args=[artifact.pk])
        response = self.client.get(url)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-original')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse('resume_history', args=[self.resume.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('resume_restore', args=[self.resume.pk, 1]), {'expected_version': 2}).status_code, 404)

    def test_diff_escapes_user_text_and_invalid_version_returns_404(self):
        self.edit('<script>alert(1)</script>')
        url = reverse('resume_history', args=[self.resume.pk])
        response = self.client.get(url, {'version': 1})
        self.assertContains(response, '&lt;script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertEqual(self.client.get(url, {'version': 'invalid'}).status_code, 404)

    def test_late_render_is_archived_without_replacing_newer_draft(self):
        old = ensure_revision(self.resume)
        self.edit()
        artifact = attach_pdf(self.resume, old, 'resumes/late.pdf')
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.content, 'Edited draft')
        self.assertNotEqual(self.resume.pdf_file.name, 'resumes/late.pdf')
        self.assertEqual(artifact.revision.number, 1)

    def test_late_qa_cannot_overwrite_new_revision_status(self):
        revision = ensure_revision(self.resume)
        artifact = attach_pdf(self.resume, revision, 'resumes/version1.pdf')
        service = Mock()
        def qa(*args):
            self.edit()
            return {'status': 'passed', 'notes': 'Old draft passed', 'passed': True,
                    'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0}
        service.qa_check_resume.side_effect = qa
        run_pdf_qa(self.resume, revision.content, service, 'test/qa', artifact=artifact)
        self.resume.refresh_from_db()
        artifact.refresh_from_db()
        self.assertEqual(self.resume.qa_status, '')
        self.assertEqual(artifact.qa['qa_status'], 'passed')

    def test_late_parse_check_stays_with_original_artifact(self):
        revision = ensure_revision(self.resume)
        artifact = attach_pdf(self.resume, revision, 'resumes/version1.pdf')
        analysis = Mock(score=99)
        analysis.as_model_kwargs.return_value = {'score': 99}
        def analyze(*args, **kwargs):
            self.edit()
            return analysis
        with patch('resume.services.generation.analyze_pdf_resume', side_effect=analyze):
            run_ats_report(self.resume, 'unused.pdf', artifact=artifact)
        self.resume.refresh_from_db()
        self.assertIsNone(self.resume.ats_score)
        self.assertEqual(artifact.ats_reports.get().score, 99)

    @patch('resume.views.run_pdf_qa')
    def test_regeneration_binds_new_pdf_to_current_revision(self, _qa):
        self.edit()
        response = self.client.post(reverse('regenerate_pdf', args=[self.resume.pk]))
        self.assertEqual(response.status_code, 302)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.pdf_revision_number, 2)
        self.assertFalse(self.resume.pdf_is_stale)
        artifact = self.resume.revisions.get(number=2).artifacts.get()
        self.assertTrue(artifact.verified)
        self.assertEqual(artifact.pdf_file.name, self.resume.pdf_file.name)
        self.assertEqual(self.resume.ats_reports.get().artifact_id, artifact.pk)

    def test_snapshot_inputs_are_captured_before_generation_not_at_completion(self):
        service = Mock()
        service.build_tailored_resume_messages.return_value = ([{'role': 'user', 'content': 'Exact inputs'}], 'Resolved prompt')
        service.split_resume_assessment.return_value = ('Generated draft', '')
        job = prepare_tailored_resume_job(self.user, self.master, self.jd, 'test/model', service=service)
        self.master.content = 'Changed source'
        self.master.save()
        self.jd.content = 'Changed job'
        self.jd.save()
        with patch('resume.services.generation.generate_ats_resume_pdf', side_effect=RuntimeError('render failed')):
            generated, _ = finalize_tailored_resume_job(job, {'content': 'raw response', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0})
        generated.refresh_from_db()
        self.assertEqual(generated.generation_inputs['master_resume']['content'], 'Source résumé — Montréal')
        self.assertEqual(generated.generation_inputs['job_description']['content'], 'Original job')
        self.assertEqual(generated.generation_inputs['raw_output'], 'raw response')
        self.assertEqual(generated.revisions.get().origin, 'generated')

    def test_unicode_submission_snapshots_round_trip(self):
        self.resume.content = 'Zoë — Montréal 🚀'
        self.resume.save()
        submission = record_submission(self.app, actor=self.user, submitted_on=timezone.localdate(), destination='Portal',
                                       confirmation_id=uuid.uuid4(), resume=self.resume)
        submission.refresh_from_db()
        self.assertEqual(submission.snapshot['resume']['content'], 'Zoë — Montréal 🚀')

    def test_async_batch_preserves_submission_time_inputs_until_finalization(self):
        run = CronJobRun.objects.create(command_name='batch_generate_resumes', triggered_by=self.user)
        batch = BatchResumeGenerationRequest.objects.create(
            owner=self.user, model_id='anthropic/test:batch', cron_job_run=run,
            items=[{'job_description_id': self.jd.pk, 'master_resume_id': self.master.pk}],
        )
        service = Mock()
        service.build_tailored_resume_messages.return_value = ([{'role': 'user', 'content': 'Exact résumé request'}], 'Resolved prompt')
        service.submit_batch.return_value = {'id': 'batch-1', 'status': 'validating'}
        with patch('resume.management.commands.batch_generate_resumes.OpenRouterService', return_value=service):
            call_command('batch_generate_resumes', job_run_id=run.pk)
        batch.refresh_from_db()
        saved = json.loads(decode_pending_text(batch.pending_batch_items[0]['generation_inputs']))
        self.assertEqual(saved['execution_mode'], 'batch')
        self.assertNotIn('temperature', saved['parameters'])
        self.assertEqual(saved['parameters']['endpoint'], '/v1/messages')
        self.master.content = 'Later source'
        self.master.save()
        self.jd.content = 'Later posting'
        self.jd.save()
        service.get_batch.return_value = {'status': 'completed', 'results': [{'custom_id': f'jd-{self.jd.pk}'}]}
        service.parse_batch_result.return_value = {'content': 'raw', 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0}
        service.split_resume_assessment.return_value = ('Batch draft', '')
        with patch('resume.services.generation.OpenRouterService', return_value=service), \
             patch('resume.services.generation.generate_ats_resume_pdf', side_effect=RuntimeError('render unavailable')):
            poll_and_finalize_openrouter_batch(batch)
        generated = self.app.tailored_resumes.get(content='Batch draft')
        self.assertEqual(generated.generation_inputs['master_resume']['content'], 'Source résumé — Montréal')
        self.assertEqual(generated.generation_inputs['job_description']['content'], 'Original job')

    def test_existing_drafts_are_migrated_as_unverified_without_invented_inputs(self):
        migration = importlib.import_module('resume.migrations.0032_resume_revisions')
        migration.preserve_legacy_drafts(apps, SimpleNamespace(connection=SimpleNamespace(alias='default')))
        revision = self.resume.revisions.get()
        self.assertEqual(revision.origin, 'legacy')
        self.assertFalse(revision.artifacts.get().verified)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.generation_inputs, {})

    def test_export_contains_all_revisions_and_original_pdf(self):
        self.edit()
        dest = io.BytesIO()
        build_export_zip(self.user, dest)
        with zipfile.ZipFile(dest) as archive:
            revisions = json.loads(archive.read('data/resume_revisions.json'))
            self.assertEqual({r['number'] for r in revisions}, {1, 2})
            old = next(r for r in revisions if r['number'] == 1)
            self.assertEqual(archive.read(old['artifacts'][0]['pdf_file']), b'%PDF-original')


class RevisionMigrationTests(TransactionTestCase):
    def test_existing_submission_json_and_draft_survive_schema_upgrade(self):
        old_target = [('resume', '0031_application_history_submissions')]
        new_target = [('resume', '0032_resume_revisions')]
        executor = MigrationExecutor(connection)
        latest_targets = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(old_target)
            old = executor.loader.project_state(old_target).apps
            owner = old.get_model('auth', 'User').objects.create(username='migration-user')
            jd = old.get_model('resume', 'JobDescription').objects.create(owner_id=owner.pk, title='Job', content='Original job')
            application = old.get_model('resume', 'Application').objects.create(owner_id=owner.pk, job_description_id=jd.pk)
            resume = old.get_model('resume', 'TailoredResume').objects.create(
                owner_id=owner.pk, application_id=application.pk, content='Legacy draft', model_used='old/model', pdf_file='resumes/legacy.pdf',
            )
            submission = old.get_model('resume', 'Submission').objects.create(
                application_id=application.pk, recorded_by_id=owner.pk, submitted_on=timezone.localdate(), destination='Portal',
                snapshot={'version': 1, 'resume': {'content': 'Legacy submitted text'}},
            )
            executor = MigrationExecutor(connection)
            executor.migrate(new_target)
            new = executor.loader.project_state(new_target).apps
            migrated = new.get_model('resume', 'Submission').objects.get(pk=submission.pk)
            self.assertEqual(migrated.snapshot['resume']['content'], 'Legacy submitted text')
            revision = new.get_model('resume', 'ResumeRevision').objects.get(tailored_resume_id=resume.pk)
            self.assertEqual(revision.content, 'Legacy draft')
            self.assertFalse(new.get_model('resume', 'ResumeArtifact').objects.get(revision_id=revision.pk).verified)
        finally:
            MigrationExecutor(connection).migrate(latest_targets)
