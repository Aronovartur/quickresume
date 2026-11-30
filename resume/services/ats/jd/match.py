"""
JD keyword coverage.

    normalize -> split into runs -> tokenize -> build n-grams -> canonicalize
    -> weigh -> select -> match

Coverage is reported as "24 of 31 terms" and is **never** folded into the ATS
parse score. The two measure different things — one is whether software can read
the file, the other is whether this posting's vocabulary appears in it — and
mixing them produces a number that means nothing.
"""
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field

from .aliases import MAX_ALIAS_WORDS, canonicalize, is_known_skill, surface_forms
from .stopwords import (
    BOILERPLATE_PHRASES, BOILERPLATE_RUN, BOILERPLATE_SECTION_HEADING,
    CONTENT_SECTION_HEADING, FILLER, STOPWORDS, WEAK_ALONE, WEAK_TERMS,
)
from .thresholds import (
    KNOWN_SKILL_BOOST, MAX_NGRAM_WORDS, MAX_PLAIN_PHRASE_WORDS, MAX_SELECTED_TERMS,
    PHRASE_BONUS_PER_WORD, REQUIREMENTS_BOOST, STUFFING_MIN_COUNT, STUFFING_MIN_DENSITY,
    STUFFING_MULTIPLIER,
)
from .tokenize import runs_with_tokens, stem, tokenize_text

# A heading that flips "we are now listing requirements" on for the runs that
# follow. The heading itself contributes no terms.
_REQUIREMENTS_HEADING = re.compile(
    r'\b('
    # Plural or singular: "Requirements" and "Qualifications" are how these
    # headings are almost always written, and the trailing \b meant neither
    # spelling matched — the boost this pattern exists to apply was firing
    # only on the rarer singular. The federal template's own heading is
    # "Essential qualifications".
    r'requirements?|qualifications?|must[- ]?have|nice[- ]?to[- ]?have|'
    r"what you'?ll (need|bring|do)|about you|we'?re looking for|"
    r'your (profile|background)|you (have|bring|will have)|'
    r'minimum|preferred|basic qualifications|skills? (and|&) experience'
    r')\b'
)

# Once a posting moves on to boilerplate, nothing after it is a requirement.
_REQUIREMENTS_END = re.compile(
    r'\b(equal opportunity|benefits|compensation|about (us|the company)|how to apply)\b'
)


@dataclass(frozen=True)
class JdMatchReport:
    terms: list = field(default_factory=list)          # most important first
    matched_terms: list = field(default_factory=list)
    missing_terms: list = field(default_factory=list)
    total_terms: int = 0
    matched_count: int = 0
    weighted_coverage: float = 0.0                     # [0,1]
    stuffed_terms: list = field(default_factory=list)
    document_has_hidden_text: bool = False

    def as_dict(self):
        return asdict(self)


# --------------------------------------------------------------------------- #
# term extraction
# --------------------------------------------------------------------------- #

def _ngrams(tokens):
    """Yield (phrase, word_count) for every window worth considering.

    Keep only:
      * any phrase the curated alias list recognises, at any length, or
      * 1-2 word phrases with no stopword in them.

    A posting's "hands-on kubernetes and terraform in production" is a sentence,
    not a search term. No resume matches it verbatim, so reporting it as missing
    is advice the reader cannot act on. Every term in the report must be
    something a person could actually add.
    """
    ceiling = max(MAX_NGRAM_WORDS, MAX_ALIAS_WORDS)
    for start in range(len(tokens)):
        for size in range(1, min(ceiling, len(tokens) - start) + 1):
            window = tokens[start:start + size]
            phrase = ' '.join(window)

            if is_known_skill(phrase):
                yield phrase, size
                continue
            if size > MAX_PLAIN_PHRASE_WORDS:
                continue
            if phrase in BOILERPLATE_PHRASES:
                continue
            if any(token in STOPWORDS or token in FILLER for token in window):
                continue
            # Every token of a plain phrase must carry a letter: "5+ years" is
            # not something a reader can add to a resume.
            if not all(any(char.isalpha() for char in token) for token in window):
                continue
            if size == 1 and (window[0] in WEAK_TERMS or len(window[0]) < 2):
                continue
            # A generic leading word makes the phrase a fragment, not a term:
            # "years experience", "experience designing", "team player".
            if window[0] in WEAK_ALONE:
                continue
            yield phrase, size


