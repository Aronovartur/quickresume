"""
Stage 1: analyze the job description in code.

- Splits the posting into requirement tiers by its own headings (must-have,
  duties, nice-to-have, other).
- Tags each tier with the fixed vocabulary; a tag's weight is the sum of its
  tier weights, capped.
- Weighs the role-family mix from the job title and the tags' family
  affinities.
- Reads seniority from the title (used to spot overqualification).
"""
import re

from django.utils.html import strip_tags

from factbase.models import FAMILIES
from resume.services.text_normalize import normalize_punctuation

from .facts import content_tokens
from .tags import tag_counts, tag_families

TIER_WEIGHTS = {'must': 3, 'duties': 2, 'nice': 1, 'other': 1}
MAX_TAG_WEIGHT = 8
CLOSE_MIX = 0.15  # top two families within this share count as "close"
TITLE_WEIGHT = 12

_TIER_HEADINGS = [
    ('nice', ('nice to have', 'nice-to-have', 'preferred', 'bonus', 'plus', 'asset', 'desirable', 'ideally')),
    ('must', ('requirement', 'qualification', 'must have', 'must-have', 'required', 'what you bring',
              "what you'll need", 'what you will need', 'who you are', 'you have', 'skills and experience',
              'about you', 'what we are looking for', "what we're looking for", 'experience')),
    ('duties', ('responsibilit', "what you'll do", 'what you will do', 'the role', 'day to day', 'day-to-day',
                'you will', 'duties', 'your impact', 'in this role', 'key accountabilities')),
]
_INLINE_NICE_RE = re.compile(r'\b(nice to have|preferred|is a plus|a bonus|an asset|desirable)\b', re.I)

FAMILY_TITLE_SIGNALS = {
    'implementation': ('implementation', 'onboarding', 'deployment', 'integration specialist', 'integration engineer',
                       'solutions engineer', 'professional services', 'technical consultant', 'go-live'),
    'csm': ('customer success', 'client success', 'account manager', 'csm', 'customer experience',
            'relationship manager', 'renewals', 'customer outcomes'),
    'consulting': ('consultant', 'consulting', 'advisory', 'advisor', 'strategy', 'business analyst'),
    'developer': ('developer', 'software engineer', 'programmer', 'sde', 'full stack', 'full-stack', 'backend',
                  'back-end', 'frontend', 'front-end', 'web engineer', 'platform engineer', 'devops'),
}
_JUNIOR_RE = re.compile(r'\b(junior|jr\.?|associate|entry[- ]level|intern|internship|graduate|trainee)\b', re.I)
_SENIOR_RE = re.compile(r'\b(senior|sr\.?|lead|principal|staff|director|head of|manager|vp|vice president)\b', re.I)
_GENERIC = frozenset('''experience years year work working team teams ability strong excellent skills skill role
    company customers customer business you we our your will must have has able including etc plus knowledge
    understanding environment related field degree job position candidate'''.split())


def _heading_tier(line):
    if re.match(r'^\s*(?:[-•]|\*\s|\d+[.)])', line):
        return None  # a list item, even an all-caps one ('- SQL'), is never a heading
    plain = re.sub(r'^[#*_\s]+|[*_:\s]+$', '', line).strip().lower()
    if not plain or len(plain.split()) > 9:
        return None
    is_heading = line.strip().endswith(':') or line.lstrip().startswith('#') or line.strip().isupper() \
        or bool(re.fullmatch(r'[*_]{2}.+[*_]{2}:?', line.strip()))
    if not is_heading:
        return None
    for tier, needles in _TIER_HEADINGS:
        if any(n in plain for n in needles):
            return tier
    return 'other'


def split_tiers(content):
    """-> {'must': text, 'duties': text, 'nice': text, 'other': text}"""
    text = normalize_punctuation(strip_tags(content or ''))
    buckets = {tier: [] for tier in TIER_WEIGHTS}
    tier = 'other'
    for line in text.replace('\r\n', '\n').split('\n'):
        heading = _heading_tier(line)
        if heading:
            tier = heading
            continue
        line_tier = 'nice' if tier in ('must', 'duties') and _INLINE_NICE_RE.search(line) else tier
        buckets[line_tier].append(line)
    return {tier: '\n'.join(lines) for tier, lines in buckets.items()}


def _seniority(title):
    if _JUNIOR_RE.search(title or ''):
        return 'junior'
    if _SENIOR_RE.search(title or ''):
        return 'senior'
    return ''


def family_mix(title, tag_weights):
    scores = dict.fromkeys(FAMILIES, 0.0)
    lowered = (title or '').lower()
    for family, signals in FAMILY_TITLE_SIGNALS.items():
        if any(signal in lowered for signal in signals):
            scores[family] += TITLE_WEIGHT
    for tag, weight in tag_weights.items():
        families = tag_families(tag)
        for family in families:
            scores[family] += weight / len(families)
    total = sum(scores.values())
    if not total:
        return {}
    return {family: round(score / total, 3) for family, score in scores.items()}


def analyze_jd(title, content):
    tiers = split_tiers(content)
    tier_tags = {tier: tag_counts(text) for tier, text in tiers.items()}
    tag_weights = {}
    for tier, counts in tier_tags.items():
        for tag in counts:
            tag_weights[tag] = min(MAX_TAG_WEIGHT, tag_weights.get(tag, 0) + TIER_WEIGHTS[tier])
    title_tags = tag_counts(title)
    for tag in title_tags:
        tag_weights[tag] = min(MAX_TAG_WEIGHT, tag_weights.get(tag, 0) + TIER_WEIGHTS['must'])
    mix = family_mix(title, tag_weights)
    ranked = sorted(mix.items(), key=lambda kv: (-kv[1], FAMILIES.index(kv[0])))
    top = ranked[0][0] if ranked and ranked[0][1] > 0 else ''
    second = ranked[1][0] if len(ranked) > 1 and ranked[1][1] > 0 else ''
    close = bool(top and second and mix[top] - mix[second] < CLOSE_MIX)
    keywords = sorted((content_tokens(tiers['must'] + '\n' + tiers['duties'] + '\n' + (title or ''))) - _GENERIC)
    return {
        'title': title or '',
        'tier_tags': tier_tags,
        'tag_weights': dict(sorted(tag_weights.items(), key=lambda kv: (-kv[1], kv[0]))),
        'family_mix': mix,
        'top_family': top,
        'second_family': second,
        'close': close,
        'seniority': _seniority(title),
        'values': [tag for tag, _w in sorted(tag_weights.items(), key=lambda kv: (-kv[1], kv[0]))[:6]],
        'keywords': keywords,
        'must_keywords': sorted(content_tokens(tiers['must']) - _GENERIC),
    }
