"""Scraper for GC Jobs (Government of Canada / PSRS).

Protocol, as verified against the live site:

  1. GET  /psrs-srfp/applicant/page2440
         Establishes the server-side session and sets JSESSIONID. The HTML
         that comes back is only the page shell — the results list is not in it.
  2. GET  /psrs-srfp/applicant/page2440?isSecondPartOfPage=1&isInitialNetworkCheck=1
         The request the page's own jobSearch.js makes to fill #bodyPart. The
         isInitialNetworkCheck flag is what promotes the session from
         provisional to established; without it every later fragment request
         comes back as the "Lost Connection" stub, which is what makes this
         look like it needs a JS engine when it doesn't.
  3. GET  ...?isSecondPartOfPage=1&requestedPage=N&fromPage=N-1&tab=1&log=false
         Pagination. requestedPage has to be on the fragment request itself —
         navigating the shell to page N and then asking for the fragment
         without it just returns page 1 again.
  4. GET  /psrs-srfp/applicant/page1800?poster={id}
         The detail page, in the same session. No login needed.

An anonymous session only ever sees tab=1, "Jobs open to the public", so the
external-only filter QuickResume needs is implicit: internal postings are not
in the anonymous result set at all.
"""
import logging
import re
from urllib.parse import urljoin, urlparse

import lxml.html

from .http import BotChallengeBlocked, SiteUnavailable, build_session, fetch, polite_sleep
from .listing_type import classify_listing_type
from .parsing import (
    block_text, clean_block, clean_text, deadline_fields,
    parse_salary, split_location, truncate,
)

logger = logging.getLogger('govjobs')

BASE = 'https://emploisfp-psjobs.cfp-psc.gc.ca/psrs-srfp/applicant'
SEARCH_URL = f'{BASE}/page2440'
DETAIL_URL = f'{BASE}/page1800'

PUBLIC_TAB = 1  # "Jobs open to the public"
# The Federal Student Work Experience Program advertises in the same result set
# but links to the student recruitment site instead of a page1800 detail page.
# Its poster ids come from a different, much shorter sequence, so they are
# namespaced: poster=1 there is not poster=1 on the job site.
STUDENT_PROGRAM_PREFIX = 'fswep-'
MAX_PAGES = 200  # a sanity bound; the site runs ~20 pages of 20

_SESSION_LOST = re.compile(r'Lost Connection|Connexion interrompue', re.I)
# Everything on the hand-off page that is GC's own navigation and footer. What
# is left is the employer's link.
_GC_OWN_HOSTS = ('canada.ca', 'cfp-psc.gc.ca')

_EXTERNAL_POSTING = re.compile(
    r'You will leave the GC Jobs Web site|Vous quitterez le site Web des Emplois', re.I,
)
_MAINTENANCE = re.compile(
    r'(site|service|system)\s+(is\s+)?(currently\s+)?(unavailable|down for maintenance)', re.I,
)


class GCJobsError(Exception):
    """The site responded, but not with something we can read as results."""


class ExternallyHostedPosting(Exception):
    """The detail page is the "you will leave the GC Jobs Web site" interstitial.

    Separate employers in the wider public service (Bank of Canada, the museums,
    the National Arts Centre) advertise through GC Jobs but host the posting on
    their own site, and page1800 serves a hand-off notice instead of the job.
    The notice carries no posting content, so the listing row is the best
    record available — and it is a good one, since it already has title,
    organisation, location, language, salary and closing date. Raising here
    keeps the notice's own heading from being written as the job title, which
    is what made these rows come back as "You will leave the GC Jobs Web site".

    It does carry an outbound link, despite an earlier note in this file
    claiming otherwise: an anchor whose text is the employer's own job title
    and whose href is the real posting. Both ride along on the exception so
    the caller can store them. One posting in seven has the title as bare text
    with no anchor — GC's own page is broken for those — so both are optional.
    """

    def __init__(self, poster_id, url='', title=''):
        super().__init__(poster_id)
        self.poster_id = poster_id
        self.url = url
        self.title = title


def _strip(doc, xpath='//script|//style|//noscript'):
    for node in doc.xpath(xpath):
        node.getparent().remove(node)
    return doc


def _text(node):
    return clean_text(node.text_content()) if node is not None else ''


def _nonempty_lines(block):
    return [line.strip() for line in block.splitlines() if line.strip()]


def _cell_lines(cell):
    """Read a listing cell as one line per visual line.

    The fields in a cell are separated by <br>, and text_content() drops those
    entirely — it only works on this page because the server happens to emit
    newlines in the markup as well. Turning each <br> into a newline first makes
    the split intentional rather than a lucky side effect of the formatting.
    """
    for br in cell.xpath('.//br'):
        br.tail = '\n' + (br.tail or '')
    return _nonempty_lines(clean_block(cell.text_content()))


