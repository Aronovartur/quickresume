"""
Shared resume-generation pipeline used by both the single Generate Resume
view and batch generation. Compresses inputs, runs optional utility-model
preprocessing, generates the tailored resume, and produces its PDF + QA check.
"""
import base64
import datetime
import logging
import os
import json
import re

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from ..models import (
    APIUsage, AppSettings, AtsReport, FitAssessment, JobDescription, MasterResume, TailoredResume,
    GenerationCheckpoint,
)
from .ats import analyze_pdf_resume, analyze_text
from .ai_phrases import format_scrub_note, scrub_ai_phrases
from .chronology import check_chronology
from .fidelity import check_fidelity, format_issues
from .keyword_tiers import TIER_KEYS, parse_keyword_tiers
from .prompt_safety import sanitize_untrusted_text
from .ollama import is_ollama, get_base_url
from .openrouter import ANTHROPIC_BATCH_MAX_TOKENS, RESUME_PAGE_LIMIT, RESUME_RESPONSE_FORMAT, STRUCTURED_OUTPUT_PROVIDER, OpenRouterService
from .preserve import format_repairs, preserve_master_content
from .page_fit import OVER, UNAVAILABLE, fit_to_page_limit, format_fit_note
from .pdf_generator import count_resume_pages, generate_ats_resume_pdf
from .stream_log import StreamWriter
from .token_utils import compress_resume, compress_text, token_estimate
from .revisions import attach_pdf, ensure_revision
from .salary import fill_salary_range
from .evidence import generation_evidence
from .checkpoints import start_checkpoint, save_response, job_from_checkpoint
from workers.services.lifecycle import worker_write, assert_worker_active

logger = logging.getLogger(__name__)

# Model used as QA fallback when no utility model is configured
QA_FALLBACK_MODEL = 'meta-llama/llama-3.2-3b-instruct:free'


def encode_pending_text(text):
    """
    This project's Postgres database was created with SQL_ASCII server
    encoding. Plain text/varchar columns pass bytes through untouched under
    SQL_ASCII, but jsonb columns actually parse \\uXXXX escapes and try to
    convert them to the server encoding on write — which fails outright the
    moment the text contains any non-ASCII character (an em dash in a
    system prompt, a "…" truncation marker, an accented name, etc.), with
    "Unicode escape value could not be translated to the server's encoding
    SQL_ASCII". notes/system_prompt (unlike job/master-resume ids) are
    free text that can't be guaranteed ASCII-only, so they're base64-encoded
    before going into BatchResumeGenerationRequest.pending_batch_items
    (a JSONField) — see decode_pending_text() for the read side.
    """
    return base64.b64encode((text or '').encode('utf-8')).decode('ascii')


def decode_pending_text(encoded):
    return base64.b64decode((encoded or '').encode('ascii')).decode('utf-8')


def run_pdf_qa(tailored, resume_content, service, qa_model, *, artifact=None):
    """
    Send resume text to a cheap model for a quick presentability check.
    Saves qa_status / qa_notes / qa_passed / qa_model on the TailoredResume and
    logs APIUsage. Non-fatal — silently skips on any error.

    The checker's own words are stored: a failed check with no reason behind it
    is an assertion the reader can neither act on nor argue with.
    """
    try:
        qa_result = service.qa_check_resume(resume_content, qa_model)
        with worker_write():
            tailored.qa_status = qa_result['status']
            tailored.qa_notes = qa_result['notes']
            tailored.qa_passed = qa_result['passed']
            tailored.qa_model = qa_model
            values = {field: getattr(tailored, field) for field in ('qa_status', 'qa_notes', 'qa_passed', 'qa_model')}
            if artifact:
                artifact.qa = values
                artifact.save(update_fields=['qa'])
            current = TailoredResume.objects.filter(pk=tailored.pk, content=resume_content)
            if artifact:
                current = current.filter(revision_number=artifact.revision.number, pdf_file=artifact.pdf_file.name)
            current.update(**values)
            APIUsage.objects.create(
                owner=tailored.owner,
                model=qa_model,
                prompt_tokens=qa_result['prompt_tokens'],
                completion_tokens=qa_result['completion_tokens'],
                cost_usd=qa_result['cost_usd'],
                purpose='pdf_qa',
            )

    except Exception:
        pass


def run_ats_report(tailored, pdf_path, job_description_text='', *, artifact=None):
    """Store a deterministic parse-check + JD-coverage report for a generation.

    Costs no tokens and never fails a generation the user already paid for: any
    exception here is logged away and the resume stands as it is.
    """
    try:
        analysis = analyze_pdf_resume(
            pdf_path,
            job_description=job_description_text or None,
            now=timezone.now(),
            file_name=os.path.basename(pdf_path),
        )
        with worker_write():
            AtsReport.objects.create(
                tailored_resume=tailored, artifact=artifact, source='pdf', **analysis.as_model_kwargs()
            )
            tailored.ats_score = analysis.score
            current = TailoredResume.objects.filter(pk=tailored.pk, revision_number=tailored.revision_number)
            if artifact:
                current = current.filter(pdf_file=artifact.pdf_file.name, revision_number=artifact.revision.number)
            current.update(ats_score=analysis.score)

        return analysis
    except Exception:
        logger.exception('ATS parse check failed for TailoredResume %s', tailored.pk)
        return None


