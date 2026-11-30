"""Deterministic helpers over accomplishment text: metrics, scope, tokens, similarity."""
import re

from resume.services.text_normalize import normalize_punctuation

# A number with its unit: $1.2M, 35%, 4x, 1,200+, 12k, 3.5 million.
_NUMBER_RE = re.compile(
    r'(?<![\w.])(?P<cur>[$€£])?(?P<num>\d+(?:[,.]\d+)*)(?P<suf>\s?(?:%|percent|x\b|k\b|K\b|M\b|B\b|\+|'
    r'million\b|billion\b|thousand\b))?',
)
_SCOPE_RE = re.compile(
    r'(?:\b(?:team of|teams of|across|portfolio of|book of|for|with|managing|managed|led|leading|supporting|supported)\s+)?'
    r'\b\d[\d,]*\+?\s+(?:[a-z-]+\s+)?(?:clients|customers|accounts|engineers|developers|people|users|'
    r'stakeholders|countries|sites|locations|projects|teams|reports|direct reports|members|partners|'
    r'markets|regions|hospitals|schools|stores|offices|departments|implementations|enterprises|agents)\b',
    re.I,
)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./-]*", re.I)
_STOP = frozenset('''a an and the of to in for on with by at from as or into via over across within per
    that this these those their its our my was were is are be been being using used use while including
    which who than then also more most new all each through up out about'''.split())


def _canonical_number(match):
    num = match.group('num').replace(',', '')
    if num.count('.') > 1:
        num = num.replace('.', '')
    num = num.rstrip('.')
    try:
        value = float(num)
        num = ('%f' % value).rstrip('0').rstrip('.')
    except ValueError:
        pass
    suffix = (match.group('suf') or '').strip().lower()
    suffix = {'percent': '%', 'thousand': 'k', 'million': 'm', 'billion': 'b'}.get(suffix, suffix)
    return f"{match.group('cur') or ''}{num}{suffix}"


def number_tokens(text):
    """Canonical numeric tokens in `text`, e.g. {'35%', '$1.2m', '12'}."""
    text = normalize_punctuation(text or '')
    return {_canonical_number(m) for m in _NUMBER_RE.finditer(text)}


def bare_numbers(text):
    """Numbers without units, for loose comparisons ('35%' and '35 percent' both give '35')."""
    return {re.sub(r'[^\d.]', '', t) for t in number_tokens(text)} - {''}


def extract_metric(text):
    """The metric string stored on an accomplishment: every number with its unit, in order."""
    text = normalize_punctuation(text or '')
    seen, out = set(), []
    for m in _NUMBER_RE.finditer(text):
        raw = m.group(0).strip()
        if _canonical_number(m) not in seen:
            seen.add(_canonical_number(m))
            out.append(raw)
    return '; '.join(out)


def metric_items(metric):
    return [part.strip() for part in (metric or '').split(';') if part.strip()]


def extract_scope(text):
    found = [m.group(0).strip() for m in _SCOPE_RE.finditer(normalize_punctuation(text or ''))]
    return '; '.join(dict.fromkeys(found))


def content_tokens(text):
    return {w.lower().strip('./') for w in _WORD_RE.findall(normalize_punctuation(text or ''))} - _STOP - {''}


def similarity(a, b):
    """Jaccard similarity of content words, 0..1."""
    ta, tb = content_tokens(a), content_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def normalize_key(text):
    return re.sub(r'[^a-z0-9]+', ' ', normalize_punctuation(text or '').lower()).strip()