# A location line either names a province in parentheses or is the literal
# "Various Locations". Matching on that is what lets the organisation name wrap
# across lines — "Office of the Auditor General of Canada" / "- Audit Services"
# — without the wrapped half being mistaken for the location.
# A location line is normally "City (Province)", but the board also uses two
# bare country-wide values. Without them the location is glued onto the end
# of the organisation name.
_LOOKS_LIKE_PLACE = re.compile(
    r'\([^)]+\)\s*$|^various locations$|^across canada$', re.I,
)


def _split_org_and_location(lines):
    """Split a listing cell's lines into (organisation, location).

    Some rows carry an advisory note after the organisation ("*Applicants are
    encouraged to apply ONLY if..."), which belongs to neither field.
    """
    for index in range(len(lines) - 1, -1, -1):
        if _LOOKS_LIKE_PLACE.search(lines[index]):
            org_lines = [l for l in lines[:index] if not l.startswith('*')]
            return ' '.join(org_lines).strip(), lines[index]
    org_lines = [l for l in lines if not l.startswith('*')]
    return ' '.join(org_lines).strip(), ''


def _handoff_target(doc):
    """(url, title) of the employer's posting, from the hand-off notice.

    The notice reads "Select the link below to be transferred", and that link's
    text is the employer's own job title. Everything else on the page is GC's
    navigation and footer, all of it on canada.ca or the PSC's own domain, so
    the first anchor to anywhere else is the destination.
    """
    for anchor in doc.xpath('//a[@href]'):
        href = (anchor.get('href') or '').strip()
        if not href.lower().startswith('http'):
            continue
        host = (urlparse(href).hostname or '').lower()
        if any(host == known or host.endswith('.' + known) for known in _GC_OWN_HOSTS):
            continue
        return href, _text(anchor)
    return '', ''


def _split_department(org):
    """Separate organisation from the branch inside it, on the first dash."""
    dept, _, division = org.partition(' - ')
    return clean_text(dept), clean_text(division)


class GCJobsClient:
    """Holds the PSRS session and knows the handshake it needs."""

    def __init__(self, session=None):
        self.session = session or build_session()
        self._established = False
        # The board's own count of public postings, read during the handshake.
        # The expiry sweep needs it: it is the only way to tell a complete walk
        # from one that quietly stopped short.
        self.public_count = None

    def establish(self):
        """Run the two-step handshake and return the first results fragment."""
        fetch(self.session, SEARCH_URL)
        polite_sleep()
        response = fetch(
            self.session, SEARCH_URL,
            params={'isSecondPartOfPage': 1, 'isInitialNetworkCheck': 1},
            referer=SEARCH_URL,
        )
        if _MAINTENANCE.search(response.text[:6000]):
            raise SiteUnavailable('GC Jobs is in a maintenance window')
        if _SESSION_LOST.search(response.text):
            raise GCJobsError('handshake did not establish a session (got the Lost Connection stub)')
        self._established = True
        return response.text

    def fragment(self, page, allow_reestablish=True):
        """Fetch the results fragment for a 1-based page number.

        A session that has gone stale is re-established once. `allow_reestablish`
        makes that a single retry rather than a recursion: if the fresh session
        also comes back stale, something is wrong that repeating will not fix.
        """
        if not self._established:
            self.establish()
            polite_sleep()

        params = {'isSecondPartOfPage': 1, 'tab': PUBLIC_TAB, 'log': 'false'}
        if page > 1:
            params['requestedPage'] = page
            params['fromPage'] = page - 1
        response = fetch(self.session, SEARCH_URL, params=params, referer=SEARCH_URL)

        if _SESSION_LOST.search(response.text):
            # Sessions expire after 60 minutes of inactivity, which a long run
            # can cross.
            if not allow_reestablish:
                raise GCJobsError(f'session still lost after re-establishing (page {page})')
            logger.info('gc_jobs: session expired at page %d, re-establishing', page)
            self._established = False
            polite_sleep()
            return self.fragment(page, allow_reestablish=False)
        return response.text

    def detail(self, poster_id, allow_reestablish=True):
        response = fetch(
            self.session, DETAIL_URL, params={'poster': poster_id}, referer=SEARCH_URL,
        )
        if _SESSION_LOST.search(response.text):
            if not allow_reestablish:
                raise GCJobsError(f'session still lost after re-establishing (poster {poster_id})')
            logger.info('gc_jobs: session expired fetching poster %s, re-establishing', poster_id)
            self._established = False
            self.establish()
            polite_sleep()
            return self.detail(poster_id, allow_reestablish=False)
        return response.text


def parse_total_pages(fragment_html):
    pages = [int(n) for n in re.findall(r'requestedPage=(\d+)', fragment_html)]
    return min(max(pages), MAX_PAGES) if pages else 1


