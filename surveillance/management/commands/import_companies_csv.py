from django.core.management.base import BaseCommand, CommandError

from surveillance.services.company_import import CsvImportError, import_companies, parse_csv_rows

PROGRESS_INTERVAL = 100


class Command(BaseCommand):
    help = (
        'Bulk import companies from a CSV with columns: company, city, detected_ats, '
        'matched_url, matched_slug. Rows already matched to a "Greenhouse" board are '
        'imported straight into enrichment_status=enriched (token discovery skipped — '
        'the token is already known). Rows on any other ATS (Lever, Ashby, ...) are '
        'imported as manual_review, since the scrape pipeline only supports Greenhouse '
        'today; their careers_url is kept on file but they stay out of '
        'enrich_companies_via_brave\'s queue. Matches existing companies by name '
        '(case-insensitive) and updates them rather than creating duplicates. A row that '
        'fails is logged and skipped — it never aborts the rest of the import. Same '
        'import logic as the "Import Companies" page in the app.'
    )

    def add_arguments(self, parser):
        parser.add_argument('csv_path', help='Path to the CSV file to import.')

    def handle(self, *args, **options):
        path = options['csv_path']

        try:
            f = open(path, encoding='utf-8-sig', newline='')
        except OSError as exc:
            raise CommandError(f'Could not open {path}: {exc}')

        with f:
            try:
                rows = parse_csv_rows(f)
            except UnicodeDecodeError as exc:
                raise CommandError(
                    f'{path} is not valid UTF-8 ({exc}). Re-save it as UTF-8 '
                    '(e.g. Excel: Save As > CSV UTF-8) and try again.'
                )
            except CsvImportError as exc:
                raise CommandError(str(exc))

        total = len(rows)
        self.stdout.write(f'{total} rows to import from {path}...')

        def progress(i, total):
            if i % PROGRESS_INTERVAL == 0:
                self.stdout.write(f'  {i}/{total}...')

        stats = import_companies(rows, progress_callback=progress)

        by_ats = ', '.join(f'{ats}: {count}' for ats, count in stats['by_ats'].most_common())
        self.stdout.write(self.style.SUCCESS(
            f"Imported {stats['created'] + stats['updated']} rows "
            f"({stats['created']} new, {stats['updated']} updated) — {by_ats or 'no ATS data'}, "
            f"{stats['skipped_blank']} blank rows skipped, {len(stats['errors'])} errors."
        ))

        if stats['errors']:
            self.stdout.write(self.style.WARNING(f"{len(stats['errors'])} row(s) failed:"))
            for row_num, name, message in stats['errors'][:20]:
                self.stdout.write(f'  row {row_num} ("{name}"): {message}')
            if len(stats['errors']) > 20:
                self.stdout.write(f"  ...and {len(stats['errors']) - 20} more.")
