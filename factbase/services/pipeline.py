"""
The new method's staged pipeline for one job description.

  queued -> analyzing: analyze the JD, score and select in code; the utility model
            may nudge ambiguous scores; the primary model drafts missing variants.
         -> needs_approval: the user approves, edits or rejects each draft
            (approved drafts are saved as variants; rejected ones fall back to
            the default phrasing).
         -> assembling: select again with the saved variants, assemble and fit
            in code, verify, save the TailoredResume, render the PDF.
         -> done | failed

Model calls run in a leased worker (`run_factbase_generation`), never in a request.
"""
import logging
import os
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Prefetch
from django.utils import timezone

from resume.models import APIUsage, AppSettings, TailoredResume
from resume.services.ai_phrases import format_scrub_note, scrub_ai_phrases
from resume.services.chronology import check_chronology
from resume.services.fidelity import CRITICAL, check_fidelity, format_issues
from resume.services.ollama import is_ollama
from resume.services.openrouter import RESUME_PAGE_LIMIT, OpenRouterService
from resume.services.page_fit import OVER, fit_to_page_limit, format_fit_note
from resume.services.pdf_generator import count_resume_pages, generate_ats_resume_pdf
from resume.services.qa_lint import find_formatting_issues
from resume.services.revisions import attach_pdf, ensure_revision

from factbase.models import Accomplishment, FactBaseImport, FactGenerationRun, FactItem, FactJob, VariantDraft
from .analysis import analyze_jd
from .assemble import assemble, fact_base_text
from .drafting import adjust_ambiguous, draft_variants
from .scoring import score_accomplishment, select
from .variants import check_variant_text, save_variant

logger = logging.getLogger(__name__)


def load_jobs(user):
    return list(FactJob.objects.filter(owner=user).prefetch_related(Prefetch(
        'accomplishments',
        queryset=Accomplishment.objects.filter(is_archived=False).select_related('job').annotate(
            evidence_count=Count('evidence')).prefetch_related('variants'),
    )))


def _record_usage(run, result, purpose, model_id):
    if not result:
        return
    APIUsage.objects.create(owner=run.owner, model=model_id, purpose=purpose,
                            prompt_tokens=result.get('prompt_tokens', 0),
                            completion_tokens=result.get('completion_tokens', 0),
                            cost_usd=result.get('cost_usd', 0))
    FactGenerationRun.objects.filter(pk=run.pk).update(
        prompt_tokens=run.prompt_tokens + result.get('prompt_tokens', 0),
        completion_tokens=run.completion_tokens + result.get('completion_tokens', 0),
        cost_usd=run.cost_usd + Decimal(str(result.get('cost_usd', 0))),
    )
    run.refresh_from_db(fields=['prompt_tokens', 'completion_tokens', 'cost_usd'])


def _note(run, heading, text):
    run.notes = (run.notes + f'\n\n[{heading}]\n{text}').strip()


# ------------------------------------------------------------------ start

def create_run(user, job_description, model_id):
    from resume.models import Application
    if not FactJob.objects.filter(owner=user).exists():
        raise ValidationError('Your fact base is empty. Import a master resume first.')
    model_id = (model_id or '').strip()
    if not model_id or (model_id.endswith(':batch') and not is_ollama(model_id)):
        raise ValidationError('Choose a synchronous model. Batch-only models are not supported by the new method.')
    if job_description.owner_id != user.pk:
        raise ValidationError('That job description is not yours.')
    application, _ = Application.objects.get_or_create(owner=user, job_description=job_description)
    if FactGenerationRun.objects.filter(owner=user, application=application, status__in=FactGenerationRun.ACTIVE).exists():
        raise ValidationError('A new-method run for this job is already in progress.')
    return FactGenerationRun.objects.create(owner=user, job_description=job_description, application=application,
                                            model_id=model_id)


@transaction.atomic
def launch_run(run, user):
    """Start the leased worker for the run's next stage once the row commits."""
    from workers.services.runner import _create_job_run, _spawn_subprocess
    current = FactGenerationRun.objects.select_for_update().get(pk=run.pk, owner=user)
    if current.status not in FactGenerationRun.ACTIVE:
        return None
    job = _create_job_run('run_factbase_generation', user)
    current.worker = job
    current.save(update_fields=['worker'])

    def spawn():
        try:
            _spawn_subprocess(job, user)
        except OSError:
            FactGenerationRun.objects.filter(pk=current.pk).update(
                status='failed', error='Worker could not start. No model request was made.')
    transaction.on_commit(spawn)
    return job


# ------------------------------------------------------------------ worker

def run_stage(run_id, service=None):
    run = FactGenerationRun.objects.select_related('owner', 'job_description', 'application').get(pk=run_id)
    service = service or OpenRouterService(run.owner)
    if run.status == 'queued':
        return analyze_and_draft(run, service)
    if run.status == 'assembling':
        return finish(run, service)
    return run


