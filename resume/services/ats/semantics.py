"""
Layer 3 — resume meaning read off the geometry.

Everything here is derived from an ExtractedDocument and nothing else, so the
whole layer can be built by hand in a test. That matters: it is the only way to
exercise skip paths that are near-impossible to trigger with a real file.
"""
import datetime
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from .thresholds import HEADING_MAX_WORDS, HEADING_SIZE_MULTIPLE, MARGIN_ZONE_PT

# --------------------------------------------------------------------------- #
# heading recognition (English)
# --------------------------------------------------------------------------- #
# Heading recognition works off this English alias list, which is exactly why
# every check built on it must skip('not-english') rather than assert an absence.
SECTION_ALIASES = {
    'experience': (
        'experience', 'work experience', 'professional experience', 'employment',
        'employment history', 'work history', 'career history', 'professional background',
        'relevant experience', 'positions held',
    ),
    'education': (
        'education', 'academic background', 'academic history', 'qualifications',
        'education and training', 'academics', 'degrees',
    ),
    'skills': (
        'skills', 'technical skills', 'core skills', 'key skills', 'competencies',
        'core competencies', 'areas of expertise', 'technologies', 'technical proficiencies',
        'tools and technologies', 'expertise',
    ),
    'summary': (
        'summary', 'professional summary', 'profile', 'professional profile', 'objective',
        'career objective', 'about me', 'about', 'overview', 'personal statement',
    ),
    'projects': (
        'projects', 'personal projects', 'selected projects', 'side projects',
        'portfolio', 'key projects', 'ai projects', 'technical projects',
    ),
    'volunteer': (
        'volunteer', 'volunteering', 'volunteer experience', 'community involvement',
        'community service',
    ),
    'certifications': (
        'certifications', 'certificates', 'licenses', 'licences', 'accreditations',
        'professional certifications',
    ),
    'awards': ('awards', 'honors', 'honours', 'achievements', 'recognition'),
    'publications': ('publications', 'papers', 'research'),
    'languages': ('languages', 'language skills'),
    'interests': ('interests', 'hobbies', 'activities'),
    'references': ('references', 'referees'),
}

_HEADING_LOOKUP = {
    alias: section
    for section, aliases in SECTION_ALIASES.items()
    for alias in aliases
}

# Words common enough that seeing several is decent evidence the document is in
# English. Nothing more sophisticated is warranted: the only decision this feeds
# is whether an English-heading check is allowed to run.
# Words common enough that seeing several is decent evidence the document is in
# English. Deliberately excludes the short function words German, French and
# Spanish share with English ("in", "an", "a", "at", "on", "or") — those made a
# German resume read as English and turned a skip into a false accusation.
# Nothing more sophisticated is warranted: the only decision this feeds is
# whether an English-heading check is allowed to run.
_ENGLISH_MARKERS = frozenset("""
the and with that this from have has had are was were been will would their there which
not but who what when where while about into over under between through during
experience education skills work working company team project management development
university college degree bachelor master present current responsible led managed built
developed designed engineer analyst manager summary profile references achievements
""".split())

_VOWELS = frozenset('aeiouAEIOU')

EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+')
# A split address extracts with whitespace inside the local part or domain.
SPLIT_EMAIL_RE = re.compile(r'[\w.+-]+\s+@\s*[\w-]+\.[\w.-]+|[\w.+-]+@\s+[\w-]+\.[\w.-]+')
PHONE_RE = re.compile(r'(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{3}[\s.-]?\d{3,4}'
                      r'(?:[\s.-]?\d{2,4})?(?!\w)')
PLAUSIBLE_PHONE_RE = re.compile(r'^\+?[\d\s().-]{7,20}$')
URL_RE = re.compile(r'\bhttps?://[^\s,;)]+', re.I)
# The lookbehind keeps "example.com" inside jane@example.com from reading as a
# bare URL of its own.
BARE_URL_RE = re.compile(
    r'(?<![\w@.])(?:www\.[\w-]+\.\w{2,}|[\w-]+\.(?:com|net|org|io|dev|me|co)\b)', re.I,
)
PROFESSIONAL_LINK_RE = re.compile(
    r'linkedin\.com|github\.com|gitlab\.com|behance\.net|dribbble\.com|medium\.com|'
    r'stackoverflow\.com|portfolio|orcid\.org|scholar\.google',
    re.I,
)

