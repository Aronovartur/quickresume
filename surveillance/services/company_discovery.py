"""
Turns raw Brave Search results (from the discover_companies sweep) into new
Company rows — filtering out obvious non-company pages (listicles, blog/news
posts) that slip past the query-level -site: exclusions, extracting a
plausible company name, and deduping against both the existing Company table
and companies already created earlier in the same sweep run.
"""

import re
from urllib.parse import urlparse

from ..models import Company
from .company_intake import normalize_company_name

NAME_MAX_LENGTH = 200

# Directory/aggregator/listicle domains — also used to build each sweep query's
# -site: exclusions (see discover_companies.py). Kept here, not there, since
# Brave's 400-char/50-word query cap means not every domain fits into every
# query, so this list also has to double as a result-level filter: a domain
# near the end of the list can still slip through a given query's exclusions
# and show up in real results.
EXCLUDED_DOMAINS = [
    'crunchbase.com', 'wellfound.com', 'tracxn.com', 'getlatka.com',
    'gregslist.com', 'builtintoronto.com', 'reddit.com', 'linkedin.com',
    'g2.com', 'capterra.com', 'clutch.co', 'goodfirms.co',
    'glassdoor.com', 'indeed.com', 'simplyhired.ca', 'ziprecruiter.com',
    'saastartups.org', 'startups-list.com', 'golden.com', 'tbdc.com',
    'beststartup.ca', 'aeroleads.com', 'owler.com', 'zoominfo.com',
    'pitchbook.com', 'saasworthy.com', 'getapp.com', 'softwareadvice.com',
    'trustradius.com', 'softwaredevelopmentontario.ca', 'local.saastock.com',
]

_TITLE_SEPARATOR_RE = re.compile(r'\s[|:]\s|\s+—\s+|\s+-\s+')
_GENERIC_TRAILING_RE = re.compile(
    r'\s*[-|:–—]?\s*(home\s*page|homepage|official\s+(site|website)|careers?(\s+page)?|jobs)\s*$',
    re.I,
)

# Conservative on purpose: false negatives (missing a real company) are
# cheaper than false positives (a listicle/article turned into a fake
# company). Word-boundaries keep compound words like "BestBuy" or
# "Guidewire" from false-triggering.
_LISTICLE_TITLE_PATTERNS = [
    re.compile(r'^\s*\d+\s'),
    re.compile(r'\btop\s+\d+\b', re.I),
    re.compile(r'\bbest\b.{0,25}\b(companies|company|software|platforms?|tools?|startups?|apps?)\b', re.I),
    re.compile(r'\balternatives?\b', re.I),
    re.compile(r'\bvs\.?\b', re.I),
    re.compile(r'\breviews?\b', re.I),
    re.compile(r'\bcomparison\b', re.I),
    re.compile(r'\bcompanies to (watch|know|follow)\b', re.I),
    re.compile(r'\blist of\b', re.I),
    re.compile(r'\bguide\b', re.I),
]

_LISTICLE_PATH_SEGMENTS = (
    '/blog/', '/news/', '/article/', '/articles/', '/press/', '/press-release',
    '/resources/', '/guide/', '/guides/', '/wiki/', '/category/', '/tag/',
)


def extract_domain(url):
    """Lowercased netloc of `url`, 'www.' and port stripped. '' if url is blank or unparseable."""
    if not url:
        return ''
    try:
        netloc = urlparse(url).netloc.lower()
    except ValueError:
        return ''
    netloc = netloc.split(':', 1)[0]
    if netloc.startswith('www.'):
        netloc = netloc[4:]
    return netloc


def _is_excluded_domain(domain):
    """True if `domain` is (or is a subdomain of) one of EXCLUDED_DOMAINS."""
    return any(domain == d or domain.endswith(f'.{d}') for d in EXCLUDED_DOMAINS)


