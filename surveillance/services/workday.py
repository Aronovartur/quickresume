"""
Workday CXS (Candidate Experience Site) job-board client.

Unlike Greenhouse/Lever/Ashby, Workday doesn't publish a single stable
public jobs endpoint — every tenant runs the same underlying search API at
{origin}/wday/cxs/{subdomain}/{companyId}/jobs, discoverable by parsing the
tenant's careers_url. Also unlike the other three, Workday's list endpoint
doesn't include full description text inline — that requires one extra GET
per posting.

Ported from OpenPostings' server/ats/workday/service.js (the compensation-
parsing half of that same port already lives in comp_extract.py).
"""
import re
from urllib.parse import unquote, urlparse

import requests

from .html_text import html_to_text
from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 15
_PAGE_SIZE = 20
# 500 jobs/company ceiling — a runaway-pagination guard against a
# misbehaving tenant, not a real limit any company should ever hit.
_MAX_PAGES_PER_COMPANY = 25
_LOCALE_SEGMENT_RE = re.compile(r'^[a-z]{2}(?:-[a-z]{2})?$', re.I)


class WorkdayConfigInvalid(Exception):
    """Raised when a tenant's CXS endpoint 404s — the careers_url no longer resolves."""


def parse_workday_company(url):
    """
    Parse a Workday careers URL, e.g.
    https://company.wd5.myworkdayjobs.com/en-US/CompanyCareers, into the CXS
    API config. Returns None (never raises) on any parse failure — callers
    treat "can't parse" the same as extract_lever_org/extract_ashby_org
    returning '': not this company's problem to sync yet.
    """
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if not parsed.netloc or 'myworkdayjobs.com' not in parsed.netloc.lower():
        return None

    subdomain = parsed.netloc.split('.')[0].lower()
    path_parts = [p.strip() for p in parsed.path.split('/') if p.strip()]
    first = path_parts[0] if path_parts else ''
    second = path_parts[1] if len(path_parts) > 1 else ''
    # A locale segment (e.g. "en-US") in the first path slot means the real
    # company id is the second segment; otherwise the first segment is it.
    company_id_raw = second if (first and _LOCALE_SEGMENT_RE.match(first) and second) else (first or subdomain)
    company_id_api = company_id_raw.lower()
    if not subdomain or not company_id_api:
        return None

    origin = f'{parsed.scheme}://{parsed.netloc}'
    return {
        'company_base_url': f'{origin}/{company_id_raw}',
        'detail_base_url': f'{origin}/wday/cxs/{subdomain}/{company_id_api}',
        'cxs_url': f'{origin}/wday/cxs/{subdomain}/{company_id_api}/jobs',
    }


def infer_location_from_job_url(job_url):
    """
    Workday embeds location as a URL path segment right after /job/, e.g.
    .../job/Toronto--ON/Software-Engineer_R12345 -> 'Toronto- ON'. There's no
    reliable location field on the list-endpoint posting object itself.
    """
    try:
        parsed = urlparse(job_url or '')
    except ValueError:
        return ''
    parts = [p.strip() for p in parsed.path.split('/') if p.strip()]
    job_index = next((i for i, p in enumerate(parts) if p.lower() == 'job'), -1)
    if job_index < 0 or job_index + 2 >= len(parts):
        return ''
    raw_location = unquote(parts[job_index + 1]).strip()
    if not raw_location:
        return ''
    placeholder = '\0DOUBLE_DASH\0'
    text = raw_location.replace('--', placeholder).replace('-', ' ').replace(placeholder, '- ')
    return re.sub(r'\s+', ' ', text).strip()


@retry_with_backoff()
def fetch_workday_page(cxs_url, limit=_PAGE_SIZE, offset=0):
    """POST one page of postings from a Workday CXS jobs endpoint."""
    try:
        response = requests.post(
            cxs_url,
            json={'appliedFacets': {}, 'limit': limit, 'offset': offset, 'searchText': ''},
            headers={'Accept': 'application/json', 'Content-Type': 'application/json'},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Workday request failed: {exc}') from exc

    if response.status_code == 404:
        raise WorkdayConfigInvalid(cxs_url)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Workday returned HTTP {response.status_code}')
    response.raise_for_status()
    return response.json()


def fetch_workday_job_description(detail_base_url, external_path):
    """GET one posting's full detail payload and pull out its description text."""
    return fetch_workday_job_detail(detail_base_url, external_path)['content']


@retry_with_backoff()
def fetch_workday_job_detail(detail_base_url, external_path):
    """
    GET one posting's detail payload: {content, start_date}. start_date is
    Workday's exact ISO posting date (jobPostingInfo.startDate), '' if absent.
    """
    detail_url = f'{detail_base_url}{external_path}'
    try:
        response = requests.get(detail_url, headers={'Accept': 'application/json'}, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise TransientAPIError(f'Workday detail request failed: {exc}') from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Workday detail returned HTTP {response.status_code}')
    if not response.ok:
        return {'content': '', 'start_date': ''}
    info = response.json().get('jobPostingInfo') or {}
    raw = str(info.get('jobDescription') or '').strip()
    return {'content': html_to_text(raw), 'start_date': str(info.get('startDate') or '').strip()}


def fetch_workday_jobs(config):
    """
    Paginate through every open posting for one Workday tenant. Returns a
    list of dicts: {external_id, title, url, location, content, posted_on, start_date}.

    A single posting's description-fetch failure doesn't abort the whole
    company — it's recorded with empty content instead, same as the
    reference implementation's per-posting try/catch.
    """
    collected = []
    offset = 0
    for _page in range(_MAX_PAGES_PER_COMPANY):
        data = fetch_workday_page(config['cxs_url'], limit=_PAGE_SIZE, offset=offset)
        postings = data.get('jobPostings') or []
        if not postings:
            break

        for posting in postings:
            external_path = str(posting.get('externalPath') or '').strip()
            if not external_path:
                continue
            normalized_path = external_path if external_path.startswith('/') else f'/{external_path}'
            job_url = f"{config['company_base_url']}{normalized_path}"

            try:
                detail = fetch_workday_job_detail(config['detail_base_url'], normalized_path)
            except TransientAPIError:
                detail = {'content': '', 'start_date': ''}
            content = detail['content']

            collected.append({
                'external_id': job_url,
                'title': str(posting.get('title') or '').strip() or 'Untitled Position',
                'url': job_url,
                'location': infer_location_from_job_url(job_url),
                'content': content,
                'posted_on': str(posting.get('postedOn') or '').strip(),
                'start_date': detail['start_date'],
            })

        if len(postings) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE

    return collected
