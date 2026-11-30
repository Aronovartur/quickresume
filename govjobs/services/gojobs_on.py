"""Scraper for the Ontario Public Service job board (gojobs.gov.on.ca).

Two constraints shape this module, and both differ from what the build spec
assumed. They are worth stating plainly because they change what the command
can do:

robots.txt disallows BOTH discovery paths, not just one:

    User-Agent: *
    Disallow: /alljobs.aspx
    Disallow: /ReadPDF.aspx

So the ALLJobs.aspx -> ReadPDF.aspx daily-PDF route is off the table entirely,
not merely the PDF half of it. What remains permitted is Preview.aspx, which
robots.txt does not disallow — hence discovery here is the sequential-Job-ID
walk, used as the primary strategy rather than as a fallback.

The site sits behind Radware Bot Manager. Requests from non-browser clients are
302'd to validate.perfdrive.com, and the site will serve an outright CAPTCHA
page once a client is flagged. This module does not attempt to satisfy, solve,
or evade that challenge; `fetch` raises BotChallengeBlocked and the run stops
with an explanation. Obtaining access is a conversation to have with the OPS
(an allowlisted source address or a data-sharing arrangement), not something to
engineer around.

Because that challenge stands between us and a live posting, the field mapping
below is written against the board's documented label set and is exercised by
fixture tests — it has NOT been checked against a live Preview.aspx response.
Re-verify `_FIELD_ALIASES` against a real page the first time the scraper is
run with working access.
"""
import logging
import re

import lxml.html

from .http import build_session, fetch, polite_sleep
from .parsing import (
    clean_block, clean_text, parse_date_only, deadline_fields,
    parse_salary, split_location, truncate,
)

logger = logging.getLogger('govjobs')

BASE = 'https://www.gojobs.gov.on.ca'
PREVIEW_URL = f'{BASE}/Preview.aspx'

# Preview.aspx serves this for IDs that are unpublished, expired, or simply
# don't exist. It is a normal outcome of walking IDs, not an error.
_NOT_CURRENT = re.compile(r"this job is not current|no longer available|n'est plus", re.I)

_FIELD_ALIASES = {
    'job id': 'external_id',
    'organization': 'department_or_ministry',
    'ministry': 'department_or_ministry',
    'division': 'division',
    'city': 'city',
    'location': 'location_raw',
    'region': 'region',
    'job term': 'job_term',
    'position term': 'job_term',
    'salary': 'salary_raw',
    'salary range': 'salary_raw',
    'job code': 'category',
    'category': 'category',
    'job category': 'category',
    'language of position': 'language_requirement',
    'language': 'language_requirement',
    'closing date': 'apply_by_raw',
    'closing': 'apply_by_raw',
    'posted on': 'posted_on_raw',
    'posted': 'posted_on_raw',
    'job status': 'status',
    'status': 'status',
    'position status': 'status',
}


class JobNotCurrent(Exception):
    """Preview.aspx has no live posting at this Job ID."""


def _strip(doc):
    for node in doc.xpath('//script|//style|//noscript'):
        node.getparent().remove(node)
    return doc


def fetch_preview(session, job_id):
    """Fetch one Preview.aspx page. Raises BotChallengeBlocked if challenged."""
    response = fetch(session, PREVIEW_URL, params={'JobID': job_id}, referer=BASE)
    return response.text


def parse_preview(html, job_id):
    """Parse a Preview.aspx page into the GovJobPosting field shape.

    Label-driven rather than position-driven: the board renders its metadata as
    label/value pairs, and matching on the label text survives the column and
    ordering changes that a fixed-index parser would break on.
    """
    if _NOT_CURRENT.search(html):
        raise JobNotCurrent(job_id)

    doc = _strip(lxml.html.fromstring(html))
    data = {'external_id': str(job_id), 'source_url': f'{PREVIEW_URL}?JobID={job_id}'}

    heading = doc.xpath('//h1') or doc.xpath('//h2')
    if heading:
        data['title'] = clean_text(heading[0].text_content())

    for label_node in doc.xpath('//dt | //th | //*[self::strong or self::b or self::label]'):
        label = clean_text(label_node.text_content()).rstrip(':').lower()
        target = _FIELD_ALIASES.get(label)
        if not target:
            continue
        value = _sibling_value(label_node)
        if value and not data.get(target):
            data[target] = value

    body = doc.xpath('//div[contains(@class,"job-description")]') or doc.xpath('//main') or doc.xpath('//body')
    if body:
        data['description'] = clean_block(body[0].text_content())

    return data