def parse_public_count(fragment_html):
    match = re.search(r'Jobs open to the public\s*\((\d+)\)', fragment_html)
    return int(match.group(1)) if match else None


def parse_listing(fragment_html):
    """Pull the summary rows out of a results fragment.

    The summary already carries organisation, location, language and salary, so
    a row that fails its detail fetch is still worth inserting.
    """
    doc = _strip(lxml.html.fromstring(fragment_html))
    rows = []
    for item in doc.xpath('//li[contains(@class,"searchResult")]'):
        identity = _identify(item)
        if identity is None:
            continue
        link, external_id, source_url, has_detail = identity

        cells = [_cell_lines(c) for c in item.xpath('.//div[contains(@class,"tableCell")]')]
        left = cells[0] if cells else []
        right = cells[1] if len(cells) > 1 else []

        closing = next((l for l in left if l.lower().startswith('closing date')), '')
        rest = [l for l in left if not l.lower().startswith('closing date')]
        org, location = _split_org_and_location(rest)
        department, division = _split_department(org)

        rows.append({
            'external_id': external_id,
            'title': _text(link),
            'source_url': source_url,
            **deadline_fields(closing),
            # The board's own words, kept because "no closing date" and "a date
            # we could not parse" mean opposite things and only the raw string
            # tells them apart.
            'closing_raw': closing,
            'has_detail': has_detail,
            'department_or_ministry': department,
            'division': division,
            'location_raw': location,
            'language_requirement': right[0] if right else '',
            'salary_raw': right[1] if len(right) > 1 else '',
        })
    return rows


def _identify(item):
    """(link, external_id, source_url, has_detail) for one result row, or None.

    Most rows link to a page1800 detail page. Student-programme rows link to
    the student recruitment site instead, and requiring a page1800 link dropped
    them silently — four real postings, with nothing in the run summary to say
    a row had been seen and discarded. The tab header is a `searchResult` too,
    and is what returning None is actually for.
    """
    link = item.xpath('.//a[contains(@href,"page1800")]')
    if link:
        match = re.search(r'poster=(\d+)', link[0].get('href', ''))
        if match:
            return link[0], match.group(1), f'{DETAIL_URL}?poster={match.group(1)}', True

    link = item.xpath('.//a[contains(@href,"/srs-sre/")]')
    if link:
        href = link[0].get('href', '')
        match = re.search(r'poster=(\d+)', href)
        if match:
            return (link[0], f'{STUDENT_PROGRAM_PREFIX}{match.group(1)}',
                    urljoin(BASE, href), False)

    return None


# Detail-page labels we lift into typed columns. Everything else on the page
# still reaches QuickResume through `description`.
_FIELD_ALIASES = {
    'location': 'location_raw',
    'salary': 'salary_raw',
    'level': 'category',
    'classification': 'category',
    'reference number': 'reference_number',
    'selection process number': 'selection_process_number',
    'tenure': 'job_term',
    'employment tenure': 'job_term',
    'type of employment': 'job_term',
    'who can apply': 'who_can_apply',
}

# The posting body is a run of <div id="..."><h2>..</h2>..</div> sections.
# Keyed by id, not by heading text: the headings are prose that varies with the
# posting ("You need (essential for the job)"), while the ids are stable. The
# names on the right are the canonical federal ones, which is also what the JD
# matcher's section rules already recognise.
#
# The qualifications half of the page — youNeed, langReq, mayNeedAsset,
# conditionEmp, operationalReq — has no <b> labels inside it, so the old
# label-driven parse skipped every one of them. That was most of a posting's
# actual requirements, on a page already being fetched.
_SECTIONS = (
    ('aboutPosition', 'About the position'),
    ('youNeed', 'Essential qualifications'),
    ('langReq', 'Language requirements'),
    ('mayNeedAsset', 'Asset qualifications'),
    ('conditionEmp', 'Conditions of employment'),
    ('operationalReq', 'Operational requirements'),
    ('howToApply', 'How to apply'),
    ('hiringOrgContact', 'Hiring organization contact'),
)

# Present on every posting and identical on every posting: employment-equity
# policy and the accommodation statement. Not stored — they describe the
# employer, not the job.
_SKIPPED_SECTIONS = ('ourCommitment', 'diversity')

