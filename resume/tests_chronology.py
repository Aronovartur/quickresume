"""Tests for the tailored-resume chronology check (pure function, so SimpleTestCase)."""
import json
from datetime import date
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from resume.services.chronology import check_chronology
from resume.services.fidelity import WARNING, format_issues
from resume.services.generation import finalize_tailored_resume_job
from resume.tests_checkpoints import CheckpointFixtures
from resume.tests_fidelity import model_result

TODAY = date(2026, 10, 29)

MASTER = """Jane Doe
jane@example.com

## WORK EXPERIENCE
### Initech | Analyst
@@ Toronto, ON | Jun 2018 - Dec 2019
- Reported weekly numbers

### Acme Corp | Senior Data Analyst
@@ Toronto, ON | Jan 2020 - Mar 2022
- Built dashboards

### Globex | Lead Analyst
@@ Remote | Apr 2022 - Present
- Led a team

## EDUCATION
### University of Toronto | B.Sc. Statistics
@@ 2008 - 2012
"""


def resume(summary='Analyst.', experience=None):
    experience = experience if experience is not None else (
        '### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n- Led a team\n\n'
        '### Acme Corp | Senior Data Analyst\n@@ Toronto, ON | Jan 2020 - Mar 2022\n- Built dashboards\n\n'
        '### Initech | Analyst\n@@ Toronto, ON | Jun 2018 - Dec 2019\n- Reported weekly numbers')
    return f"""Jane Doe
jane@example.com

## PROFESSIONAL SUMMARY
{summary}

## WORK EXPERIENCE
{experience}

## EDUCATION
### University of Toronto | B.Sc. Statistics
@@ 2008 - 2012
"""


def codes(issues):
    return [i.code for i in issues]


class ClaimTests(SimpleTestCase):
    def check(self, summary, **kwargs):
        return check_chronology(resume(summary, **kwargs), MASTER, today=TODAY)

    def test_claim_within_the_dated_span_is_clean(self):
        self.assertEqual(self.check('Data analyst with 8+ years of experience.'), [])

    def test_open_ended_role_runs_to_today(self):
        self.assertEqual(self.check('Analyst with 8 years of experience.'), [])
        self.assertEqual(codes(self.check('Analyst with 9 years of experience.')), ['experience_claim_exceeds_dates'])

    def test_claim_longer_than_the_dates_is_flagged(self):
        issues = self.check('Analyst with 12+ years of experience.')
        self.assertEqual(codes(issues), ['experience_claim_exceeds_dates'])
        self.assertEqual(issues[0].severity, WARNING)
        self.assertIn('12+ years of experience', issues[0].message)
        self.assertIn('8.4 years from Jun 2018', issues[0].message)

    def test_word_numbers_and_leads_are_read(self):
        issues = self.check('Analyst with over twelve years in data.')
        self.assertEqual(codes(issues), ['experience_claim_exceeds_dates'])

    def test_rounding_slack(self):
        only_acme = '### Acme Corp | Senior Data Analyst\n@@ Toronto, ON | Jan 2020 - Mar 2022\n- Built dashboards'
        # Jan 2020 - Mar 2022 is 2.25 years: 2.5 would pass, but whole years above 2.75 do not.
        self.assertEqual(self.check('Analyst with 2.5 years of experience.', experience=only_acme), [])
        self.assertEqual(codes(self.check('Analyst with 3 years of experience.', experience=only_acme)),
                         ['experience_claim_exceeds_dates'])

    def test_education_dates_do_not_extend_the_span(self):
        # 2008 - 2012 is in EDUCATION; counting it would make 18 years look supported.
        self.assertEqual(codes(self.check('Analyst with 15+ years of experience.')),
                         ['experience_claim_exceeds_dates'])

    def test_hint_when_the_master_supports_the_claim_but_a_role_was_cut(self):
        no_initech = ('### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n- Led a team\n\n'
                      '### Acme Corp | Senior Data Analyst\n@@ Toronto, ON | Jan 2020 - Mar 2022\n- Built dashboards')
        issues = self.check('Analyst with 8+ years of experience.', experience=no_initech)
        self.assertEqual(codes(issues), ['experience_claim_exceeds_dates'])
        self.assertIn('older role may have been cut', issues[0].message)

    def test_no_hint_when_the_master_does_not_support_it_either(self):
        issues = self.check('Analyst with 12+ years of experience.')
        self.assertNotIn('older role', issues[0].message)

    def test_domain_specific_claim_is_still_bounded_by_total_span(self):
        issues = self.check('Engineer with 12 years of Python experience.')
        self.assertEqual(codes(issues), ['experience_claim_exceeds_dates'])

    def test_role_duration_statements_are_not_claims(self):
        self.assertEqual(self.check('Led a team for 20 years at Globex.'), [])

    def test_claims_in_experience_bullets_are_ignored(self):
        bullets = '### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n- Maintained a 30 years of experience archive'
        self.assertEqual(self.check('Analyst.', experience=bullets), [])

    def test_header_block_headline_is_scanned(self):
        text = resume().replace('jane@example.com', 'jane@example.com\nData Analyst | 15+ years')
        self.assertEqual(codes(check_chronology(text, MASTER, today=TODAY)), ['experience_claim_exceeds_dates'])