def analyze_and_draft(run, service):
    claimed = FactGenerationRun.objects.filter(pk=run.pk, status='queued').update(status='analyzing')
    if not claimed:
        return run
    run.status = 'analyzing'
    user, jd = run.owner, run.job_description
    jobs = load_jobs(user)
    analysis = analyze_jd(jd.title, jd.content)
    run.analysis = analysis

    utility_model = AppSettings.get('utility_model', '', user=user).strip()
    if is_ollama(run.model_id):
        utility_model = run.model_id
    ambiguous = [(acc, s) for job in jobs for acc in job.accomplishments.all()
                 for s in [score_accomplishment(acc, analysis)] if s.ambiguous]
    if utility_model and ambiguous:
        try:
            run.adjustments, usage = adjust_ambiguous(service, utility_model, analysis, ambiguous, jd.content)
            _record_usage(run, usage, 'factbase_score_adjust', utility_model)
            _note(run, 'Score adjustments', f'{utility_model} reviewed {len(ambiguous)} ambiguous item(s); '
                                            f'{sum(1 for a in run.adjustments.values() if a["delta"])} changed.')
        except Exception as exc:
            logger.exception('Score adjustment failed for run %s', run.pk)
            _note(run, 'Score adjustments', f'Skipped ({exc}).')

    selection = select(jobs, analysis, adjustments=run.adjustments)
    run.selection = selection
    by_id = {acc.pk: acc for job in jobs for acc in job.accomplishments.all()}
    requests = [(by_id[d['id']], d['family']) for d in selection['drafts_needed'] if d['id'] in by_id]
    if requests:
        drafts, usage = draft_variants(service, run.model_id, requests, jd.content)
        _record_usage(run, usage, 'factbase_variant_drafting', run.model_id)
        for draft in drafts:
            VariantDraft.objects.create(run=run, accomplishment=draft['accomplishment'], family=draft['family'],
                                        model_text=draft['model_text'], text=draft['text'],
                                        problems=draft['problems'])
        run.status = 'needs_approval'
    else:
        run.status = 'assembling'
    run.save(update_fields=['analysis', 'adjustments', 'selection', 'status', 'notes'])
    if run.status == 'assembling':
        return finish(run, service)
    return run


# ------------------------------------------------------------------ approval

@transaction.atomic
def decide_drafts(run, decisions):
    """
    decisions: {draft_id: ('approve' | 'reject', text)}. Approved text is checked again and saved as
    the family's active variant (provenance 'drafted'). -> list of errors; empty when all were applied.
    """
    run = FactGenerationRun.objects.select_for_update().get(pk=run.pk)
    if run.status != 'needs_approval':
        raise ValidationError('This run is not waiting for approval.')
    errors = []
    now = timezone.now()
    for draft in run.drafts.select_related('accomplishment').filter(status='pending'):
        action, text = decisions.get(draft.pk, (None, ''))
        if action == 'reject':
            draft.status, draft.decided_at = 'rejected', now
            draft.save(update_fields=['status', 'decided_at'])
        elif action == 'approve':
            text = ' '.join((text or draft.text).split())
            problems = check_variant_text(draft.accomplishment, text)
            if problems:
                draft.text, draft.problems = text, problems
                draft.save(update_fields=['text', 'problems'])
                errors.append(f'{draft.accomplishment.code}: ' + ' '.join(problems))
                continue
            variant = save_variant(draft.accomplishment, draft.family, text, provenance='drafted',
                                   source_application=run.application)
            draft.text, draft.problems, draft.variant = text, [], variant
            draft.status, draft.decided_at = 'approved', now
            draft.save(update_fields=['text', 'problems', 'variant', 'status', 'decided_at'])
    if not run.drafts.filter(status='pending').exists():
        run.status = 'assembling'
        run.save(update_fields=['status'])
    return errors


# ------------------------------------------------------------------ assemble, fit, verify

def _chosen_texts(selection):
    return {job['job_id']: [item['text'] for item in job['items']] for job in selection['jobs']}


