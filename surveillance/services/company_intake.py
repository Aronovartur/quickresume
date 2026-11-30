"""
The front door for getting a company into the Company table with a stable
identity — used by every path that can mint a Company row (a pushed/typed
job description, the bulk-add box, the CSV importer, the Brave sweep).

Two jobs:

1. Name normalization. "Acme Corp.", "Acme, Inc." and "ACME Corporation"
   are one company, but a plain iexact match treats them as three, and
   three rows means three paid Brave Answers lookups and three sets of
   duplicate jobs. normalize_company_name() collapses them onto one
   name_key, which Company.save() keeps in sync and every lookup here goes
   through.

2. Free ATS detection. A job description usually arrives with the URL it
   was captured from, and for the four ATS this project scrapes natively
   that URL already contains the board token — jobs.lever.co/acme/<uuid>
   names the Lever org outright. Seeding careers_url/ats_type/token from
   it promotes the company straight to `enriched`, skipping the Brave
   Answers call (and its per-company cost) entirely.

Non-native ATS get their ats_type recorded but not a careers_url: a
posting URL is not a board URL, and outside the native four there's no
single reliable rule for walking one back to the other (Workable and
SmartRecruiters are origin-plus-first-segment, iCIMS is not). Brave
enrichment resolves those properly in step 2 of the pipeline.
"""

import logging
import re
from urllib.parse import urlparse

from django.utils import timezone

from ..models import Company
from .ats_detect import (
    detect_ats_from_url, extract_ashby_org, extract_bamboohr_org, extract_greenhouse_token, extract_lever_org,
    extract_rippling_org, extract_smartrecruiters_org,
)
from .enrichment import transition_status
from .workday import parse_workday_company

logger = logging.getLogger('surveillance')

NAME_KEY_MAX_LENGTH = 200

# Legal-entity suffixes only. Deliberately excludes "Group", "Holdings",
# "Labs", "Studio" and friends — those are part of the brand often enough
# that stripping them would merge genuinely different companies, and a
# false merge is much harder to notice and undo than a false split.
_LEGAL_SUFFIXES = (
    'inc', 'incorporated', 'llc', 'llp', 'lp', 'ltd', 'limited', 'corp',
    'corporation', 'co', 'company', 'gmbh', 'ag', 'sa', 'sas', 'bv', 'nv',
    'plc', 'pty', 'pte', 'srl', 'spa', 'oy', 'ab', 'as', 'aps', 'kk',
)
_LEGAL_SUFFIX_RE = re.compile(
    r'[\s,]+(?:' + '|'.join(_LEGAL_SUFFIXES) + r')\.?$', re.I,
)
# Everything that isn't a letter, digit, space or internal hyphen — so
# "Acme (Canada)" and "Acme, Inc." reduce the same way punctuation-wise.
_PUNCTUATION_RE = re.compile(r'[^\w\s-]', re.UNICODE)
_WHITESPACE_RE = re.compile(r'\s+')

# ATS this project has a native scraper for. Each entry maps the ATS name to
# (token extractor, board-URL builder) — the token is what the sync command
# actually calls the ATS with, the board URL is what a human clicks.
_NATIVE_ATS = {
    'Greenhouse': (
        extract_greenhouse_token,
        lambda token: f'https://job-boards.greenhouse.io/{token}',
    ),
    'Lever': (
        extract_lever_org,
        lambda org: f'https://jobs.lever.co/{org}',
    ),
    'Ashby': (
        extract_ashby_org,
        lambda org: f'https://jobs.ashbyhq.com/{org}',
    ),
    'BambooHR': (
        extract_bamboohr_org,
        lambda org: f'https://{org}.bamboohr.com/careers',
    ),
    'SmartRecruiters': (
        extract_smartrecruiters_org,
        lambda org: f'https://jobs.smartrecruiters.com/{org}',
    ),
    'Rippling': (
        extract_rippling_org,
        lambda slug: f'https://ats.rippling.com/{slug}/jobs',
    ),
}


def normalize_company_name(name):
    """
    Collapse a company name to its identity key: lowercased, legal-entity
    suffix removed, punctuation stripped, whitespace squeezed.

        'Acme Corp.'      -> 'acme'
        'ACME, Inc.'      -> 'acme'
        'Acme Software'   -> 'acme software'

    Returns '' for a blank name. Falls back to the plain lowercased,
    punctuation-stripped form whenever suffix-stripping would leave
    nothing behind (a company literally named "Limited" keeps its name).
    """
    if not name:
        return ''

    working = _WHITESPACE_RE.sub(' ', str(name)).strip()
    if not working:
        return ''

    # Repeat so "Acme Holdings Co. Ltd." sheds both trailing entity words.
    stripped = working
    while True:
        shorter = _LEGAL_SUFFIX_RE.sub('', stripped).strip()
        if shorter == stripped:
            break
        stripped = shorter

    def _reduce(value):
        value = _PUNCTUATION_RE.sub(' ', value)
        return _WHITESPACE_RE.sub(' ', value).strip().lower()

    return (_reduce(stripped) or _reduce(working))[:NAME_KEY_MAX_LENGTH]