def run_fit_analysis(job_description, master_resume=None):
    """Score how well a master resume's text covers a newly added job description.

    Runs off the master resume's plain text rather than a PDF, so this is the
    resume's own words against this posting's vocabulary — not a parse check
    (there is no rendered file yet to parse). Defaults to the owner's default
    master resume; returns None with nothing stored if there isn't one, so a
    user who hasn't picked a default yet just sees no analysis rather than an
    error. Never blocks JD creation: any failure here is logged and swallowed.
    """
    if master_resume is None:
        master_resume = MasterResume.objects.filter(
            owner=job_description.owner, is_default=True,
        ).first()
    if master_resume is None:
        return None
    try:
        analysis = analyze_text(
            master_resume.content, job_description=job_description.content, now=timezone.now(),
        )
        return AtsReport.objects.create(
            master_resume=master_resume, job_description=job_description,
            source='content', **analysis.as_model_kwargs()
        )
    except Exception:
        logger.exception('Fit analysis failed for JobDescription %s', job_description.pk)
        return None


_FIT_LEVEL_RE = re.compile(r'FIT LEVEL:\s*(Strong|Moderate|Weak)', re.I)
_CRITICAL_GAP_RE = re.compile(r'CRITICAL GAP:\s*(.+)', re.I | re.S)


def run_fit_assessment(job_description, master_resume=None, *, force=False):
    """Ask the owner's utility model for a quick Strong/Moderate/Weak fit
    read plus the single biggest gap, so the application board can show a
    badge the moment a job description is added - before any tailored resume
    exists. Companion to run_fit_analysis() (deterministic keyword coverage,
    AtsReport): this is a model judgment call instead, using the same cheap
    utility model as infer_job_role/infer_job_category rather than the
    primary model resume generation uses.

    Off by default - opt in from Settings (AppSettings key 'fit_assessment_enabled'),
    since it's an extra LLM call on every JD add. `force=True` skips that
    opt-in check (but not the default-master-resume/utility-model
    prerequisites below) - for backfill_fit_assessment, where running it is
    already an explicit, deliberate action and the on-add opt-in doesn't
    apply. Defaults to the owner's default master resume; returns None with
    nothing stored if there isn't one, or if no utility model is configured.
    Never blocks JD creation: any failure here is logged and swallowed, same
    as run_fit_analysis().
    """
    user = job_description.owner
    if not force and AppSettings.get('fit_assessment_enabled', '', user=user) != '1':
        return None
    if master_resume is None:
        master_resume = MasterResume.objects.filter(owner=user, is_default=True).first()
    if master_resume is None:
        return None
    utility_model = AppSettings.get('utility_model', '', user=user).strip()
    if not utility_model:
        return None
    try:
        service = OpenRouterService(user=user)
        # Hand the model the deterministic read's unmatched terms so it can say which are real gaps and
        # which are wording. Silent when no coverage report exists yet (e.g. backfill) - the call is
        # then exactly what it was before.
        report = job_description.fit_analyses.filter(master_resume=master_resume).first()
        missing_terms = ((report.jd_coverage or {}).get('missing_terms') or []) if report else []
        extra = {'missing_terms': missing_terms} if missing_terms else {}
        result = service.assess_fit_level(
            master_resume.content, job_description.content, utility_model, **extra,
        )
        content = result['content'] or ''
        level_match = _FIT_LEVEL_RE.search(content)
        gap_match = _CRITICAL_GAP_RE.search(content)
        fit_level = level_match.group(1).lower() if level_match else ''
        critical_gap = gap_match.group(1).strip() if gap_match else ''
        APIUsage.objects.create(
            owner=user, model=utility_model,
            prompt_tokens=result['prompt_tokens'], completion_tokens=result['completion_tokens'],
            cost_usd=result['cost_usd'], purpose='fit_assessment',
        )
        assessment, _created = FitAssessment.objects.update_or_create(
            job_description=job_description,
            defaults={
                'master_resume': master_resume, 'fit_level': fit_level,
                'critical_gap': critical_gap, 'model_used': utility_model,
            },
        )
        return assessment
    except Exception:
        logger.exception('Fit assessment failed for JobDescription %s', job_description.pk)
        return None


