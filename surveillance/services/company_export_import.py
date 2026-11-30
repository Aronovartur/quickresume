"""
Full-fidelity JSON export/import for the Company table — a backup/restore
path distinct from services/company_import.py's CSV importer, which only
ever touches the narrow set of ATS-detection columns. This one round-trips
every field a company carries, so an export can be re-imported to fully
restore or clone a company registry.

Two import modes:
- augment: only creates companies that don't already exist (matched on the
  normalized name_key). Existing companies are left completely untouched —
  safe to run against a live registry to merge in a new list.
- override: creates new companies and overwrites every field below on
  existing ones matched by name_key. Locked companies are skipped entirely
  (see Company.is_locked), same protection the CSV importer gives them.
"""

import json

from django.db import transaction
from django.utils.dateparse import parse_datetime

from ..models import Company
from .company_intake import normalize_company_name

# Every field that round-trips through the export. Deliberately excludes
# `id` (re-import shouldn't fight the DB for primary keys) and `name_key`
# (derived by Company.save() from `name`, never itself an input).
EXPORT_FIELDS = [
    'name', 'city', 'province', 'website_url', 'careers_url',
    'greenhouse_token', 'description', 'ats_type', 'scrape_instructions',
    'enrichment_status', 'enrichment_attempts', 'last_enriched_at',
    'last_scraped_at', 'last_job_count', 'consecutive_zero_scrapes',
    'llm_enriched_at', 'is_locked', 'locked_at', 'created_at', 'updated_at',
]

_DATETIME_FIELDS = {
    'last_enriched_at', 'last_scraped_at', 'llm_enriched_at', 'locked_at',
    'created_at', 'updated_at',
}

# created_at/updated_at are auto-managed (auto_now_add/auto_now) — exported
# for reference but never written back on import.
_IMPORTABLE_FIELDS = [f for f in EXPORT_FIELDS if f not in ('name', 'created_at', 'updated_at')]

_VALID_ENRICHMENT_STATUSES = {choice for choice, _ in Company.ENRICHMENT_STATUS_CHOICES}


class JsonImportError(Exception):
    """Raised for problems with the JSON file itself — not a list, or malformed rows."""


def export_companies():
    """Returns a list of dicts — every Company row, ready for json.dumps."""
    data = []
    for company in Company.objects.all().order_by('name'):
        row = {}
        for field in EXPORT_FIELDS:
            value = getattr(company, field)
            if field in _DATETIME_FIELDS and value is not None:
                value = value.isoformat()
            row[field] = value
        data.append(row)
    return data


def parse_json_rows(text):
    """
    text: the decoded file contents. Returns a list of dicts. Raises
    JsonImportError if the file isn't a JSON array of objects.
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JsonImportError(f'Not valid JSON: {exc}') from exc

    if not isinstance(data, list):
        raise JsonImportError('JSON must be a list of company objects (an array at the top level).')
    for row in data:
        if not isinstance(row, dict):
            raise JsonImportError('Each item in the JSON list must be an object.')
    return data


def _apply_row_fields(company, row):
    """Sets every importable field present in `row` onto `company` in place."""
    for field in _IMPORTABLE_FIELDS:
        if field not in row:
            continue
        value = row[field]
        if field == 'enrichment_status':
            if value not in _VALID_ENRICHMENT_STATUSES:
                raise ValueError(f'"{value}" is not a valid enrichment_status')
        elif field in _DATETIME_FIELDS:
            value = parse_datetime(value) if value else None
        setattr(company, field, value)


def import_companies_json(rows, mode='augment'):
    """
    Upserts Company rows from parsed JSON rows (list of dicts, as produced
    by export_companies). One outer transaction for the whole run, with
    each row in its own savepoint so a bad row rolls back without aborting
    or poisoning the rest of the import.

    mode: 'augment' only adds companies that don't already exist (matched
    on the normalized name_key) — existing rows are never touched.
    'override' additionally overwrites every field on existing companies,
    skipping ones that are currently locked.

    Returns a stats dict: created, updated, skipped_blank, skipped_existing,
    skipped_locked (ints), errors (list of (row_number, name, message)).
    """
    assert mode in ('augment', 'override')

    stats = {
        'created': 0, 'updated': 0, 'skipped_blank': 0,
        'skipped_existing': 0, 'skipped_locked': 0, 'errors': [],
    }

    with transaction.atomic():
        for i, row in enumerate(rows, start=1):
            name = (row.get('name') or '').strip()
            if not name:
                stats['skipped_blank'] += 1
                continue

            try:
                with transaction.atomic():
                    key = normalize_company_name(name)
                    existing = Company.objects.filter(name_key=key).first()

                    if existing is None:
                        company = Company(name=name)
                        _apply_row_fields(company, row)
                        company.save()
                        stats['created'] += 1
                        continue

                    if mode == 'augment':
                        stats['skipped_existing'] += 1
                        continue

                    if existing.is_locked:
                        stats['skipped_locked'] += 1
                        continue

                    existing.name = name
                    _apply_row_fields(existing, row)
                    existing.save()
                    stats['updated'] += 1
            except Exception as exc:
                stats['errors'].append((i, name, str(exc)))

    return stats
