"""
Deterministic parsing for the keyword-scanner utility model's tiered output.

extract_keywords() (see openrouter.py) prompts a cheap utility model to
return three labeled, comma-separated lines - MUST_HAVE / CORE /
DIFFERENTIATOR - rather than JSON, because utility models run without
response_format enforcement (see STRUCTURED_OUTPUT_PROVIDER in
openrouter.py, which is only wired up for the primary tailoring call) and
cannot be trusted to honor a schema. Parsing that fixed, simple line format
here, rather than asking a cheap model to self-report structure, is the
reliable half of the contract.
"""
import re

TIER_KEYS = ('must_have', 'core', 'differentiator')
TIER_LABELS = {'must_have': 'MUST_HAVE', 'core': 'CORE', 'differentiator': 'DIFFERENTIATOR'}

_TIER_PATTERNS = {
    key: re.compile(rf'^\s*{label}\s*:\s*(.*)$', re.IGNORECASE)
    for key, label in TIER_LABELS.items()
}


def parse_keyword_tiers(raw_text):
    """
    Parse extract_keywords()'s raw MUST_HAVE/CORE/DIFFERENTIATOR text into
    {'must_have': [...], 'core': [...], 'differentiator': [...]}.

    Tolerant of the model emitting the three labels in any order or mixed
    with blank lines. A continuation line with no label of its own is
    appended to whichever tier was last seen, in case the model wraps a
    tier's list onto more than one line. A tier the model left out comes
    back as an empty list rather than raising.
    """
    tiers = {key: [] for key in TIER_KEYS}
    current = None
    for line in (raw_text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        matched_key = None
        for key, pattern in _TIER_PATTERNS.items():
            match = pattern.match(line)
            if match:
                matched_key = key
                current = key
                tiers[key].extend(_split_items(match.group(1)))
                break
        if not matched_key and current:
            tiers[current].extend(_split_items(line))
    return tiers


def format_keyword_tiers_block(tiers):
    """
    Render parsed tiers back into the MUST_HAVE/CORE/DIFFERENTIATOR block the
    tailoring prompt's user turn expects, omitting any tier that came back
    empty. Returns '' if every tier is empty.
    """
    lines = []
    for key in TIER_KEYS:
        items = (tiers or {}).get(key) or []
        if items:
            lines.append(f"{TIER_LABELS[key]}: {', '.join(items)}")
    return '\n'.join(lines)


def _split_items(text):
    return [item.strip() for item in text.split(',') if item.strip()]