def backfill_fit_assessments(owner=None, stage='saved', dry_run=False):
    """Run run_fit_assessment(force=True) for every job description that
    doesn't have one yet, optionally narrowed to one owner and/or one
    application stage (default: 'saved'). Used directly (owner=None, every
    user) by the backfill_fit_assessment management command. For a single
    logged-in user's own action, call backfill_fit_assessments_for_user()
    instead of passing owner= here yourself - it adds the checks that keep
    that action from ever reaching another user's job descriptions, rather
    than relying on the caller to have passed the right thing.

    Returns {'assessed', 'failed', 'no_default_resume', 'skipped_wrong_owner',
    'would_assess'} - the last a list of the JobDescriptions that would be
    assessed, populated only when dry_run=True (dry_run never calls the LLM).
    'skipped_wrong_owner' should always be 0; see the loop below for why it
    exists at all.
    """
    job_descriptions = JobDescription.objects.filter(fit_assessment__isnull=True)
    if owner is not None:
        job_descriptions = job_descriptions.filter(owner=owner)
    if stage:
        job_descriptions = job_descriptions.filter(application__stage=stage)

    default_master_resumes_qs = MasterResume.objects.filter(is_default=True)
    if owner is not None:
        default_master_resumes_qs = default_master_resumes_qs.filter(owner=owner)
    default_master_resumes = {mr.owner_id: mr for mr in default_master_resumes_qs}

    return _process_backfill_candidates(
        job_descriptions.select_related('owner'), default_master_resumes, owner=owner, dry_run=dry_run,
    )


def _process_backfill_candidates(job_descriptions, default_master_resumes, *, owner, dry_run):
    """The per-item loop behind backfill_fit_assessments(), split out so its
    owner guard can be exercised directly in tests against a deliberately
    unfiltered queryset - i.e. the exact failure mode (the owner filter in
    backfill_fit_assessments() silently stops filtering) that the guard
    exists to catch - without that test depending on the filtering bug
    actually existing.
    """
    assessed = failed = no_default_resume = skipped_wrong_owner = 0
    would_assess = []
    for jd in job_descriptions:
        # Belt-and-braces check, independent of whatever filtering the
        # caller already did: an owner-scoped call must never run an LLM
        # call against, or write a FitAssessment for, a job description it
        # doesn't own - even if a future change ever stopped filtering
        # correctly upstream. This is the actual guarantee behind
        # backfill_fit_assessments_for_user(); nothing here just trusts the
        # caller to have filtered right.
        if owner is not None and jd.owner_id != owner.pk:
            logger.error(
                'backfill_fit_assessments: refusing to process JobDescription %s (owner %s) '
                'while scoped to owner %s - the caller should have excluded it.',
                jd.pk, jd.owner_id, owner.pk,
            )
            skipped_wrong_owner += 1
            continue
        master_resume = default_master_resumes.get(jd.owner_id)
        if master_resume is None:
            no_default_resume += 1
            continue
        if dry_run:
            would_assess.append(jd)
            assessed += 1
            continue
        assessment = run_fit_assessment(jd, master_resume=master_resume, force=True)
        if assessment is None:
            failed += 1
        else:
            assessed += 1

    return {
        'assessed': assessed, 'failed': failed, 'no_default_resume': no_default_resume,
        'skipped_wrong_owner': skipped_wrong_owner, 'would_assess': would_assess,
    }


def backfill_fit_assessments_for_user(user, stage='saved'):
    """Owner-locked entry point for the per-user "Backfill My Saved Job
    Descriptions" Settings-page button (see
    resume/views.py:fit_assessment_backfill). `user` is a required, validated
    argument here - unlike backfill_fit_assessments()'s optional owner=
    kwarg, which defaults to running for every user - so the button's
    request handler has no way to accidentally end up running this for
    anyone but the person who clicked it. Raises PermissionDenied for
    anything that isn't a real, saved, authenticated user (never silently
    falls back to an unscoped run).
    """
    if user is None or not getattr(user, 'is_authenticated', False) or not user.pk:
        raise PermissionDenied('A logged-in user is required to run this backfill.')
    return backfill_fit_assessments(owner=user, stage=stage)


def infer_job_role(job_description):
    """
    Classify a job description into a short, normalized role/title family
    (e.g. 'Backend Engineer', 'Product Manager') using the owner's utility
    model, so a corpus of many JDs can later be filtered to related roles
    (see analysis.services.candidate_profile) instead of blending unrelated
    job types together. Skipped entirely if no utility model is configured
    - same gating as the JD-preprocessing steps in
    prepare_tailored_resume_job(). Never blocks JD creation/edit: any
    failure here is logged and swallowed, same as run_fit_analysis().
    """
    user = job_description.owner
    utility_model = AppSettings.get('utility_model', '', user=user).strip()

    if not utility_model:
        return None
    try:
        service = OpenRouterService(user=user)
        result = service.infer_job_role(job_description.title, job_description.content, utility_model)
        role = result['content'].strip().strip('."\'')[:100]
        APIUsage.objects.create(
            owner=user, model=utility_model,
            prompt_tokens=result['prompt_tokens'], completion_tokens=result['completion_tokens'],
            cost_usd=result['cost_usd'], purpose='job_role_inference',
        )
        job_description.inferred_role = role
        job_description.role_inferred_at = timezone.now()
        job_description.save(update_fields=['inferred_role', 'role_inferred_at'])
        return role
    except Exception:
        logger.exception('Role inference failed for JobDescription %s', job_description.pk)
        return None


