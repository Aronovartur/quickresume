"""
Stage 2: score every accomplishment against the job, choose its phrasing, and
select what goes on the page, all in code.

Scores are on a fixed -3..+3 scale with a one-line reason tied to a JD
requirement. Negative scores come in two kinds:
  - irrelevant: nothing in the JD asks for it; it costs space and is dropped
    first when the page is full;
  - harmful: it works against the application (overqualification for a junior
    role, an off-field item for this family); it is cut even when there is room.
Tags give the base score; quantified or evidenced items weigh more. A model
may later adjust only the items marked ambiguous (see factbase.services.adjust).
"""
from dataclasses import asdict, dataclass, field

from factbase.models import FAMILY_CHOICES

from .facts import content_tokens, similarity
from .tags import FAMILY_CONFLICTS
from .variants import check_variant_text

HELPS, IRRELEVANT, HARMFUL = 'helps', 'irrelevant', 'harmful'
TIER_LABELS = {'must': 'must-have', 'duties': 'duty', 'nice': 'nice-to-have', 'other': 'mention'}

ROLE_CAPS = (6, 5, 4, 3)   # bullets for the 1st, 2nd, 3rd, 4th role; later roles get OLDER_ROLE_CAP
OLDER_ROLE_CAP = 2
TOTAL_BULLETS = 18
DUPLICATE_SIMILARITY = 0.6
DUPLICATE_PENALTY = 2
MIN_DRAFT_SHARE = 0.35     # the job must lean this much toward a family before drafting for it
MAX_DRAFTS = 8

FAMILY_LABELS = dict(FAMILY_CHOICES)


@dataclass
class Score:
    id: int
    score: int
    kind: str
    reason: str
    relevance: float = 0.0
    ambiguous: bool = False
    source: str = 'tags'
    matched: list = field(default_factory=list)

    def as_dict(self):
        return asdict(self)


def _strongest_tier(tag, analysis):
    for tier in ('must', 'duties', 'nice', 'other'):
        if tag in analysis['tier_tags'].get(tier, {}):
            return tier
    return 'must'  # only in the title


def score_accomplishment(acc, analysis):
    weights = analysis['tag_weights']
    tags = list(acc.tags or [])
    matched = sorted((t for t in tags if t in weights), key=lambda t: (-weights[t], t))
    literal = sorted((content_tokens(acc.fact) & set(analysis.get('must_keywords', []))))
    relevance = sum(weights[t] for t in matched) + min(2.0, 0.5 * len(literal))

    top = analysis.get('top_family') or ''
    conflicts = FAMILY_CONFLICTS.get(top, set())
    if analysis.get('seniority') == 'junior' and 'people-management' in tags:
        return Score(acc.pk, -2, HARMFUL, 'Signals overqualification for a junior role (people management).',
                     relevance, matched=matched)
    if tags and conflicts and set(tags) <= conflicts:
        return Score(acc.pk, -2, HARMFUL,
                     f'Off-field for a {FAMILY_LABELS.get(top, top)} role ({", ".join(tags)}).',
                     relevance, matched=matched)
    if relevance <= 0:
        return Score(acc.pk, -1, IRRELEVANT, 'No JD requirement matches it.', 0.0, matched=matched)

    score = 1 if relevance < 3 else 2 if relevance < 6 else 3
    strength = []
    if acc.metric:
        strength.append(f'quantified ({acc.metric})')
    if getattr(acc, 'evidence_count', 0):
        strength.append('evidence attached')
    if strength and score < 3:
        score += 1
    if matched:
        lead = matched[0]
        reason = f"Matches {TIER_LABELS[_strongest_tier(lead, analysis)]} '{lead}'"
        if len(matched) > 1:
            reason += f" (+ {', '.join(matched[1:3])})"
    else:
        reason = f"Uses the JD's words: {', '.join(literal[:3])}"
    if strength:
        reason += '; ' + ', '.join(strength)
    ambiguous = score <= 2 and not literal and len(matched) <= 1
    return Score(acc.pk, score, HELPS, reason + '.', relevance, ambiguous=ambiguous, matched=matched)


def _overlap(text, analysis):
    return len(content_tokens(text) & set(analysis.get('keywords', [])))