# Canadian provinces/territories and US states, abbreviation -> full name. Used
# to recognise a "City, Region" pair without mistaking ordinary prose for one.
CA_PROVINCES = {
    'ab': 'alberta', 'bc': 'british columbia', 'mb': 'manitoba', 'nb': 'new brunswick',
    'nl': 'newfoundland and labrador', 'ns': 'nova scotia', 'nt': 'northwest territories',
    'nu': 'nunavut', 'on': 'ontario', 'pe': 'prince edward island', 'qc': 'quebec',
    'sk': 'saskatchewan', 'yt': 'yukon',
}
US_STATES = {
    'al': 'alabama', 'ak': 'alaska', 'az': 'arizona', 'ar': 'arkansas', 'ca': 'california',
    'co': 'colorado', 'ct': 'connecticut', 'de': 'delaware', 'dc': 'district of columbia',
    'fl': 'florida', 'ga': 'georgia', 'hi': 'hawaii', 'id': 'idaho', 'il': 'illinois',
    'in': 'indiana', 'ia': 'iowa', 'ks': 'kansas', 'ky': 'kentucky', 'la': 'louisiana',
    'me': 'maine', 'md': 'maryland', 'ma': 'massachusetts', 'mi': 'michigan',
    'mn': 'minnesota', 'ms': 'mississippi', 'mo': 'missouri', 'mt': 'montana',
    'ne': 'nebraska', 'nv': 'nevada', 'nh': 'new hampshire', 'nj': 'new jersey',
    'nm': 'new mexico', 'ny': 'new york', 'nc': 'north carolina', 'nd': 'north dakota',
    'oh': 'ohio', 'ok': 'oklahoma', 'or': 'oregon', 'pa': 'pennsylvania',
    'ri': 'rhode island', 'sc': 'south carolina', 'sd': 'south dakota', 'tn': 'tennessee',
    'tx': 'texas', 'ut': 'utah', 'vt': 'vermont', 'va': 'virginia', 'wa': 'washington',
    'wv': 'west virginia', 'wi': 'wisconsin', 'wy': 'wyoming',
}
_REGIONS = {**CA_PROVINCES, **US_STATES}
# Abbreviations stay uppercase-only in the pattern ("ON", "CA") — several of
# them ("in", "or", "co", "me", "hi", "pa") are ordinary English words, and
# case-sensitivity is what keeps those out of a prose sentence.
_REGION_ABBR_PATTERN = '|'.join(sorted((code.upper() for code in _REGIONS), reverse=True))
_REGION_NAME_PATTERN = '|'.join(
    re.escape(name) for name in sorted(_REGIONS.values(), key=len, reverse=True)
)
CITY_ABBR_RE = re.compile(
    r"\b[A-Z][A-Za-z.'-]+(?:[ \t]+[A-Z][A-Za-z.'-]+){0,2},\s*"
    rf"(?:{_REGION_ABBR_PATTERN})\b(?!\.\w)"
)
CITY_REGION_NAME_RE = re.compile(
    r"\b[A-Z][A-Za-z.'-]+(?:[ \t]+[A-Z][A-Za-z.'-]+){0,2},\s*"
    rf"(?:{_REGION_NAME_PATTERN})\b",
    re.I,
)

_MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun',
           'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
_MONTH_INDEX = {name: number for number, name in enumerate(_MONTHS, start=1)}

_MONTH_WORD = (r'(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|'
               r'aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)')
_DASH = r'\s*(?:-|–|—|to|until|through)\s*'

# Date shapes, in the order they are tried. The shape name is what
# MIXED_DATE_FORMATS counts.
DATE_SHAPES = (
    ('month-year',   re.compile(rf'\b({_MONTH_WORD})\.?\s+(\d{{4}})\b', re.I)),
    ('numeric-slash', re.compile(r'\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b')),
    ('month-slash-year', re.compile(r'\b(\d{1,2})/(\d{4})\b')),
    ('iso',          re.compile(r'\b(\d{4})-(\d{2})(?:-(\d{2}))?\b')),
    ('year',         re.compile(r'(?<![\d/-])(19\d{2}|20\d{2})(?![\d/-])')),
)