def infer_job_category(job_description):
    """
    Sort a job description into one of JobDescription's fixed category
    choices (the same taxonomy as MasterResume.target_role) using the
    owner's utility model. Exists alongside infer_job_role because that
    field is free text and clusters too loosely to filter a JD corpus by -
    this gives a small, stable set of buckets instead (see
    analysis.services.candidate_profile). Skipped entirely if no utility
    model is configured, and never blocks JD creation/edit: any failure is
    logged and swallowed, same as infer_job_role().
    """
    user = job_description.owner
    utility_model = AppSettings.get('utility_model', '', user=user).strip()
    if not utility_model:
        return None
    try:
        service = OpenRouterService(user=user)
        category_choices = JobDescription._meta.get_field('category').choices
        result = service.classify_job_category(
            job_description.title, job_description.content, category_choices, utility_model,
        )
        code = result['content'].strip().strip('."\'').lower()
        valid_codes = {c for c, _ in category_choices if c}
        if code not in valid_codes:
            code = 'other'
        APIUsage.objects.create(
            owner=user, model=utility_model,
            prompt_tokens=result['prompt_tokens'], completion_tokens=result['completion_tokens'],
            cost_usd=result['cost_usd'], purpose='job_category_inference',
        )
        job_description.category = code
        job_description.category_inferred_at = timezone.now()
        job_description.save(update_fields=['category', 'category_inferred_at'])
        return code
    except Exception:
        logger.exception('Category inference failed for JobDescription %s', job_description.pk)
        return None


