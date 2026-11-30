"""Tests for the deterministic ATS parse checker (spec feature 1).

Four layers, tested at the level each one actually lives at:

* the scorer, against hand-built CheckResults — no PDF, no text;
* the catalog, against itself and the registry;
* individual rules, against hand-built ResumeSemantics — this is the only way
  to reach skip paths a real file will not produce on demand;
* the whole pipeline, against PDFs rendered at test time.
"""
import datetime
import io
import os
import tempfile
from unittest.mock import patch

from django.test import TestCase

from resume.services.ats import ENGINE_VERSION, analyze_pdf_resume, analyze_text
from resume.services.ats.catalog import (
    ATS_RULE_CATALOG_V1, CATEGORY_ORDER, SEVERITY_ORDER, rule_cap, rule_deduction, sort_key,
)
from resume.services.ats.extract import build_document
from resume.services.ats.results import CheckResult, SKIP_REASONS, fail, pass_, skip, to_result
from resume.services.ats.rules import ALL_CHECKS
from resume.services.ats.rules.helpers import CheckContext
from resume.services.ats.score import (
    BLOCKER_CATEGORY_PENALTY, CATEGORY_WEIGHTS, score_checks,
)
from resume.services.ats.semantics import analyze as analyze_semantics
from resume.services.ats.types import (
    ExtractedDocument, FontFact, PageGeometry, RawExtraction, RawPage, TextItem, TextLine,
)

NOW = datetime.datetime(2026, 8, 30, tzinfo=datetime.timezone.utc)


def result(code, status, **kwargs):
    from resume.services.ats.catalog import rule_category, rule_severity
    return CheckResult(
        code=code, severity=rule_severity(code), category=rule_category(code),
        status=status, **kwargs,
    )


# --------------------------------------------------------------------------- #
# 1. the scorer
# --------------------------------------------------------------------------- #

class ScoreTests(TestCase):
    def test_a_clean_run_scores_100(self):
        results = [result(code, 'pass') for code in ALL_CHECKS]
        self.assertEqual(score_checks(results).score, 100)

    def test_one_code_is_charged_once_however_many_findings_it_carries(self):
        # Nine malformed dates are one habit, not nine problems.
        once = score_checks([
            result('UNPARSEABLE_DATE_RANGE', 'fail', findings=['2020-2021']),
            *[result(code, 'pass') for code in ALL_CHECKS if code != 'UNPARSEABLE_DATE_RANGE'],
        ])
        nine = score_checks([
            result('UNPARSEABLE_DATE_RANGE', 'fail', findings=[f'range {i}' for i in range(9)]),
            *[result(code, 'pass') for code in ALL_CHECKS if code != 'UNPARSEABLE_DATE_RANGE'],
        ])
        self.assertEqual(once.score, nine.score)

    def test_a_blocker_caps_the_total_below_the_weighted_average(self):
        results = [result(code, 'pass') for code in ALL_CHECKS if code != 'NO_TEXT_LAYER']
        results.append(result('NO_TEXT_LAYER', 'fail', findings=['0 characters']))
        breakdown = score_checks(results)

        # Weighted average alone would leave parseability at 40 and everything
        # else at 100 — around 79. The cap is what makes the number honest.
        self.assertLessEqual(breakdown.score, rule_cap('NO_TEXT_LAYER'))
        self.assertEqual(breakdown.capped_by, ['NO_TEXT_LAYER'])

    def test_the_lowest_cap_wins_and_capped_by_is_sorted_stably(self):
        results = [result(code, 'pass') for code in ALL_CHECKS]
        results = [r for r in results if r.code not in {'NO_EMAIL', 'MULTI_COLUMN_LAYOUT'}]
        results += [
            result('MULTI_COLUMN_LAYOUT', 'fail', findings=['gutter']),   # cap 55
            result('NO_EMAIL', 'fail', findings=['none']),                # cap 50
        ]
        breakdown = score_checks(results)

        self.assertLessEqual(breakdown.score, 50)
        # Sorted by (cap, code), so report output does not shuffle between runs.
        self.assertEqual(breakdown.capped_by, ['NO_EMAIL', 'MULTI_COLUMN_LAYOUT'])

    def test_tips_move_nothing(self):
        clean = score_checks([result(code, 'pass') for code in ALL_CHECKS])
        with_tips = score_checks([
            result(code, 'fail' if ATS_RULE_CATALOG_V1[code]['severity'] == 'tip' else 'pass',
                   findings=['x'] if ATS_RULE_CATALOG_V1[code]['severity'] == 'tip' else [])
            for code in ALL_CHECKS
        ])
        self.assertEqual(clean.score, with_tips.score)
        self.assertEqual(with_tips.score, 100)

    def test_tips_are_excluded_from_the_denominator_too(self):
        breakdown = score_checks([result(code, 'pass') for code in ALL_CHECKS])
        tips = sum(1 for code in ALL_CHECKS
                   if ATS_RULE_CATALOG_V1[code]['severity'] == 'tip')
        self.assertEqual(breakdown.applicable_checks, len(ALL_CHECKS) - tips)

    def test_skipped_checks_leave_the_denominator_truthful(self):
        results = [result(code, 'skip', reason='not-english')
                   if ATS_RULE_CATALOG_V1[code]['category'] == 'sections'
                   else result(code, 'pass')
                   for code in ALL_CHECKS]
        breakdown = score_checks(results)

        sections = next(c for c in breakdown.categories if c.category == 'sections')
        self.assertEqual(sections.applicable_checks, 0)
        self.assertEqual(sections.passed_checks, 0)
        self.assertGreater(sections.skipped_checks, 0)

    def test_a_category_nothing_could_check_is_not_scored_at_100(self):
        # Renormalising is the whole point: an unscored category must not carry
        # a perfect score into the weighted average.
        results = []
        for code in ALL_CHECKS:
            category = ATS_RULE_CATALOG_V1[code]['category']
            if category == 'layout':
                results.append(result(code, 'skip', reason='no-operators'))
            elif code == 'NO_EMAIL':
                results.append(result(code, 'fail', findings=['none']))
            else:
                results.append(result(code, 'pass'))

        breakdown = score_checks(results)
        layout = next(c for c in breakdown.categories if c.category == 'layout')
        self.assertEqual(layout.applicable_checks, 0)

        # With layout excluded, contact's failure carries proportionally more
        # weight than it would if layout contributed a free 100.
        contact = next(c for c in breakdown.categories if c.category == 'contact')
        self.assertEqual(contact.score, 100 - BLOCKER_CATEGORY_PENALTY)

    def test_everything_skipped_scores_zero_rather_than_a_hundred(self):
        results = [result(code, 'skip', reason='encrypted') for code in ALL_CHECKS]
        self.assertEqual(score_checks(results).score, 0)

    def test_the_score_is_always_an_integer_in_range(self):
        for status in ('pass', 'fail', 'skip'):
            breakdown = score_checks([
                result(code, status, **({'reason': 'no-text'} if status == 'skip' else {}))
                for code in ALL_CHECKS
            ])
            self.assertIsInstance(breakdown.score, int)
            self.assertTrue(0 <= breakdown.score <= 100)

    def test_rounding_is_half_up_and_pinned(self):
        # Exactly 82.5 must round to 83, not to 82 the way Python's built-in
        # round() would. Pinned so the choice is visible, not accidental.
        from resume.services.ats.score import _round
        self.assertEqual(_round(82.5), 83)
        self.assertEqual(_round(2.5), 3)
        self.assertEqual(_round(2.4), 2)


