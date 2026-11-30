"""
Heuristic "possible duplicate" detection for job descriptions.

Deterministic on purpose: this is a text-similarity problem over an owner's
own (typically small) corpus of JDs, not an unknown-layout parsing problem,
so plain string comparison is cheap, instant, and doesn't burn API calls on
every JD saved.
"""
import difflib

# Content is compared in full even when the title/company differ (e.g. the
# same posting copy-pasted from two different job boards with slightly
# reworded headers).
CONTENT_SIMILARITY_THRESHOLD = 0.85
# Title comparison only counts when the company also matches, since job
# titles alone collide too often across unrelated postings (see
# _find_duplicate_jds in views.py for the same reasoning).
TITLE_SIMILARITY_THRESHOLD = 0.6


def _normalize(text):
    return ' '.join((text or '').lower().split())


def _ratio(a, b):
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def find_possible_duplicate(job_description):
    """
    Best match among this owner's other JDs, or None. Scores each candidate
    by content similarity, falling back to title similarity when the
    company also matches, and returns the highest-scoring candidate that
    clears the relevant threshold.
    """
    owner = job_description.owner
    title = _normalize(job_description.title)
    company = _normalize(job_description.company)
    content = _normalize(job_description.content)

    candidates = (
        type(job_description).objects
        .filter(owner=owner)
        .exclude(pk=job_description.pk)
    )

    best_match = None
    best_score = 0.0
    for other in candidates:
        content_score = _ratio(content, _normalize(other.content))
        score = content_score if content_score >= CONTENT_SIMILARITY_THRESHOLD else 0.0

        if not score and company and company == _normalize(other.company):
            title_score = _ratio(title, _normalize(other.title))
            if title_score >= TITLE_SIMILARITY_THRESHOLD:
                score = title_score

        if score > best_score:
            best_score = score
            best_match = other

    return best_match


def flag_possible_duplicate(job_description):
    """
    Runs find_possible_duplicate and stores the result on the JD. Never
    blocks JD creation/edit: this is a best-effort label, not a validation
    gate (that's the exact-URL check in the create/edit views).
    """
    match = find_possible_duplicate(job_description)
    if match != job_description.possible_duplicate_of:
        job_description.possible_duplicate_of = match
        job_description.save(update_fields=['possible_duplicate_of'])
    return match


# Stages where deleting the JD (which cascades to its Application) loses no
# real progress. Anything applied/interviewing/etc. is never auto-deleted.
_DELETABLE_STAGES = {'saved', 'resume_ready'}


def duplicate_jds_to_delete(owner):
    """
    Returns (doomed_pks, kept_in_progress_count). For every JD flagged as a
    possible duplicate of another, the most recently created of the pair is
    the one to remove. A loser that is past the resume stage or has a
    resume queued/generating is left alone and counted instead.
    """
    from resume.models import Application, JobDescription

    flagged = (
        JobDescription.objects.filter(owner=owner, possible_duplicate_of__isnull=False)
        .select_related('possible_duplicate_of')
    )
    losers = {}
    for jd in flagged:
        loser = max((jd, jd.possible_duplicate_of), key=lambda j: (j.created_at, j.pk))
        losers[loser.pk] = loser

    doomed, protected = [], 0
    for jd in losers.values():
        app = Application.objects.filter(job_description=jd).first()
        if app is None or (app.stage in _DELETABLE_STAGES
                           and app.generation_status not in ('queued', 'generating')):
            doomed.append(jd.pk)
        else:
            protected += 1
    return doomed, protected