def prepare_tailored_resume_job(
    user, master_resume, job_description, model_id, *,
    notes='', is_government_job=False, service=None, stream=None, evidence_ids=None,
):
    """
    Phase 1 of tailored-resume generation: runs utility-model preprocessing
    (JD boilerplate strip + keyword extraction — cheap/fast, never subject
    to the Batch API restriction) and builds the exact messages that will be
    sent to the primary model, without calling it yet.

    Used directly by generate_tailored_resume_for_jd() for the normal
    synchronous path, and by batch_generate_resumes.py for ":batch"-only
    model ids, where every item's messages must be collected up front and
    submitted together via OpenRouterService.submit_batch() instead of
    calling the model once per item (see finalize_tailored_resume_job() and
    poll_and_finalize_openrouter_batch() for the rest of that flow).

    Returns a dict of everything finalize_tailored_resume_job() needs:
    {user, master_resume, job_description, model_id, notes, system_prompt,
    messages, service}.

    Pass a stream_log.StreamWriter as `stream` to echo every pipeline step to
    this job's transcript for the live view. Without one nothing changes: the
    writes go to a no-op sink. The Batch API path never passes one.
    """
    evidence = generation_evidence(user, evidence_ids)
    service = service or OpenRouterService(user)
    stream = stream or StreamWriter(None)
    utility_model = AppSettings.get('utility_model', '', user=user).strip()
    if is_ollama(model_id):
        utility_model = model_id

    user_story = AppSettings.get('user_story', '', user=user)
    generation_inputs = {
        'version': 1, 'master_resume': {'id': master_resume.pk, 'name': master_resume.name, 'content': master_resume.content},
        'job_description': {'id': job_description.pk, 'title': job_description.title,
                            'company': job_description.company, 'content': job_description.content, 'url': job_description.url},
        'user_story': user_story, 'model_id': model_id, 'utility_model': utility_model,
        'is_government_job': is_government_job,
        'candidate_evidence': evidence,
        'parameters': {'temperature': 0.3, 'response_format': RESUME_RESPONSE_FORMAT,
                       'provider': STRUCTURED_OUTPUT_PROVIDER},
    }
    if is_ollama(model_id):
        generation_inputs['provider'] = 'ollama'
        generation_inputs['execution_mode'] = 'synchronous'
        generation_inputs['parameters'] = {
            'temperature': 0.3, 'num_ctx': 32768,
            'format': RESUME_RESPONSE_FORMAT['json_schema']['schema'],
            'endpoint': get_base_url(user) + '/api/chat',
        }
    elif model_id.endswith(':batch'):
        native = model_id.startswith('anthropic/')
        generation_inputs['execution_mode'] = 'batch'
        generation_inputs['parameters'] = {
            'response_format': RESUME_RESPONSE_FORMAT,
            'endpoint': '/v1/messages' if native else '/v1/chat/completions',
        }
        if native:
            generation_inputs['parameters']['max_tokens'] = ANTHROPIC_BATCH_MAX_TOKENS
    else:
        generation_inputs['execution_mode'] = 'synchronous'

    # Pay range for the JD: read from the posting, else a fair-market estimate.
    # Never blocks generation - failures are logged inside.
    try:
        stream.status('Determining the salary range…')
        source = fill_salary_range(job_description, service, generation_model=model_id)
        if source:
            stream.status(f'Salary range ({source}): {job_description.salary_display}')
    except Exception:
        logger.exception('Salary range step failed for JobDescription %s', job_description.pk)

    compressed_resume = compress_resume(master_resume.content)
    # Postings come from scrapers and extensions; redact instruction-like text before any model sees it.
    compressed_jd, redactions = sanitize_untrusted_text(compress_text(job_description.content))

    preprocessing_log = []
    if redactions:
        preprocessing_log.append(f"Job description: {redactions} instruction-like phrase(s) redacted")
        stream.status(f'Redacted {redactions} instruction-like phrase(s) from the job description.')
    clean_jd = compressed_jd
    keywords = None

    if utility_model:
        stream.status(f'Stripping boilerplate from the job description with {utility_model}…')
        try:
            strip_result = service.strip_jd_boilerplate(compressed_jd, utility_model)
            clean_jd = strip_result['content']
            APIUsage.objects.create(
                owner=user,
                model=utility_model,
                prompt_tokens=strip_result['prompt_tokens'],
                completion_tokens=strip_result['completion_tokens'],
                cost_usd=strip_result['cost_usd'],
                purpose='jd_preprocessing',
            )
            saved = token_estimate(compressed_jd) - token_estimate(clean_jd)
            preprocessing_log.append(
                f"JD stripped by {utility_model} (~{max(0, saved)} tokens saved)"
            )
            stream.status(f'Job description trimmed (~{max(0, saved)} tokens saved).')
        except Exception as e:
            clean_jd = compressed_jd
            preprocessing_log.append(f"JD strip skipped ({e})")
            stream.status(f'JD strip skipped ({e}).')

        stream.status('Extracting the key requirements…')
        try:
            kw_result = service.extract_keywords(clean_jd, utility_model)
            keywords = parse_keyword_tiers(kw_result['content'])
            APIUsage.objects.create(
                owner=user,
                model=utility_model,
                prompt_tokens=kw_result['prompt_tokens'],
                completion_tokens=kw_result['completion_tokens'],
                cost_usd=kw_result['cost_usd'],
                purpose='keyword_extraction',
            )
            tier_counts = ', '.join(f"{key}={len(keywords[key])}" for key in TIER_KEYS)
            preprocessing_log.append(f"Keywords extracted ({tier_counts})")
            stream.status(f"Key requirements extracted ({tier_counts}).")
        except Exception as e:
            keywords = None
            preprocessing_log.append(f"Keyword extraction skipped ({e})")
            stream.status(f'Keyword extraction skipped ({e}).')

    messages, system_prompt = service.build_tailored_resume_messages(
        master_resume_content=compressed_resume,
        job_description_content=clean_jd,
        model_id=model_id,
        keywords=keywords,
        is_government_job=is_government_job,
        user_story=user_story,
        **({'candidate_evidence': evidence} if evidence else {}),
    )

    if preprocessing_log:
        separator = '\n\n[Preprocessing]\n'
        notes = (notes + separator + '\n'.join(preprocessing_log)).strip()

    generation_inputs.update(messages=messages, system_prompt=system_prompt)
    return {
        'user': user,
        'master_resume': master_resume,
        'job_description': job_description,
        'model_id': model_id,
        'notes': notes,
        'system_prompt': system_prompt,
        'messages': messages,
        'service': service,
        'generation_inputs': generation_inputs,
    }


