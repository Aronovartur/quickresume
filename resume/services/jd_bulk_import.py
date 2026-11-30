"""
Bulk import of job descriptions from a JSON document.

Accepts either a top-level array of objects or an object wrapping one under
"job_descriptions". Each object takes `title`, `company`, `content` (required)
and `url`. Rows are matched against the owner's existing JDs by URL so a
re-run of the same file is idempotent.

Every created JD gets the same *deterministic* follow-ups as a manual add (an
Application card, the company watch list, the keyword-coverage fit analysis,
the near-duplicate flag). The utility-model calls (fit assessment, role and
category inference) are deliberately NOT run inline: they cost one LLM
round-trip per row, which would stall the request on a large file. Use the
infer_job_roles / infer_job_categories / backfill_fit_assessment management
commands to fill those in afterwards.
"""

import json

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction

from ..models import Application, JobDescription
from .duplicates import flag_possible_duplicate
from .generation import run_fit_analysis

MAX_ROWS = 500


class JdImportError(Exception):
    """Problem with the document itself (not JSON, wrong shape, too large)."""


def parse_json_rows(text):
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JdImportError(f'Not valid JSON: {exc}') from exc

    if isinstance(data, dict):
        data = data.get('job_descriptions')
    if not isinstance(data, list):
        raise JdImportError(
            'JSON must be an array of job description objects, or an object with a '
            '"job_descriptions" array.'
        )
    if len(data) > MAX_ROWS:
        raise JdImportError(f'Too many rows ({len(data)}); the limit is {MAX_ROWS} per import.')
    return data


def _text(row, key, max_length=None):
    value = row.get(key)
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'"{key}" must be a string')
    value = value.strip()
    return value[:max_length] if max_length else value


def import_job_descriptions(owner, rows):
    """Returns {'created': [JobDescription], 'skipped_duplicates': int, 'errors': [(row_num, label, message)]}."""
    title_max = JobDescription._meta.get_field('title').max_length
    company_max = JobDescription._meta.get_field('company').max_length
    url_max = JobDescription._meta.get_field('url').max_length
    url_validator = URLValidator()

    seen_urls = {
        u.lower() for u in JobDescription.objects.filter(owner=owner).exclude(url='')
        .values_list('url', flat=True)
    }
    stats = {'created': [], 'skipped_duplicates': 0, 'errors': []}

    for row_num, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            stats['errors'].append((row_num, '', 'Row is not an object.'))
            continue
        try:
            title = _text(row, 'title', title_max)
            company = _text(row, 'company', company_max)
            content = _text(row, 'content')
            url = _text(row, 'url')
        except ValueError as exc:
            stats['errors'].append((row_num, str(row.get('title') or ''), str(exc) + '.'))
            continue

        label = f'{title} at {company}' if title and company else (title or company)
        if not content:
            stats['errors'].append((row_num, label, '"content" is required.'))
            continue
        if url:
            if len(url) > url_max:
                stats['errors'].append((row_num, label, f'"url" is longer than {url_max} characters.'))
                continue
            try:
                url_validator(url)
            except ValidationError:
                stats['errors'].append((row_num, label, f'"url" is not a valid URL: {url}'))
                continue
            if url.lower() in seen_urls:
                stats['skipped_duplicates'] += 1
                continue
            seen_urls.add(url.lower())

        with transaction.atomic():
            jd = JobDescription.objects.create(
                owner=owner, title=title or 'Untitled', company=company, content=content, url=url,
            )
            Application.objects.create(job_description=jd, owner=owner)
        # Best-effort follow-ups; each swallows its own failures.
        _post_create(jd)
        stats['created'].append(jd)

    return stats


def _post_create(jd):
    # Local import: views imports this module's siblings at load time.
    from ..views import _watch_company_from_jd

    _watch_company_from_jd(jd)
    run_fit_analysis(jd)
    flag_possible_duplicate(jd)
