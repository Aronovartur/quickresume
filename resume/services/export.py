"""
Builds the resume/JD export bundle shared by the CSV download and the AI
analysis feature — single source of truth so both see identical data.
"""
import csv
import hashlib
import io

from ..models import MasterResume, TailoredResume
from .token_utils import compress_resume, compress_text, diff_against_master


def build_export_bundle(user):
    """
    Returns {'masters_csv', 'prompts_csv', 'pairs_csv', 'resume_count'}.
    Master resumes and system prompts are deduplicated (each written once,
    referenced by id) since they repeat across many applications; each
    tailored resume is stored as a compact diff against its master rather
    than full text. See export_resume_jd_pairs / analyze_prompt_performance
    in views.py for how this gets used.
    """
    master_resumes = MasterResume.objects.filter(owner=user).order_by('pk')
    tailored_resumes = (
        TailoredResume.objects.filter(owner=user)
        .select_related('master_resume', 'application__job_description')
        .order_by('created_at')
    )

    masters_io = io.StringIO()
    writer = csv.writer(masters_io)
    writer.writerow(['master_resume_id', 'name', 'target_role', 'content'])
    for mr in master_resumes:
        writer.writerow([mr.pk, mr.name, mr.target_role, compress_resume(mr.content)])

    prompts_by_hash = {}  # prompt_id -> prompt content, in first-seen order

    def _prompt_id(system_prompt):
        if not system_prompt:
            return ''
        prompt_id = hashlib.sha256(system_prompt.encode()).hexdigest()[:12]
        prompts_by_hash.setdefault(prompt_id, system_prompt)
        return prompt_id

    pairs_io = io.StringIO()
    writer = csv.writer(pairs_io)
    writer.writerow([
        'tailored_resume_id', 'jd_id', 'jd_title', 'jd_company',
        'master_resume_id', 'prompt_id', 'model_used', 'qa_status', 'qa_passed',
        'jd_content', 'resume_diff_vs_master', 'assessment', 'notes', 'created_at',
    ])
    resume_count = 0
    for tr in tailored_resumes:
        resume_count += 1
        jd = tr.application.job_description
        master = tr.master_resume
        tailored_content = compress_text(tr.content)
        if master:
            resume_field = diff_against_master(compress_resume(master.content), tailored_content)
        else:
            resume_field = tailored_content
        writer.writerow([
            tr.pk, jd.pk, jd.title, jd.company,
            master.pk if master else '',
            _prompt_id(compress_text(tr.system_prompt)),
            tr.model_used, tr.qa_status, tr.qa_passed,
            compress_text(jd.content), resume_field,
            compress_text(tr.assessment), compress_text(tr.notes),
            tr.created_at.isoformat(),
        ])

    prompts_io = io.StringIO()
    writer = csv.writer(prompts_io)
    writer.writerow(['prompt_id', 'content'])
    for prompt_id, content in prompts_by_hash.items():
        writer.writerow([prompt_id, content])

    return {
        'masters_csv': masters_io.getvalue(),
        'prompts_csv': prompts_io.getvalue(),
        'pairs_csv': pairs_io.getvalue(),
        'resume_count': resume_count,
    }


def bundle_as_text(bundle):
    """Flatten the three CSVs into one labeled text blob for an LLM prompt."""
    return (
        "=== MASTER RESUMES (masters.csv) ===\n"
        f"{bundle['masters_csv']}\n"
        "=== SYSTEM PROMPTS USED (prompts.csv) ===\n"
        f"{bundle['prompts_csv']}\n"
        "=== GENERATED RESUME / JD PAIRS (pairs.csv) — "
        "resume_diff_vs_master shows only what changed from the master resume ===\n"
        f"{bundle['pairs_csv']}"
    )
