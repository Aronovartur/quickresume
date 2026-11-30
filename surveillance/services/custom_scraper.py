import json
import logging
import re
import socket
from ipaddress import ip_address
from urllib.parse import urljoin, urlparse

import requests
from django.utils import timezone

from .comp_extract import classify_work_mode, extract_compensation
from .retry import retry_with_backoff, TransientAPIError

logger = logging.getLogger('surveillance')

_TIMEOUT = 20
_MAX_CONTENT_CHARS = 40000  # keeps the LLM prompt (and its cost) bounded

DEFAULT_MODEL = 'meta-llama/llama-3.1-8b-instruct'


class ScrapeError(Exception):
    """Raised for problems fetching or interpreting a careers page."""


def _is_public_host(hostname):
    """
    Reject localhost/private/link-local/reserved targets. careers_url is
    user-supplied and this fetch happens server-side, so without this check
    a company record could be used to make the server request internal
    services or cloud metadata endpoints (SSRF).
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        addr = ip_address(info[4][0])
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            return False
    return True


def _validate_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ScrapeError(f'Unsupported URL scheme: {parsed.scheme!r}')
    if not parsed.hostname:
        raise ScrapeError('URL has no hostname')
    if not _is_public_host(parsed.hostname):
        raise ScrapeError(f'Refusing to fetch a private/internal address ({parsed.hostname})')


@retry_with_backoff()
def _fetch_page(url):
    try:
        response = requests.get(
            url,
            headers={'User-Agent': 'Mozilla/5.0 (compatible; QuickResumeSurveillance/1.0)'},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Fetch failed: {exc}') from exc
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'{url} returned HTTP {response.status_code}')
    if response.status_code >= 400:
        raise ScrapeError(f'{url} returned HTTP {response.status_code}')
    return response.text


def _strip_html_noise(html):
    """Cheap HTML->text cleanup so the LLM prompt isn't dominated by markup/script/style."""
    text = re.sub(r'(?is)<(script|style|svg|noscript).*?</\1>', ' ', html)
    text = re.sub(r'(?s)<[^>]+>', ' ', text)
    text = re.sub(r'&nbsp;', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:_MAX_CONTENT_CHARS]