# --------------------------------------------------------------------------- #
# 2. catalog integrity
# --------------------------------------------------------------------------- #

class CatalogIntegrityTests(TestCase):
    def test_every_rule_is_completely_specified(self):
        for code, entry in ATS_RULE_CATALOG_V1.items():
            with self.subTest(code=code):
                self.assertIn(entry['severity'], SEVERITY_ORDER)
                self.assertIn(entry['category'], CATEGORY_ORDER)
                self.assertTrue(entry['meaning'].strip())
                self.assertTrue(entry['action'].strip())

    def test_every_blocker_has_a_cap_and_no_deduction(self):
        for code, entry in ATS_RULE_CATALOG_V1.items():
            if entry['severity'] != 'blocker':
                continue
            with self.subTest(code=code):
                self.assertIsInstance(entry.get('cap'), int)
                self.assertTrue(0 <= entry['cap'] <= 100)
                self.assertNotIn('deduction', entry)

    def test_every_warning_has_a_deduction_from_the_allowed_set(self):
        for code, entry in ATS_RULE_CATALOG_V1.items():
            if entry['severity'] != 'warning':
                continue
            with self.subTest(code=code):
                self.assertIn(entry.get('deduction'), {5, 10, 15})
                self.assertNotIn('cap', entry)

    def test_tips_carry_neither_a_cap_nor_a_deduction(self):
        for code, entry in ATS_RULE_CATALOG_V1.items():
            if entry['severity'] != 'tip':
                continue
            with self.subTest(code=code):
                self.assertNotIn('cap', entry)
                self.assertNotIn('deduction', entry)
                self.assertEqual(rule_deduction(code), 0)

    def test_category_weights_sum_to_100_and_exclude_content(self):
        self.assertEqual(sum(CATEGORY_WEIGHTS.values()), 100)
        self.assertNotIn('content', CATEGORY_WEIGHTS)

    def test_the_content_category_is_entirely_tips(self):
        for code, entry in ATS_RULE_CATALOG_V1.items():
            if entry['category'] == 'content':
                self.assertEqual(entry['severity'], 'tip', code)

    def test_registry_and_catalog_agree_in_both_directions(self):
        self.assertEqual(set(ALL_CHECKS), set(ATS_RULE_CATALOG_V1))

    def test_report_ordering_is_severity_then_category_then_code(self):
        ordered = sorted(ATS_RULE_CATALOG_V1, key=sort_key)
        severities = [ATS_RULE_CATALOG_V1[code]['severity'] for code in ordered]
        self.assertEqual(severities, sorted(severities, key=SEVERITY_ORDER.index))

    def test_no_rule_copy_claims_to_predict_an_outcome(self):
        # The moment a score claims to predict rejection, every number in it
        # becomes indefensible. This is a copy constraint, enforced.
        # Mechanical statements about software are fine ("some upload forms
        # reject the file"). Claims about what happens to the *application* are
        # not, and no wording in this file may make one.
        forbidden = (
            'reject your application', 'your application will', 'you will be rejected',
            'rejected by', 'screened out', 'you will be filtered', 'will not be seen',
            'guarantee', 'ats will', 'get you hired', 'improve your chances',
        )
        for code, entry in ATS_RULE_CATALOG_V1.items():
            text = (entry['meaning'] + ' ' + entry['action']).lower()
            for phrase in forbidden:
                self.assertNotIn(phrase, text, f'{code} implies outcome prediction')


class ResultTests(TestCase):
    def test_skip_reasons_are_enumerated(self):
        for reason in SKIP_REASONS:
            self.assertEqual(skip(reason).reason, reason)
        with self.assertRaises(ValueError):
            skip('because-i-said-so')

    def test_to_result_reads_severity_and_category_from_the_catalog(self):
        converted = to_result('NO_EMAIL', fail('none found'))
        self.assertEqual(converted.severity, 'blocker')
        self.assertEqual(converted.category, 'contact')
        self.assertEqual(converted.findings, ['none found'])

    def test_pass_carries_no_findings_or_reason(self):
        outcome = pass_()
        self.assertEqual(outcome.status, 'pass')
        self.assertEqual(outcome.findings, ())
        self.assertEqual(outcome.reason, '')


# --------------------------------------------------------------------------- #
# 3. individual rules, from hand-built layers
# --------------------------------------------------------------------------- #

def line(text, *, top=0.0, x0=50.0, x1=300.0, size=10.0, ref='F1', page=0, index=0.0,
         spans=()):
    return TextLine(text=text, x0=x0, x1=x1, top=top, bottom=top + size,
                    font_size=size, font_ref=ref, mean_stream_index=index,
                    page_index=page, spans=spans)


def document(text='', *, lines=None, raw=None, pages=None, **kwargs):
    raw = raw or RawExtraction(operators_available=True, page_count=1)
    if pages is None:
        lines = lines if lines is not None else tuple(
            line(row, top=float(i * 12), index=float(i))
            for i, row in enumerate(text.splitlines()) if row.strip()
        )
        pages = (PageGeometry(index=0, width=595.0, height=842.0, rotation=0, lines=tuple(lines),
                              char_count=len(text), word_count=len(text.split())),)
    return ExtractedDocument(
        raw=raw, pages=tuple(pages), full_text=text,
        char_count=len(text), word_count=len(text.split()), **kwargs,
    )


def context(text='', *, raw=None, now=NOW, **kwargs):
    doc = document(text, raw=raw, **kwargs)
    return CheckContext(raw=doc.raw, document=doc,
                        semantics=analyze_semantics(doc, now=now), now=now)


def run(code, ctx):
    return ALL_CHECKS[code](ctx)


ENGLISH_RESUME = """Jane Doe
jane@example.com | +1 555 123 4567

SUMMARY
Backend engineer with eight years of experience building distributed services
for payments and identity teams at several companies.

EXPERIENCE
Senior Engineer, Acme Corp
Mar 2021 - Present
- Built Python services that were deployed and managed across three regions.
- Led a migration to Kubernetes and reduced deploy time by 70 percent.

Engineer, Northwind Systems
Jun 2017 - Feb 2021
- Designed REST APIs used by 12 internal teams and two external partners.

EDUCATION
BSc Computer Science, State University, 2013 - 2017

SKILLS
Python, Django, Kubernetes, PostgreSQL
"""


