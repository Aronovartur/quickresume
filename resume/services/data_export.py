"""
Builds the "Export My Data" zip — a full, human-readable backup of
everything one user owns across the app: one JSON file per data type under
data/, plus the actual generated resume/cover-letter PDFs under files/, so
it's restorable/inspectable without this codebase.

Deliberately excludes:
  - Shared/global data that isn't this user's own (the surveillance job
    board scrape, government JD listings) — see the ADR in the "Export My
    Data" card's help text.
  - Live secrets: OpenRouter/Brave/Perplexity API keys (AppSettings),
    Gmail OAuth tokens (GmailConnection.access_token/refresh_token), and
    the browser-extension push token value (JDPushToken.token). A backup
    that leaked one of these would hand out working credentials, not just
    data — see SECRET_APPSETTINGS_KEYS below.

Runs as a background job (resume/management/commands/export_user_data.py,
launched via surveillance/services/job_runner.py:launch_data_export) rather
than inline in the request — zipping a user's PDFs can take a while.
"""
import io
import json
import os
import zipfile

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.utils import timezone

from advisor.models import AdvisorMessage, AdvisorSession, JobRecommendation
from analysis.models import AnalysisRun, CandidateProfileRun, PostMortem, Suggestion

from ..models import (
    APIUsage, AppSettings, Application, ApplicationLogEntry, AtsReport,
    BatchResumeGenerationRequest, CoverLetter, GmailConnection, GmailProcessedMessage,
    JDPushToken, JobDescription, MasterResume, PromptAnalysisReport, PromptTemplate,
    ResumeLink, TailoredResume,
)

# AppSettings keys that hold live credentials rather than preferences — see
# module docstring. Keep in sync with resume/forms.py:SettingsForm's *_api_key
# fields if a new secret setting is ever added.
SECRET_APPSETTINGS_KEYS = {'openrouter_api_key', 'brave_search_api_key', 'perplexity_api_key'}

README_TEXT = """QuickResume data export
========================

Everything you own in QuickResume, as of the date in manifest.json.

data/*.json  — one file per data type, plain lists of records.
files/       — the actual generated resume and cover-letter PDFs. Each
               record's "pdf_file" field in the matching data/*.json is the
               path to it, relative to this folder (e.g.
               "files/resumes/example.pdf"), or null if none was generated.

Not included, on purpose:
  - Your OpenRouter/Brave/Perplexity API keys, Gmail OAuth tokens, and
    browser-extension push token — this is a data backup, not a credential
    backup. Re-enter these from Settings if you restore from this export.
  - Shared data that isn't yours specifically: the Surveillance job-board
    scrape and Government JD listings.
"""


def _write_json(zf, path, records):
    zf.writestr(path, json.dumps(records, cls=DjangoJSONEncoder, indent=2, ensure_ascii=False))


def _copy_pdf_into_zip(zf, field, files_prefix):
    """field is a FileField value (TailoredResume.pdf_file / CoverLetter.pdf_file).
    Returns the zip-relative path written, or None if there's nothing on disk
    to copy — a record whose PDF generation failed or was never run."""
    if not field:
        return None
    disk_path = os.path.join(settings.MEDIA_ROOT, str(field))
    if not os.path.exists(disk_path):
        return None
    arcname = f'{files_prefix}/{os.path.basename(str(field))}'
    zf.write(disk_path, arcname)
    return arcname