PRESENT_RE = re.compile(r'\b(present|current|now|ongoing|to date)\b', re.I)
RANGE_RE = re.compile(
    rf'({_MONTH_WORD}\.?\s+\d{{4}}|\d{{1,2}}/\d{{4}}|\d{{4}}-\d{{2}}|\b(?:19|20)\d{{2}}\b)'
    rf'{_DASH}'
    rf'({_MONTH_WORD}\.?\s+\d{{4}}|\d{{1,2}}/\d{{4}}|\d{{4}}-\d{{2}}|\b(?:19|20)\d{{2}}\b|'
    rf'present|current|now|ongoing)',
    re.I,
)
# Something that reads as a range but resolved to no known format.
RANGE_SHAPED_RE = re.compile(rf'\S+{_DASH}\S+')

BULLET_PREFIX_RE = re.compile(r'^\s*([-*•·‣▪◦o▸►◆■□☐✓✔»→⁃∙])\s+')
ROLE_LINE_RE = re.compile(
    r'^[^,|]{2,60}(?:,|\s+[–—|]\s+|\s+at\s+)[^,|]{2,60}$', re.I,
)
NAME_LINE_RE = re.compile(r"^[A-Z][A-Za-z'’.-]+(?:\s+[A-Z][A-Za-z'’.-]+){1,3}$")

ACTION_VERBS = frozenset("""
achieved acquired adapted administered advised analyzed analysed architected assembled assessed
audited authored automated built captured chaired coached coded collaborated compiled completed
composed conceived conducted consolidated constructed consulted converted coordinated created
cultivated cut debugged decreased defined delivered demonstrated deployed designed developed
devised diagnosed directed documented doubled drafted drove earned edited eliminated enabled
engineered enhanced established evaluated executed expanded expedited facilitated forecast
formulated founded generated grew guided handled headed hired implemented improved increased
influenced initiated innovated inspected installed instituted instructed integrated interpreted
introduced invented investigated launched led leveraged maintained managed mapped marketed
mediated mentored migrated minimized modeled modernized monitored motivated negotiated operated
optimized orchestrated organized overhauled oversaw partnered performed piloted pioneered
planned prepared presented prioritized processed produced programmed promoted proposed prototyped
provided published purchased quantified raised ran rebuilt recommended reconciled recorded
recruited redesigned reduced refactored refined reorganized repaired replaced reported
researched resolved restored restructured revamped reviewed revised saved scaled scheduled
secured selected shaped shipped simplified solved sourced spearheaded specified standardized
steered streamlined strengthened structured supervised supported surveyed sustained synthesized
taught tested tracked trained transformed translated tripled troubleshot unified upgraded
validated verified won wrote
""".split())

FIRST_PERSON_RE = re.compile(r'\b(i|me|my|mine|myself)\b', re.I)


@dataclass(frozen=True)
class Heading:
    text: str
    section: str
    page_index: int
    distinguished: bool


@dataclass(frozen=True)
class DateToken:
    text: str
    shape: str
    year: int
    month: int = 0


@dataclass(frozen=True)
class DateRange:
    text: str
    start: DateToken = None
    end: DateToken = None
    is_present: bool = False


