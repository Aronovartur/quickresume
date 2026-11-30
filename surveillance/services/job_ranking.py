"""
Free ranking of sourced jobs against one of the user's master resumes.

No model is called. The score is the keyword coverage the ATS checker already
computes (resume.services.ats.jd.match.match_job_description): the share of a
posting's weighted vocabulary — skills, tools, phrases from its requirements —
that the resume also contains, with aliases and stemming ("k8s" = Kubernetes).
It is a "does the resume talk about what this posting talks about" signal, not
a judgement of seniority, domain or real fit, so treat it as a sort order, not
a verdict.

Scoring costs a few milliseconds per posting, so results are cached in
JobMatch keyed by (job, master resume) and invalidated when the resume is
edited or the posting's text changes. A single request scores at most
SCORE_BUDGET uncached jobs and the rest wait for the next load, so opening the
page never stalls on a large backlog.
"""
import hashlib

from ..models import JobMatch

SCORE_BUDGET = 300


def _digest(text):
    return hashlib.md5((text or '').encode('utf-8', 'ignore')).hexdigest()


def job_text(job):
    return f'{job.title}\n{job.content or ""}'


def pick_master_resume(user, resume_id=''):
    """The resume to rank against: the one asked for, else the default, else the newest active."""
    from resume.models import MasterResume

    active = MasterResume.objects.filter(owner=user, is_active=True)
    if resume_id:
        chosen = active.filter(pk=resume_id).first() if str(resume_id).isdigit() else None
        if chosen:
            return chosen
    return active.filter(is_default=True).first() or active.order_by('-updated_at').first()


def score_jobs(jobs, master):
    """
    Attach `.match` (a JobMatch, or None when not scored yet) to every job in
    `jobs`, scoring up to SCORE_BUDGET uncached ones. Returns the number left
    unscored.
    """
    from resume.services.ats.jd.match import match_job_description

    jobs = list(jobs)
    cached = {m.job_id: m for m in JobMatch.objects.filter(master_resume=master, job__in=jobs)}
    resume_stamp = master.updated_at

    budget = SCORE_BUDGET
    for job in jobs:
        text = job_text(job)
        digest = _digest(text)
        match = cached.get(job.pk)
        if match and match.content_hash == digest and match.master_updated_at == resume_stamp:
            job.match = match
            continue
        if budget <= 0:
            job.match = None
            continue
        budget -= 1
        report = match_job_description(text, master.content)
        job.match, _ = JobMatch.objects.update_or_create(
            job=job, master_resume=master,
            defaults={
                'coverage': report.weighted_coverage,
                'matched_count': report.matched_count,
                'total_terms': report.total_terms,
                'content_hash': digest,
                'master_updated_at': resume_stamp,
            },
        )
    return sum(1 for job in jobs if job.match is None)


def rank(jobs, master):
    """(jobs sorted best match first, unscored count). Unscored and term-less postings sink."""
    unscored = score_jobs(jobs, master)
    ordered = sorted(
        jobs,
        key=lambda j: (j.match is None or j.match.total_terms == 0, -(j.match.coverage if j.match else 0)),
    )
    return ordered, unscored
