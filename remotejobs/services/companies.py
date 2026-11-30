"""
Feeding surveillance.Company from Remotive postings.

Every company that appears on Remotive is a company that hires remotely right now, which
is exactly what the Companies list is for. Two stages, kept apart because one is free and
the other is not:

1. `sync_companies` (free, no network): add any company not already tracked (matched by the
   same normalised name_key every other intake path uses, so "Acme, Inc." never becomes a
   second row), then read the ATS straight out of the links inside its postings. Remote job
   ads very often carry an "apply" link to the employer's own board (jobs.ashbyhq.com/acme/...,
   boards.greenhouse.io/acme/...), which is the same free identity the job-description intake
   path already takes from a posting URL (company_intake.apply_ats_url): a native-ATS link
   promotes the company straight to `enriched`, with no lookup spent.

2. `enrich_companies` (paid, the account's own Brave key): the existing Brave Answers lookup
   for website, careers page, ATS and description, run only on companies that Remotive turned
   up and that are still pending/flagged. Never runs on its own: see pipeline.py.

Nothing here edits a locked company or one that is already enriched, and nothing is sent back
to Remotive or on to any other site.
"""
import logging
from dataclasses import dataclass, field

from lxml import html as lxml_html

from surveillance.models import Company
from surveillance.services.ats_detect import detect_ats_from_url
from surveillance.services.company_intake import (
    apply_ats_url, get_or_create_company, normalize_company_name,
)

from ..models import RemoteJobPosting

logger = logging.getLogger('remotejobs')

NAME_MAX_LENGTH = Company._meta.get_field('name').max_length

# Remotive lets employers post without naming themselves, or under a placeholder. A row for
# "Confidential" would only collect unrelated postings and cost a lookup for nothing.
_PLACEHOLDER_NAMES = {
    'confidential', 'confidential company', 'stealth', 'stealth startup', 'stealth company',
    'anonymous', 'undisclosed', 'unknown', 'n/a', 'na', 'none', 'tbd', 'remote', 'company',
}


@dataclass
class CompanySyncStats:
    seen: int = 0
    created: int = 0
    existing: int = 0
    skipped: int = 0
    ats_found: int = 0
    created_names: list = field(default_factory=list)

    def summary(self):
        return (
            f'remotive companies: {self.seen} seen, {self.created} new, {self.existing} already tracked, '
            f'{self.skipped} skipped, {self.ats_found} promoted from posting links'
        )


def clean_company_name(raw):
    """The name to track, or '' when Remotive's value is blank, a placeholder, or unusable."""
    name = ' '.join(str(raw or '').split())
    if not name or normalize_company_name(name) in _PLACEHOLDER_NAMES or name.lower() in _PLACEHOLDER_NAMES:
        return ''
    return name[:NAME_MAX_LENGTH]


def extract_links(markup):
    """Every http(s) href in a posting's HTML description, in document order, de-duplicated."""
    if not markup or not markup.strip():
        return []
    try:
        root = lxml_html.fragment_fromstring(markup, create_parent='div')
    except Exception:
        return []
    seen, links = set(), []
    for href in root.xpath('.//a/@href'):
        href = href.strip()
        if href.lower().startswith(('http://', 'https://')) and href not in seen:
            seen.add(href)
            links.append(href)
    return links


def ats_links(markup):
    """Only the links that point at a recognised ATS, which are the only ones worth reading."""
    return [url for url in extract_links(markup) if detect_ats_from_url(url)]


def sync_companies(postings=None):
    """Create missing Company rows for the postings' companies and read ATS identity from their links.

    `postings` defaults to every open posting. Returns CompanySyncStats.
    """
    if postings is None:
        postings = RemoteJobPosting.objects.filter(is_active=True)

    # One pass groups postings by company key, so a company with 40 postings is looked up once.
    grouped = {}
    for posting in postings.only('company_name', 'description_html', 'published_at', 'id').order_by('-published_at', '-id'):
        name = clean_company_name(posting.company_name)
        if not name:
            grouped.setdefault(None, []).append(posting)
            continue
        entry = grouped.setdefault(normalize_company_name(name), {'name': name, 'postings': []})
        entry['postings'].append(posting)

    stats = CompanySyncStats()
    stats.skipped = len(grouped.pop(None, []))

    for entry in grouped.values():
        stats.seen += 1
        try:
            company, created = get_or_create_company(entry['name'])
        except Exception:
            stats.skipped += 1
            logger.exception('remote companies: could not record %r', entry['name'])
            continue
        if created:
            stats.created += 1
            stats.created_names.append(company.name)
            logger.info('Company %s (%s): created from Remotive', company.id, company.name)
        else:
            stats.existing += 1

        # Already enriched or locked companies are left exactly as they are (apply_ats_url
        # refuses them too; checking here just avoids parsing HTML for nothing).
        if company.is_locked or company.enrichment_status == Company.STATUS_ENRICHED:
            continue
        for posting in entry['postings']:
            if any(apply_ats_url(company, url) for url in ats_links(posting.description_html)):
                stats.ats_found += 1
                break
    return stats


def remote_company_keys():
    """name_keys of every company with an open Remotive posting."""
    names = RemoteJobPosting.objects.filter(is_active=True).values_list('company_name', flat=True).distinct()
    return {normalize_company_name(n) for n in (clean_company_name(n) for n in names) if n}


def enrichment_candidates(limit=None):
    """Remotive companies still waiting for the paid lookup: pending/flagged and not locked."""
    keys = remote_company_keys()
    queryset = Company.objects.filter(
        name_key__in=keys, enrichment_status__in=[Company.STATUS_PENDING, Company.STATUS_FLAGGED], is_locked=False,
    ).order_by('enrichment_attempts', 'created_at', 'pk')
    return queryset[:limit] if limit else queryset