@dataclass(frozen=True)
class ResumeSemantics:
    is_english: bool = False
    headings: tuple = ()
    sections_found: frozenset = frozenset()
    emails: tuple = ()
    has_split_email: bool = False
    phones: tuple = ()
    urls: tuple = ()
    bare_urls: tuple = ()
    professional_links: tuple = ()
    contact_on_first_page: bool = False
    contact_in_margin_zone: bool = False
    name_line: str = ''
    locations: tuple = ()
    date_tokens: tuple = ()
    date_ranges: tuple = ()
    unparseable_ranges: tuple = ()
    reversed_ranges: tuple = ()
    future_ranges: tuple = ()
    ambiguous_numeric_dates: tuple = ()
    has_present_marker: bool = False
    date_shape_counts: dict = field(default_factory=dict)
    employment_gaps: tuple = ()
    bullets: tuple = ()
    role_lines: tuple = ()
    all_caps_lines: tuple = ()
    repeated_bullet_openings: tuple = ()
    repeated_running_heads: tuple = ()
    bullet_glyphs: frozenset = frozenset()
    replacement_char_ratio: float = 0.0
    private_use_char_ratio: float = 0.0
    ligature_count: int = 0
    lexicon_ratio: float = 0.0
    vowelless_ratio: float = 0.0
    long_token_ratio: float = 0.0
    first_person_count: int = 0


def analyze(document, *, now=None):
    """ExtractedDocument -> ResumeSemantics."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    text = document.full_text
    lines = list(document.lines)

    words = re.findall(r"[A-Za-z][A-Za-z'-]*", text)
    lower_words = [word.lower() for word in words]
    lexicon_hits = sum(1 for word in lower_words if word in _ENGLISH_MARKERS)
    lexicon_ratio = lexicon_hits / len(lower_words) if lower_words else 0.0

    vowelless = sum(1 for word in words if len(word) > 3 and not (set(word) & _VOWELS))
    long_tokens = sum(1 for word in words if len(word) > 24)

    headings = _headings(document)
    emails = tuple(dict.fromkeys(EMAIL_RE.findall(text)))
    phones = tuple(dict.fromkeys(
        match.strip() for match in PHONE_RE.findall(text) if _plausible_phone(match)
    ))
    urls = tuple(dict.fromkeys(URL_RE.findall(text)))
    bare_urls = tuple(
        match for match in dict.fromkeys(BARE_URL_RE.findall(text))
        if not any(match in url for url in urls) and '@' not in match
    )

    date_tokens, shape_counts, ambiguous = _dates(text)
    ranges, unparseable, reversed_, future = _ranges(text, now)

    bullets = tuple(line.text for line in lines if BULLET_PREFIX_RE.match(line.text))
    glyphs = frozenset(
        match.group(1) for match in
        (BULLET_PREFIX_RE.match(line.text) for line in lines) if match
    )

    return ResumeSemantics(
        is_english=_looks_english(lower_words, lexicon_ratio),
        headings=headings,
        sections_found=frozenset(heading.section for heading in headings),
        emails=emails,
        has_split_email=bool(SPLIT_EMAIL_RE.search(text)) and not emails,
        phones=phones,
        urls=urls,
        bare_urls=bare_urls,
        professional_links=tuple(
            link for link in urls + bare_urls if PROFESSIONAL_LINK_RE.search(link)
        ),
        contact_on_first_page=_contact_on_first_page(document),
        contact_in_margin_zone=_contact_in_margin_zone(document),
        name_line=_name_line(document),
        locations=_locations(text),
        date_tokens=date_tokens,
        date_ranges=ranges,
        unparseable_ranges=unparseable,
        reversed_ranges=reversed_,
        future_ranges=future,
        ambiguous_numeric_dates=ambiguous,
        has_present_marker=any(r.is_present for r in ranges),
        date_shape_counts=shape_counts,
        employment_gaps=_gaps(ranges),
        bullets=bullets,
        role_lines=tuple(
            line.text for line in lines
            if ROLE_LINE_RE.match(line.text.strip()) and not BULLET_PREFIX_RE.match(line.text)
        ),
        all_caps_lines=tuple(
            line.text for line in lines
            if len(line.text) > 12 and line.text.upper() == line.text
            and any(char.isalpha() for char in line.text)
        ),
        repeated_bullet_openings=_repeated_openings(bullets),
        repeated_running_heads=_running_heads(document),
        bullet_glyphs=glyphs,
        replacement_char_ratio=_char_ratio(text, lambda c: c == '�'),
        private_use_char_ratio=_char_ratio(text, lambda c: '' <= c <= ''),
        ligature_count=sum(text.count(ligature) for ligature in 'ﬀﬁﬂﬃﬄ'),
        lexicon_ratio=round(lexicon_ratio, 4),
        vowelless_ratio=round(vowelless / len(words), 4) if words else 0.0,
        long_token_ratio=round(long_tokens / len(words), 4) if words else 0.0,
        first_person_count=len(FIRST_PERSON_RE.findall(text)),
    )


def _looks_english(lower_words, lexicon_ratio):
    if len(lower_words) < 25:
        return False
    return lexicon_ratio >= 0.05


def _char_ratio(text, predicate):
    if not text:
        return 0.0
    return round(sum(1 for char in text if predicate(char)) / len(text), 4)


def _headings(document):
    """Recognised section headings, each flagged for whether it stands out."""
    body_size = document.modal_font_size or 0.0
    body_ref = document.modal_font_ref
    out = []
    for line in document.lines:
        key = _heading_key(line.text)
        section = _HEADING_LOOKUP.get(key)
        if not section:
            continue
        if len(line.text.split()) > HEADING_MAX_WORDS:
            continue
        bigger = bool(body_size) and line.font_size >= body_size * HEADING_SIZE_MULTIPLE
        capitals = line.text.strip() == line.text.strip().upper()
        different_font = bool(body_ref) and line.font_ref != body_ref
        bold = 'bold' in (line.font_ref or '').lower()
        out.append(Heading(
            text=line.text.strip(), section=section, page_index=line.page_index,
            distinguished=bool(bigger or capitals or different_font or bold),
        ))
    return tuple(out)


def _heading_key(text):
    text = unicodedata.normalize('NFKC', text).strip().lower()
    text = re.sub(r'^[\W_]+|[\W_]+$', '', text)
    text = re.sub(r'\s+', ' ', text)
    return text


def _contact_on_first_page(document):
    if not document.pages:
        return False
    first = '\n'.join(line.text for line in document.pages[0].lines)
    return bool(EMAIL_RE.search(first) or PHONE_RE.search(first))


def _contact_in_margin_zone(document):
    """Contact details inside the extreme header/footer band of any page.

    Some parsers discard that band as a running head, taking the email with it.
    """
    for page in document.pages:
        for line in page.lines:
            if not (EMAIL_RE.search(line.text) or PHONE_RE.search(line.text)):
                continue
            if line.top <= MARGIN_ZONE_PT or line.bottom >= page.height - MARGIN_ZONE_PT:
                return True
    return False


def _name_line(document):
    """A line near the top of page one that looks like a person's name."""
    for line in document.first_page_lines[:3]:
        text = line.text.strip()
        if not text or EMAIL_RE.search(text) or any(char.isdigit() for char in text):
            continue
        candidate = text.title() if text == text.upper() else text
        if NAME_LINE_RE.match(candidate):
            return text
    return ''