def finalize_tailored_resume_job(job, result, *, stream=None, run_qa=True, recovering=False):
    """
    Phase 2 of tailored-resume generation: given a job dict from
    prepare_tailored_resume_job() (or reconstructed from
    BatchResumeGenerationRequest.pending_batch_items — see
    poll_and_finalize_openrouter_batch()) and the raw LLM result
    ({content, prompt_tokens, completion_tokens, cost_usd}), persists the
    TailoredResume, bumps the application stage, and generates the PDF + QA
    check.

    Returns (tailored_resume, pdf_error) — pdf_error is None on success, or
    a message if the resume generated fine but PDF/QA failed (non-fatal).

    `stream` is the same optional StreamWriter phase 1 takes; the Batch API
    path leaves it out.
    """
    stream = stream or StreamWriter(None)
    user = job['user']
    master_resume = job['master_resume']
    job_description = job['job_description']
    model_id = job['model_id']
    notes = job['notes']
    service = job['service']

    checkpoint = job.get('checkpoint')
    if checkpoint is None:
        checkpoint, _ = start_checkpoint(job, job.get('attempt_key'))
        job['checkpoint'] = checkpoint
    if checkpoint.owner_id != user.pk or checkpoint.application_id != job_description.application.pk:
        raise ValueError('Saved attempt does not belong to this generation.')
    checkpoint = save_response(checkpoint, result)
    job = job_from_checkpoint(checkpoint, service)
    master_resume = job['master_resume']
    model_id = job['model_id']
    notes = job['notes']
    result = checkpoint.response
    content, assessment = service.split_resume_assessment(result['content'])

    # Local scrub of stock AI wording ('utilized', 'in order to'); keeps phrases the JD or master uses.
    # Never blocks: on any failure the model's text is stored as-is.
    try:
        gen_inputs = job.get('generation_inputs', {})
        content, scrubbed = scrub_ai_phrases(
            content,
            job_description=gen_inputs.get('job_description', {}).get('content') or job_description.content,
            master_resume=gen_inputs.get('master_resume', {}).get('content') or (master_resume.content if master_resume else ''),
        )
        if scrubbed:
            notes = (notes + '\n\n[AI-phrase scrub]\n' + format_scrub_note(scrubbed)).strip()
            stream.status(f'Replaced {sum(scrubbed.values())} stock AI phrase(s).')
    except Exception:
        logger.exception('AI-phrase scrub failed for JobDescription %s', job_description.pk)

    # Restore the master's role tools lines and projects section from the master itself rather than
    # trusting the prompt to keep them. Runs before page fit so the page count includes them.
    master_text = job.get('generation_inputs', {}).get('master_resume', {}).get('content') \
        or (master_resume.content if master_resume else '')
    try:
        content, repairs = preserve_master_content(master_text, content)
        if repairs:
            notes = (notes + '\n\n[Preserved from master]\n' + format_repairs(repairs)).strip()
            stream.status(f'Restored {len(repairs)} item(s) the model dropped from the master resume.')
    except Exception:
        logger.exception('Master preservation failed for JobDescription %s', job_description.pk)

    # Enforce the page limit by measuring, not by asking: when the rendered draft is over, drop the
    # least JD-relevant bullets (never below one per entry). Skipped for government postings, whose
    # prompt budget is deliberately larger. The untrimmed model output stays in raw_output.
    try:
        if not job.get('generation_inputs', {}).get('is_government_job'):
            jd_text = job.get('generation_inputs', {}).get('job_description', {}).get('content') or job_description.content
            fit = fit_to_page_limit(content, jd_text, RESUME_PAGE_LIMIT, count_resume_pages)
            if fit.dropped:
                content = fit.content
                notes = (notes + '\n\n[Page fit]\n' + format_fit_note(fit, RESUME_PAGE_LIMIT)).strip()
                stream.status(f'Page fit: cut {len(fit.dropped)} bullet(s) to meet the {RESUME_PAGE_LIMIT}-page limit.')
            elif fit.status == OVER:
                notes = (notes + '\n\n[Page fit]\n' + format_fit_note(fit, RESUME_PAGE_LIMIT)).strip()
            elif fit.status == UNAVAILABLE:
                stream.status('Page fit skipped: could not measure the page count.')
    except Exception:
        logger.exception('Page fit failed for JobDescription %s', job_description.pk)

    # Deterministic check that the draft traces back to the master. Informational only: it never
    # blocks or edits the resume, and a failure here must not lose a paid-for generation.
    try:
        fidelity_issues = check_fidelity(master_text, content)
        if fidelity_issues:
            notes = (notes + '\n\n[Fidelity check]\n' + format_issues(fidelity_issues)).strip()
            stream.status(f'Fidelity check: {len(fidelity_issues)} item(s) to review (see notes).')
    except Exception:
        logger.exception('Fidelity check failed for JobDescription %s', job_description.pk)

    # Same contract for the dates the draft shows: duration claims and gaps left by a cut role.
    try:
        chronology_issues = check_chronology(content, master_text)
        if chronology_issues:
            notes = (notes + '\n\n[Chronology check]\n' + format_issues(chronology_issues)).strip()
            stream.status(f'Chronology check: {len(chronology_issues)} item(s) to review (see notes).')
    except Exception:
        logger.exception('Chronology check failed for JobDescription %s', job_description.pk)

    with worker_write():
        checkpoint = GenerationCheckpoint.objects.select_for_update().get(pk=checkpoint.pk)
        if checkpoint.finalized_at and not checkpoint.output_id:
            raise ValueError('The original output was deleted. Start a new generation to create another resume.')
        if checkpoint.output_id:
            tailored = checkpoint.output
            revision = tailored.revisions.get(number=1)
            content = revision.content
        else:
            tailored = TailoredResume.objects.create(
                owner=user,
                master_resume=master_resume,
                application=job_description.application,
                content=content,
                assessment=assessment,
                system_prompt=job['system_prompt'],
                model_used=model_id,
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
                notes=notes,
                generation_inputs={**job.get('generation_inputs', {}), 'raw_output': result['content']}
                                  if job.get('generation_inputs') else {},
            )
            revision = ensure_revision(tailored, origin='generated')

            application = job_description.application
            update_fields = []

            # First resume for a still-"Saved" application moves it into its own
            # swimlane on the board — distinguishes "JD added, resume drafted" from
            # "JD added, nothing done yet" without touching applications a user has
            # already progressed further (applied, interview, etc.).
            from .applications import transition_application
            transition_application(application, 'resume_ready', source='generation',
                                   expected_stage='saved', reference=str(tailored.pk))

            # Keep Application.master_resume pointing at whichever master resume
            # actually produced the most recent tailored resume for this
            # application, regardless of which path generated it (the sidebar
            # dropdown, the single Generate Resume form picking a different one, a
            # batch run, or the OpenRouter Batch API) — so anything that reads
            # application.master_resume afterward (e.g. analysis.services.queue's
            # gap-analysis trigger) reflects what was actually sent, not just
            # whatever was last queued to try next.
            if not recovering and master_resume is not None and application.master_resume_id != master_resume.pk:
                application.master_resume = master_resume
                update_fields.append('master_resume')

            if update_fields:
                application.save(update_fields=update_fields)

            checkpoint.output = tailored
            checkpoint.finalized_at = timezone.now()
            checkpoint.save(update_fields=['output', 'finalized_at'])

    pdf_error = None
    stream.status('Rendering the PDF…')
    try:
        # Only local rendering is serialized here. No provider request holds a lock.
        with worker_write():
            checkpoint = GenerationCheckpoint.objects.select_for_update().get(pk=checkpoint.pk)
            artifact = checkpoint.artifact
            if artifact is None:
                pdf_filename = f'resume_{tailored.pk}_{checkpoint.pk.hex}.pdf'
                pdf_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
                os.makedirs(pdf_dir, exist_ok=True)
                pdf_path = os.path.join(pdf_dir, pdf_filename)
                generate_ats_resume_pdf(content, pdf_path)
                artifact = attach_pdf(tailored, revision, f'resumes/{pdf_filename}')
                checkpoint.artifact = artifact
                checkpoint.save(update_fields=['artifact'])
                stream.status('Running the deterministic ATS parse check…')
                jd_content = job.get('generation_inputs', {}).get('job_description', {}).get('content', job_description.content)
                run_ats_report(tailored, pdf_path, jd_content, artifact=artifact)
            check_qa = run_qa and not checkpoint.qa_started
            if check_qa:
                checkpoint.qa_started = True
                checkpoint.save(update_fields=['qa_started'])

        if check_qa:
            utility_model = AppSettings.get('utility_model', '', user=user).strip()
            qa_model = model_id if is_ollama(model_id) else (utility_model or QA_FALLBACK_MODEL)
            stream.status(f'Checking the PDF is presentable with {qa_model}…')
            run_pdf_qa(tailored, content, service, qa_model, artifact=artifact)
    except Exception as e:
        pdf_error = str(e)
        stream.status(f'PDF step failed ({e}) — the resume itself was saved.')

    return tailored, pdf_error


