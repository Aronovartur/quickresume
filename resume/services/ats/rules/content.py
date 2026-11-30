"""
Content checks — every one is a tip, and the category carries no weight.

These are human-preference advice and must stay out of every number. Note the
register on HIGH_PAGE_COUNT and EMPLOYMENT_GAP in particular: length is not a
defect, and a gap is not a problem. A tool that scolds someone for a career
break is a tool they close.
"""
import re

from ..results import skip
from ..semantics import ACTION_VERBS, BULLET_PREFIX_RE
from ..thresholds import (
    ACTION_VERB_BULLET_SHARE, ALL_CAPS_RUN_LINES, FIRST_PERSON_MAX, HIGH_PAGE_COUNT,
    LONG_BULLET_SHARE, LONG_BULLET_WORDS, QUANTIFIED_BULLET_SHARE,
)
from .helpers import guard, needs_english, needs_text, verdict

_NUMBER_RE = re.compile(r'\d')


def _bullet_body(bullet):
    return BULLET_PREFIX_RE.sub('', bullet).strip()


def no_quantified_impact(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bullets = context.semantics.bullets
    if not bullets:
        return skip('not-applicable')
    quantified = sum(1 for bullet in bullets if _NUMBER_RE.search(bullet))
    share = quantified / len(bullets)
    return verdict(share < QUANTIFIED_BULLET_SHARE,
                   f'{quantified} of {len(bullets)} bullets carry a number')


def weak_action_verbs(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    bullets = context.semantics.bullets
    if not bullets:
        return skip('not-applicable')
    strong = 0
    for bullet in bullets:
        words = _bullet_body(bullet).split()
        if words and words[0].lower().strip('.,;:') in ACTION_VERBS:
            strong += 1
    share = strong / len(bullets)
    return verdict(share < ACTION_VERB_BULLET_SHARE,
                   f'{strong} of {len(bullets)} bullets open with a concrete verb')


def first_person_pronouns(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    count = context.semantics.first_person_count
    return verdict(count > FIRST_PERSON_MAX, f'{count} first-person pronouns')


def long_bullets(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bullets = context.semantics.bullets
    if not bullets:
        return skip('not-applicable')
    long_ones = [bullet for bullet in bullets
                 if len(_bullet_body(bullet).split()) > LONG_BULLET_WORDS]
    return verdict(len(long_ones) / len(bullets) >= LONG_BULLET_SHARE and long_ones,
                   *(bullet[:60] for bullet in long_ones[:3]))


def high_page_count(context):
    count = context.raw.page_count
    if not count:
        return skip('insufficient-data')
    return verdict(count > HIGH_PAGE_COUNT, f'{count} pages')


def employment_gap(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    gaps = context.semantics.employment_gaps
    if not context.semantics.date_ranges:
        return skip('not-applicable')
    return verdict(gaps, *gaps[:3])


def all_caps_runs(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    lines = context.semantics.all_caps_lines
    return verdict(len(lines) >= ALL_CAPS_RUN_LINES, *(line[:50] for line in lines[:3]))


def repeated_phrases(context):
    outcome = guard(context, needs_text, needs_english)
    if outcome:
        return outcome
    if not context.semantics.bullets:
        return skip('not-applicable')
    repeated = context.semantics.repeated_bullet_openings
    return verdict(repeated, *repeated[:3])


CHECKS = {
    'NO_QUANTIFIED_IMPACT': no_quantified_impact,
    'WEAK_ACTION_VERBS': weak_action_verbs,
    'FIRST_PERSON_PRONOUNS': first_person_pronouns,
    'LONG_BULLETS': long_bullets,
    'HIGH_PAGE_COUNT': high_page_count,
    'EMPLOYMENT_GAP': employment_gap,
    'ALL_CAPS_RUNS': all_caps_runs,
    'REPEATED_PHRASES': repeated_phrases,
}