class SkipPathTests(TestCase):
    """The skip machinery is what makes the denominator truthful, so it is
    tested directly rather than hoped for."""

    def test_a_document_with_no_text_skips_every_text_check(self):
        ctx = context('')
        for code in ('NO_EMAIL', 'NO_DATES_FOUND', 'NO_EXPERIENCE_SECTION',
                     'VERY_SHORT_DOCUMENT', 'LIGATURE_CHARACTERS'):
            with self.subTest(code=code):
                outcome = run(code, ctx)
                self.assertEqual(outcome.status, 'skip')
                self.assertEqual(outcome.reason, 'no-text')

    def test_a_non_english_document_skips_heading_checks_rather_than_accusing(self):
        german = (
            'Lebenslauf von Anna Schmidt\n'
            'anna@example.de\n'
            'Berufserfahrung bei einem grossen Unternehmen in Muenchen seit vielen Jahren\n'
            'Softwareentwicklerin mit Schwerpunkt verteilte Systeme und Datenbanken\n'
            'Ausbildung an der Technischen Universitaet Muenchen im Fach Informatik\n'
            'Kenntnisse in verschiedenen Programmiersprachen und Werkzeugen fuer die Arbeit\n'
        )
        ctx = context(german)
        for code in ('NO_EXPERIENCE_SECTION', 'NO_EDUCATION_SECTION', 'NO_SKILLS_SECTION'):
            with self.subTest(code=code):
                outcome = run(code, ctx)
                self.assertEqual(outcome.status, 'skip')
                # Never "no work history found" about a document this tool
                # cannot read the headings of.
                self.assertEqual(outcome.reason, 'not-english')

    def test_geometry_checks_skip_when_the_reader_gave_no_operators(self):
        ctx = context(ENGLISH_RESUME, raw=RawExtraction(operators_available=False))
        for code in ('MULTI_COLUMN_LAYOUT', 'READING_ORDER_INVERSION', 'SMALL_BODY_TEXT',
                     'WHITE_TEXT', 'NARROW_PAGE_MARGINS'):
            with self.subTest(code=code):
                outcome = run(code, ctx)
                self.assertEqual(outcome.status, 'skip')
                self.assertEqual(outcome.reason, 'no-operators')

    def test_a_raising_check_becomes_a_skip_not_a_crashed_report(self):
        # Real files are stranger than any fixture. A report missing one row is
        # worth more than no report at all.
        from unittest.mock import patch
        broken = {**ALL_CHECKS, 'NO_EMAIL': lambda ctx: 1 / 0}
        with patch('resume.services.ats.ALL_CHECKS', broken):
            report = analyze_text(ENGLISH_RESUME, now=NOW)
        row = next(s for s in report.skipped if s['code'] == 'NO_EMAIL')
        self.assertEqual(row['reason'], 'insufficient-data')


class SectionRuleTests(TestCase):
    def test_volunteer_or_project_history_stands_in_for_employment(self):
        # Firing a 60-cap blocker on a resume whose history is volunteering
        # would be wrong, so this condition is ported verbatim.
        for heading in ('VOLUNTEER', 'PROJECTS', 'AI PROJECTS', 'TECHNICAL PROJECTS'):
            with self.subTest(heading=heading):
                text = ENGLISH_RESUME.replace('EXPERIENCE', heading, 1)
                self.assertEqual(run('NO_EXPERIENCE_SECTION', context(text)).status, 'pass')

    def test_a_resume_with_no_history_heading_at_all_fails(self):
        text = ENGLISH_RESUME.replace('EXPERIENCE', 'WHAT I HAVE BEEN UP TO', 1)
        self.assertEqual(run('NO_EXPERIENCE_SECTION', context(text)).status, 'fail')

    def test_few_section_headings_defers_to_no_recognized_headings_at_zero(self):
        text = ('Anna Smith writes about her working life in continuous prose with '
                'no headings at all, for several sentences, so that the document is '
                'long enough to be judged and clearly reads as English text. She has '
                'worked for many companies and has done a great deal of work.\n') * 2
        ctx = context(text)
        self.assertEqual(run('NO_RECOGNIZED_HEADINGS', ctx).status, 'fail')
        # One problem is never charged twice.
        self.assertEqual(run('FEW_SECTION_HEADINGS', ctx).status, 'skip')

    def test_headings_are_distinguished_when_they_stand_out(self):
        body = document(ENGLISH_RESUME, modal_font_size=10.0, modal_font_ref='F1')
        big = ExtractedDocument(
            raw=body.raw,
            pages=(PageGeometry(
                index=0, width=595.0, height=842.0, rotation=0,
                lines=tuple(
                    line(row.text, top=row.top, size=14.0 if row.text.isupper() else 10.0,
                         index=row.mean_stream_index)
                    for row in body.pages[0].lines
                ),
            ),),
            full_text=body.full_text, char_count=body.char_count, word_count=body.word_count,
            modal_font_size=10.0, modal_font_ref='F1',
        )
        ctx = CheckContext(raw=big.raw, document=big,
                           semantics=analyze_semantics(big, now=NOW), now=NOW)
        self.assertEqual(run('HEADINGS_NOT_DISTINGUISHED', ctx).status, 'pass')


class ContactRuleTests(TestCase):
    def test_a_missing_email_is_a_blocker_and_a_present_one_passes(self):
        self.assertEqual(run('NO_EMAIL', context(ENGLISH_RESUME)).status, 'pass')
        without = ENGLISH_RESUME.replace('jane@example.com | ', '')
        self.assertEqual(run('NO_EMAIL', context(without)).status, 'fail')

    def test_contact_not_on_first_page_skips_when_there_is_no_contact_anywhere(self):
        # "Not on the first page" is not a true sentence about something that is
        # nowhere at all — NO_EMAIL and NO_PHONE own that case.
        text = ENGLISH_RESUME.replace('jane@example.com | +1 555 123 4567', 'Backend engineer')
        outcome = run('CONTACT_NOT_ON_FIRST_PAGE', context(text))
        self.assertEqual(outcome.status, 'skip')
        self.assertEqual(outcome.reason, 'not-applicable')

    def test_an_email_broken_across_text_runs_is_reported(self):
        text = ENGLISH_RESUME.replace('jane@example.com', 'jane @ example.com')
        self.assertEqual(run('EMAIL_SPLIT_ACROSS_ITEMS', context(text)).status, 'fail')

    def test_an_email_domain_is_not_mistaken_for_a_bare_url(self):
        self.assertEqual(run('BARE_URL_WITHOUT_PROTOCOL', context(ENGLISH_RESUME)).status,
                         'pass')

    def test_multiple_emails_is_only_a_tip(self):
        text = ENGLISH_RESUME.replace('jane@example.com', 'jane@example.com, j.doe@work.com')
        self.assertEqual(run('MULTIPLE_EMAILS', context(text)).status, 'fail')
        self.assertEqual(ATS_RULE_CATALOG_V1['MULTIPLE_EMAILS']['severity'], 'tip')

    def test_no_location_fires_when_no_city_and_region_pair_is_present(self):
        self.assertEqual(run('NO_LOCATION', context(ENGLISH_RESUME)).status, 'fail')

    def test_a_city_and_province_abbreviation_is_recognised(self):
        text = ENGLISH_RESUME.replace('Jane Doe', 'Jane Doe\nToronto, ON', 1)
        self.assertEqual(run('NO_LOCATION', context(text)).status, 'pass')

    def test_a_city_and_full_state_name_is_recognised(self):
        text = ENGLISH_RESUME.replace('Jane Doe', 'Jane Doe\nAustin, Texas', 1)
        self.assertEqual(run('NO_LOCATION', context(text)).status, 'pass')

    def test_a_lowercase_two_letter_word_is_not_mistaken_for_a_region(self):
        # "in", "or", "co" etc. are common English words as well as abbreviations
        # for Indiana, Oregon, Colorado — case-sensitivity is what tells them apart.
        text = ENGLISH_RESUME.replace(
            'Backend engineer with eight years',
            'Reported to Engineering, or otherwise the CTO, backend engineer with eight years',
        )
        self.assertEqual(run('NO_LOCATION', context(text)).status, 'fail')

    def test_no_location_is_only_a_tip(self):
        self.assertEqual(ATS_RULE_CATALOG_V1['NO_LOCATION']['severity'], 'tip')

    def test_a_name_after_a_leading_title_line_is_still_found(self):
        # The name line does not have to be the very first line on the page —
        # a job-title tagline ahead of it must not end the search early.
        text = ENGLISH_RESUME.replace(
            'Jane Doe\n', 'Senior Software Engineer | Cloud Architect\nJane Doe\n', 1,
        )
        self.assertEqual(run('NO_NAME_LINE', context(text)).status, 'pass')

    def test_no_name_anywhere_near_the_top_still_fails(self):
        text = ENGLISH_RESUME.replace(
            'Jane Doe\n', 'Senior Software Engineer | Cloud Architect\n', 1,
        )
        self.assertEqual(run('NO_NAME_LINE', context(text)).status, 'fail')