def build_export_zip(user, dest_path, progress=None):
    """
    Writes the export zip to dest_path (a filesystem path — the caller owns
    moving/attaching it to a DataExportRequest.export_file afterward).

    progress, if given, is called as progress(current, total, label) —
    matches surveillance.services.job_runner.ProgressReporter.update's
    signature closely enough that a caller can pass
    `lambda c, t, l: reporter.update(c, label=l)`.
    """
    master_resumes = list(MasterResume.objects.filter(owner=user).order_by('pk'))
    prompt_templates = list(PromptTemplate.objects.filter(owner=user).order_by('pk'))
    job_descriptions = list(JobDescription.objects.filter(owner=user).order_by('pk'))
    applications = list(Application.objects.filter(owner=user).select_related('job_description')
                        .prefetch_related('events', 'submissions').order_by('pk'))
    log_entries = list(ApplicationLogEntry.objects.filter(application__owner=user).order_by('pk'))
    tailored_resumes = list(
        TailoredResume.objects.filter(owner=user).select_related('application__job_description').order_by('pk')
    )
    # AtsReport has no direct owner FK — it belongs to the user via whichever
    # of tailored_resume/master_resume is set.
    ats_reports = list(
        AtsReport.objects.filter(Q(tailored_resume__owner=user) | Q(master_resume__owner=user)).order_by('pk')
    )
    resume_links = list(ResumeLink.objects.filter(tailored_resume__owner=user).order_by('pk'))
    cover_letters = list(CoverLetter.objects.filter(tailored_resume__owner=user).order_by('pk'))
    prompt_analysis_reports = list(PromptAnalysisReport.objects.filter(owner=user).order_by('pk'))
    api_usage = list(APIUsage.objects.filter(owner=user).order_by('pk'))
    app_settings = list(
        AppSettings.objects.filter(owner=user).exclude(key__in=SECRET_APPSETTINGS_KEYS).order_by('pk')
    )
    jd_push_token = JDPushToken.objects.filter(user=user).first()
    gmail_connection = GmailConnection.objects.filter(user=user).first()
    gmail_messages = (
        list(GmailProcessedMessage.objects.filter(connection__user=user).order_by('pk'))
        if gmail_connection else []
    )
    batch_requests = list(BatchResumeGenerationRequest.objects.filter(owner=user).order_by('pk'))

    advisor_sessions = list(AdvisorSession.objects.filter(owner=user).order_by('pk'))
    advisor_messages = list(AdvisorMessage.objects.filter(session__owner=user).order_by('pk'))
    advisor_recommendations = list(
        JobRecommendation.objects.filter(session__owner=user).select_related('job__company').order_by('pk')
    )

    analysis_runs = list(AnalysisRun.objects.filter(owner=user).order_by('pk'))
    suggestions = list(Suggestion.objects.filter(run__owner=user).order_by('pk'))
    candidate_profile_runs = list(CandidateProfileRun.objects.filter(owner=user).order_by('pk'))
    post_mortems = list(PostMortem.objects.filter(owner=user).order_by('pk'))

    total_steps = 27  # includes immutable draft revisions and their PDFs
    step = 0

    def tick(label):
        nonlocal step
        step += 1
        if progress:
            progress(step, total_steps, label)

    with zipfile.ZipFile(dest_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        tick('Master resumes')
        _write_json(zf, 'data/master_resumes.json', [
            {
                'id': r.pk, 'name': r.name, 'target_role': r.target_role, 'content': r.content,
                'is_active': r.is_active, 'is_default': r.is_default,
                'created_at': r.created_at, 'updated_at': r.updated_at,
            }
            for r in master_resumes
        ])

        tick('Prompt templates')
        _write_json(zf, 'data/prompt_templates.json', [
            {
                'id': p.pk, 'name': p.name, 'target_model': p.target_model, 'content': p.content,
                'is_active': p.is_active, 'created_at': p.created_at, 'updated_at': p.updated_at,
            }
            for p in prompt_templates
        ])

        tick('Job descriptions')
        _write_json(zf, 'data/job_descriptions.json', [
            {
                'id': jd.pk, 'title': jd.title, 'company': jd.company, 'content': jd.content,
                'url': jd.url, 'inferred_role': jd.inferred_role, 'category': jd.category,
                'created_at': jd.created_at,
            }
            for jd in job_descriptions
        ])

        tick('Applications')
        _write_json(zf, 'data/applications.json', [
            {
                'id': a.pk, 'job_description_id': a.job_description_id,
                'job_description_title': str(a.job_description), 'stage': a.stage,
                'stage_changed_at': a.stage_changed_at, 'created_at': a.created_at,
                'master_resume_id': a.master_resume_id,
                'generation_status': a.generation_status, 'generation_error': a.generation_error,
                'generation_attempts': a.generation_attempts,
            }
            for a in applications
        ])

        tick('Application stage history')
        _write_json(zf, 'data/application_events.json', [
            {'id': e.pk, 'application_id': a.pk, 'from_stage': e.from_stage,
             'to_stage': e.to_stage, 'source': e.source, 'actor_id': e.actor_id,
             'reason': e.reason, 'reference': e.reference, 'created_at': e.created_at}
            for a in applications for e in a.events.all()
        ])
        tick('Confirmed submissions')
        _write_json(zf, 'data/submissions.json', [
            {'id': s.pk, 'application_id': a.pk, 'submitted_on': s.submitted_on,
             'destination': s.destination, 'confirmation_id': s.confirmation_id,
             'recorded_by_id': s.recorded_by_id, 'created_at': s.created_at,
             'snapshot': s.snapshot,
             'resume_pdf': _copy_pdf_into_zip(zf, s.resume_pdf, 'files/submissions'),
             'cover_letter_pdf': _copy_pdf_into_zip(zf, s.cover_letter_pdf, 'files/submissions')}
            for a in applications for s in a.submissions.all()
        ])

        tick('Application log entries')
        _write_json(zf, 'data/application_log_entries.json', [
            {
                'id': e.pk, 'application_id': e.application_id, 'content': e.content,
                'created_at': e.created_at,
            }
            for e in log_entries
        ])

        tick('Tailored resumes (and PDFs)')
        tr_records = []
        for tr in tailored_resumes:
            pdf_path = _copy_pdf_into_zip(zf, tr.pdf_file, 'files/resumes')
            tr_records.append({
                'id': tr.pk, 'application_id': tr.application_id,
                'job_description_title': str(tr.application.job_description),
                'master_resume_id': tr.master_resume_id, 'content': tr.content,
                'assessment': tr.assessment, 'system_prompt': tr.system_prompt,
                'pdf_file': pdf_path, 'ats_score': tr.ats_score,
                'qa_status': tr.qa_status, 'qa_notes': tr.qa_notes, 'qa_passed': tr.qa_passed,
                'model_used': tr.model_used, 'prompt_tokens': tr.prompt_tokens,
                'completion_tokens': tr.completion_tokens, 'cost_usd': tr.cost_usd,
                'notes': tr.notes, 'created_at': tr.created_at,
                'revision_number': tr.revision_number, 'pdf_revision_number': tr.pdf_revision_number,
                'generation_inputs': tr.generation_inputs,
            })
        _write_json(zf, 'data/tailored_resumes.json', tr_records)

        from resume.models import GenerationCheckpoint
        _write_json(zf, 'data/generation_checkpoints.json', list(
            GenerationCheckpoint.objects.filter(owner=user).values(
                'id', 'application_id', 'master_resume_id', 'model_id', 'inputs', 'system_prompt',
                'notes', 'response', 'output_id', 'artifact_id', 'qa_started', 'created_at',
                'response_saved_at', 'finalized_at',
            )))
        tick('Resume revisions and PDFs')
        _write_json(zf, 'data/resume_revisions.json', [
            {'id': revision.pk, 'tailored_resume_id': tr.pk, 'number': revision.number,
             'content': revision.content, 'content_hash': revision.content_hash,
             'notes': revision.notes, 'origin': revision.origin, 'created_at': revision.created_at,
             'artifacts': [
                 {'id': artifact.pk, 'verified': artifact.verified, 'qa': artifact.qa,
                  'created_at': artifact.created_at,
                  'pdf_file': _copy_pdf_into_zip(zf, artifact.pdf_file, 'files/revisions')}
                 for artifact in revision.artifacts.all()]}
            for tr in tailored_resumes for revision in tr.revisions.prefetch_related('artifacts')
        ])

        tick('ATS reports')
        _write_json(zf, 'data/ats_reports.json', [
            {
                'id': r.pk, 'tailored_resume_id': r.tailored_resume_id,
                'artifact_id': r.artifact_id,
                'master_resume_id': r.master_resume_id, 'job_description_id': r.job_description_id,
                'score': r.score, 'categories': r.categories, 'findings': r.findings,
                'tips': r.tips, 'jd_coverage': r.jd_coverage, 'source': r.source,
                'created_at': r.created_at,
            }
            for r in ats_reports
        ])

        tick('Resume links')
        _write_json(zf, 'data/resume_links.json', [
            {
                'id': l.pk, 'tailored_resume_id': l.tailored_resume_id, 'label': l.label,
                'url': l.url, 'link_type': l.link_type, 'created_at': l.created_at,
            }
            for l in resume_links
        ])

        tick('Cover letters (and PDFs)')
        cl_records = []
        for cl in cover_letters:
            pdf_path = _copy_pdf_into_zip(zf, cl.pdf_file, 'files/cover_letters')
            cl_records.append({
                'id': cl.pk, 'tailored_resume_id': cl.tailored_resume_id, 'content': cl.content,
                'pdf_file': pdf_path, 'gaps_identified': cl.gaps_identified,
                'revision_number': cl.revision_number, 'pdf_revision_number': cl.pdf_revision_number,
                'model_used': cl.model_used, 'prompt_tokens': cl.prompt_tokens,
                'completion_tokens': cl.completion_tokens, 'cost_usd': cl.cost_usd,
                'created_at': cl.created_at,
            })
        _write_json(zf, 'data/cover_letters.json', cl_records)
        from resume.models import CoverLetterRevision, CoverLetterApproval
        letter_revisions = []
        for revision in CoverLetterRevision.objects.filter(cover_letter__tailored_resume__owner=user).order_by('pk'):
            letter_revisions.append({
                'id': revision.pk, 'cover_letter_id': revision.cover_letter_id,
                'number': revision.number, 'content': revision.content, 'content_hash': revision.content_hash,
                'source_resume_revision_id': revision.source_resume_revision_id, 'origin': revision.origin,
                'generation_inputs': revision.generation_inputs, 'created_at': revision.created_at,
                'pdf_file': _copy_pdf_into_zip(zf, revision.pdf_file, 'files/cover_letter_history'),
                'pdf_verified': revision.pdf_verified,
            })
        _write_json(zf, 'data/cover_letter_revisions.json', letter_revisions)
        _write_json(zf, 'data/cover_letter_approvals.json', list(CoverLetterApproval.objects.filter(
            revision__cover_letter__tailored_resume__owner=user).values()))

        tick('Prompt analysis reports')
        _write_json(zf, 'data/prompt_analysis_reports.json', [
            {
                'id': r.pk, 'model_used': r.model_used, 'resume_count': r.resume_count,
                'content': r.content, 'cost_usd': r.cost_usd, 'created_at': r.created_at,
            }
            for r in prompt_analysis_reports
        ])

        tick('API usage history')
        _write_json(zf, 'data/api_usage.json', [
            {
                'id': u.pk, 'model': u.model, 'prompt_tokens': u.prompt_tokens,
                'completion_tokens': u.completion_tokens, 'cost_usd': u.cost_usd,
                'purpose': u.purpose, 'created_at': u.created_at,
            }
            for u in api_usage
        ])

        tick('Batch generation requests')
        _write_json(zf, 'data/batch_generation_requests.json', [
            {
                'id': b.pk, 'model_id': b.model_id, 'is_government_job': b.is_government_job,
                'notes': b.notes, 'items': b.items, 'results': b.results,
                'created_at': b.created_at,
            }
            for b in batch_requests
        ])

        tick('Settings & preferences')
        _write_json(zf, 'data/settings.json', [
            {'key': s.key, 'value': s.value, 'updated_at': s.updated_at}
            for s in app_settings
        ])

        tick('Browser extension push token')
        _write_json(zf, 'data/jd_push_token.json', (
            {'connected': True, 'created_at': jd_push_token.created_at} if jd_push_token
            else {'connected': False}
        ))

        tick('Gmail connector')
        _write_json(zf, 'data/gmail_connection.json', (
            {
                'connected': True, 'email_address': gmail_connection.email_address,
                'last_synced_at': gmail_connection.last_synced_at,
                'created_at': gmail_connection.created_at,
            } if gmail_connection else {'connected': False}
        ))

        tick('Gmail processed messages')
        from resume.models import GmailUpdateProposal
        from resume.models import CandidateEvidence, ResumeClaimReview, ResumeClaimApproval, ResumeSectionProposal, SectionGenerationRequest
        _write_json(zf, 'data/section_generation_requests.json', list(SectionGenerationRequest.objects.filter(revision__tailored_resume__owner=user).values()))
        from resume.models import ScreeningWorkspace, ScreeningCriterion, ScreeningAnswerRevision
        _write_json(zf, 'data/screening_workspaces.json', list(ScreeningWorkspace.objects.filter(application__owner=user).values()))
        _write_json(zf, 'data/screening_criteria.json', list(ScreeningCriterion.objects.filter(workspace__application__owner=user).values()))
        _write_json(zf, 'data/screening_answer_revisions.json', list(ScreeningAnswerRevision.objects.filter(criterion__workspace__application__owner=user).values()))
        _write_json(zf, 'data/section_proposals.json', list(ResumeSectionProposal.objects.filter(revision__tailored_resume__owner=user).values()))
        _write_json(zf, 'data/candidate_evidence.json', list(CandidateEvidence.objects.filter(owner=user).values()))
        _write_json(zf, 'data/claim_reviews.json', list(ResumeClaimReview.objects.filter(revision__tailored_resume__owner=user).values()))
        _write_json(zf, 'data/claim_approvals.json', list(ResumeClaimApproval.objects.filter(revision__tailored_resume__owner=user).values()))
        _write_json(zf, 'data/gmail_reviews.json', list(GmailUpdateProposal.objects.filter(owner=user).values()))
        _write_json(zf, 'data/gmail_processed_messages.json', [
            {
                'id': m.pk, 'gmail_message_id': m.gmail_message_id,
                'application_id': m.application_id, 'new_stage': m.new_stage,
                'created_at': m.created_at,
            }
            for m in gmail_messages
        ])

        tick('Advisor chat sessions')
        _write_json(zf, 'data/advisor_sessions.json', [
            {
                'id': s.pk, 'title': s.title, 'linked_application_id': s.linked_application_id,
                'model_id': s.model_id, 'created_at': s.created_at, 'updated_at': s.updated_at,
            }
            for s in advisor_sessions
        ])

        tick('Advisor chat messages')
        _write_json(zf, 'data/advisor_messages.json', [
            {
                'id': m.pk, 'session_id': m.session_id, 'role': m.role, 'content': m.content,
                'tool_calls': m.tool_calls, 'created_at': m.created_at,
            }
            for m in advisor_messages
            if not m.is_pruned  # pruned rows are just a placeholder string, not real content
        ])

        tick('Advisor job recommendations')
        _write_json(zf, 'data/advisor_recommendations.json', [
            {
                'id': r.pk, 'session_id': r.session_id, 'job_title': r.job.title,
                'job_company': r.job.company.name if r.job.company else '',
                'job_url': r.job.url, 'rationale': r.rationale, 'created_at': r.created_at,
            }
            for r in advisor_recommendations
        ])

        tick('Resume alignment analysis runs')
        _write_json(zf, 'data/analysis_runs.json', [
            {
                'id': r.pk, 'master_resume_id': r.master_resume_id,
                'job_description_id': r.job_description_id, 'status': r.status,
                'model_id': r.model_id, 'created_at': r.created_at,
            }
            for r in analysis_runs
        ])

        tick('Resume alignment suggestions')
        _write_json(zf, 'data/analysis_suggestions.json', [
            {
                'id': s.pk, 'run_id': s.run_id, 'role_hint': s.role_hint,
                'suggestion_type': s.suggestion_type, 'original_text': s.original_text,
                'suggested_bullet': s.suggested_bullet, 'rationale': s.rationale,
                'grounding': s.grounding, 'status': s.status, 'created_at': s.created_at,
            }
            for s in suggestions
        ])

        tick('Candidate profile runs')
        _write_json(zf, 'data/candidate_profile_runs.json', [
            {
                'id': r.pk, 'status': r.status, 'model_id': r.model_id,
                'job_description_count': r.job_description_count, 'summary': r.summary,
                'core_skills': r.core_skills, 'tools_technologies': r.tools_technologies,
                'qualifications': r.qualifications, 'keywords_phrasing': r.keywords_phrasing,
                'seniority_notes': r.seniority_notes, 'outliers': r.outliers,
                'created_at': r.created_at,
            }
            for r in candidate_profile_runs
        ])

        tick('Application post-mortems')
        _write_json(zf, 'data/post_mortems.json', [
            {
                'id': r.pk, 'application_id': r.application_id, 'status': r.status,
                'model_id': r.model_id, 'summary': r.summary, 'lessons_learned': r.lessons_learned,
                'action_items': r.action_items, 'prompt_suggestions': r.prompt_suggestions,
                'created_at': r.created_at,
            }
            for r in post_mortems
        ])

        tick('Manifest & README')
        manifest = {
            'username': user.get_username(),
            'generated_at': timezone.now(),
            'counts': {
                'master_resumes': len(master_resumes),
                'prompt_templates': len(prompt_templates),
                'job_descriptions': len(job_descriptions),
                'applications': len(applications),
                'tailored_resumes': len(tailored_resumes),
                'cover_letters': len(cover_letters),
                'advisor_sessions': len(advisor_sessions),
                'analysis_runs': len(analysis_runs),
            },
        }
        _write_json(zf, 'manifest.json', manifest)
        zf.writestr('README.txt', README_TEXT)
