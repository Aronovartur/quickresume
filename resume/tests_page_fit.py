"""Tests for the code-enforced page limit (resume/services/page_fit.py)."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from resume.services.page_fit import FITS, OVER, TRIMMED, UNAVAILABLE, drop_order, fit_to_page_limit, format_fit_note
from resume.services.page_fit import _bullets
from resume.services.pdf_generator import count_resume_pages
from resume.tests_checkpoints import CheckpointFixtures
from resume.services.generation import finalize_tailored_resume_job

JD = 'We need Python and Kubernetes experience. Python and Kubernetes are required.'

RESUME = """Jane Doe

## PROFESSIONAL SUMMARY
Engineer.

## WORK EXPERIENCE
### Acme | Engineer
@@ Toronto | 2020 - 2024
- Built Python services on Kubernetes
- Organized the office party
- Fixed printer problems

### Globex | Intern
@@ Austin | 2019
- Filed paperwork
- Cut costs by 30%

## EDUCATION
### University | B.Sc.
- Dean's list
- Chess club
"""


def lines_measure(per_page):
    """A fake renderer: one page per `per_page` non-empty lines."""
    def measure(text):
        count = sum(1 for line in text.split('\n') if line.strip())
        return max(1, -(-count // per_page))
    return measure


class DropOrderTests(SimpleTestCase):
    def setUp(self):
        from resume.services.ats.jd.match import extract_jd_terms
        self.bullets = _bullets(RESUME.split('\n'), extract_jd_terms(JD))

    def test_only_work_style_entries_are_eligible(self):
        texts = [b.text for b in self.bullets]
        self.assertIn('Built Python services on Kubernetes', texts)
        self.assertNotIn("Dean's list", texts)

    def test_irrelevant_entry_is_cut_before_relevant_one(self):
        order = [b.text for b in drop_order(self.bullets)]
        self.assertEqual(order[0], 'Filed paperwork')  # Globex entry is the least relevant
        self.assertLess(order.index('Organized the office party'), len(order))

    def test_relevant_bullet_is_cut_last_within_its_entry(self):
        order = [b.text for b in drop_order(self.bullets)]
        self.assertNotIn('Built Python services on Kubernetes', order)  # the entry keeps its best bullet

    def test_never_cuts_an_entry_below_one_bullet(self):
        order = drop_order(self.bullets)
        for entry in {b.entry for b in self.bullets}:
            total = sum(1 for b in self.bullets if b.entry == entry)
            self.assertLessEqual(sum(1 for b in order if b.entry == entry), total - 1)

    def test_quantified_bullet_outlasts_an_unquantified_peer(self):
        order = [b.text for b in drop_order(self.bullets)]
        self.assertNotIn('Cut costs by 30%', order)
        self.assertIn('Filed paperwork', order)


class FitToPageLimitTests(SimpleTestCase):
    def test_within_limit_is_returned_unchanged(self):
        result = fit_to_page_limit(RESUME, JD, 1, lambda text: 1)
        self.assertEqual((result.status, result.content, result.dropped), (FITS, RESUME, []))
        self.assertEqual(result.renders, 1)

    def test_trims_the_fewest_bullets_needed(self):
        full = sum(1 for line in RESUME.split('\n') if line.strip())
        measure = lines_measure(full - 1)  # one line over a single page
        result = fit_to_page_limit(RESUME, JD, 1, measure)
        self.assertEqual(result.status, TRIMMED)
        self.assertEqual(result.dropped, ['Filed paperwork'])
        self.assertEqual(measure(result.content), 1)
        self.assertNotIn('Filed paperwork', result.content)
        self.assertIn('Built Python services on Kubernetes', result.content)

    def test_trimmed_content_changes_only_by_removed_bullet_lines(self):
        measure = lines_measure(sum(1 for line in RESUME.split('\n') if line.strip()) - 2)
        result = fit_to_page_limit(RESUME, JD, 1, measure)
        kept = result.content.split('\n')
        original = RESUME.split('\n')
        self.assertEqual([line for line in original if line in kept], kept)
        self.assertEqual(len(original) - len(kept), len(result.dropped))

    def test_headers_dates_and_education_are_never_removed(self):
        result = fit_to_page_limit(RESUME, JD, 1, lines_measure(1))
        self.assertEqual(result.status, OVER)
        for kept in ('### Acme | Engineer', '@@ Toronto | 2020 - 2024', '### Globex | Intern',
                     "- Dean's list", '- Chess club', '## EDUCATION'):
            self.assertIn(kept, result.content)

    def test_over_status_when_one_bullet_per_entry_still_does_not_fit(self):
        result = fit_to_page_limit(RESUME, JD, 1, lambda text: 2)
        self.assertEqual(result.status, OVER)
        self.assertEqual(result.pages, 2)
        self.assertIn('Still 2 pages', format_fit_note(result, 1))

    def test_render_budget_is_bounded(self):
        big = '## WORK EXPERIENCE\n' + '\n'.join(
            f'### Co{i} | Role\n' + '\n'.join(f'- bullet {i} {j} python' for j in range(6)) for i in range(20))
        measure = lines_measure(60)
        result = fit_to_page_limit(big, JD, 1, measure)
        self.assertLessEqual(result.renders, 6)
        self.assertLessEqual(measure(result.content), 2)

    def test_unmeasurable_draft_is_left_alone(self):
        def broken(text):
            raise RuntimeError('renderer down')
        result = fit_to_page_limit(RESUME, JD, 1, broken)
        self.assertEqual((result.status, result.content, result.pages), (UNAVAILABLE, RESUME, None))

    def test_a_late_render_failure_keeps_a_known_good_trim(self):
        full = sum(1 for line in RESUME.split('\n') if line.strip())
        inner = lines_measure(full - 2)
        calls = []

        def flaky(text):
            calls.append(1)
            if len(calls) > 2:
                raise RuntimeError('renderer died')
            return inner(text)
        result = fit_to_page_limit(RESUME, JD, 1, flaky)
        self.assertEqual(result.status, TRIMMED)
        self.assertEqual(inner(result.content), 1)

    def test_note_lists_what_was_cut(self):
        measure = lines_measure(sum(1 for line in RESUME.split('\n') if line.strip()) - 1)
        note = format_fit_note(fit_to_page_limit(RESUME, JD, 1, measure), 1)
        self.assertIn('cut 1 least-relevant bullet(s)', note)
        self.assertIn('- Filed paperwork', note)


class RealRendererTests(SimpleTestCase):
    def test_count_resume_pages_sees_overflow_and_trimming_fixes_it(self):
        bullets = '\n'.join(f'- Built service number {i} with Python and a few more words to fill the line' for i in range(60))
        long = f'Jane\n\n## WORK EXPERIENCE\n### Acme | Dev\n@@ Toronto | 2020\n{bullets}\n'
        self.assertGreater(count_resume_pages(long), 1)
        result = fit_to_page_limit(long, 'Python', 1, count_resume_pages)
        self.assertEqual(result.status, TRIMMED)
        self.assertEqual(count_resume_pages(result.content), 1)
        self.assertIn('### Acme | Dev', result.content)


def model_result(bullets):
    return {'content': json.dumps({
        'contact': {'name': 'Jane Doe', 'email': None, 'phone': None, 'location': None, 'links': []},
        'summary': 'Analyst.',
        'sections': [{'heading': 'Work Experience', 'entries': [{
            'header': 'Acme | Analyst', 'location': None, 'dates': None, 'tools': [],
            'bullets': [{'mini_title': None, 'text': b} for b in bullets], 'paragraph': None}]}],
        'assessment': {'fit_level': 'Strong', 'strongest_angle': 'x', 'critical_gap': 'None',
                       'unquantified_bullets': []},
    }), 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': Decimal('0')}


class PageFitPipelineTests(CheckpointFixtures, TestCase):
    def finalize(self, bullets, *, government=False, jd='Python required'):
        gi = self.job['generation_inputs']
        gi['master_resume']['content'] = 'Acme Analyst ' + ' '.join(bullets)
        gi['job_description']['content'] = jd
        gi['is_government_job'] = government
        resume, error = finalize_tailored_resume_job(self.job, model_result(bullets), run_qa=False)
        self.assertIsNone(error)
        return resume

    def test_overflowing_draft_is_trimmed_and_noted(self):
        bullets = ['Wrote Python tools', 'Organized the picnic', 'Ordered snacks']
        with patch('resume.services.generation.count_resume_pages', side_effect=lambda t: 4 if 'snacks' in t else 3):
            resume = self.finalize(bullets)
        self.assertNotIn('Ordered snacks', resume.content)
        self.assertIn('Wrote Python tools', resume.content)
        self.assertIn('[Page fit]', resume.notes)
        self.assertIn('- Ordered snacks', resume.notes)
        self.assertIn('Ordered snacks', resume.generation_inputs['raw_output'])  # untrimmed original kept

    def test_draft_within_limit_is_untouched(self):
        bullets = ['Wrote Python tools', 'Organized the picnic']
        with patch('resume.services.generation.count_resume_pages', return_value=2):
            resume = self.finalize(bullets)
        self.assertIn('Organized the picnic', resume.content)
        self.assertNotIn('[Page fit]', resume.notes)

    def test_government_postings_are_not_trimmed(self):
        with patch('resume.services.generation.count_resume_pages', return_value=9) as measure:
            resume = self.finalize(['Wrote Python tools', 'Organized the picnic'], government=True)
        measure.assert_not_called()
        self.assertIn('Organized the picnic', resume.content)

    def test_page_fit_crash_never_loses_the_generation(self):
        with patch('resume.services.generation.fit_to_page_limit', side_effect=RuntimeError('boom')):
            resume = self.finalize(['Wrote Python tools', 'Organized the picnic'])
        self.assertIn('Organized the picnic', resume.content)
