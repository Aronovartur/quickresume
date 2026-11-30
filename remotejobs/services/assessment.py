"""
A model's read of a remote posting against a master resume — the paid tier above the free
keyword fit in fit.py. Same rules as govjobs/services/assessment.py:

- one read per posting and user, ever (unique row per (posting, owner));
- always the asking user's own model, key and resume; the result is private to them;
- only before import (an imported posting's application has its own fit assessment);
- the model comes from the same "Govt Fit Scoring Model" setting as Government JDs, with no
  fallback: blank means the feature is off;
- nothing runs on its own: a person presses Assess, or runs `assess_remote_jobs --top N`;
- every call is recorded as APIUsage (purpose "remote_fit_scoring");
- a run stops after a few consecutive failures instead of paying for a broken key or model.
"""
import logging
import re
from dataclasses import dataclass

from django.db import transaction

from . import fit
from ..models import PostingAssessment, PostingMatch, RemoteJobPosting

logger = logging.getLogger('remotejobs')

SETTING_KEY = 'govt_fit_model'
PURPOSE = 'remote_fit_scoring'
MAX_CONSECUTIVE_FAILURES = 3

_LEVEL_RE = re.compile(r'FIT LEVEL:\s*(Strong|Moderate|Weak)', re.I)
_GAP_RE = re.compile(r'CRITICAL GAP:\s*(.+)', re.I | re.S)


class NotConfigured(Exception):
    """No fit scoring model is set for this account."""


class AssessmentError(Exception):
    """One posting could not be assessed (no text, already imported, or an unusable reply)."""


class AlreadyAssessed(AssessmentError):
    def __init__(self, existing):
        super().__init__('This posting has already been read.')
        self.assessment = existing


@dataclass
class AssessStats:
    assessed: int = 0
    failed: int = 0
    stopped_early: bool = False

    def summary(self):
        text = f'remote fit scoring: {self.assessed} assessed, {self.failed} failed'
        return text + ' (stopped after repeated failures)' if self.stopped_early else text


def get_model(user):
    from resume.models import AppSettings
    return (AppSettings.get(SETTING_KEY, '', user=user) or '').strip()


def attach_assessments(postings, user):
    """Set `.assessment` on each posting to this user's stored read, or None. Never another user's."""
    postings = list(postings)
    stored = {a.posting_id: a for a in PostingAssessment.objects.filter(posting__in=postings, owner=user)}
    for posting in postings:
        posting.assessment = stored.get(posting.pk)
    return postings


def assess(user, master, posting, service=None):
    """Make the posting's one read. Raises NotConfigured, AlreadyAssessed or AssessmentError."""
    model = get_model(user)
    if not model:
        raise NotConfigured('Set a Govt Fit Scoring Model in Settings to use this.')
    if master.owner_id != user.pk:
        raise AssessmentError('That resume does not belong to this account.')

    unusable = False
    with transaction.atomic():
        # Locked for the whole call, so a second click or a concurrent batch waits and then
        # finds the read instead of paying for another.
        posting = RemoteJobPosting.objects.select_for_update().get(pk=posting.pk)
        existing = PostingAssessment.objects.filter(posting=posting, owner=user).first()
        if existing:
            raise AlreadyAssessed(existing)
        if posting.fed_to_quickresume:
            raise AssessmentError('This posting is already imported; its application has its own fit assessment.')
        text = fit.posting_text(posting)
        if not text:
            raise AssessmentError('This posting has no description to read.')

        if service is None:
            from resume.services.openrouter import OpenRouterService
            service = OpenRouterService(user=user)
        result = service.assess_fit_level(master.content, text, model)

        # Recorded before the reply is judged, so the spend is kept even if the reply is unusable.
        from resume.models import APIUsage
        APIUsage.objects.create(
            owner=user, model=model, prompt_tokens=result['prompt_tokens'],
            completion_tokens=result['completion_tokens'], cost_usd=result['cost_usd'], purpose=PURPOSE,
        )
        content = result['content'] or ''
        level = _LEVEL_RE.search(content)
        if level:
            gap = _GAP_RE.search(content)
            return PostingAssessment.objects.create(
                posting=posting, owner=user, master_resume=master, fit_level=level.group(1).lower(),
                critical_gap=gap.group(1).strip() if gap else '', model_used=model,
            )
        unusable = True
    if unusable:
        raise AssessmentError('The model did not return a fit level.')


def top_candidates(master, limit, include_closed=False):
    """The best keyword fits this resume's owner has not read and has not imported yet, best first."""
    matches = PostingMatch.objects.filter(
        master_resume=master, total_terms__gt=0, posting__fed_to_quickresume=False,
    ).exclude(posting__assessment_records__owner_id=master.owner_id)
    if not include_closed:
        matches = matches.filter(posting__is_active=True)
    chosen = []
    for match in matches.select_related('posting').order_by('-coverage', '-posting__scraped_at'):
        if fit.posting_text(match.posting):
            chosen.append(match.posting)
            if len(chosen) >= limit:
                break
    return chosen


def assess_many(user, master, postings, service=None, on_each=None):
    stats = AssessStats()
    failures = 0
    for posting in postings:
        try:
            result = assess(user, master, posting, service=service)
        except NotConfigured:
            raise
        except AlreadyAssessed:
            continue
        except Exception as exc:
            stats.failed += 1
            failures += 1
            if not isinstance(exc, AssessmentError):
                logger.exception('remote fit scoring: call failed for %s', posting.external_id)
            if on_each:
                on_each(posting, None, exc)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                stats.stopped_early = True
                break
            continue
        failures = 0
        stats.assessed += 1
        if on_each:
            on_each(posting, result, None)
    return stats