def generate_tailored_resume_for_jd(
    user, master_resume, job_description, model_id, *,
    notes='', is_government_job=False, service=None, stream=None, attempt_key=None, evidence_ids=None,
):
    """
    Run the full generation pipeline for one (master resume, job description)
    pair and persist a TailoredResume + PDF for it. Thin synchronous wrapper
    around prepare_tailored_resume_job() + finalize_tailored_resume_job() —
    used by the single "Generate Resume" page and by batch generation for
    regular (non ":batch") model ids.

    Returns (tailored_resume, pdf_error). pdf_error is None on success, or a
    message if the resume generated fine but PDF/QA failed (non-fatal).
    Raises on a hard failure of the core LLM generation step.

    Pass a stream_log.StreamWriter as `stream` to have every pipeline step
    echoed to this job's transcript file for the live view. Without one,
    nothing about the run changes.

    The primary model reply is a single JSON object (see
    resume/services/resume_json.py), not prose, so this call is always a
    single blocking request rather than a token-by-token stream — a stream of
    raw JSON fragments has nothing readable to show while it's in progress.
    """
    service = service or OpenRouterService(user)
    stream = stream or StreamWriter(None)

    if attempt_key:
        previous = GenerationCheckpoint.objects.filter(dedupe_key=attempt_key, owner=user).first()
        if previous:
            if previous.application.job_description_id != job_description.pk:
                raise ValueError('Attempt identity belongs to another job description.')
            if not previous.response_saved_at:
                raise ValueError('This attempt has no saved response. Review the interrupted request before starting a new generation.')
            return finalize_tailored_resume_job(job_from_checkpoint(previous, service), previous.response,
                                               stream=stream, run_qa=False, recovering=True)

    job = prepare_tailored_resume_job(
        user, master_resume, job_description, model_id,
        notes=notes, is_government_job=is_government_job, service=service,
        stream=stream, evidence_ids=evidence_ids,
    )

    checkpoint, created = start_checkpoint(job, attempt_key)
    if not created:
        raise ValueError('This generation attempt is already in progress. No model request was repeated.')
    job['checkpoint'] = checkpoint
    assert_worker_active()
    stream.status(f'Writing the tailored resume with {model_id}… (this can take a minute)')

    result = service.call_messages(
        job['messages'], model_id, temperature=0.3,
        response_format=RESUME_RESPONSE_FORMAT, provider=STRUCTURED_OUTPUT_PROVIDER,
    )
    save_response(checkpoint, result)
    return finalize_tailored_resume_job(job, result, stream=stream)