_DOMAIN_HINT_RE = re.compile(
    r'^(?:https?://)?(?:www\.)?'
    r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}'
    r'(?:[/?#].*)?$',
    re.I,
)


def extract_domain_hint(value):
    """
    If `value` is itself a bare domain, or a URL on one ("ada.cx",
    "https://ada.cx/careers"), return its lowercased host with any
    scheme/"www."/path stripped. Returns '' for anything else — an ordinary
    company name like "Acme Software" has no dot-plus-TLD shape.

    Used to ground a Brave Answers company lookup on a known domain instead
    of a free-text name search — see company_brave_lookup.py. A name search
    for "Ada" has no way to prefer the specific company at ada.cx over a
    more prominent, unrelated "Ada" elsewhere on the web; a domain hint does.
    """
    value = (value or '').strip()
    if not value or not _DOMAIN_HINT_RE.match(value):
        return ''
    netloc = urlparse(value if '://' in value else f'//{value}').netloc.lower()
    return netloc[4:] if netloc.startswith('www.') else netloc


def domain_matches_hint(url, hint_domain):
    """
    True if `url`'s host is exactly `hint_domain` or a subdomain of it
    (jobs.ada.cx matches ada.cx). Always True when `hint_domain` is '' —
    nothing to check a lookup against.
    """
    if not hint_domain:
        return True
    try:
        host = urlparse(url or '').netloc.lower()
    except ValueError:
        return False
    host = host[4:] if host.startswith('www.') else host
    return host == hint_domain or host.endswith(f'.{hint_domain}')


def get_or_create_company(name, defaults=None):
    """
    Look a company up by its normalized name_key, creating it if it's new.
    Returns (company, created).

    This is the only supported way to reach a Company by name — going
    through Company.objects.get_or_create(name__iexact=...) directly
    re-opens the "Acme Corp." / "Acme, Inc." duplicate hole this module
    exists to close.
    """
    name = (name or '').strip()
    if not name:
        raise ValueError('Company name is required')

    key = normalize_company_name(name)
    company = Company.objects.filter(name_key=key).order_by('pk').first()
    if company is not None:
        return company, False

    return Company.objects.create(name=name, **(defaults or {})), True


def usable_url(url, field_name='careers_url'):
    """
    Return `url` if it's something we can actually store and fetch —
    an http(s) URL that fits the model field — and '' otherwise.

    Two failure modes this closes, both from LLM-supplied values: a model
    that answers "N/A" or "not found" instead of the empty string it was
    asked for (which would enrich a company onto an unfetchable page), and
    a genuinely long URL that overflows URLField's 200 characters and
    raises a database error mid-batch, taking every remaining company in
    the run down with it.
    """
    url = (url or '').strip()
    if not url:
        return ''
    try:
        parsed = urlparse(url)
    except ValueError:
        return ''
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return ''
    max_length = Company._meta.get_field(field_name).max_length
    return url if len(url) <= max_length else ''


def default_scrape_instructions(ats_type=''):
    """
    Starter instructions for the AI custom scraper, so a company whose ATS
    has no native adapter still gets scraped instead of stalling. Phrased
    as guidance rather than selectors — the model reads the page text.
    A human can always replace this from the company edit form.
    """
    if ats_type:
        return (
            f'This is a {ats_type} careers board. Extract every open role listed on the '
            'page: its title, its direct posting link, and its location as shown. Skip '
            'navigation, filters, benefits copy, and "no results" placeholders — return '
            'an empty list if the page shows no open roles.'
        )
    return (
        'Extract every open role listed on this careers page: its title, its direct '
        'posting link, and its location as shown. Skip navigation, filters, benefits '
        'copy, and "no results" placeholders — return an empty list if the page shows '
        'no open roles.'
    )