def _parse_json_array(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass
    # Output may have been cut off mid-object by the model's token limit.
    # Salvage whichever leading objects are complete rather than discarding
    # the whole response.
    start = text.find('[')
    if start == -1:
        return None
    last_close = text.rfind('}', start)
    if last_close == -1:
        return None
    salvaged = text[start:last_close + 1] + ']'
    try:
        return json.loads(salvaged)
    except json.JSONDecodeError:
        return None


def scrape_jobs_with_ai(url, instructions, model_id=DEFAULT_MODEL, user=None):
    """
    Fetch `url`, reduce it to plain text, and ask an LLM to extract job
    postings per `instructions` (free-form natural language, e.g. "job
    listings are under the Careers heading; ignore internship postings").

    Returns (jobs, api_result) where jobs is a list of dicts
    {title, url, location} — relative job URLs are resolved against `url`'s
    origin — and api_result is the raw {content, prompt_tokens,
    completion_tokens, cost_usd} from the model call, for cost logging.

    This is LLM-guided extraction, not literal executable code: the model
    reads the page and returns structured JSON, adapting to markup changes
    the way a hand-written CSS-selector scraper wouldn't. It can also
    misread a page, so treat results as best-effort, not verified data.
    """
    from resume.services.openrouter import OpenRouterService

    _validate_url(url)

    try:
        html = _fetch_page(url)
    except TransientAPIError as exc:
        raise ScrapeError(str(exc)) from exc

    content = _strip_html_noise(html)

    service = OpenRouterService(user)
    messages = [
        {
            'role': 'system',
            'content': (
                "You extract job postings from a careers page's text content. Respond with "
                "ONLY a JSON array, no other text, no markdown fences, in exactly this shape: "
                '[{"title": "...", "url": "...", "location": "..."}, ...]. '
                "url should be the direct link to that job posting if present in the content "
                "(absolute or relative), with any query string (anything from a '?' onward, "
                "e.g. utm_source/utm_medium tracking params) stripped off. location is the "
                "job's listed location, or an empty string if not stated. If you find no job "
                "postings, return an empty array []. Do not invent postings that are not "
                "actually present in the content."
            ),
        },
        {
            'role': 'user',
            'content': (
                (f'Extraction instructions: {instructions}\n\n' if instructions else '')
                + f'Page content from {url}:\n\n{content}'
            ),
        },
    ]

    try:
        result = service.ask(messages, model_id, temperature=0.0, max_tokens=4000, timeout=60)
    except (RuntimeError, ValueError) as exc:
        raise ScrapeError(str(exc)) from exc

    data = _parse_json_array(result['content'])
    if data is None or not isinstance(data, list):
        raise ScrapeError(f'Model did not return a JSON array: {result["content"][:200]!r}')

    jobs = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = (item.get('title') or '').strip()
        if not title:
            continue
        raw_url = (item.get('url') or '').strip()
        jobs.append({
            'title': title,
            'url': urljoin(url, raw_url) if raw_url else '',
            'location': (item.get('location') or '').strip(),
        })

    return jobs, result


def _location_matches(company, location_name):
    """Tag a job against the company's target city/province by substring match."""
    if not location_name:
        return False
    location_lower = location_name.lower()
    city_match = bool(company.city) and company.city.lower() in location_lower
    province_match = bool(company.province) and company.province.lower() in location_lower
    return city_match or province_match


def run_custom_scrape(company, model_id=DEFAULT_MODEL, user=None):
    """
    Runs the AI scraper against company.careers_url using
    company.scrape_instructions, upserts results into Job (source='custom',
    keyed on the job's own URL since there's no ATS-native id), and updates
    the company's scrape-tracking fields the same way sync_greenhouse_jobs
    does for consistency. Logs an APIUsage row.

    Raises ScrapeError on failure — callers decide how to report/skip.
    """
    from resume.models import APIUsage
    from ..models import Job

    jobs, result = scrape_jobs_with_ai(
        company.careers_url, company.scrape_instructions,
        model_id=model_id, user=user,
    )

    APIUsage.objects.create(
        owner=user,
        model=model_id,
        prompt_tokens=result['prompt_tokens'],
        completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'],
        purpose='surveillance_custom_scrape',
    )

    company.last_job_count = len(jobs)
    company.last_scraped_at = timezone.now()
    company.consecutive_zero_scrapes = 0 if jobs else company.consecutive_zero_scrapes + 1
    company.save(update_fields=['last_job_count', 'last_scraped_at', 'consecutive_zero_scrapes'])

    for job in jobs:
        external_id = job['url'] or f"{company.pk}:{job['title']}"
        location = job['location']
        # Same derived fields the native sync commands fill in, so a
        # custom-scraped job is filterable on the jobs page exactly like a
        # Greenhouse or Lever one. There's no description text to mine here
        # (the scraper reads a listing page, not each posting), so
        # compensation comes from the title and location only — which is
        # usually nothing, and extract_compensation returns blanks rather
        # than guesses in that case.
        comp = extract_compensation(f"{job['title']} {location}")
        Job.objects.update_or_create(
            company=company, external_id=external_id,
            defaults={
                'title': job['title'],
                'location': location,
                'location_matches_company': _location_matches(company, location),
                'url': job['url'],
                'source': Job.SOURCE_CUSTOM,
                'compensation_type': comp['type'],
                'pay_min': comp['pay_min'],
                'pay_max': comp['pay_max'],
                'pay_currency': comp['currency'],
                'pay_period': comp['period'],
                'pay_raw': comp['raw'],
                'work_mode': classify_work_mode(location),
            },
        )

    return jobs
