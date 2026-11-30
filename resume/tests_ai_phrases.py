"""Tests for the local AI-phrase scrubber and its wiring into generation."""
import json
from decimal import Decimal
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from resume.services.ai_phrases import REPLACEMENTS, format_scrub_note, scrub_ai_phrases
from resume.services.generation import finalize_tailored_resume_job
from resume.tests_checkpoints import CheckpointFixtures

DOC = """Jane Doe
Utilized@example.com | Toronto

## PROFESSIONAL SUMMARY
Analyst who utilized SQL in order to cut reporting time.

## WORK EXPERIENCE
### Spearheaded Corp | Utilized Title
@@ Utilized Place | 2020 - 2022
%% Leveraged Tool, Python
- **Impact:** Spearheaded a migration and leveraged Tableau on a daily basis
- Utilized Python; championed testing
"""


class ScrubAiPhrasesTests(SimpleTestCase):
    def test_replaces_body_text_with_matching_case(self):
        out, counts = scrub_ai_phrases(DOC)
        self.assertIn('Analyst who used SQL to cut reporting time.', out)
        self.assertIn('- **Impact:** Led a migration and used Tableau daily', out)
        self.assertIn('- Used Python; advocated for testing', out)
        self.assertEqual(counts['utilized'], 2)
        self.assertEqual(counts['spearheaded'], 1)
        self.assertEqual(counts['in order to'], 1)

    def test_structural_lines_and_contact_block_are_never_touched(self):
        out, _ = scrub_ai_phrases(DOC)
        for untouched in ('Utilized@example.com | Toronto', '### Spearheaded Corp | Utilized Title',
                          '@@ Utilized Place | 2020 - 2022', '%% Leveraged Tool, Python'):
            self.assertIn(untouched, out)

    def test_phrases_in_the_job_description_are_kept(self):
        out, counts = scrub_ai_phrases(DOC, job_description='We want someone who has spearheaded migrations.')
        self.assertIn('Spearheaded a migration', out)
        self.assertNotIn('spearheaded', counts)
        self.assertIn('utilized', counts)  # other phrases are still scrubbed

    def test_phrases_in_the_master_resume_are_kept(self):
        out, counts = scrub_ai_phrases(DOC, master_resume='- Utilized Python daily')
        self.assertIn('Utilized Python;', out)
        self.assertNotIn('utilized', counts)

    def test_words_that_can_be_load_bearing_are_never_replaced(self):
        text = '## SKILLS\nscalable robust stakeholder deliverables facilitated proactive leverage (finance)\n'
        out, counts = scrub_ai_phrases(text)
        self.assertEqual((out, counts), (text, {}))

    def test_whole_words_only(self):
        text = '## X\nUtilizedly and reutilize and cutting-edgeness stay put.\n'
        out, counts = scrub_ai_phrases(text)
        self.assertEqual((out, counts), (text, {}))

    def test_sentence_start_phrase_is_capitalised(self):
        out, _ = scrub_ai_phrases('## X\nIn order to grow, we hired.\n')
        self.assertIn('To grow, we hired.', out)

    def test_every_replacement_is_a_real_change(self):
        for phrase, replacement in REPLACEMENTS.items():
            self.assertNotEqual(phrase, replacement)
            self.assertEqual(phrase, phrase.lower())

    def test_idempotent_and_empty_safe(self):
        once, _ = scrub_ai_phrases(DOC)
        self.assertEqual(scrub_ai_phrases(once), (once, {}))
        self.assertEqual(scrub_ai_phrases(None), ('', {}))

    def test_note_format(self):
        _, counts = scrub_ai_phrases(DOC)
        note = format_scrub_note(counts)
        self.assertIn('utilized -> used (2)', note)
        self.assertIn('in order to -> to (1)', note)


class ScrubPipelineTests(CheckpointFixtures, TestCase):
    def result(self, bullet):
        return {'content': json.dumps({
            'contact': {'name': 'Jane Doe', 'email': None, 'phone': None, 'location': None, 'links': []},
            'summary': 'Analyst.',
            'sections': [{'heading': 'Work Experience', 'entries': [{
                'header': 'Acme | Analyst', 'location': None, 'dates': None, 'tools': [],
                'bullets': [{'mini_title': None, 'text': bullet}], 'paragraph': None}]}],
            'assessment': {'fit_level': 'Strong', 'strongest_angle': 'x', 'critical_gap': 'None',
                           'unquantified_bullets': []},
        }), 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': Decimal('0')}

    def finalize(self, bullet, jd='Original JD'):
        self.job['generation_inputs']['master_resume']['content'] = 'Acme Analyst'
        self.job['generation_inputs']['job_description']['content'] = jd
        resume, error = finalize_tailored_resume_job(self.job, self.result(bullet), run_qa=False)
        self.assertIsNone(error)
        return resume

    def test_stored_resume_is_scrubbed_and_the_change_is_noted(self):
        resume = self.finalize('Utilized SQL in order to cut costs')
        self.assertIn('- Used SQL to cut costs', resume.content)
        self.assertIn('[AI-phrase scrub]', resume.notes)
        self.assertIn('utilized -> used (1)', resume.notes)
        self.assertIn('Utilized SQL in order to cut costs', resume.generation_inputs['raw_output'])  # original kept

    def test_jd_vocabulary_survives_the_pipeline(self):
        resume = self.finalize('Utilized SQL', jd='Must have utilized SQL in production')
        self.assertIn('- Utilized SQL', resume.content)
        self.assertNotIn('[AI-phrase scrub]', resume.notes)

    def test_scrubber_crash_never_loses_the_generation(self):
        with patch('resume.services.generation.scrub_ai_phrases', side_effect=RuntimeError('boom')):
            resume = self.finalize('Utilized SQL')
        self.assertIn('- Utilized SQL', resume.content)