def choose_phrasing(acc, analysis):
    """-> (text, family or '', family to draft for or '').

    Top family's valid variant; when the top two families are close, whichever of
    their variants overlaps the JD more, default on a tie. A missing variant for a
    family the job clearly leans toward is a drafting candidate.
    """
    top, second = analysis.get('top_family') or '', analysis.get('second_family') or ''
    if not top:
        return acc.fact, '', ''
    variants = {}
    for family in filter(None, (top, second if analysis.get('close') else '')):
        variant = acc.active_variant(family)
        if variant is not None and not check_variant_text(acc, variant.text):
            variants[family] = variant
    draft = top if top not in variants and analysis['family_mix'].get(top, 0) >= MIN_DRAFT_SHARE else ''
    if not variants:
        return acc.fact, '', draft
    if len(variants) == 1:
        family, variant = next(iter(variants.items()))
        return variant.text, family, draft if family != top else ''
    a, b = _overlap(variants[top].text, analysis), _overlap(variants[second].text, analysis)
    if a == b:
        return acc.fact, '', ''
    family = top if a > b else second
    return variants[family].text, family, ''


def _role_cap(index):
    return ROLE_CAPS[index] if index < len(ROLE_CAPS) else OLDER_ROLE_CAP


def apply_adjustment(score, adjustment):
    """A model's -1/0/+1 nudge, accepted only for an ambiguous helps-score and kept on the scale."""
    if not adjustment or not score.ambiguous or score.kind != HELPS:
        return score
    delta = max(-1, min(1, int(adjustment.get('delta') or 0)))
    if not delta:
        return score
    score.score = max(1, min(3, score.score + delta))
    score.source = 'model'
    score.reason = f"{score.reason} Model: {str(adjustment.get('reason') or '').strip()[:160]}".strip()
    return score


def select(jobs, analysis, *, total=TOTAL_BULLETS, adjustments=None):
    """
    adjustments: optional {accomplishment id (str): {'delta': -1|0|1, 'reason'}} from the model,
    applied to ambiguous scores only.
    jobs: FactJob list in page order (most recent first) with accomplishments prefetched.
    -> {'scores': {id: dict}, 'jobs': [{'job_id', 'heading', 'items': [...]}], 'dropped': [...],
        'drafts_needed': [{'id', 'family'}]}
    """
    scores, by_id, job_index = {}, {}, {}
    for index, job in enumerate(jobs):
        for acc in job.accomplishments.all():
            if acc.is_archived:
                continue
            scores[acc.pk] = apply_adjustment(score_accomplishment(acc, analysis),
                                              (adjustments or {}).get(str(acc.pk)))
            by_id[acc.pk] = acc
            job_index[acc.pk] = index

    chosen = {index: [] for index in range(len(jobs))}
    dropped = {}
    count = 0

    def is_duplicate(acc):
        return any(similarity(acc.fact, by_id[other].fact) >= DUPLICATE_SIMILARITY
                   for ids in chosen.values() for other in ids)

    ranked = sorted(scores.values(), key=lambda s: (-s.score, job_index[s.id], by_id[s.id].order, s.id))
    for s in ranked:
        acc, index = by_id[s.id], job_index[s.id]
        if s.kind != HELPS:
            dropped[s.id] = s.reason
            continue
        if is_duplicate(acc) and s.score - DUPLICATE_PENALTY <= 0:
            dropped[s.id] = 'Near-duplicate of a selected accomplishment.'
            continue
        if len(chosen[index]) >= _role_cap(index):
            dropped[s.id] = 'Role bullet cap reached.'
            continue
        if count >= total:
            dropped[s.id] = 'Page budget reached.'
            continue
        chosen[index].append(s.id)
        count += 1

    # Every role keeps at least one bullet (its best non-harmful one) so the timeline has no holes.
    for index, job in enumerate(jobs):
        if chosen[index]:
            continue
        candidates = [scores[a.pk] for a in job.accomplishments.all()
                      if a.pk in scores and scores[a.pk].kind != HARMFUL]
        if candidates:
            best = max(candidates, key=lambda s: (s.score, -by_id[s.id].order))
            chosen[index].append(best.id)
            dropped.pop(best.id, None)

    out_jobs, drafts = [], []
    for index, job in enumerate(jobs):
        items = []
        for acc_id in sorted(chosen[index], key=lambda i: (-scores[i].score, by_id[i].order, i)):
            acc = by_id[acc_id]
            text, family, draft_family = choose_phrasing(acc, analysis)
            items.append({'id': acc_id, 'text': text, 'family': family, 'score': scores[acc_id].score})
            if draft_family and scores[acc_id].score >= 1:
                drafts.append({'id': acc_id, 'family': draft_family, 'score': scores[acc_id].score})
        out_jobs.append({'job_id': job.pk, 'heading': job.heading, 'items': items})
    drafts.sort(key=lambda d: (-d['score'], d['id']))
    return {
        'scores': {str(k): v.as_dict() for k, v in scores.items()},
        'jobs': out_jobs,
        'dropped': [{'id': k, 'reason': v} for k, v in dropped.items()],
        'drafts_needed': [{'id': d['id'], 'family': d['family']} for d in drafts[:MAX_DRAFTS]],
    }
