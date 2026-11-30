import csv
from collections import Counter

from django.db import transaction
from django.utils import timezone

from ..models import Company
from .ats_detect import extract_ashby_org, extract_greenhouse_token, extract_lever_org
from .company_intake import default_scrape_instructions, get_or_create_company
from .enrichment import transition_status

REQUIRED_COLUMNS = {'company', 'city', 'detected_ats', 'matched_url', 'matched_slug'}

# ATS whose scrape pipeline we support natively today. matched_slug from the
# CSV is trusted as-is when present (the exporting tool already resolved
# it); otherwise the token/org slug is re-derived from matched_url.
_NATIVE_ATS_EXTRACTORS = {
    'greenhouse': extract_greenhouse_token,
    'lever': extract_lever_org,
    'ashby': extract_ashby_org,
}


class CsvImportError(Exception):
    """Raised for problems with the CSV itself — missing required columns."""


def _split_city_province(raw):
    """'Toronto, ON' -> ('Toronto', 'ON'). Missing comma -> (raw, '')."""
    if ',' not in raw:
        return raw.strip(), ''
    city, province = raw.split(',', 1)
    return city.strip(), province.strip()


def parse_csv_rows(text_file_obj):
    """
    text_file_obj: anything yielding str lines (a file opened in text mode, or
    io.StringIO). Returns a list of dict rows. Raises CsvImportError if any
    required column is missing from the header.
    """
    reader = csv.DictReader(text_file_obj)
    missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
    if missing:
        raise CsvImportError(f'CSV is missing required column(s): {", ".join(sorted(missing))}')
    return list(reader)


def _import_row(row, name):
    """
    Upsert one Company from a CSV row. Returns (was_created, ats_type, was_locked)
    — was_locked is True when the row matched a locked company and was left
    untouched rather than applied, so callers can report it separately from
    skipped-blank/error rows.
    """
    city, province = _split_city_province((row.get('city') or '').strip())
    detected_ats = (row.get('detected_ats') or '').strip()
    matched_url = (row.get('matched_url') or '').strip()
    matched_slug = (row.get('matched_slug') or '').strip()

    company, was_created = get_or_create_company(name)

    if company.is_locked:
        return was_created, (detected_ats or 'Unspecified'), True

    company.city = city
    company.province = province
    company.careers_url = matched_url
    company.ats_type = detected_ats

    extractor = _NATIVE_ATS_EXTRACTORS.get(detected_ats.lower())
    token = (matched_slug or (extractor(matched_url) if extractor else '')) if extractor else ''
    fields = ['city', 'province', 'careers_url', 'ats_type']

    if token:
        if detected_ats.lower() == 'greenhouse':
            company.greenhouse_token = token
            fields.append('greenhouse_token')
        company.enrichment_attempts = 0
        company.consecutive_zero_scrapes = 0
        company.last_enriched_at = timezone.now()
        fields += ['enrichment_attempts', 'consecutive_zero_scrapes', 'last_enriched_at']
        transition_status(
            company, Company.STATUS_ENRICHED,
            reason=f'Imported from CSV: {detected_ats} token "{token}" pre-detected',
            extra_fields=fields,
        )
    elif matched_url:
        # No native scraper for this ATS, but we do have a careers page —
        # hand it to the custom AI scraper rather than parking it in
        # manual_review, which is where these used to go to die.
        if not company.scrape_instructions:
            company.scrape_instructions = default_scrape_instructions(detected_ats)
            fields.append('scrape_instructions')
        company.enrichment_attempts = 0
        company.consecutive_zero_scrapes = 0
        company.last_enriched_at = timezone.now()
        fields += ['enrichment_attempts', 'consecutive_zero_scrapes', 'last_enriched_at']
        transition_status(
            company, Company.STATUS_ENRICHED,
            reason=(
                f'Imported from CSV: runs on {detected_ats or "no recognized ATS"} with no '
                'native scraper — queued for the custom AI scraper'
            ),
            extra_fields=fields,
        )
    else:
        transition_status(
            company, Company.STATUS_MANUAL_REVIEW,
            reason=(
                f'Imported from CSV: runs on {detected_ats or "an unspecified ATS"} — no '
                'usable token/org slug and no careers URL to scrape'
            ),
            extra_fields=fields,
        )

    return was_created, (detected_ats or 'Unspecified'), False


def import_companies(rows, progress_callback=None):
    """
    Upserts Company rows from parsed CSV rows (list of dicts with the
    REQUIRED_COLUMNS keys). One outer transaction for the whole run, with
    each row in its own savepoint so a bad row rolls back without aborting
    or poisoning the rest of the import.

    progress_callback(index, total), if given, is called after every row.

    Returns a stats dict: created, updated, skipped_blank, skipped_locked
    (ints), by_ats (Counter of ats_type -> row count, in original CSV
    casing), errors (list of (row_number, name, message)). A row matching a
    locked company (see Company.is_locked) counts as skipped_locked, not
    updated — its fields are left untouched.
    """
    total = len(rows)
    stats = {
        'created': 0, 'updated': 0, 'skipped_blank': 0, 'skipped_locked': 0,
        'by_ats': Counter(), 'errors': [],
    }

    with transaction.atomic():
        for i, row in enumerate(rows, start=1):
            name = (row.get('company') or '').strip()
            if not name:
                stats['skipped_blank'] += 1
                if progress_callback:
                    progress_callback(i, total)
                continue

            try:
                with transaction.atomic():
                    was_created, ats_type, was_locked = _import_row(row, name)
            except Exception as exc:
                stats['errors'].append((i, name, str(exc)))
                if progress_callback:
                    progress_callback(i, total)
                continue

            if was_locked:
                stats['skipped_locked'] += 1
                if progress_callback:
                    progress_callback(i, total)
                continue

            stats['created' if was_created else 'updated'] += 1
            stats['by_ats'][ats_type] += 1

            if progress_callback:
                progress_callback(i, total)

    return stats