def poll_and_finalize_openrouter_batch(batch_request):
    """
    Cheap check called from the batch detail page on every load: if this
    batch request has a submitted-but-not-finalized OpenRouter Batch API job
    (see batch_generate_resumes.py's handling of ":batch"-only model ids),
    polls it and, once OpenRouter reports a terminal status, finalizes every
    pending item — creating its TailoredResume, generating the PDF, running
    QA — the same finishing work generate_tailored_resume_for_jd() does
    inline for the synchronous path.

    No-op if there's no pending batch. Never raises: a transient error
    polling OpenRouter is silently retried on the next page load, and a
    per-item finalize failure is recorded on that item alone so it can't
    block the rest.
    """
    if not batch_request.openrouter_batch_id or not batch_request.pending_batch_items:
        return

    user = batch_request.owner
    service = OpenRouterService(user)
    try:
        status_obj = service.get_batch(batch_request.openrouter_batch_id)
    except Exception:
        return

    status = status_obj.get('status', '')
    pending = batch_request.pending_batch_items

    if status not in ('completed', 'failed', 'expired', 'cancelled'):
        if status != batch_request.batch_api_status:
            batch_request.batch_api_status = status
            batch_request.save(update_fields=['batch_api_status'])
        return

    batch_request.batch_api_status = status
    results = list(batch_request.results)

    if status != 'completed':
        for record in pending:
            results.append({
                'job_description_id': record['job_description_id'],
                'ok': False,
                'error': f'OpenRouter batch {status} before finishing.',
            })
    else:
        result_map = {r['custom_id']: r for r in (status_obj.get('results') or [])}
        jd_map = {
            jd.pk: jd for jd in
            JobDescription.objects.filter(owner=user, pk__in=[r['job_description_id'] for r in pending])
        }
        master_resume_map = {
            mr.pk: mr for mr in
            MasterResume.objects.filter(owner=user, pk__in=[r['master_resume_id'] for r in pending])
        }

        for record in pending:
            jd = jd_map.get(record['job_description_id'])
            master_resume = master_resume_map.get(record['master_resume_id'])
            if jd is None or master_resume is None:
                results.append({
                    'job_description_id': record['job_description_id'], 'ok': False,
                    'error': 'Job description or master resume no longer exists.',
                })
                continue

            raw_result = result_map.get(record['custom_id'])
            if raw_result is None:
                results.append({
                    'job_description_id': jd.pk, 'ok': False,
                    'error': 'No result returned for this item.',
                })
                continue

            try:
                parsed = service.parse_batch_result(raw_result, batch_request.model_id)
                job = {
                    'attempt_key': f'openrouter:{batch_request.pk}:{record["custom_id"]}',
                    'user': user,
                    'master_resume': master_resume,
                    'job_description': jd,
                    'model_id': batch_request.model_id,
                    'notes': decode_pending_text(record['notes']),
                    'system_prompt': decode_pending_text(record['system_prompt']),
                    'service': service,
                    'generation_inputs': json.loads(decode_pending_text(record['generation_inputs']))
                                         if record.get('generation_inputs') else {},
                }
                tailored, pdf_error = finalize_tailored_resume_job(job, parsed)
                results.append({
                    'job_description_id': jd.pk, 'ok': True,
                    'tailored_resume_id': tailored.pk, 'pdf_error': pdf_error,
                })
            except Exception as exc:
                results.append({'job_description_id': jd.pk, 'ok': False, 'error': str(exc)})

    batch_request.results = results
    batch_request.pending_batch_items = []
    batch_request.save(update_fields=['results', 'pending_batch_items', 'batch_api_status'])
