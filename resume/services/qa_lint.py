"""
Deterministic formatting checks on tailored-resume text.

Runs before the LLM quality check: a small model reading a resume will happily
say PASS to '[Company Name]' or a stray '**', while a regex never misses them.
Pure string parsing, no tokens spent.

The markup a resume may legitimately contain is the one documented in
resume_render.py (## / ### / @@ / %% markers, '- ' bullets, inline **bold** and
*italic*). Everything below flags text that is *not* that: template
placeholders, unbalanced or leaked markdown, and leftover model chatter.
"""
import re

_MAX_EXAMPLES = 3

_PLACEHOLDER_WORDS_RE = re.compile(
    r'\b(?:lorem ipsum|TBD|TODO|FIXME|insert [a-z ]{2,30} here|your (?:name|company|title) here)\b', re.I)
_CURLY_TEMPLATE_RE = re.compile(r'\{\{.*?\}\}|\{%.*?%\}|\{[A-Za-z_ ]{2,40}\}')
_ANGLE_PLACEHOLDER_RE = re.compile(r'<[A-Za-z][A-Za-z _/-]{1,40}>')
_CODE_FENCE_RE = re.compile(r'^\s*(```|~~~)', re.M)
_HEADING_MARKER_RE = re.compile(r'^\s*(#{1,6})(?!#)\S')  # '##Skills' - no space
_BAD_HEADING_DEPTH_RE = re.compile(r'^\s*(#{4,}|#)\s')     # only ## and ### are valid
_MODEL_CHATTER_RE = re.compile(
    r"^\s*(?:sure|certainly|here(?:'s| is| are)|below is|as an ai|i (?:have|hope|cannot|can't))\b", re.I)
_REPEATED_PUNCT_RE = re.compile(r'(?<![.\-])([,;:])\1|,\s*,|\.\s*,|\(\s*\)')
_DOUBLE_MARKER_RE = re.compile(r'^\s*(?:-\s+-\s|@@\s*@@|%%\s*%%)', re.M)


def _quote(s, limit=40):
    s = ' '.join(s.split())
    return f'"{s[:limit]}{"…" if len(s) > limit else ""}"'


def _examples(matches):
    shown = [_quote(m) for m in matches[:_MAX_EXAMPLES]]
    more = len(matches) - _MAX_EXAMPLES
    return ', '.join(shown) + (f' (+{more} more)' if more > 0 else '')


def find_formatting_issues(text):
    """Return a list of short human-readable problems; empty means clean."""
    text = text or ''
    issues = []

    brackets = re.findall(r'\[[^\]\n]*\]?|\[|\]', text)
    if brackets:
        issues.append(f'square brackets (placeholder or markdown link left in): {_examples(brackets)}')

    if _CURLY_TEMPLATE_RE.search(text):
        issues.append(f'template braces: {_examples([m.group(0) for m in _CURLY_TEMPLATE_RE.finditer(text)])}')

    angle = [m.group(0) for m in _ANGLE_PLACEHOLDER_RE.finditer(text)]
    if angle:
        issues.append(f'angle-bracket placeholders or tags: {_examples(angle)}')

    words = [m.group(0) for m in _PLACEHOLDER_WORDS_RE.finditer(text)]
    if words:
        issues.append(f'placeholder text: {_examples(words)}')

    if _CODE_FENCE_RE.search(text) or '`' in text:
        issues.append('code fence or backtick left in the text')

    # Emphasis markers: an odd count on a line means one was never closed.
    unbalanced = [ln for ln in text.splitlines()
                  if ln.count('**') % 2 or (ln.replace('**', '').count('*') % 2
                                            and not ln.lstrip().startswith('* '))]
    # A lone leading '* ' bullet marker is accepted by the renderer; discount it.
    unbalanced = [ln for ln in unbalanced
                  if not (ln.lstrip().startswith('* ') and ln.replace('**', '').count('*') == 1
                          and ln.count('**') % 2 == 0)]
    if unbalanced:
        issues.append(f'unclosed bold/italic markers (**, *): {_examples(unbalanced)}')

    if re.search(r'(?<!_)__[^_\n]+__(?!_)', text):
        issues.append('underscore emphasis (__text__) instead of **text**')

    bad_heading = [ln for ln in text.splitlines()
                   if _HEADING_MARKER_RE.match(ln) or _BAD_HEADING_DEPTH_RE.match(ln)]
    if bad_heading:
        issues.append(f'malformed heading markers (need "## " or "### "): {_examples(bad_heading)}')

    if _DOUBLE_MARKER_RE.search(text):
        issues.append('doubled line markers (e.g. "- -", "@@ @@")')

    chatter = [ln for ln in text.splitlines()[:3] if _MODEL_CHATTER_RE.match(ln)]
    if chatter:
        issues.append(f'model preamble left in the resume: {_examples(chatter)}')

    for label, ch_open, ch_close in (('parentheses', '(', ')'),):
        bad = [ln for ln in text.splitlines() if ln.count(ch_open) != ln.count(ch_close)]
        if bad:
            issues.append(f'unbalanced {label}: {_examples(bad)}')

    punct = [m.group(0) for m in _REPEATED_PUNCT_RE.finditer(text)]
    if punct:
        issues.append(f'stray punctuation: {_examples(punct)}')

    if '�' in text:
        issues.append('replacement characters (U+FFFD) from a decoding error')

    return issues