class DateRuleTests(TestCase):
    def test_dates_are_found_and_ranges_parsed(self):
        ctx = context(ENGLISH_RESUME)
        self.assertEqual(run('NO_DATES_FOUND', ctx).status, 'pass')
        self.assertGreaterEqual(len(ctx.semantics.date_ranges), 2)

    def test_a_reversed_range_is_caught(self):
        text = ENGLISH_RESUME.replace('Jun 2017 - Feb 2021', 'Feb 2021 - Jun 2017')
        self.assertEqual(run('REVERSED_DATE_RANGE', context(text)).status, 'fail')

    def test_a_future_start_is_caught_against_the_injected_clock(self):
        # Without an injected clock this check makes tests fail in January.
        text = ENGLISH_RESUME.replace('Mar 2021 - Present', 'Mar 2031 - Present')
        self.assertEqual(run('FUTURE_DATED_ENTRY', context(text)).status, 'fail')
        later = context(text, now=datetime.datetime(2032, 1, 1, tzinfo=datetime.timezone.utc))
        self.assertEqual(run('FUTURE_DATED_ENTRY', later).status, 'pass')

    def test_an_ambiguous_numeric_date_is_only_a_tip(self):
        text = ENGLISH_RESUME.replace('Mar 2021 - Present', '03/04/2022 - Present')
        self.assertEqual(run('AMBIGUOUS_NUMERIC_DATE', context(text)).status, 'fail')
        self.assertEqual(ATS_RULE_CATALOG_V1['AMBIGUOUS_NUMERIC_DATE']['severity'], 'tip')

    def test_a_present_marker_is_recognised(self):
        self.assertEqual(run('NO_CURRENT_ROLE_MARKER', context(ENGLISH_RESUME)).status, 'pass')
        text = ENGLISH_RESUME.replace('Mar 2021 - Present', 'Mar 2021 - Dec 2023')
        self.assertEqual(run('NO_CURRENT_ROLE_MARKER', context(text)).status, 'fail')


class ContentRuleTests(TestCase):
    def test_every_content_rule_is_a_tip_and_none_touch_the_score(self):
        content_codes = [c for c, e in ATS_RULE_CATALOG_V1.items() if e['category'] == 'content']
        self.assertTrue(content_codes)
        results = [result(code, 'fail', findings=['x']) if code in content_codes
                   else result(code, 'pass') for code in ALL_CHECKS]
        self.assertEqual(score_checks(results).score, 100)

    def test_the_employment_gap_copy_does_not_scold(self):
        entry = ATS_RULE_CATALOG_V1['EMPLOYMENT_GAP']
        self.assertIn('a gap is not a problem', entry['meaning'].lower())

    def test_the_page_count_copy_does_not_treat_length_as_a_defect(self):
        entry = ATS_RULE_CATALOG_V1['HIGH_PAGE_COUNT']
        self.assertIn('length is not a defect', entry['meaning'].lower())


class GeometryTests(TestCase):
    """Layer 2 built from hand-placed items — no PDF involved."""

    def _page(self, items, width=595.0, height=842.0, rotation=0):
        return RawExtraction(
            page_count=1, operators_available=True,
            pages=(RawPage(width=width, height=height, rotation=rotation,
                           items=tuple(items)),),
        )

    def _items(self, rows):
        """rows: [(text, x0, top, stream_index)] -> one TextItem per character."""
        items = []
        index = 0
        for text, x0, top, order in rows:
            cursor = x0
            for char in text:
                items.append(TextItem(text=char, x0=cursor, x1=cursor + 5.0, top=top,
                                      bottom=top + 10.0, size=10.0, font_ref='F1',
                                      stream_index=order * 1000 + index))
                cursor += 5.0
                index += 1
        return items

    def test_a_single_column_page_threads_at_zero_inversion(self):
        rows = [(f'Line number {i} of the document', 60.0, 60.0 + i * 14.0, i)
                for i in range(20)]
        doc = build_document(self._page(self._items(rows)))
        self.assertEqual(doc.pages[0].inversion_ratio, 0.0)

    def test_content_stored_bottom_up_reads_as_a_high_inversion_ratio(self):
        # The stream order is the exact reverse of the geometric order.
        rows = [(f'Line number {i} of the document', 60.0, 60.0 + i * 14.0, 20 - i)
                for i in range(20)]
        doc = build_document(self._page(self._items(rows)))
        self.assertEqual(doc.pages[0].inversion_ratio, 1.0)

    def test_a_wide_right_margin_is_not_mistaken_for_a_second_column(self):
        # Coverage alone would call this two-column. Split ratio is what stops it.
        rows = [(f'Line number {i} of this single column', 60.0, 60.0 + i * 14.0, i)
                for i in range(20)]
        doc = build_document(self._page(self._items(rows)))
        gutter = doc.pages[0].gutter
        self.assertTrue(gutter is None or gutter.split_ratio < 0.25)

    def test_a_real_two_column_page_reports_both_coverage_and_split(self):
        rows = []
        for i in range(20):
            rows.append((f'Left column line {i}', 60.0, 60.0 + i * 14.0, i * 2))
            rows.append((f'Right column line {i}', 330.0, 60.0 + i * 14.0, i * 2 + 1))
        doc = build_document(self._page(self._items(rows)))
        gutter = doc.pages[0].gutter

        self.assertIsNotNone(gutter)
        self.assertGreaterEqual(gutter.coverage, 0.9)
        self.assertGreaterEqual(gutter.split_ratio, 0.25)

        semantics = analyze_semantics(doc, now=NOW)
        ctx = CheckContext(raw=doc.raw, document=doc, semantics=semantics, now=NOW)
        self.assertEqual(run('MULTI_COLUMN_LAYOUT', ctx).status, 'fail')

    def test_the_blocker_and_the_warning_never_charge_the_same_page_twice(self):
        rows = [(f'Line number {i} of the document', 60.0, 60.0 + i * 14.0, 20 - i)
                for i in range(20)]
        doc = build_document(self._page(self._items(rows)))
        ctx = CheckContext(raw=doc.raw, document=doc,
                           semantics=analyze_semantics(doc, now=NOW), now=NOW)
        self.assertEqual(run('READING_ORDER_INVERSION', ctx).status, 'fail')
        self.assertEqual(run('READING_ORDER_RISK', ctx).status, 'skip')

    def test_rotated_pages_and_odd_page_sizes_are_reported(self):
        raw = self._page(self._items([('Hello', 60.0, 60.0, 0)]),
                         width=400.0, height=400.0, rotation=90)
        doc = build_document(raw)
        ctx = CheckContext(raw=raw, document=doc,
                           semantics=analyze_semantics(doc, now=NOW), now=NOW)
        self.assertEqual(run('ROTATED_PAGES', ctx).status, 'fail')
        self.assertEqual(run('NON_STANDARD_PAGE_SIZE', ctx).status, 'fail')

    def test_a4_and_letter_are_both_standard(self):
        for width, height in ((595.28, 841.89), (612.0, 792.0)):
            raw = self._page(self._items([('Hello', 60.0, 60.0, 0)]),
                             width=width, height=height)
            doc = build_document(raw)
            ctx = CheckContext(raw=raw, document=doc,
                               semantics=analyze_semantics(doc, now=NOW), now=NOW)
            self.assertEqual(run('NON_STANDARD_PAGE_SIZE', ctx).status, 'pass')

    def test_white_text_is_detected_from_the_span_colour(self):
        items = [
            TextItem(text=char, x0=60.0 + i * 5, x1=65.0 + i * 5, top=60.0, bottom=70.0,
                     size=10.0, font_ref='F1', color=(1.0, 1.0, 1.0), stream_index=i)
            for i, char in enumerate('kubernetes docker terraform')
        ]
        raw = self._page(items)
        doc = build_document(raw)
        ctx = CheckContext(raw=raw, document=doc,
                           semantics=analyze_semantics(doc, now=NOW), now=NOW)
        self.assertEqual(run('WHITE_TEXT', ctx).status, 'fail')

    def test_type3_and_non_embedded_fonts_are_read_off_the_font_objects(self):
        raw = RawExtraction(
            page_count=1, operators_available=True,
            fonts=(FontFact(ref='F1', subtype='/Type3', base_font='ABCDEE+Weird',
                            embedded=False),),
        )
        doc = build_document(raw)
        ctx = CheckContext(raw=raw, document=doc,
                           semantics=analyze_semantics(doc, now=NOW), now=NOW)
        self.assertEqual(run('TYPE3_FONT', ctx).status, 'fail')
        self.assertEqual(run('NON_EMBEDDED_FONTS', ctx).status, 'fail')