def is_non_company_result(result):
    """
    True if this Brave result (dict with 'title'/'url') is almost certainly
    not a company's own homepage — a listicle, blog post, news article, or a
    directory/aggregator site — and should be skipped. Conservative: only
    rejects on a specific signal; defaults to False (keep it) when unsure.
    """
    title = result.get('title') or ''
    url = result.get('url') or ''

    if any(pattern.search(title) for pattern in _LISTICLE_TITLE_PATTERNS):
        return True

    if _is_excluded_domain(extract_domain(url)):
        return True

    path = urlparse(url).path.lower() if url else ''
    if any(segment in path for segment in _LISTICLE_PATH_SEGMENTS):
        return True

    return False


def _name_from_domain(domain):
    """'get-acmesoftware.io' -> 'Get Acmesoftware'. '' if domain is blank."""
    if not domain:
        return ''
    label = domain.rsplit('.', 1)[0] if '.' in domain else domain
    words = [w for w in re.split(r'[-.]+', label) if w]
    if not words:
        return ''
    return ' '.join(w.capitalize() for w in words)[:NAME_MAX_LENGTH]


def extract_company_name(title, url):
    """
    Best-effort brand name from a search result's title, falling back to a
    name derived from the URL's domain when the title doesn't yield a
    short, clean candidate. '' if neither source works.
    """
    title = (title or '').strip()
    segment = _TITLE_SEPARATOR_RE.split(title, maxsplit=1)[0] if title else ''
    segment = _GENERIC_TRAILING_RE.sub('', segment).strip()

    if segment and 2 <= len(segment) and len(segment.split()) <= 6:
        return segment[:NAME_MAX_LENGTH]

    return _name_from_domain(extract_domain(url))


def is_duplicate(name, domain, seen_names, seen_domains):
    """
    True if `name`'s normalized key is already in seen_names, or `domain`
    is non-empty and already in seen_domains. Either match is sufficient —
    catches the same company recurring under slightly different name
    formatting ("Acme Corp." vs "Acme, Inc."), or under a
    different/unextractable URL.
    """
    if normalize_company_name(name) in seen_names:
        return True
    if domain and domain in seen_domains:
        return True
    return False


def load_dedup_state():
    """
    One-time load of existing Company identity signals: (seen_names,
    seen_domains) — the set of every Company.name_key, and a set of
    normalized domains extracted from every non-blank website_url. Callers
    mutate both sets in place as new companies are created during a run.
    """
    seen_names = set(Company.objects.values_list('name_key', flat=True))
    seen_domains = {
        extract_domain(url)
        for url in Company.objects.exclude(website_url='').values_list('website_url', flat=True)
    }
    seen_domains.discard('')
    return seen_names, seen_domains


def discover_company_from_result(result, city, seen_names, seen_domains, dry_run=False):
    """
    Evaluate one Brave search result and, if it looks like a genuine new
    company, create a Company row (name, city, website_url only —
    enrichment_status stays at the model default 'pending').

    Returns (outcome, company, detail):
      outcome: 'created' | 'duplicate' | 'filtered'
      company: the new Company instance on 'created' with dry_run=False,
               None otherwise
      detail:  short human-readable string for logging/stdout

    dry_run=True still runs filtering, name extraction, and the dedup
    check, and still adds the candidate to seen_names/seen_domains (so
    within-run duplicate detection behaves identically to a live run) — it
    just skips the actual Company.objects.create() call.
    """
    if is_non_company_result(result):
        return 'filtered', None, f'non-company result: {result.get("title", "")!r}'

    url = result.get('url') or ''
    domain = extract_domain(url)
    name = extract_company_name(result.get('title', ''), url)

    if not name:
        return 'filtered', None, 'no usable name extracted'

    if is_duplicate(name, domain, seen_names, seen_domains):
        return 'duplicate', None, f'duplicate: {name}'

    seen_names.add(normalize_company_name(name))
    if domain:
        seen_domains.add(domain)

    if dry_run:
        return 'created', None, f'[dry-run] would create: {name} ({domain or "no domain"})'

    website_url = url if len(url) <= 200 else ''
    company = Company.objects.create(name=name, city=city, website_url=website_url)
    return 'created', company, f'created: {name} ({domain or "no domain"})'
