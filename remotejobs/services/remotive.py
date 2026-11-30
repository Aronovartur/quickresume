"""Client and normaliser for the Remotive public API (https://github.com/remotive-com/remote-jobs-api).

One unauthenticated GET returns every active remote job as JSON, so there is no
session handshake, pagination or HTML scraping here. What the terms of use ask
for shapes the rest of the app:

- fetch a few times a day at most (they advise 4; more than 2 requests a minute is
  blocked), hence MIN_FETCH_INTERVAL and the "fetched recently" guard in the command;
- link back to the Remotive URL and name Remotive as the source wherever a job is
  shown, hence `source_url` on every row and the attribution on every page;
- do not pass the jobs on to other job sites, and do not show them to collect
  sign-ups.
"""
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone

import requests
from lxml import html as lxml_html

logger = logging.getLogger('remotejobs')

API_URL = 'https://remotive.com/api/remote-jobs'
CATEGORIES_URL = 'https://remotive.com/api/remote-jobs/categories'
DEFAULT_TIMEOUT = 30
# Remotive advises at most 4 fetches a day; 6 hours keeps a nightly cron plus a manual
# "Refresh" click comfortably inside that.
MIN_FETCH_INTERVAL = timedelta(hours=6)
USER_AGENT = 'QuickResumeRemoteJobs/1.0 (+job posting aggregation; source: Remotive)'


class RemotiveError(Exception):
    """The API could not be read: network failure, bad status, or a body that is not the expected JSON."""


class PostingError(Exception):
    """One job in the response is unusable (no id, title or URL)."""


def fetch_jobs(category='', search='', company_name='', limit=None, session=None, timeout=DEFAULT_TIMEOUT):
    """Return the `jobs` list from one API call. Raises RemotiveError on any failure."""
    params = {}
    if category:
        params['category'] = category
    if search:
        params['search'] = search
    if company_name:
        params['company_name'] = company_name
    if limit:
        params['limit'] = int(limit)

    http = session or requests
    try:
        response = http.get(API_URL, params=params, headers={'User-Agent': USER_AGENT}, timeout=timeout)
    except requests.RequestException as exc:
        raise RemotiveError(f'request to Remotive failed: {exc}') from exc
    if response.status_code == 429:
        raise RemotiveError('Remotive rate-limited the request (HTTP 429); try again later.')
    if response.status_code != 200:
        raise RemotiveError(f'Remotive returned HTTP {response.status_code}')
    try:
        data = response.json()
    except ValueError as exc:
        raise RemotiveError('Remotive did not return JSON') from exc
    jobs = data.get('jobs') if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise RemotiveError('Remotive response has no "jobs" list')
    return jobs


_BLOCK_TAGS = ('p', 'div', 'li', 'ul', 'ol', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'tr', 'br', 'blockquote')
_BLANK_LINES = re.compile(r'\n{3,}')
_SPACES = re.compile(r'[ \t ]+')


def html_to_text(markup):
    """Flatten a job's HTML description into readable plain text, keeping paragraph and list breaks."""
    if not markup or not markup.strip():
        return ''
    try:
        root = lxml_html.fragment_fromstring(markup, create_parent='div')
    except Exception:
        return _SPACES.sub(' ', re.sub(r'<[^>]+>', ' ', markup)).strip()
    for dead in root.xpath('.//script | .//style'):
        dead.drop_tree()
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag == 'li':
            el.text = '- ' + (el.text or '')
        if el.tag in _BLOCK_TAGS:
            el.tail = '\n' + (el.tail or '')
    text = root.text_content()
    lines = [_SPACES.sub(' ', line).strip() for line in text.split('\n')]
    return _BLANK_LINES.sub('\n\n', '\n'.join(lines)).strip()


def parse_published(raw):
    """Remotive's `publication_date` is a naive ISO timestamp; it is read as UTC."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_timezone.utc)


def _clean(value, limit):
    return str(value or '').strip()[:limit]


def normalise(job):
    """Map one API job to RemoteJobPosting fields. Raises PostingError when it is unusable."""
    if not isinstance(job, dict):
        raise PostingError('job is not an object')
    external_id = _clean(job.get('id'), 64)
    title = _clean(job.get('title'), 500)
    url = _clean(job.get('url'), 500)
    if not external_id:
        raise PostingError('job has no id')
    if not title:
        raise PostingError(f'job {external_id} has no title')
    if not url.startswith(('http://', 'https://')):
        # Without the Remotive URL the posting could not be attributed, which the terms require.
        raise PostingError(f'job {external_id} has no usable url')

    markup = job.get('description') or ''
    tags = job.get('tags')
    return {
        'external_id': external_id,
        'title': title,
        'company_name': _clean(job.get('company_name'), 255),
        'company_logo_url': _clean(job.get('company_logo_url') or job.get('company_logo'), 500),
        'category': _clean(job.get('category'), 255),
        'tags': [str(t).strip() for t in tags if str(t).strip()] if isinstance(tags, list) else [],
        'job_type': _clean(job.get('job_type'), 50),
        'candidate_required_location': _clean(job.get('candidate_required_location'), 500),
        'salary_raw': _clean(job.get('salary'), 255),
        'published_at': parse_published(job.get('publication_date')),
        'description': html_to_text(markup),
        'description_html': markup,
        'source_url': url,
    }