def parse_detail(html, poster_id):
    """Parse a page1800 detail page into the GovJobPosting field shape."""
    doc = _strip(lxml.html.fromstring(html))
    if _EXTERNAL_POSTING.search(html):
        raise ExternallyHostedPosting(poster_id, *_handoff_target(doc))

    data = {'external_id': str(poster_id), 'source_url': f'{DETAIL_URL}?poster={poster_id}'}

    heading = doc.xpath('//h1')
    if heading:
        data['title'] = _text(heading[0])

    org = doc.xpath('//h2[contains(@class,"pst-h2")]')
    if org:
        data['department_or_ministry'], data['division'] = _split_department(_text(org[0]))

    closing = doc.xpath('//h3[contains(@class,"pst-h3")]')
    if closing:
        data['closing_raw'] = _text(closing[0])
        data.update(deadline_fields(data['closing_raw']))

    sections = {}
    for block in doc.xpath('//div[contains(@class,"bottomSpace")]'):
        labels = block.xpath('./b | ./*/b')
        if not labels:
            continue
        label = _text(labels[0]).rstrip(':').lower()
        if not label:
            continue
        body = block.text_content()
        # Drop the label itself off the front of the block's text.
        body = re.sub(r'^\s*' + re.escape(_text(labels[0])) + r'\s*', '', clean_block(body))
        sections[label] = clean_block(body)

    for label, value in sections.items():
        target = _FIELD_ALIASES.get(label)
        if target:
            data[target] = clean_text(value)

    description = []
    for section_id, heading in _SECTIONS:
        container = doc.xpath(f'//div[@id="{section_id}"]')
        if not container:
            continue
        body = _section_body(container[0])
        if body:
            description.append(f'{heading}\n{body}')

    if data.get('who_can_apply'):
        description.insert(0, f'Who can apply\n{data["who_can_apply"]}')
    data['description'] = '\n\n'.join(description)
    data['_sections'] = sections
    return data


def _section_body(container):
    """One section's text, minus its own <h2> — the caller supplies a canonical
    heading in its place."""
    return block_text(container, skip_tags=('h2',))


def to_posting_fields(listing_row, detail=None):
    """Merge a listing row with its detail page into model kwargs.

    The detail page wins wherever both have a value — it is the authoritative
    copy — but the listing fills the gaps if a detail fetch failed.
    """
    merged = dict(listing_row)
    if detail:
        for key, value in detail.items():
            if key.startswith('_'):
                continue
            if value not in (None, ''):
                merged[key] = value

    if detail and 'deadline_metadata' in detail:
        merged['apply_by'] = detail['apply_by']

    city, region = split_location(merged.get('location_raw', ''))
    salary_min, salary_max = parse_salary(merged.get('salary_raw', ''))

    fields = {
        'external_id': str(merged['external_id']),
        'title': truncate(merged.get('title', ''), 500),
        'department_or_ministry': truncate(merged.get('department_or_ministry', ''), 255),
        'division': truncate(merged.get('division', ''), 255),
        'city': truncate(city, 255),
        'region': truncate(region, 255),
        'job_term': truncate(merged.get('job_term', ''), 255),
        'salary_raw': truncate(merged.get('salary_raw', ''), 255),
        'salary_min': salary_min,
        'salary_max': salary_max,
        'category': truncate(merged.get('category', ''), 255),
        'language_requirement': truncate(merged.get('language_requirement', ''), 100),
        'apply_by': merged.get('apply_by'),
        'deadline_metadata': merged.get('deadline_metadata', {}),
        'posted_on': merged.get('posted_on'),
        'status': truncate(merged.get('status', ''), 100),
        'description': merged.get('description', '') or '',
        'source_url': merged.get('source_url', ''),
    }
    fields['listing_type'] = classify_listing_type(
        fields['title'], fields['description'], merged.get('closing_raw', ''),
    )

    # GC Jobs has no equivalent of Ontario's posting status, so `status` stays
    # blank rather than being repurposed. The reference and selection process
    # numbers are what applicants actually quote, so they lead the description.
    identifiers = [
        f'{label}: {merged[key]}'
        for key, label in (
            ('reference_number', 'Reference number'),
            ('selection_process_number', 'Selection process number'),
        )
        if merged.get(key)
    ]
    if identifiers:
        fields['description'] = '\n'.join(identifiers) + '\n\n' + fields['description']
    return fields


def iter_listings(client, max_pages=None):
    """Yield listing rows across every results page, one page at a time."""
    fragment = client.establish()
    total_pages = parse_total_pages(fragment)
    count = parse_public_count(fragment)
    client.public_count = count
    if max_pages:
        total_pages = min(total_pages, max_pages)
    logger.info('gc_jobs: %s public postings across %d page(s)', count if count is not None else '?', total_pages)

    seen = set()
    for row in parse_listing(fragment):
        if row['external_id'] not in seen:
            seen.add(row['external_id'])
            yield row

    for page in range(2, total_pages + 1):
        polite_sleep()
        try:
            fragment = client.fragment(page)
        except (SiteUnavailable, BotChallengeBlocked):
            raise
        except Exception as exc:
            logger.error('gc_jobs: page %d failed (%s), continuing', page, exc)
            continue
        for row in parse_listing(fragment):
            if row['external_id'] not in seen:
                seen.add(row['external_id'])
                yield row