def resolve_native_ats(url, ats_type=''):
    """
    Pull the native-ATS scraping identity out of a Greenhouse/Lever/Ashby/
    Workday URL — a board URL or a single posting URL, both carry it.

    Returns (ats_type, token, board_url), all '' when `url` isn't one of
    the four ATS with a native scraper. `ats_type`, if given, is only a
    hint; the URL's own domain always wins, same rule as
    company_brave_lookup applies to Brave's self-reported answer.
    """
    detected = detect_ats_from_url(url) or ats_type
    if not detected:
        return '', '', ''

    if detected in _NATIVE_ATS:
        extract, build_board_url = _NATIVE_ATS[detected]
        token = extract(url)
        return (detected, token, build_board_url(token)) if token else (detected, '', '')

    if detected == 'Workday':
        config = parse_workday_company(url)
        if not config:
            return detected, '', ''
        return detected, config['cxs_url'], config['company_base_url']

    return detected, '', ''


def apply_ats_url(company, url):
    """
    Seed a company's ATS fields from a careers-board or job-posting URL and
    promote it to `enriched` when that URL yields a token one of the native
    scrapers can use. Returns True if the company was promoted.

    Only ever fills gaps and upgrades: an existing careers_url, ats_type or
    greenhouse_token set by a human (or by a previous, better source) is
    left alone, and an already-enriched or locked company is never disturbed.
    """
    if not url or company.enrichment_status == Company.STATUS_ENRICHED or company.is_locked:
        return False

    ats_type, token, board_url = resolve_native_ats(url)
    if not ats_type:
        return False

    # A URL on a different ATS than the company is already marked as — a
    # stray aggregator link, or an acquired brand's old board. Touch
    # nothing: writing its board URL onto a company marked for another ATS
    # would leave careers_url and ats_type contradicting each other, and
    # send the wrong sync command after it.
    if company.ats_type and company.ats_type != ats_type:
        return False

    fields = []
    if not company.ats_type:
        company.ats_type = ats_type
        fields.append('ats_type')
    board_url = usable_url(board_url)
    if board_url and not company.careers_url:
        company.careers_url = board_url
        fields.append('careers_url')

    if not token:
        if fields:
            company.save(update_fields=fields)
        return False

    if ats_type == 'Greenhouse' and not company.greenhouse_token:
        company.greenhouse_token = token
        fields.append('greenhouse_token')

    company.enrichment_attempts = 0
    company.consecutive_zero_scrapes = 0
    company.last_enriched_at = timezone.now()
    fields += ['enrichment_attempts', 'consecutive_zero_scrapes', 'last_enriched_at']

    transition_status(
        company, Company.STATUS_ENRICHED,
        reason=f'{ats_type} token "{token}" read directly from {url}',
        extra_fields=fields,
    )
    return True


def apply_careers_url(company, keep_ats=False):
    """
    Re-derive a company's scraping setup after its careers_url was changed
    by a human, and mark it `enriched` so the scrape can run. The caller has
    already saved the new URL; this saves everything else it touches.

    The ATS follows the new URL (a stale 'Lever' on a BambooHR link would
    send the wrong sync command after it) unless `keep_ats` says the human
    set ats_type explicitly alongside it. A URL with a native token goes to
    that ATS's scraper; anything else gets starter instructions for the
    custom AI scraper, unless a human already wrote some.
    """
    fields = ['enrichment_attempts', 'consecutive_zero_scrapes', 'last_enriched_at']
    if not keep_ats:
        company.ats_type = detect_ats_from_url(company.careers_url)
        fields.append('ats_type')

    ats_type, token, _board = resolve_native_ats(company.careers_url, company.ats_type)
    if token and ats_type == 'Greenhouse':
        company.greenhouse_token = token
        fields.append('greenhouse_token')

    if token:
        reason = f'Careers URL changed — {ats_type} token "{token}" read from it'
    else:
        if not company.scrape_instructions:
            company.scrape_instructions = default_scrape_instructions(company.ats_type)
            fields.append('scrape_instructions')
        reason = 'Careers URL changed — scraping it with the custom AI scraper'

    company.enrichment_attempts = 0
    company.consecutive_zero_scrapes = 0
    company.last_enriched_at = timezone.now()
    transition_status(company, Company.STATUS_ENRICHED, reason=reason, extra_fields=fields)
    return bool(token)


def record_company_from_job_description(name, job_url='', city=''):
    """
    The step-1 entry point: a job description named `name` was saved, so
    make sure that company is on the watch list. Creates it if new (as
    `pending`, ready for Brave enrichment), and — whether new or not —
    takes the free ATS identity out of `job_url` when there is one.

    Returns (company, created), or (None, False) for a blank name.
    Deliberately total: this runs inside the JD-save request path, so it
    never raises on bad input and never blocks saving the JD itself.
    """
    name = (name or '').strip()
    if not name:
        return None, False

    company, created = get_or_create_company(name, defaults={'city': city} if city else None)
    if created:
        logger.info('Company %s (%s): created from job description', company.id, company.name)

    apply_ats_url(company, job_url)
    return company, created