def _locations(text):
    """"City, Region" pairs, region matched against known provinces/states."""
    matches = CITY_ABBR_RE.findall(text) + CITY_REGION_NAME_RE.findall(text)
    return tuple(dict.fromkeys(matches))


def _dates(text):
    tokens = []
    shape_counts = Counter()
    ambiguous = []
    consumed = []

    for shape, pattern in DATE_SHAPES:
        for match in pattern.finditer(text):
            if any(start <= match.start() < end for start, end in consumed):
                continue
            consumed.append((match.start(), match.end()))
            token = _token(shape, match)
            if token is None:
                continue
            shape_counts[shape] += 1
            tokens.append(token)
            if shape == 'numeric-slash':
                first, second = int(match.group(1)), int(match.group(2))
                if first <= 12 and second <= 12:
                    ambiguous.append(match.group(0))

    return tuple(tokens), dict(shape_counts), tuple(dict.fromkeys(ambiguous))


def _token(shape, match):
    try:
        if shape == 'month-year':
            month = _MONTH_INDEX[match.group(1)[:3].lower()]
            return DateToken(match.group(0), shape, int(match.group(2)), month)
        if shape == 'numeric-slash':
            year = int(match.group(3))
            year += 2000 if year < 100 and year < 50 else (1900 if year < 100 else 0)
            return DateToken(match.group(0), shape, year, int(match.group(1)))
        if shape == 'month-slash-year':
            return DateToken(match.group(0), shape, int(match.group(2)), int(match.group(1)))
        if shape == 'iso':
            return DateToken(match.group(0), shape, int(match.group(1)), int(match.group(2)))
        if shape == 'year':
            return DateToken(match.group(0), shape, int(match.group(1)))
    except (KeyError, ValueError):
        return None
    return None