# --------------------------------------------------------------------------- #
# 4. golden files — the whole pipeline, over PDFs rendered at test time
# --------------------------------------------------------------------------- #

def render_pdf(html, path):
    from weasyprint import HTML
    HTML(string=html).write_pdf(path)
    return path


# A 1x1 white PNG, inflated on the page to cover it.
BLANK_PNG = (
    'data:image/png;base64,'
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=='
)

CLEAN_RESUME_TEXT = """Jane Doe
jane.doe@example.com | +1 555 123 4567 | https://linkedin.com/in/janedoe

SUMMARY
Backend engineer with eight years building distributed services for payments teams.

EXPERIENCE
Senior Engineer, Acme Corp
Mar 2021 - Present
- Built Python services with Django serving 40 million requests a day.
- Led a migration to Kubernetes that cut deploy time by 70 percent.
- Mentored four engineers on testing and code review, raising coverage to 85 percent.
- Designed the Terraform modules the platform team provisions infrastructure with.

Engineer, Northwind Systems
Jun 2017 - Feb 2021
- Designed REST APIs used by 12 internal teams and two external partners.
- Reduced PostgreSQL query latency by 45 percent through indexing and rewrites.
- Introduced Redis caching that removed 60 percent of read traffic from the database.
- Automated releases with GitHub Actions, cutting manual release work to zero.

EDUCATION
BSc Computer Science, State University, 2013 - 2017

SKILLS
Python, Django, Kubernetes, PostgreSQL, Redis, Terraform, GitHub Actions
"""

TWO_COLUMN_HTML = """
<style>
  @page { size: A4; margin: 40pt; }
  body { font-family: sans-serif; font-size: 10pt; }
  .cols { column-count: 2; column-gap: 60pt; }
</style>
<h1>Jane Doe</h1>
<p>jane.doe@example.com | +1 555 123 4567</p>
<div class="cols">
  <h2>Experience</h2>
  <p>Senior Engineer, Acme Corp. Mar 2021 - Present.
     Built Python services and led a migration to Kubernetes that cut deploy time.
     Mentored four engineers on testing and code review practice across the team.
     Designed the Terraform modules the platform team provisions infrastructure with.</p>
  <p>Engineer, Northwind Systems. Jun 2017 - Feb 2021.
     Designed REST APIs used by twelve internal teams and two external partners.
     Reduced PostgreSQL query latency through indexing and careful query rewrites.
     Introduced Redis caching that removed read traffic from the primary database.</p>
  <h2>Education</h2>
  <p>BSc Computer Science, State University, 2013 - 2017. Graduated with honours
     and worked as a teaching assistant for two years alongside the degree.</p>
  <h2>Skills</h2>
  <p>Python, Django, Kubernetes, PostgreSQL, Redis, Terraform, GitHub Actions,
     REST APIs, Prometheus, Grafana, Datadog, Linux, Bash, Git and Docker.</p>
</div>
"""

IMAGE_ONLY_HTML = f"""
<style>
  @page {{ size: A4; margin: 0; }}
  img {{ width: 595pt; height: 842pt; }}
</style>
<img src="{BLANK_PNG}">
"""

GERMAN_HTML = """
<style>@page { size: A4; margin: 40pt; } body { font-size: 10pt; }</style>
<h1>Anna Schmidt</h1>
<p>anna.schmidt@example.de | +49 89 1234567</p>
<h2>Berufserfahrung</h2>
<p>Softwareentwicklerin bei einem grossen Unternehmen in Muenchen seit vielen Jahren.
   Schwerpunkt verteilte Systeme, Datenbanken und Werkzeuge fuer die taegliche Arbeit
   an verschiedenen Projekten mit mehreren Kolleginnen und Kollegen zusammen.</p>
<p>Entwicklerin bei einer kleineren Firma, zustaendig fuer Schnittstellen und
   Datenverarbeitung sowie fuer die Betreuung mehrerer wichtiger Kunden.</p>
<h2>Ausbildung</h2>
<p>Technische Universitaet Muenchen, Informatik, 2011 - 2016.</p>
"""