def build_content(run, jobs, items, master_text):
    """Assemble, scrub, fit and verify. -> (content, selection)"""
    jd = run.job_description
    selection = select(jobs, run.analysis, adjustments=run.adjustments)
    content = assemble(jobs, items, _chosen_texts(selection))

    try:
        content, counts = scrub_ai_phrases(content, job_description=jd.content, master_resume=master_text)
        if counts:
            _note(run, 'AI-phrase scrub', format_scrub_note(counts))
    except Exception:
        logger.exception('AI-phrase scrub failed for run %s', run.pk)

    # Verify; a failing experience section is retried once with every bullet at its default phrasing.
    issues = check_fidelity(master_text, content)
    if any(i.severity == CRITICAL for i in issues):
        defaults = {acc.pk: acc.fact for job in jobs for acc in job.accomplishments.all()}
        for job in selection['jobs']:
            for item in job['items']:
                item['text'], item['family'] = defaults.get(item['id'], item['text']), ''
        retried = assemble(jobs, items, _chosen_texts(selection))
        retry_issues = check_fidelity(master_text, retried)
        if len(retry_issues) < len(issues):
            content, issues = retried, retry_issues
            _note(run, 'Section retry', 'Experience reassembled with default phrasings after a fidelity failure.')
    if issues:
        _note(run, 'Fidelity check', format_issues(issues))
    chronology = check_chronology(content, master_text)
    if chronology:
        _note(run, 'Chronology check', format_issues(chronology))
    formatting = find_formatting_issues(content)
    if formatting:
        _note(run, 'Formatting check', '\n'.join(str(f) for f in formatting))

    try:
        fit = fit_to_page_limit(content, jd.content, RESUME_PAGE_LIMIT, count_resume_pages)
        if fit.dropped:
            content = fit.content
        if fit.dropped or fit.status == OVER:
            _note(run, 'Page fit', format_fit_note(fit, RESUME_PAGE_LIMIT))
    except Exception:
        logger.exception('Page fit failed for run %s', run.pk)
    return content, selection


def _scores_note(selection, analysis):
    mix = ', '.join(f'{k} {round(v * 100)}%' for k, v in sorted(analysis.get('family_mix', {}).items(),
                                                                  key=lambda kv: -kv[1]))
    used = sum(len(j['items']) for j in selection['jobs'])
    return f'Family mix: {mix or "none"}. {used} accomplishment(s) selected, {len(selection["dropped"])} left out.'


def finish(run, service):
    claimed = FactGenerationRun.objects.filter(pk=run.pk, status='assembling', tailored_resume__isnull=True).exists()
    if not claimed:
        return run
    user, jd = run.owner, run.job_description
    jobs = load_jobs(user)
    items = list(FactItem.objects.filter(owner=user))
    master_text = fact_base_text(jobs, items)
    content, selection = build_content(run, jobs, items, master_text)
    _note(run, 'New method', _scores_note(selection, run.analysis))
    last_import = FactBaseImport.objects.filter(owner=user, status='applied').exclude(master_resume=None).first()
    master = last_import.master_resume if last_import else run.application.master_resume

    notes = run.notes
    with transaction.atomic():
        run = FactGenerationRun.objects.select_for_update().get(pk=run.pk)
        if run.tailored_resume_id:
            return run
        run.notes = notes
        tailored = TailoredResume.objects.create(
            owner=user, master_resume=master, application=run.application, content=content,
            generation_method='new', model_used=run.model_id, prompt_tokens=run.prompt_tokens,
            completion_tokens=run.completion_tokens, cost_usd=run.cost_usd, notes=run.notes,
            generation_inputs={
                'version': 1, 'method': 'new', 'run_id': run.pk, 'model_id': run.model_id,
                'master_resume': {'id': master.pk if master else None, 'name': 'Fact base', 'content': master_text},
                'job_description': {'id': jd.pk, 'title': jd.title, 'company': jd.company,
                                    'content': jd.content, 'url': jd.url},
                'analysis': run.analysis, 'adjustments': run.adjustments, 'selection': selection,
            },
        )
        revision = ensure_revision(tailored, origin='generated')
        from resume.services.applications import transition_application
        transition_application(run.application, 'resume_ready', source='generation',
                               expected_stage='saved', reference=str(tailored.pk))
        run.tailored_resume, run.selection, run.status = tailored, selection, 'done'
        run.save(update_fields=['tailored_resume', 'selection', 'status', 'notes'])

    try:
        from resume.services.generation import QA_FALLBACK_MODEL, run_ats_report, run_pdf_qa
        pdf_filename = f'resume_{tailored.pk}_factbase_{run.pk}.pdf'
        pdf_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, pdf_filename)
        generate_ats_resume_pdf(content, pdf_path)
        artifact = attach_pdf(tailored, revision, f'resumes/{pdf_filename}')
        run_ats_report(tailored, pdf_path, jd.content, artifact=artifact)
        utility_model = AppSettings.get('utility_model', '', user=user).strip()
        qa_model = run.model_id if is_ollama(run.model_id) else (utility_model or QA_FALLBACK_MODEL)
        run_pdf_qa(tailored, content, service, qa_model, artifact=artifact)
    except Exception as exc:
        logger.exception('PDF step failed for run %s', run.pk)
        FactGenerationRun.objects.filter(pk=run.pk).update(
            error=f'PDF step failed ({exc}); the resume itself was saved.')
    return run
