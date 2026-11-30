"""
Local scrub of stock "AI resume" wording from a tailored resume. No model call.

Only replacements that are safe in every context are made: a plain synonym
('utilized' -> 'used') or a wordy filler phrase ('in order to' -> 'to'). Words a
resume can legitimately need ('scalable', 'robust', 'stakeholder', 'deliverables',
'facilitated') are left alone, since swapping them changes meaning or removes a
term an ATS is matching on.

A phrase is also left alone when the job description or the candidate's own
master resume uses it: the posting's vocabulary is what we are tailoring toward,
and the master is the candidate's own voice.

Only body text is touched: the contact block and the '##', '###', '@@' and '%%'
structural lines are skipped, so names, employers, dates and tools never change.

Adapted from remove_ai_phrases() and the phrase lists in Resume Matcher
(https://github.com/srbhr/Resume-Matcher, Apache License 2.0),
apps/backend/app/services/refiner.py and app/prompts/refinement.py. The list here
is a deliberately smaller, meaning-preserving subset. See NOTICE.
"""
import re

REPLACEMENTS = {
    'spearheaded': 'led', 'spearheading': 'leading', 'spearhead': 'lead',
    'orchestrated': 'coordinated', 'orchestrating': 'coordinating',
    'championed': 'advocated for',
    'leveraged': 'used', 'leveraging': 'using',
    'utilized': 'used', 'utilizing': 'using', 'utilize': 'use',
    'endeavored': 'worked',
    'effectuated': 'completed',
    'operationalized': 'implemented',
    'cutting-edge': 'modern', 'bleeding-edge': 'modern',
    'in order to': 'to',
    'for the purpose of': 'to',
    'with a view to': 'to',
    'due to the fact that': 'because',
    'in light of the fact that': 'since',
    'in the event that': 'if',
    'at this point in time': 'now',
    'on a daily basis': 'daily',
    'on a regular basis': 'regularly',
    'in a timely manner': 'promptly',
}

# Longest first, so 'in order to' is never shadowed by a shorter phrase.
_PATTERN = re.compile(
    r'(?<![\w-])(' + '|'.join(re.escape(p) for p in sorted(REPLACEMENTS, key=len, reverse=True)) + r')(?![\w-])',
    re.IGNORECASE,
)
_STRUCTURAL = ('##', '###', '@@', '%%')


def _match_case(original, replacement):
    if original.isupper() and len(original) > 1:
        return replacement.upper()
    if original[0].isupper():
        return replacement[0].upper() + replacement[1:]
    return replacement


def _protected(*texts):
    """Blacklisted phrases that appear in any of the given texts (lowercased)."""
    haystack = '\n'.join(t or '' for t in texts).lower()
    return {
        phrase for phrase in REPLACEMENTS
        if re.search(r'(?<![\w-])' + re.escape(phrase) + r'(?![\w-])', haystack)
    }


def scrub_ai_phrases(content, job_description='', master_resume=''):
    """Return (scrubbed_content, {phrase: count}) for the replacements actually made."""
    protected = _protected(job_description, master_resume)
    counts = {}

    def swap(match):
        phrase = match.group(1)
        key = phrase.lower()
        if key in protected:
            return phrase
        counts[key] = counts.get(key, 0) + 1
        return _match_case(phrase, REPLACEMENTS[key])

    lines = []
    in_body = False
    for line in (content or '').split('\n'):
        stripped = line.lstrip()
        if stripped.startswith('##'):
            in_body = True
        if in_body and not stripped.startswith(_STRUCTURAL):
            line = _PATTERN.sub(swap, line)
        lines.append(line)
    return '\n'.join(lines), counts


def format_scrub_note(counts):
    """'utilized -> used (2), in order to -> to (1)' for a notes field."""
    return ', '.join(f'{p} -> {REPLACEMENTS[p]} ({n})' for p, n in sorted(counts.items()))