def extract_jd_terms(job_description):
    """Weighted, deduplicated terms from a posting, most important first."""
    counts = defaultdict(int)
    words = {}
    in_requirements = False
    in_boilerplate_section = False
    requires = defaultdict(bool)

    for run, tokens in runs_with_tokens(job_description):
        if BOILERPLATE_SECTION_HEADING.match(run):
            # A whole template section of staffing-process or policy text
            # follows. Suppressing it by heading is what run-level patterns
            # cannot do: the section's individual sentences are ordinary prose,
            # and it is only their position under the heading that marks them
            # as the same text every other posting carries.
            in_boilerplate_section = True
            continue
        if CONTENT_SECTION_HEADING.match(run):
            # Per-posting content resumes. Deliberately falls through rather
            # than continuing, so "Essential qualifications" still reaches the
            # requirements check below and keeps turning its boost on.
            in_boilerplate_section = False
        if in_boilerplate_section:
            continue
        if BOILERPLATE_RUN.search(run):
            # Legal notices and benefits blurbs are identical across every
            # posting, so nothing in them distinguishes this one.
            continue
        if _REQUIREMENTS_END.search(run):
            in_requirements = False
        elif _REQUIREMENTS_HEADING.search(run):
            # The heading turns the flag on for what follows and contributes
            # nothing itself.
            in_requirements = True
            continue

        for phrase, size in _ngrams(tokens):
            term = canonicalize(phrase)
            counts[term] += 1
            words[term] = max(words.get(term, 0), len(term.split()))
            if in_requirements:
                requires[term] = True

    entries = []
    for term, count in counts.items():
        weight = (
            count
            * (1 + PHRASE_BONUS_PER_WORD * (words[term] - 1))
            * (REQUIREMENTS_BOOST if requires[term] else 1)
            * (KNOWN_SKILL_BOOST if is_known_skill(term) else 1)
        )
        entries.append({'term': term, 'count': count, 'weight': round(weight, 3),
                        'in_requirements': requires[term],
                        'known_skill': is_known_skill(term)})

    # Sort by weight, then count, then term, so equal weights order stably.
    entries.sort(key=lambda e: (-e['weight'], -e['count'], e['term']))
    return _select(entries)


def _select(entries):
    """Top N by weight, dropping phrases already covered by a higher-ranked one.

    Without this, "react", "react hooks" and "react hooks experience" appear as
    three separate gaps for one missing skill.
    """
    chosen = []
    for entry in entries:
        if len(chosen) >= MAX_SELECTED_TERMS:
            break
        subsumed = any(
            (pick['term'] in entry['term'] or entry['term'] in pick['term'])
            and entry['count'] <= pick['count']
            for pick in chosen
        )
        if not subsumed:
            chosen.append(entry)
    return chosen


# --------------------------------------------------------------------------- #
# matching
# --------------------------------------------------------------------------- #

def _phrase_counts(text):
    """Every 1..N word phrase in `text`, counted under its own spelling *and*
    its stem, so manage/managing/managed collapse."""
    counts = defaultdict(int)
    total_tokens = 0
    ceiling = max(MAX_NGRAM_WORDS, MAX_ALIAS_WORDS)

    for tokens in tokenize_text(text):
        total_tokens += len(tokens)
        stems = [stem(token) for token in tokens]
        for start in range(len(tokens)):
            for size in range(1, min(ceiling, len(tokens) - start) + 1):
                counts[' '.join(tokens[start:start + size])] += 1
                stemmed = ' '.join(stems[start:start + size])
                if stemmed != ' '.join(tokens[start:start + size]):
                    counts[stemmed] += 1
    return counts, total_tokens


def _lookup(counts, term):
    """Count for a term under any of its alias surface forms, and its stem."""
    best = 0
    for form in surface_forms(term):
        best = max(best, counts.get(form, 0))
        stemmed = ' '.join(stem(word) for word in form.split())
        if stemmed != form:
            best = max(best, counts.get(stemmed, 0))
    return best


def match_job_description(job_description, resume_text, *, has_hidden_text=False):
    """Coverage of a posting's vocabulary by a resume.

    `has_hidden_text` rides along from the PDF analysis: the file draws text a
    reader cannot see, so a match may be against invisible keyword stuffing.
    Which specific term matched invisibly is not knowable from an operator
    summary, so this is reported at document level only and never attributed to
    individual terms.
    """
    selected = extract_jd_terms(job_description or '')
    if not selected:
        return JdMatchReport(document_has_hidden_text=has_hidden_text)

    resume_counts, resume_tokens = _phrase_counts(resume_text or '')

    terms = []
    for entry in selected:
        resume_count = _lookup(resume_counts, entry['term'])
        terms.append({
            'term': entry['term'],
            'jd_count': entry['count'],
            'resume_count': resume_count,
            'weight': entry['weight'],
            'in_requirements': entry['in_requirements'],
            'known_skill': entry['known_skill'],
        })

    matched = [t for t in terms if t['resume_count'] > 0]
    missing = [t for t in terms if t['resume_count'] == 0]

    total_weight = sum(t['weight'] for t in terms)
    matched_weight = sum(t['weight'] for t in matched)

    return JdMatchReport(
        terms=terms,
        matched_terms=[t['term'] for t in matched],
        missing_terms=[t['term'] for t in missing],
        total_terms=len(terms),
        matched_count=len(matched),
        weighted_coverage=round(matched_weight / total_weight, 4) if total_weight else 0.0,
        stuffed_terms=_stuffed(terms, resume_tokens),
        document_has_hidden_text=has_hidden_text,
    )


def _stuffed(terms, resume_tokens):
    """Terms repeated far past any plausible use. All three conditions must hold."""
    if not resume_tokens:
        return []
    flagged = []
    for term in terms:
        count = term['resume_count']
        if count < STUFFING_MIN_COUNT:
            continue
        if count < term['jd_count'] * STUFFING_MULTIPLIER:
            continue
        # Density counts the term's words, not its occurrences, against the
        # resume's own length.
        density = count * len(term['term'].split()) / resume_tokens
        if density < STUFFING_MIN_DENSITY:
            continue
        flagged.append(term['term'])
    return flagged
