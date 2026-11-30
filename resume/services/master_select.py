"""Automatic master-resume selection for a job description.

The candidate maintains multiple master resumes, each named for the role
family it targets ('Implementation', 'Customer Success', ...). Selection
matches the job description against those NAMES: a cheap utility-model call
picks the best-fitting name, degrading to keyword overlap when no utility
model is configured (or the call fails), and to the most recently updated
master as a last resort.
"""
import logging
import re

from resume.models import APIUsage, AppSettings, MasterResume
from resume.services.openrouter import OpenRouterService

logger = logging.getLogger(__name__)

# Words common in resume names that carry no role signal.
_NAME_NOISE = {'resume', 'resumes', 'cv', 'master', 'main', 'default', 'copy', 'final', 'new'}


def _keyword_pick(masters, job_description):
    """
    Score each master by how often its name's words appear in the JD - a hit
    in the posting title counts far more than repeats in the body. Returns
    the best-scoring master, or None when no name word appears at all.
    """
    title = (job_description.title or '').lower()
    content = (job_description.content or '').lower()
    best, best_score = None, 0.0
    for mr in masters:
        words = [
            w for w in re.findall(r'[a-z]{2,}', mr.name.lower())
            if w not in _NAME_NOISE
        ]
        if not words:
            continue
        score = sum(
            (10.0 if w in title else 0.0) + min(content.count(w), 5)
            for w in words
        ) / len(words)
        if score > best_score:
            best, best_score = mr, score
    return best


def select_master_resume(user, job_description, *, service=None, timeout=None, utility_model_override=None):
    """
    Pick the best active master resume for `job_description` by matching the
    posting against each master's name. Returns (master_resume, how) where
    `how` is a short human-readable explanation, or (None, reason) when the
    user has no active masters. Never raises on LLM failure - it degrades to
    keyword matching, then to the most recently updated master.

    `timeout` (seconds) caps the LLM call for latency-sensitive callers like
    request handlers; background jobs can leave it at the utility default.
    """
    masters = list(MasterResume.objects.filter(owner=user, is_active=True))
    if not masters:
        return None, 'no active master resumes'
    if len(masters) == 1:
        return masters[0], 'only active master resume'

    utility_model = (utility_model_override if utility_model_override is not None
                     else AppSettings.get('utility_model', '', user=user).strip())
    if utility_model:
        try:
            service = service or OpenRouterService(user)
            kwargs = {'timeout': timeout} if timeout else {}
            result = service.select_master_resume(
                job_description.title, job_description.content,
                [{'id': mr.pk, 'name': mr.name} for mr in masters],
                utility_model, **kwargs,
            )
            APIUsage.objects.create(
                owner=user,
                model=utility_model,
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
                purpose='master_resume_select',
            )
            match = re.search(r'\d+', result.get('content') or '')
            if match:
                chosen = next((mr for mr in masters if mr.pk == int(match.group())), None)
                if chosen:
                    return chosen, f'name matched to the posting by {utility_model}'
        except Exception as exc:
            logger.warning('Master-resume auto-select via %s failed: %s', utility_model, exc)

    chosen = _keyword_pick(masters, job_description)
    if chosen:
        return chosen, 'resume name keywords found in the posting'

    fallback = max(masters, key=lambda mr: mr.updated_at)
    return fallback, 'no name matched; using the most recently updated'
