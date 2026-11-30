"""
Fold the typographic punctuation an LLM writes into the plain ASCII an ATS
can read.

Applicant tracking systems tokenize the PDF's text layer and match it against
the job description. Characters that look identical to a human but differ by
codepoint quietly break that match: a non-breaking hyphen makes 'AI-enabled'
fail a search for 'AI-enabled', a soft hyphen or zero-width space splits a
keyword in half mid-token, and a curly apostrophe turns "candidate's" into a
string that won't match "candidate's".

Only punctuation, spacing, and invisible characters are touched. Letters are
left exactly as written, so accented names and non-English words survive.
"""
import re

# Characters that are already the model's intent, just spelled in Unicode.
# Grouped by what they are so the table stays reviewable.
_REPLACEMENTS = {
    # Hyphens and short dashes -> ASCII hyphen. U+2011 (non-breaking hyphen)
    # is the one models reach for most in compounds like 'AI-enabled'.
    '‐': '-', '‑': '-', '‒': '-', '–': '-',
    '−': '-', '﹘': '-', '﹣': '-', '－': '-',

    # Bullet and separator glyphs -> ASCII hyphen. Models use these both as
    # list markers and as inline separators ('Python * SQL').
    '•': '-', '‣': '-', '⁃': '-', '▪': '-',
    '●': '-', '◦': '-', '·': '-', '∙': '-',

    # Single quotes and primes -> apostrophe.
    '‘': "'", '’': "'", '‚': "'", '‛': "'",
    '′': "'", '‵': "'", 'ʼ': "'", '´': "'",
    '＇': "'",

    # Double quotes and guillemets -> straight quote.
    '“': '"', '”': '"', '„': '"', '‟': '"',
    '″': '"', '‶': '"', '«': '"', '»': '"',
    '＂': '"',

    # Ellipsis and fraction slash.
    '…': '...', '⁄': '/',

    # Every flavour of non-ASCII space -> a plain space. A non-breaking space
    # between a first and last name is a common one and reads as part of the
    # token to a naive parser.
    ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ',
    ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ',
    ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ', ' ': ' ',
    '　': ' ',

    # Unicode line/paragraph separators -> a real newline, so the markdown
    # line markers in resume_render.py still see one marker per line.
    ' ': '\n', ' ': '\n',

    # Invisible characters, dropped outright. These are the worst offenders:
    # they take up no space on the page, so a keyword split by one looks
    # perfect to the candidate and matches nothing.
    '­': '', '​': '', '‌': '', '‍': '',
    '⁠': '', '﻿': '',

    # Typographic ligatures, which arrive when the master resume was parsed
    # out of a PDF and then echoed back by the model. 'workflow' spelled with
    # U+FB02 does not match a search for 'workflow'.
    'ﬀ': 'ff', 'ﬁ': 'fi', 'ﬂ': 'fl',
    'ﬃ': 'ffi', 'ﬄ': 'ffl',
}

_TABLE = str.maketrans(_REPLACEMENTS)

# Em dashes become ' - ' rather than '-', since the model uses them as a
# clause break ('five years - the last two in SaaS') where a bare hyphen
# would read as a compound word. Only horizontal whitespace is absorbed:
# matching \s would swallow newlines and weld two lines together.
_EM_DASH_RE = re.compile(r'[^\S\n]*[—―⸺⸻][^\S\n]*')
_DASH_AT_LINE_START_RE = re.compile(r'(?m)^[^\S\n]+- ')
_DASH_AT_LINE_END_RE = re.compile(r'(?m) - $')


def normalize_punctuation(text):
    """
    Return `text` with typographic punctuation folded to ASCII.

    Safe to run more than once - every replacement maps to characters the
    table leaves alone, so a second pass is a no-op.
    """
    if not text:
        return text

    text = _EM_DASH_RE.sub(' - ', text)
    # An em dash that opened or closed a line leaves the substituted spaces
    # dangling at the line edge; put the line back the way it was written.
    text = _DASH_AT_LINE_START_RE.sub('- ', text)
    text = _DASH_AT_LINE_END_RE.sub(' -', text)

    return text.translate(_TABLE)