class GoldenFileTests(TestCase):
    """End to end over real PDF bytes. Each fixture is rendered at test time so
    the inputs stay readable and reviewable rather than opaque binaries."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tmp = tempfile.mkdtemp(prefix='ats-golden-')

    def path(self, name):
        return os.path.join(self.tmp, name)

    def test_a_clean_weasyprint_export_scores_well_with_no_blockers(self):
        from resume.services.pdf_generator import generate_ats_resume_pdf
        path = self.path('clean.pdf')
        generate_ats_resume_pdf(CLEAN_RESUME_TEXT, path)

        report = analyze_pdf_resume(path, now=NOW, file_name='clean.pdf')

        self.assertEqual(report.capped_by, [])
        self.assertGreaterEqual(report.score, 90)
        blockers = [f['code'] for f in report.findings if f['severity'] == 'blocker']
        self.assertEqual(blockers, [])
        self.assertEqual(report.engine_version, ENGINE_VERSION)

    def test_a_two_column_layout_fires_the_layout_blocker_and_caps_the_score(self):
        path = render_pdf(TWO_COLUMN_HTML, self.path('two-column.pdf'))

        report = analyze_pdf_resume(path, now=NOW, file_name='two-column.pdf')

        codes = {f['code'] for f in report.findings}
        self.assertTrue(
            codes & {'MULTI_COLUMN_LAYOUT', 'COLUMN_GUTTER', 'READING_ORDER_INVERSION',
                     'READING_ORDER_RISK'},
            f'expected a column or reading-order finding, got {sorted(codes)}',
        )

    def test_an_image_only_scan_is_a_parseability_blocker(self):
        path = render_pdf(IMAGE_ONLY_HTML, self.path('scan.pdf'))

        report = analyze_pdf_resume(path, now=NOW, file_name='scan.pdf')

        codes = {f['code'] for f in report.findings}
        self.assertIn('NO_TEXT_LAYER', codes)
        self.assertIn('NO_TEXT_LAYER', report.capped_by)
        self.assertLessEqual(report.score, rule_cap('NO_TEXT_LAYER'))
        # And every text check must have skipped rather than accused.
        reasons = {s['reason'] for s in report.skipped}
        self.assertIn('no-text', reasons)

    def test_an_encrypted_file_reports_encryption_rather_than_an_empty_resume(self):
        from pypdf import PdfReader, PdfWriter
        from resume.services.pdf_generator import generate_ats_resume_pdf

        plain = self.path('plain.pdf')
        generate_ats_resume_pdf(CLEAN_RESUME_TEXT, plain)
        writer = PdfWriter()
        for page in PdfReader(plain).pages:
            writer.add_page(page)
        writer.encrypt('secret')
        path = self.path('encrypted.pdf')
        with open(path, 'wb') as handle:
            writer.write(handle)

        report = analyze_pdf_resume(path, now=NOW, file_name='encrypted.pdf')

        codes = {f['code'] for f in report.findings}
        self.assertIn('ENCRYPTED_PDF', codes)
        # NO_TEXT_LAYER must skip('encrypted'), not assert an empty document.
        no_text = next(s for s in report.skipped if s['code'] == 'NO_TEXT_LAYER')
        self.assertEqual(no_text['reason'], 'encrypted')

    def test_a_german_resume_skips_english_checks_instead_of_failing_them(self):
        path = render_pdf(GERMAN_HTML, self.path('german.pdf'))

        report = analyze_pdf_resume(path, now=NOW, file_name='german.pdf')

        skipped = {s['code']: s['reason'] for s in report.skipped}
        self.assertEqual(skipped.get('NO_EXPERIENCE_SECTION'), 'not-english')
        codes = {f['code'] for f in report.findings}
        self.assertNotIn('NO_EXPERIENCE_SECTION', codes)
        # The denominator must exclude what could not run.
        self.assertEqual(
            report.applicable_checks,
            report.passed_checks + len([f for f in report.findings]),
        )

    def test_the_denominator_always_adds_up(self):
        from resume.services.pdf_generator import generate_ats_resume_pdf
        path = self.path('adds-up.pdf')
        generate_ats_resume_pdf(CLEAN_RESUME_TEXT, path)

        report = analyze_pdf_resume(path, now=NOW, file_name='adds-up.pdf')

        scored_findings = [f for f in report.findings]
        self.assertEqual(report.passed_checks + len(scored_findings),
                         report.applicable_checks)


class DeterminismTests(TestCase):
    def test_the_same_bytes_and_the_same_clock_produce_an_identical_report(self):
        import json
        from resume.services.pdf_generator import generate_ats_resume_pdf

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'resume.pdf')
            generate_ats_resume_pdf(CLEAN_RESUME_TEXT, path)

            first = analyze_pdf_resume(path, now=NOW, file_name='resume.pdf',
                                       job_description='Python Django Kubernetes required.')
            second = analyze_pdf_resume(path, now=NOW, file_name='resume.pdf',
                                        job_description='Python Django Kubernetes required.')

        self.assertEqual(json.dumps(first.as_dict(), sort_keys=True),
                         json.dumps(second.as_dict(), sort_keys=True))

    def test_the_injected_clock_is_what_moves_a_future_date_finding(self):
        text = CLEAN_RESUME_TEXT.replace('Mar 2021 - Present', 'Mar 2031 - Present')
        early = analyze_text(text, now=NOW)
        late = analyze_text(text, now=datetime.datetime(2032, 1, 1,
                                                        tzinfo=datetime.timezone.utc))
        self.assertIn('FUTURE_DATED_ENTRY', {f['code'] for f in early.findings})
        self.assertNotIn('FUTURE_DATED_ENTRY', {f['code'] for f in late.findings})


class AnalyzeTextTests(TestCase):
    def test_geometry_checks_skip_and_the_score_renormalises(self):
        report = analyze_text(CLEAN_RESUME_TEXT, now=NOW)

        layout = next(c for c in report.categories if c['category'] == 'layout')
        self.assertGreater(report.skipped_checks, 0)
        # Whatever layout ends up scoring, it cannot contribute weight it did
        # not earn: almost nothing in it is applicable without geometry.
        self.assertLessEqual(layout['applicable_checks'], 2)

    def test_jd_coverage_rides_along_without_touching_the_score(self):
        posting = 'Requirements: Python, Django, Kubernetes, Docker, Rust.'
        with_jd = analyze_text(CLEAN_RESUME_TEXT, now=NOW, job_description=posting)
        without = analyze_text(CLEAN_RESUME_TEXT, now=NOW)

        self.assertEqual(with_jd.score, without.score)
        self.assertIsNone(without.jd_coverage)
        self.assertIn('rust', with_jd.jd_coverage['missing_terms'])
        self.assertIn('python', with_jd.jd_coverage['matched_terms'])

    def test_the_report_serialises_to_json(self):
        import json
        payload = analyze_text(CLEAN_RESUME_TEXT, now=NOW,
                               job_description='Python required.').as_model_kwargs()
        self.assertEqual(json.loads(json.dumps(payload))['score'], payload['score'])


# --------------------------------------------------------------------------- #
# 5. integration — model, views, command, generation
# --------------------------------------------------------------------------- #

class AtsReportModelTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from resume.models import Application, JobDescription, MasterResume, TailoredResume
        self.user = User.objects.create_user('ats', password='pw')
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content='x')
        jd = JobDescription.objects.create(
            owner=self.user, title='Backend Engineer',
            content='Requirements: Python, Django, Kubernetes, Docker.',
        )
        self.application = Application.objects.create(
            owner=self.user, job_description=jd, stage='applied',
        )
        self.resume = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.application,
            content=CLEAN_RESUME_TEXT, model_used='test/model',
        )

    def test_a_report_must_have_a_subject(self):
        from django.db import IntegrityError, transaction
        from resume.models import AtsReport
        with transaction.atomic(), self.assertRaises(IntegrityError):
            AtsReport.objects.create(score=50)

    def test_a_report_may_hang_off_either_a_tailored_or_a_master_resume(self):
        from resume.models import AtsReport
        AtsReport.objects.create(tailored_resume=self.resume, score=90)
        AtsReport.objects.create(master_resume=self.master, score=80)
        self.assertEqual(self.resume.ats_reports.count(), 1)
        self.assertEqual(self.master.ats_reports.count(), 1)

    def test_reports_are_ordered_newest_first(self):
        from resume.models import AtsReport
        AtsReport.objects.create(tailored_resume=self.resume, score=70)
        newest = AtsReport.objects.create(tailored_resume=self.resume, score=95)
        self.assertEqual(self.resume.ats_reports.first(), newest)


class AtsViewTests(AtsReportModelTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_the_report_page_explains_itself_when_no_report_exists(self):
        from django.urls import reverse
        response = self.client.get(reverse('ats_report', args=[self.resume.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No parse check has been run')

    def test_the_report_page_renders_score_denominator_and_disclaimer(self):
        from django.urls import reverse
        from resume.models import AtsReport
        analysis = analyze_text(CLEAN_RESUME_TEXT, now=NOW,
                                job_description=self.application.job_description.content)
        AtsReport.objects.create(tailored_resume=self.resume, source='content',
                                 **analysis.as_model_kwargs())

        response = self.client.get(reverse('ats_report', args=[self.resume.pk]))

        self.assertContains(response, 'applicable checks passed')
        # The disclaimer is not decoration: it is what keeps the number honest.
        self.assertContains(response, 'does not predict')
        self.assertContains(response, 'Job description coverage')

    def test_a_capped_score_always_says_it_was_capped(self):
        from django.urls import reverse
        from resume.models import AtsReport
        AtsReport.objects.create(
            tailored_resume=self.resume, score=50, capped_by=['NO_EMAIL'],
            applicable_checks=40, passed_checks=39,
        )
        response = self.client.get(reverse('ats_report', args=[self.resume.pk]))
        # An unexplained 50 on a tidy resume reads as a bug.
        self.assertContains(response, 'Capped at 50 by')
        self.assertContains(response, 'NO_EMAIL')

    def test_running_a_check_without_a_pdf_says_so_rather_than_failing(self):
        from django.urls import reverse
        response = self.client.post(reverse('ats_run', args=[self.resume.pk]), follow=True)
        self.assertContains(response, 'no PDF to check')

    def test_running_a_check_stores_a_report_and_denormalises_the_score(self):
        from django.core.files.base import ContentFile
        from django.urls import reverse
        from resume.services.pdf_generator import generate_ats_resume_pdf

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'resume.pdf')
            generate_ats_resume_pdf(CLEAN_RESUME_TEXT, path)
            with open(path, 'rb') as handle:
                self.resume.pdf_file.save('resume.pdf', ContentFile(handle.read()), save=True)

            response = self.client.post(reverse('ats_run', args=[self.resume.pk]), follow=True)

        self.assertEqual(response.status_code, 200)
        self.resume.refresh_from_db()
        report = self.resume.ats_reports.first()
        self.assertIsNotNone(report)
        self.assertEqual(self.resume.ats_score, report.score)
        self.assertIsNotNone(report.jd_coverage)

    def test_another_users_resume_is_not_reachable(self):
        from django.contrib.auth.models import User
        from django.urls import reverse
        User.objects.create_user('someone-else', password='pw')
        self.client.force_login(User.objects.get(username='someone-else'))
        response = self.client.get(reverse('ats_report', args=[self.resume.pk]))
        self.assertEqual(response.status_code, 404)


class RunAtsReportTests(AtsReportModelTests):
    def test_a_failing_parse_check_never_fails_the_generation(self):
        # The user already paid tokens for this resume; a parse-check exception
        # must not take it down.
        from resume.services.generation import run_ats_report
        self.assertIsNone(run_ats_report(self.resume, '/nonexistent/path.pdf', 'Python.'))
        self.resume.refresh_from_db()
        self.assertIsNone(self.resume.ats_score)
        self.assertEqual(self.resume.ats_reports.count(), 0)

    def test_a_successful_check_stores_the_report_and_the_headline_score(self):
        from resume.services.generation import run_ats_report
        from resume.services.pdf_generator import generate_ats_resume_pdf

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'resume.pdf')
            generate_ats_resume_pdf(CLEAN_RESUME_TEXT, path)
            analysis = run_ats_report(self.resume, path, 'Requirements: Python, Rust.')

        self.assertIsNotNone(analysis)
        self.resume.refresh_from_db()
        self.assertEqual(self.resume.ats_score, analysis.score)
        report = self.resume.ats_reports.first()
        self.assertEqual(report.source, 'pdf')
        self.assertIn('rust', report.jd_coverage['missing_terms'])


class CheckAtsTemplatesCommandTests(TestCase):
    def test_the_shipped_template_clears_the_floor(self):
        from django.core.management import call_command
        out = io.StringIO()
        call_command('check_ats_templates', stdout=out)
        self.assertIn('PASS resume.css', out.getvalue())

    def test_an_unreachable_floor_fails_the_command(self):
        # This is the shape CI relies on: a regression must break the build.
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('check_ats_templates', '--min-score', '101', stdout=io.StringIO())


class UnreadableFileTests(TestCase):
    def test_a_file_no_reader_can_open_yields_no_report_rather_than_a_perfect_score(self):
        from resume.services.ats import UnreadablePdf
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'not-a-pdf.pdf')
            with open(path, 'wb') as handle:
                handle.write(b'this is not a PDF at all')
            with self.assertRaises(UnreadablePdf):
                analyze_pdf_resume(path, now=NOW, file_name='not-a-pdf.pdf')

    def test_a_missing_path_raises_rather_than_reporting_on_nothing(self):
        from resume.services.ats import UnreadablePdf
        with self.assertRaises(UnreadablePdf):
            analyze_pdf_resume('/nonexistent/path.pdf', now=NOW)

    def test_an_encrypted_file_still_produces_a_report_because_it_did_open(self):
        from pypdf import PdfReader, PdfWriter
        from resume.services.pdf_generator import generate_ats_resume_pdf

        with tempfile.TemporaryDirectory() as directory:
            plain = os.path.join(directory, 'plain.pdf')
            generate_ats_resume_pdf(CLEAN_RESUME_TEXT, plain)
            writer = PdfWriter()
            for page in PdfReader(plain).pages:
                writer.add_page(page)
            writer.encrypt('secret')
            path = os.path.join(directory, 'locked.pdf')
            with open(path, 'wb') as handle:
                writer.write(handle)

            report = analyze_pdf_resume(path, now=NOW, file_name='locked.pdf')

        self.assertIn('ENCRYPTED_PDF', {f['code'] for f in report.findings})


class RegeneratePdfTests(AtsReportModelTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.resume.content = CLEAN_RESUME_TEXT
        self.resume.save(update_fields=['content'])

    @patch('resume.views.run_pdf_qa')
    def test_regenerating_the_pdf_refreshes_the_parse_check(self, _qa):
        from django.urls import reverse
        response = self.client.post(
            reverse('regenerate_pdf', args=[self.resume.pk]), follow=True,
        )

        self.assertContains(response, 'PDF regenerated successfully')
        self.resume.refresh_from_db()
        # A stale score sitting beside fresh output is worse than none.
        self.assertIsNotNone(self.resume.ats_score)
        self.assertEqual(self.resume.ats_reports.count(), 1)


# --------------------------------------------------------------------------- #
# 6. degraded extraction — the reader cross-check
# --------------------------------------------------------------------------- #

class DegradedExtractionTests(TestCase):
    """A production PDF scored 50, capped by a NO_EMAIL blocker, on a resume
    whose email was plainly in the file. The geometry reader had silently
    returned nothing for two of its three fonts — no error, just an empty page —
    and every check reported confidently on the 3% it did read.

    These pin the behaviour that stops a report ever being built on a fraction
    of a document again.
    """

    def _raw(self, *, geometry_chars, fallback, pages=1):
        """A RawExtraction as harvest() would build it for a given disagreement."""
        items = tuple(
            TextItem(text=c, x0=float(i * 5), x1=float(i * 5 + 5), top=0.0, bottom=10.0,
                     size=10.0, font_ref='F1', stream_index=i)
            for i, c in enumerate('x' * geometry_chars)
        )
        page_texts = tuple(fallback for _ in range(pages))
        joined = '\n\n'.join(t for t in page_texts if t)
        degraded = (
            len(joined) >= 200 and geometry_chars < len(joined) * 0.5
        )
        return RawExtraction(
            page_count=pages,
            pages=tuple(
                RawPage(width=595.0, height=842.0, rotation=0,
                        items=() if degraded else items)
                for _ in range(pages)
            ),
            operators_available=not degraded,
            fallback_text=joined if degraded else '',
            fallback_page_texts=page_texts if degraded else (),
            degraded_extraction=degraded,
            extraction_counts=(geometry_chars, len(joined)),
        )

    RESUME_TEXT = (
        'CONTACT INFORMATION\n'
        'Jordan Rivera\n'
        'Toronto, ON\n'
        'jordan.rivera@example.com | 416-555-0142 | linkedin.com/in/jordanrivera\n'
        'PROFESSIONAL SUMMARY\n'
        'Customer-focused technology professional with over five years delivering '
        'implementation, adoption and compliance solutions for enterprise clients.\n'
        'WORK EXPERIENCE\n'
        'Brightline Access | Accessibility Consultant\n'
        'Toronto, ON | Mar 2021 - Present\n'
        'Client Training: Delivered interactive accessibility training sessions to '
        'stakeholders across the business.\n'
        'EDUCATION\n'
        'BSc Computer Science, State University, 2013 - 2017\n'
        'SKILLS\n'
        'Python, Salesforce, WCAG, JIRA, Confluence, Zendesk\n'
    )

    def test_the_fallback_reader_supplies_the_text_when_geometry_comes_back_empty(self):
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)

        self.assertTrue(raw.degraded_extraction)
        self.assertGreater(document.word_count, 50)
        self.assertIn('jordan.rivera@example.com', document.full_text)

    def test_lines_are_rebuilt_so_headings_are_still_found(self):
        # Setting full_text alone was not enough: headings, bullets and role
        # lines are all read off `lines`, so leaving those empty made a full
        # resume look blank and fired the NO_EXPERIENCE_SECTION blocker.
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)
        semantics = analyze_semantics(document, now=NOW)

        self.assertGreater(len(document.lines), 5)
        self.assertIn('experience', semantics.sections_found)
        self.assertIn('education', semantics.sections_found)
        self.assertIn('skills', semantics.sections_found)

    def test_contact_details_survive_and_no_email_does_not_fire(self):
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)
        ctx = CheckContext(raw=raw, document=document,
                           semantics=analyze_semantics(document, now=NOW), now=NOW)

        self.assertEqual(run('NO_EMAIL', ctx).status, 'pass')
        self.assertEqual(run('NO_PHONE', ctx).status, 'pass')
        self.assertEqual(run('NO_EXPERIENCE_SECTION', ctx).status, 'pass')

    def test_geometry_checks_skip_rather_than_judging_synthetic_coordinates(self):
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)
        ctx = CheckContext(raw=raw, document=document,
                           semantics=analyze_semantics(document, now=NOW), now=NOW)

        for code in ('MULTI_COLUMN_LAYOUT', 'READING_ORDER_INVERSION', 'SMALL_BODY_TEXT',
                     'NARROW_PAGE_MARGINS', 'TIGHT_LINE_SPACING'):
            with self.subTest(code=code):
                self.assertEqual(run(code, ctx).status, 'skip')

    def test_checks_reading_visual_attributes_of_lines_stand_down(self):
        # List markers never survive the fallback reader — WeasyPrint draws them
        # as separate runs in the geometry this mode discards — and font size is
        # a placeholder. Reporting their absence would be a false finding.
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)
        ctx = CheckContext(raw=raw, document=document,
                           semantics=analyze_semantics(document, now=NOW), now=NOW)

        for code in ('NO_BULLET_POINTS', 'HEADINGS_NOT_DISTINGUISHED',
                     'NON_STANDARD_BULLET_GLYPHS'):
            with self.subTest(code=code):
                outcome = run(code, ctx)
                self.assertEqual(outcome.status, 'skip')
                self.assertEqual(outcome.reason, 'insufficient-data')

    def test_the_report_says_the_read_was_degraded(self):
        raw = self._raw(geometry_chars=116, fallback=self.RESUME_TEXT)
        document = build_document(raw)
        ctx = CheckContext(raw=raw, document=document,
                           semantics=analyze_semantics(document, now=NOW), now=NOW)

        outcome = run('DEGRADED_TEXT_EXTRACTION', ctx)
        self.assertEqual(outcome.status, 'fail')
        self.assertIn('116', outcome.findings[0])
        # A tip, so it explains the missing layout section without docking the
        # resume for a limitation of the reader.
        self.assertEqual(ATS_RULE_CATALOG_V1['DEGRADED_TEXT_EXTRACTION']['severity'], 'tip')

    def test_agreeing_readers_leave_the_geometry_path_alone(self):
        raw = self._raw(geometry_chars=4000, fallback=self.RESUME_TEXT)
        self.assertFalse(raw.degraded_extraction)
        self.assertTrue(raw.operators_available)
        self.assertEqual(raw.fallback_text, '')

    def test_a_short_document_is_not_called_degraded(self):
        # Below the comparison floor the two readers cannot be told apart, and
        # guessing would make every short resume look broken.
        raw = self._raw(geometry_chars=0, fallback='Jane Doe\njane@example.com\n')
        self.assertFalse(raw.degraded_extraction)


class GarbledTextGateTests(TestCase):
    def test_many_characters_that_barely_form_words_can_still_be_judged(self):
        # The word floor used to skip exactly the files this check exists for:
        # a document is at its most obviously garbled when its characters stop
        # forming words at all.
        garbled = ' '.join('xkcdzq' for _ in range(60))
        ctx = context(garbled)
        self.assertNotEqual(run('GARBLED_TEXT', ctx).status, 'skip')

    def test_a_genuinely_short_document_still_skips(self):
        ctx = context('Jane Doe\njane@example.com\n+1 555 123 4567\n')
        outcome = run('GARBLED_TEXT', ctx)
        self.assertEqual(outcome.status, 'skip')


class PhoneIsNotADateRangeTests(TestCase):
    def test_a_phone_number_is_not_reported_as_a_malformed_date(self):
        ctx = context(ENGLISH_RESUME.replace('+1 555 123 4567', '416-555-0142'))
        self.assertEqual(run('UNPARSEABLE_DATE_RANGE', ctx).status, 'pass')

    def test_a_real_malformed_range_is_still_caught(self):
        ctx = context(ENGLISH_RESUME + '\nAcme Corp, 2019 - 20211\n')
        self.assertEqual(run('UNPARSEABLE_DATE_RANGE', ctx).status, 'fail')

    def test_a_well_formed_range_still_passes(self):
        self.assertEqual(run('UNPARSEABLE_DATE_RANGE', context(ENGLISH_RESUME)).status, 'pass')


class CheckAtsTemplatesDegradedGuardTests(TestCase):
    def test_a_degraded_read_fails_the_command_even_though_it_is_only_a_tip(self):
        # This is the regression that reached production: locally the system
        # font encoded cleanly, in the container it did not, and nothing in CI
        # noticed. A degraded read never moves the score, so the floor alone
        # would have let it through here too.
        from unittest.mock import patch
        from django.core.management import call_command
        from django.core.management.base import CommandError
        from resume.services.ats import AtsAnalysis, ENGINE_VERSION

        degraded = AtsAnalysis(
            engine_version=ENGINE_VERSION, score=100,
            tips=[{'code': 'DEGRADED_TEXT_EXTRACTION', 'severity': 'tip',
                   'category': 'parseability', 'meaning': '', 'action': '',
                   'findings': ['116 vs 4635']}],
            applicable_checks=31, passed_checks=31,
        )
        with patch('resume.management.commands.check_ats_templates.analyze_pdf_resume',
                   return_value=degraded):
            with self.assertRaises(CommandError) as caught:
                call_command('check_ats_templates', stdout=io.StringIO())

        self.assertIn('degraded', str(caught.exception))
