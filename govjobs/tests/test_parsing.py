from decimal import Decimal

from django.test import SimpleTestCase

from govjobs.services.parsing import (
    deadline_fields, parse_date_only, parse_gc_closing_date, parse_iso_date,
    parse_salary, split_location, truncate,
)


class ParseSalaryTests(SimpleTestCase):
    def test_annual_range(self):
        self.assertEqual(parse_salary('$81,970 to $95,295'), (Decimal('81970'), Decimal('95295')))

    def test_hourly_range(self):
        self.assertEqual(parse_salary('$19.92 to $19.93 per hour'), (Decimal('19.92'), Decimal('19.93')))

    def test_dash_separated_range(self):
        self.assertEqual(
            parse_salary('$1,376.86 - $1,687.87 Per Week'), (Decimal('1376.86'), Decimal('1687.87')),
        )

    def test_trailing_qualifier_is_ignored(self):
        self.assertEqual(
            parse_salary('$57,217 to $61,761 (Collective agreement under negotiation)'),
            (Decimal('57217'), Decimal('61761')),
        )

    def test_single_figure_becomes_both_ends(self):
        self.assertEqual(parse_salary('$95,295'), (Decimal('95295'), Decimal('95295')))

    def test_reversed_range_is_ordered(self):
        self.assertEqual(parse_salary('$95,295 to $81,970'), (Decimal('81970'), Decimal('95295')))

    def test_no_figure(self):
        self.assertEqual(parse_salary('To be determined'), (None, None))
        self.assertEqual(parse_salary(''), (None, None))


class SplitLocationTests(SimpleTestCase):
    def test_city_and_province(self):
        self.assertEqual(split_location('Ottawa (Ontario)'), ('Ottawa', 'Ontario'))

    def test_multi_location_keeps_the_first(self):
        self.assertEqual(
            split_location('Ottawa (Ontario), Montréal Island (Québec)'), ('Ottawa', 'Ontario'),
        )

    def test_place_name_containing_of(self):
        self.assertEqual(
            split_location('Banff National Park of Canada (Alberta)'),
            ('Banff National Park of Canada', 'Alberta'),
        )

    def test_no_province(self):
        self.assertEqual(split_location('Various Locations'), ('Various Locations', ''))

    def test_empty(self):
        self.assertEqual(split_location(''), ('', ''))


class ParseDateTests(SimpleTestCase):
    def test_gc_closing_date_with_timezone(self):
        parsed = parse_gc_closing_date('Closing date: August 30, 2026 - 23:59, Pacific Time')
        self.assertEqual((parsed.year, parsed.month, parsed.day), (2026, 8, 30))
        self.assertEqual((parsed.hour, parsed.minute), (23, 59))
        self.assertIn('Vancouver', str(parsed.tzinfo))

    def test_gc_closing_date_defaults_to_eastern(self):
        parsed = parse_gc_closing_date('Closing date: August 30, 2026 - 23:59')
        self.assertIn('Toronto', str(parsed.tzinfo))

    def test_listing_iso_date_is_end_of_day_and_aware(self):
        parsed = parse_iso_date('Closing date: 2026-08-30')
        self.assertEqual((parsed.year, parsed.month, parsed.day), (2026, 8, 30))
        self.assertEqual((parsed.hour, parsed.minute), (23, 59))
        self.assertIsNotNone(parsed.tzinfo)

    def test_date_only(self):
        self.assertEqual(str(parse_date_only('Posted on 2026-08-18')), '2026-08-18')
        self.assertEqual(str(parse_date_only('August 18, 2026')), '2026-08-18')

    def test_unparseable(self):
        self.assertIsNone(parse_gc_closing_date(''))
        self.assertIsNone(parse_date_only('soon'))


class TruncateTests(SimpleTestCase):
    def test_fits_the_column(self):
        self.assertEqual(len(truncate('x' * 900, 500)), 500)

    def test_collapses_whitespace(self):
        self.assertEqual(truncate('  a   b  ', 500), 'a b')


class DeadlineProvenanceTests(SimpleTestCase):
    def test_explicit_zone_and_time_match_normalized_instant(self):
        raw = 'Closing date: August 30, 2026 - 23:59, Pacific Time'
        fields = deadline_fields(raw)
        self.assertEqual(fields['deadline_metadata']['raw_text'], raw)
        self.assertEqual(fields['deadline_metadata']['source_timezone'], 'Pacific Time')
        self.assertEqual(fields['deadline_metadata']['assumptions'], '')
        self.assertEqual(fields['apply_by'].isoformat(), '2026-08-30T23:59:00-07:00')

    def test_date_only_records_both_defaults_without_inventing_source_zone(self):
        fields = deadline_fields('2026-09-15')
        self.assertEqual(fields['deadline_metadata']['source_timezone'], '')
        self.assertIn('assumed America/Toronto', fields['deadline_metadata']['assumptions'])
        self.assertIn('assumed 23:59', fields['deadline_metadata']['assumptions'])

    def test_unparsed_and_missing_deadlines_remain_distinct(self):
        for raw in ('No closing date', '2026-02-30', 'August 30, 2026 - 25:00, Pacific Time'):
            with self.subTest(raw=raw):
                fields = deadline_fields(raw)
                self.assertIsNone(fields['apply_by'])
                self.assertEqual(fields['deadline_metadata']['raw_text'], raw)
                self.assertEqual(fields['deadline_metadata']['status'], 'unparsed')
        self.assertEqual(deadline_fields('')['deadline_metadata']['status'], 'missing')

    def test_iso_date_respects_supplied_time_and_zone(self):
        self.assertEqual(deadline_fields('2026-09-15 5:30 PM Eastern Time')['apply_by'].hour, 17)
        self.assertEqual(deadline_fields('2026-09-15 12:30 AM Eastern Time')['apply_by'].hour, 0)
        self.assertEqual(str(deadline_fields('2026-09-15 17:30 Pacific Time')['apply_by'].tzinfo), 'America/Vancouver')

    def test_detail_deadline_replaces_listing_even_when_unparseable(self):
        from govjobs.services.gc_jobs import to_posting_fields
        listing = dict(external_id='1', **deadline_fields('2026-09-15'))
        detail = deadline_fields('No closing date')
        fields = to_posting_fields(listing, detail)
        self.assertIsNone(fields['apply_by'])
        self.assertEqual(fields['deadline_metadata']['raw_text'], 'No closing date')