def _parse_endpoint(text):
    for shape, pattern in DATE_SHAPES:
        match = pattern.match(text.strip())
        if match:
            return _token(shape, match)
    return None


def _ranges(text, now):
    ranges = []
    reversed_ = []
    future = []
    matched_spans = []

    for match in RANGE_RE.finditer(text):
        matched_spans.append((match.start(), match.end()))
        start = _parse_endpoint(match.group(1))
        end_text = match.group(2)
        is_present = bool(PRESENT_RE.fullmatch(end_text.strip()))
        end = None if is_present else _parse_endpoint(end_text)

        entry = DateRange(match.group(0), start, end, is_present)
        ranges.append(entry)

        if start and end and _as_months(end) < _as_months(start):
            reversed_.append(entry.text)
        if start and _as_months(start) > _as_months_now(now):
            future.append(entry.text)

    unparseable = tuple(
        match.group(0).strip()
        for match in RANGE_SHAPED_RE.finditer(text)
        if _looks_like_a_date_range(match.group(0))
        and not any(start <= match.start() < end for start, end in matched_spans)
    )

    return tuple(ranges), unparseable, tuple(reversed_), tuple(future)


def _looks_like_a_date_range(text):
    """Both sides carry a year-ish or month-ish token, but the pair did not parse."""
    parts = re.split(_DASH, text, maxsplit=1)
    if len(parts) != 2:
        return False
    if not all(
        re.search(r'\d{2,4}', part) or re.search(_MONTH_WORD, part, re.I)
        for part in parts
    ):
        return False
    # A date range names at least one plausible year. Without one this is
    # something else wearing a hyphen — a phone number, an ID, a postal code —
    # and reporting it as a malformed date is advice nobody can act on. The
    # test is deliberately "at least one", not "all": a typo'd 20211 is exactly
    # the malformed range this check exists to find, and it still has a good
    # year beside it.
    return any(
        len(group) == 4 and group[:2] in ('19', '20')
        for group in re.findall(r'\d+', text)
    )


def _as_months(token):
    return token.year * 12 + (token.month or 1)


def _as_months_now(now):
    return now.year * 12 + now.month


def _gaps(ranges):
    """Gaps of a year or more between dated roles.

    A gap is not a problem; it is reported as a tip and framed as one.
    """
    dated = sorted(
        (r for r in ranges if r.start and (r.end or r.is_present)),
        key=lambda r: _as_months(r.start),
    )
    gaps = []
    previous_end = None
    for entry in dated:
        start = _as_months(entry.start)
        if previous_end is not None and start - previous_end >= 12:
            gaps.append(f'{previous_end // 12} to {start // 12}')
        end = None if entry.is_present else (_as_months(entry.end) if entry.end else None)
        if end is not None:
            previous_end = max(previous_end or end, end)
        elif entry.is_present:
            previous_end = None
    return tuple(gaps)


def _repeated_openings(bullets):
    openings = Counter()
    for bullet in bullets:
        words = BULLET_PREFIX_RE.sub('', bullet).split()
        if words:
            openings[words[0].lower()] += 1
    return tuple(
        f'{word} ({count}x)' for word, count in sorted(openings.items())
        if count >= 3
    )


def _running_heads(document):
    """Identical lines appearing in the same margin zone on every page."""
    if len(document.pages) < 2:
        return ()
    per_page = []
    for page in document.pages:
        zone = {
            line.text.strip() for line in page.lines
            if line.top <= MARGIN_ZONE_PT or line.bottom >= page.height - MARGIN_ZONE_PT
        }
        per_page.append(zone)
    common = set.intersection(*per_page) if per_page else set()
    return tuple(sorted(text for text in common if text))


def _plausible_phone(match):
    digits = sum(1 for char in match if char.isdigit())
    return 7 <= digits <= 15
