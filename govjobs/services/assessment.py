"""
A model's read of a government posting against a master resume.

The paid tier above the free keyword fit in fit.py: one call to the account's
"Govt Fit Scoring Model" (Settings) returns Strong / Moderate / Weak plus the single
biggest gap, using OpenRouterService.assess_fit_level, the same prompt the application
board's fit read uses. It sees what keyword coverage cannot: seniority, years of
experience, degree equivalency, clearance, language level.

Deliberately explicit about cost:

- **one read per posting and user, ever.** Once a user's posting has a PostingAssessment it is
  never read again for them: not after a resume edit, not after the text changes, not after
  the model setting changes, not the next day. The row is unique per (posting, user), so this
  holds even if two requests race;
- **always the asking user's own credentials, resume and settings.** The model, the API key
  and the resume all belong to the user the read is for, and the result is private to them.
  Another account's key, resume or read is never used or shown;
- **only before import.** It exists to help decide which postings to import. Once a
  posting has been imported its JobDescription gets the application board's own fit
  assessment, so this one is not run for it;
- the model comes from its own setting and there is **no fallback**. Blank means the
  feature is off, not "use the utility model";
- nothing runs on its own. A person presses Assess on one posting, or runs
  `manage.py assess_postings`, which takes the best keyword fits first and is bounded by
  `--top`;
- every call is recorded as APIUsage (purpose "govt_fit_scoring"), so the spend is visible;
- a run stops after a few consecutive failures instead of paying for a broken key or model.
"""
import logging
import re
from dataclasses import dataclass

from django.db import transaction

from . import fit
from ..models import GovJobPosting, PostingAssessment, PostingMatch

logger = logging.getLogger('govjobs')

SETTING_KEY = 'govt_fit_model'
PURPOSE = 'govt_fit_scoring'
MAX_CONSECUTIVE_FAILURES = 3

_LEVEL_RE = re.compile(r'FIT LEVEL:\s*(Strong|Moderate|Weak)', re.I)
_GAP_RE = re.compile(r'CRITICAL GAP:\s*(.+)', re.I | re.S)


class NotConfigured(Exception):
    """No Govt Fit Scoring Model is set for this account."""


class AssessmentError(Exception):
    """One posting could not be assessed (no text, already imported, or an unusable reply)."""


class AlreadyAssessed(AssessmentError):
    """The posting already has its one read; no model call was made."""

    def __init__(self, existing):
        super().__init__('This posting has already been read.')
        self.assessment = existing


@dataclass
class AssessStats:
    assessed: int = 0
    failed: int = 0
    stopped_early: bool = False

    def summary(self):
        text = f'govt fit scoring: {self.assessed} assessed, {self.failed} failed'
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
        # Never send one account's resume out under another account's key.
        raise AssessmentError("That resume does not belong to this account.")

    # The posting row is locked for the whole call, so a second click or a concurrent
    # batch waits here and then finds the read instead of paying for another.
    unusable = False
    with transaction.atomic():
        posting = GovJobPosting.objects.select_for_update().get(pk=posting.pk)
        existing = PostingAssessment.objects.filter(posting=posting, owner=user).first()
        if existing:
            raise AlreadyAssessed(existing)
        if posting.fed_to_quickresume:
            raise AssessmentError('This posting is already imported; its application has its own fit assessment.')
        text = fit.posting_text(posting)
        if not text:
            raise AssessmentError("This posting has no text yet; the employer's page has not been fetched.")

        if service is None:
            from resume.services.openrouter import OpenRouterService
            service = OpenRouterService(user=user)
        result = service.assess_fit_level(master.content, text, model)

        # Recorded before the reply is judged, and without raising inside this block, so the
        # spend is kept even when the reply turns out to be unusable.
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
            continue  # read by someone else since the list was made: not a failure, not a charge
        except Exception as exc:
            stats.failed += 1
            failures += 1
            if not isinstance(exc, AssessmentError):
                logger.exception('govt fit scoring: call failed for %s', posting.external_id)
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