class GapTests(SimpleTestCase):
    def test_overlapping_and_adjacent_roles_have_no_gap(self):
        overlap = ('### A | Dev\n@@ x | 2018 - 2020\n\n### B | Dev\n@@ x | Mar 2019 - Present')
        self.assertEqual(check_chronology(resume(experience=overlap), today=TODAY), [])

    def test_year_only_dates_read_generously(self):
        years = '### A | Dev\n@@ x | 2018 - 2019\n\n### B | Dev\n@@ x | 2020 - 2022'
        self.assertEqual(check_chronology(resume(experience=years), today=TODAY), [])

    def test_cut_role_that_leaves_a_gap_is_flagged(self):
        no_acme = ('### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n- Led a team\n\n'
                   '### Initech | Analyst\n@@ Toronto, ON | Jun 2018 - Dec 2019\n- Reported weekly numbers')
        issues = check_chronology(resume(experience=no_acme), MASTER, today=TODAY)
        self.assertEqual(codes(issues), ['role_omission_gap'])
        self.assertIn('27 months', issues[0].message)
        self.assertIn('Jan 2020 to Apr 2022', issues[0].message)

    def test_a_gap_the_master_already_has_is_not_reported(self):
        master = MASTER.replace('Jan 2020 - Mar 2022', 'Jan 2021 - Mar 2022')
        gappy = resume(experience=('### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n\n'
                                   '### Acme Corp | Senior Data Analyst\n@@ Toronto, ON | Jan 2021 - Mar 2022\n\n'
                                   '### Initech | Analyst\n@@ Toronto, ON | Jun 2018 - Dec 2019'))
        self.assertEqual(check_chronology(gappy, master, today=TODAY), [])

    def test_gap_without_master_text_uses_neutral_wording(self):
        no_acme = ('### Globex | Lead Analyst\n@@ Remote | Apr 2022 - Present\n\n'
                   '### Initech | Analyst\n@@ Toronto, ON | Jun 2018 - Dec 2019')
        issues = check_chronology(resume(experience=no_acme), today=TODAY)
        self.assertEqual(codes(issues), ['employment_gap'])
        self.assertNotIn('probably cut', issues[0].message)

    def test_short_gap_is_not_reported(self):
        short = '### A | Dev\n@@ x | Jan 2020 - Jun 2020\n\n### B | Dev\n@@ x | Nov 2020 - Present'
        self.assertEqual(check_chronology(resume(experience=short), today=TODAY), [])


class EdgeTests(SimpleTestCase):
    def test_faithful_resume_has_no_issues(self):
        self.assertEqual(check_chronology(resume(), MASTER, today=TODAY), [])

    def test_empty_none_and_undated_input_are_safe(self):
        self.assertEqual(check_chronology('', ''), [])
        self.assertEqual(check_chronology(None, None), [])
        self.assertEqual(check_chronology('## SUMMARY\n15+ years of experience\n## WORK EXPERIENCE\n### A | B\n'), [])

    def test_date_formats(self):
        text = resume(experience=('### A | Dev\n@@ x | 03/2019 – Sept. 2021\n\n### B | Dev\n@@ x | October 2021 to Current'))
        self.assertEqual(check_chronology(text, today=TODAY), [])
        self.assertEqual(codes(check_chronology(resume('Dev with 10 years of experience.', text.split('## WORK EXPERIENCE')[1].split('## EDUCATION')[0].strip()),
                                                today=TODAY)), ['experience_claim_exceeds_dates'])

    def test_reversed_range_is_ignored(self):
        text = resume('Dev with 5 years of experience.', experience='### A | Dev\n@@ x | 2022 - 2019')
        self.assertEqual(check_chronology(text, today=TODAY), [])

    def test_format_issues_lists_severity(self):
        line = format_issues(check_chronology(resume('Analyst with 20 years of experience.'), today=TODAY))
        self.assertTrue(line.startswith('WARNING: Experience claim longer than the dated roles shown'))


class ChronologyPipelineTests(CheckpointFixtures, TestCase):
    def finalize(self, result):
        self.job['generation_inputs']['master_resume']['content'] = MASTER
        tailored_resume, error = finalize_tailored_resume_job(self.job, result, run_qa=False)
        self.assertIsNone(error)
        return tailored_resume

    def test_overstated_duration_is_recorded_in_notes_but_not_blocked(self):
        result = model_result('Globex | Lead Analyst', 'Led a team')
        payload = json.loads(result['content'])
        payload['summary'] = 'Analyst with 25+ years of experience.'
        payload['sections'][0]['entries'][0]['dates'] = 'Apr 2022 - Present'
        result['content'] = json.dumps(payload)
        resume_row = self.finalize(result)
        self.assertIn('[Chronology check]', resume_row.notes)
        self.assertIn('25+ years of experience', resume_row.notes)
        self.assertIn('25+ years', resume_row.content)  # informational only

    def test_a_checker_crash_never_loses_the_generation(self):
        with patch('resume.services.generation.check_chronology', side_effect=RuntimeError('boom')):
            resume_row = self.finalize(model_result('Acme Corp | Senior Data Analyst', 'Built dashboards'))
        self.assertEqual(resume_row.notes, 'original note')
        self.assertEqual(resume_row.owner, self.user)