def _sibling_value(label_node):
    """Read the value that belongs to a label node.

    The board mixes <dt>/<dd>, table header/cell, and "<strong>Label:</strong>
    value" inline forms, so all three are handled.
    """
    tag = label_node.tag.lower()
    if tag == 'dt':
        following = label_node.getnext()
        if following is not None and following.tag.lower() == 'dd':
            return clean_text(following.text_content())
    if tag == 'th':
        following = label_node.getnext()
        if following is not None and following.tag.lower() == 'td':
            return clean_text(following.text_content())
        row = label_node.getparent()
        if row is not None:
            nxt = row.getnext()
            if nxt is not None:
                cells = nxt.xpath('./td')
                if cells:
                    return clean_text(cells[0].text_content())

    # Inline form: text following the label inside the same parent.
    tail = clean_text(label_node.tail or '')
    if tail:
        return tail
    following = label_node.getnext()
    if following is not None and following.tag.lower() in ('span', 'div', 'td', 'p'):
        return clean_text(following.text_content())
    return ''


def to_posting_fields(parsed):
    """Turn a parsed Preview.aspx page into model kwargs."""
    city = parsed.get('city', '')
    region = parsed.get('region', '')
    if not city and parsed.get('location_raw'):
        city, region_guess = split_location(parsed['location_raw'])
        region = region or region_guess

    salary_min, salary_max = parse_salary(parsed.get('salary_raw', ''))

    return {
        'external_id': str(parsed['external_id']),
        'title': truncate(parsed.get('title', ''), 500),
        'department_or_ministry': truncate(parsed.get('department_or_ministry', ''), 255),
        'division': truncate(parsed.get('division', ''), 255),
        'city': truncate(city, 255),
        'region': truncate(region, 255),
        'job_term': truncate(parsed.get('job_term', ''), 255),
        'salary_raw': truncate(parsed.get('salary_raw', ''), 255),
        'salary_min': salary_min,
        'salary_max': salary_max,
        'category': truncate(parsed.get('category', ''), 255),
        'language_requirement': truncate(parsed.get('language_requirement', ''), 100),
        **deadline_fields(parsed.get('apply_by_raw', '')),
        'posted_on': parse_date_only(parsed.get('posted_on_raw', '')),
        'status': truncate(parsed.get('status', ''), 100),
        'description': parsed.get('description', '') or '',
        'source_url': parsed.get('source_url', ''),
    }


def iter_job_ids(start_id, count):
    """Yield the Job IDs to try, walking upward from start_id."""
    for offset in range(count):
        yield start_id + offset


def scrape_range(session, start_id, count, stop_after_misses=25, on_result=None):
    """Walk a range of Job IDs, yielding (job_id, fields) for live postings.

    `stop_after_misses` ends the walk once that many consecutive IDs come back
    "not current" — past the end of the allocated range, every ID is a miss, and
    without this the walk would keep requesting pages that cannot exist.
    """
    misses = 0
    for job_id in iter_job_ids(start_id, count):
        polite_sleep()
        try:
            html = fetch_preview(session, job_id)
            parsed = parse_preview(html, job_id)
        except JobNotCurrent:
            misses += 1
            if stop_after_misses and misses >= stop_after_misses:
                logger.info('gojobs_on: %d consecutive misses at ID %d, ending walk', misses, job_id)
                return
            continue
        misses = 0
        fields = to_posting_fields(parsed)
        if on_result:
            on_result(job_id, fields)
        yield job_id, fields
