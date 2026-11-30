"""
Every magic number the ATS checker uses, in one place.

Changing anything here changes what a score means, so bump
``ENGINE_VERSION`` alongside it — old reports must keep meaning what they meant
when they were written.
"""

ENGINE_VERSION = 2

# --- budget -----------------------------------------------------------------
MAX_PAGES_ANALYZED = 30      # past this, analyse a prefix and fire TRUNCATED_ANALYSIS

# --- reader cross-check -----------------------------------------------------
# The geometry reader returns nothing at all for a font whose encoding it
# cannot decode — silently, with no error. Below this share of what a second
# reader recovers, its output is treated as unusable rather than as the
# document. 0.5 rather than something tighter because the two readers legitimately
# differ by a little on whitespace and ligatures; an order-of-magnitude gap is
# the only thing this is meant to catch.
DEGRADED_EXTRACTION_RATIO = 0.5
MIN_FALLBACK_CHARS = 200     # too little from either reader to compare them

# --- parseability -----------------------------------------------------------
MIN_TEXT_CHARS = 40                  # below this there is effectively no text layer
IMAGE_ONLY_COVERAGE = 0.6            # image area share that makes a page a scan
IMAGE_ONLY_CHARS_PER_PAGE = 120
IMAGE_ONLY_PAGE_SHARE = 0.5
GARBLED_LEXICON_RATIO = 0.25         # below this share of real words, text is garbled
GARBLED_VOWELLESS_RATIO = 0.25
GARBLED_MIN_WORDS = 40               # too few words to judge...
GARBLED_MIN_CHARS = 200              # ...unless there are this many characters
FILE_TOO_LARGE_BYTES = 2_500_000
LARGE_FILE_BYTES = 1_000_000
REPLACEMENT_CHAR_RATIO = 0.02
PRIVATE_USE_CHAR_RATIO = 0.02
LIGATURE_MIN_COUNT = 3
WHITE_TEXT_MIN_CHARS = 20
LOW_TEXT_DENSITY_WORDS_PER_PAGE = 90
HIGH_IMAGE_COVERAGE = 0.5
LOST_WORD_SPACING_RATIO = 0.03
LOST_WORD_SPACING_TOKEN_LEN = 24
# SPLIT_CHARACTER_SPACING is not implemented: pdfplumber emits one item per
# character by construction, so its signal is 100% for every file. See catalog.py.
VERTICAL_TEXT_MIN_CHARS = 10
PAGE_SIZE_TOLERANCE_PT = 6
KNOWN_PAGE_SIZES_PT = {                  # width x height, portrait
    'A4':     (595.28, 841.89),
    'Letter': (612.0, 792.0),
    'Legal':  (612.0, 1008.0),
}

# --- layout -----------------------------------------------------------------
# Both gutter conditions are required. Coverage alone misclassifies a resume
# with a wide right margin as two-column; split ratio alone fires on any page
# with an indented block.
MULTI_COLUMN_GUTTER_COVERAGE = 0.9
MULTI_COLUMN_SPLIT_RATIO = 0.25
MULTI_COLUMN_PAGE_SHARE = 0.5
COLUMN_GUTTER_COVERAGE = 0.85
GUTTER_MIN_WIDTH_PT = 18             # narrower than this is word spacing, not a gutter
READING_ORDER_INVERSION = 0.45
READING_ORDER_RISK = 0.25
READING_ORDER_MIN_LINES = 15
TABLE_LIKE_LINE_SHARE = 0.2
TABLE_LIKE_MIN_LINES = 6
TABLE_LIKE_MIN_COLUMNS = 3
TABLE_LIKE_GAP_MULTIPLE = 2.5
MARGIN_ZONE_PT = 18
TIGHT_LINE_PITCH_MULTIPLE = 1.05
SMALL_BODY_TEXT_PT = 9
MANY_DISTINCT_FONTS = 6
NARROW_MARGIN_PT = 8
TEXT_OUTSIDE_PAGE_PT = 1
DENSE_PAGE_TEXT_AREA_RATIO = 0.55
SAFE_BULLET_GLYPHS = frozenset('-*•·‣▪◦o')

# --- sections ---------------------------------------------------------------
FEW_SECTION_HEADINGS = 2
HEADINGS_DISTINGUISHED_SHARE = 0.5
VERY_SHORT_DOCUMENT_WORDS = 150
HEADING_MAX_WORDS = 6                # a heading is short; a sentence is not
HEADING_SIZE_MULTIPLE = 1.08         # stands out by size

# --- dates ------------------------------------------------------------------
FEW_DATES = 2
MIXED_DATE_FORMAT_MIN_SHAPES = 2
MIXED_DATE_FORMAT_MIN_EACH = 2

# --- content (unscored) -----------------------------------------------------
QUANTIFIED_BULLET_SHARE = 0.2
ACTION_VERB_BULLET_SHARE = 0.5
FIRST_PERSON_MAX = 2
LONG_BULLET_WORDS = 45
LONG_BULLET_SHARE = 0.2
HIGH_PAGE_COUNT = 3
EMPLOYMENT_GAP_MONTHS = 12
ALL_CAPS_RUN_LINES = 4
REPEATED_PHRASE_MIN = 3              # same bullet opening this many times
