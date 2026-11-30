"""What kind of thing a posting is: a job, a pool, or a standing programme.

Ported from Civic Careers' `normalizeListingType`, which draws the distinction
this table was missing. A candidate inventory has no closing date and no
specific position behind it; a standing recruitment programme runs all year.
Ranking either against a real vacancy compares things that are not alike, and
the four Federal Student Work Experience Program rows GC Jobs carries were
being dropped entirely for want of somewhere to put them.

Classification is deliberately conservative: only an explicit signal counts.
A posting that merely mentions establishing "a pool of qualified candidates"
in its Intent of the process section is still an ordinary posting for a
specific job — most federal postings say that — so prose about pools is not a
signal here. Only the labels a board actually uses are.
"""
import re

REGULAR = 'regular'
INVENTORY = 'inventory'
ONGOING_RECRUITMENT = 'ongoing_recruitment'

CHOICES = [
    (REGULAR, 'Regular posting'),
    (INVENTORY, 'Candidate inventory'),
    (ONGOING_RECRUITMENT, 'Ongoing recruitment'),
]

# In a *title*, "inventory" is the board's own label for a pool — it appears
# set off by a dash, a colon, brackets, or on its own at either end:
#
#   Lifeguard - Inventory        INVENTORY - Maritime Search and Rescue Coordinator
#   Firearms Officer - INVENTORY Inventory: Marine Communications and Traffic Services
#   Civil Aviation Safety Inspector, Airworthiness (Inventory)
#
# The one thing it is not is a pool: "Inventory Analyst", "Inventory Control
# Clerk" — jobs *about* inventory, where the word is followed directly by the
# noun it modifies. Excluding that one shape is what separates the two, and it
# is checked against the title alone. A description is free to talk about
# inventory duties without the posting being a pool.
_INVENTORY_TITLE = re.compile(
    r'\binventor(?:y|ies)\b'
    r'(?!\s+(?:analyst|clerk|manag|control|coordinat|specialist|officer|'
    r'technician|supervisor|planner|associate|assistant|administrat|'
    r'auditor|accountant|system))',
    re.I,
)

# The sentence the federal template uses to say so in as many words. Safe to
# run over the description because it is unambiguous prose, not a keyword.
_INVENTORY_TEXT = re.compile(
    r'\bnot applying for a specific job\b'
    r'|\b(?:candidate|talent)\s+inventor(?:y|ies)\b',
    re.I,
)

_ONGOING = re.compile(
    r'\bongoing\s+(?:\w+\s+)?recruitment\b'
    r'|\bcontinuous\s+recruitment\b'
    r'|\bopen\s+(?:un)?til+\s+filled\b'
    r'|\b(?:candidate|talent)\s+pool\b',
    re.I,
)

# A board that states no closing date is not running a dated competition.
_NO_CLOSING_DATE = re.compile(r'\bn/?a\b|\bnone\b|\bopen\b', re.I)


def classify_listing_type(title='', text='', closing_raw=''):
    """One of REGULAR / INVENTORY / ONGOING_RECRUITMENT.

    `closing_raw` is the board's own closing-date text rather than the parsed
    date, because "no date" and "we could not parse the date" mean opposite
    things and only the raw string tells them apart.
    """
    title = title or ''
    text = text or ''

    if _INVENTORY_TITLE.search(title) or _INVENTORY_TEXT.search(f'{title}\n{text}'):
        return INVENTORY
    if _ONGOING.search(f'{title}\n{text}'):
        return ONGOING_RECRUITMENT

    closing = (closing_raw or '').split(':', 1)[-1].strip()
    if closing and _NO_CLOSING_DATE.fullmatch(closing):
        return ONGOING_RECRUITMENT

    return REGULAR
