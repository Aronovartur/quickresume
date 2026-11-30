"""
Normalisation, run-splitting and tokenizing for job-description matching.

The tokenizer is the subtle part. Naive word segmentation splits ``C++`` into
three pieces and ``Node.js`` into three more — precisely the terms candidates
are searched on. So: segment first, then merge connectors back.

This is deliberately 40 readable lines rather than an NLP dependency. A
tokenizer you cannot read is a tokenizer you cannot fix.
"""
import re
import unicodedata

# Cosmetic differences between a pasted posting and PDF-extracted text silently
# destroy matches, so fold them away before anything else looks at the text.
_QUOTES = {
    '‘': "'", '’': "'", '‚': "'", '‛': "'", '′': "'",
    '“': '"', '”': '"', '„': '"', '‟': '"', '″': '"',
}
_DASHES = dict.fromkeys('‐‑‒–—―−', '-')
_SPACES = dict.fromkeys(
    '            '
    '   　​',
    ' ',
)
_FOLD = {ord(k): v for k, v in {**_QUOTES, **_DASHES, **_SPACES}.items()}

# A phrase never crosses a sentence, a bullet or a line: "React. Node" is not
# the phrase "react node".
_RUN_SPLIT = re.compile(r'[\n\r]+|(?<=[.!?;:])\s+|[•▪◦‣·|,()\[\]{}]')

# Segment on word characters, keeping single punctuation marks as their own
# tokens so the merge pass below can decide what attaches to what.
_SEGMENT = re.compile(r'[^\W_]+|[^\w\s]|_', re.UNICODE)

# `.` `/` `-` `_` join two words: ci/cd, node.js, back-end. A sentence-ending
# `.` has no word immediately after it, so it never joins.
_JOINING = frozenset('./-_')
# `+` and `#` attach to the end of a token: c++, c#, f#.
_TRAILING = frozenset('+#')


def normalize(text):
    """NFKC, fold quotes/dashes/exotic spaces, lowercase."""
    if not text:
        return ''
    return unicodedata.normalize('NFKC', text).translate(_FOLD).lower()


def split_runs(text):
    """Split normalised text into runs a phrase may not cross."""
    return [run.strip() for run in _RUN_SPLIT.split(text) if run and run.strip()]


def tokenize(run):
    """Tokenize one run, merging connectors back into their words."""
    pieces = _SEGMENT.findall(run)
    tokens = []
    i = 0
    while i < len(pieces):
        token = pieces[i]
        if not _is_word(token):
            i += 1
            continue

        i += 1
        while i < len(pieces):
            piece = pieces[i]
            if piece in _JOINING and i + 1 < len(pieces) and _is_word(pieces[i + 1]):
                token += piece + pieces[i + 1]
                i += 2
            elif piece in _TRAILING:
                token += piece
                i += 1
            else:
                break

        tokens.append(token)
    return tokens


def _is_word(piece):
    return bool(piece) and piece[0].isalnum()


def runs_with_tokens(text):
    """Normalised text -> [(run_text, [token, ...]), ...], empty runs dropped.

    Callers that need to match a heading pattern want the *run text*, not the
    token join: tokenizing drops the apostrophe in "what you'll need", and a
    heading regex written for English prose would then never fire.
    """
    pairs = []
    for run in split_runs(normalize(text)):
        tokens = tokenize(run)
        if tokens:
            pairs.append((run, tokens))
    return pairs


def tokenize_text(text):
    """Normalised text -> [[token, ...], ...], one token list per run."""
    return [tokens for _, tokens in runs_with_tokens(text)]


# --- stemming ---------------------------------------------------------------
# Only enough suffix-stripping to fold inflections, so manage/managing/managed
# collapse. A full Porter2 would be a dependency for no extra signal here.
_SUFFIXES = ('ingly', 'edly', 'ing', 'ies', 'ied', 'ed', 'es', 's', 'ly')


def stem(token):
    """Fold a token's common English inflections. Idempotent enough for matching."""
    if len(token) < 4 or not token.isalpha():
        return token
    for suffix in _SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            base = token[:-len(suffix)]
            if suffix in ('ies', 'ied'):
                return base + 'y'
            # doubled consonant before -ing/-ed: "shipping" -> "ship"
            if suffix in ('ing', 'ed') and len(base) > 3 and base[-1] == base[-2] \
                    and base[-1] not in 'aeiou':
                return base[:-1]
            return base
    # A silent trailing -e must go too, or "manage" and "managed" stem apart and
    # the pair the whole exercise exists to fold stays unfolded.
    if token.endswith('e') and len(token) > 3:
        return token[:-1]
    return token
