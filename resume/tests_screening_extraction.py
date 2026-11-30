from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from resume.services.screening import ensure_workspace
from resume.services.screening_extraction import extract_sections, suggestions
from resume import tests_screening as support


class SectionExtractionTests(SimpleTestCase):
    def test_preserves_questions_instructions_and_exact_offsets(self):
        content = ('Overview\nEssential qualifications:\nDescribe your experience.\n'
                   'Give examples.\n\nMaximum 500 words.\nAsset qualifications:\n'
                   'Do you speak French?\nConditions of employment:\nSecurity clearance.\n')
        rows = extract_sections(content)
        self.assertEqual([row['kind'] for row in rows], ['essential', 'asset'])
        self.assertEqual(rows[0]['question'], 'Describe your experience.\nGive examples.\n\nMaximum 500 words.')
        self.assertEqual((rows[0]['limit'], rows[0]['limit_unit']), (500, 'words'))
        self.assertEqual(rows[1]['question'], 'Do you speak French?')
        for row in rows:
            self.assertEqual(content[row['source_start']:row['source_end']], row['source_excerpt'])

    def test_ambiguous_limits_are_not_assigned_to_a_combined_section(self):
        row = extract_sections('Essential qualifications:\nQuestion one: max 100 words.\nQuestion two: max 200 words.')[0]
        self.assertIsNone(row['limit'])

    def test_unknown_markdown_heading_stops_extraction(self):
        rows = extract_sections('## Essential qualifications\nPython.\n## Benefits\nVacation.\n')
        self.assertEqual(rows[0]['source_excerpt'], 'Python.')

    def test_mentions_and_unlabeled_prose_are_not_classified(self):
        self.assertEqual(extract_sections('These are essential qualifications for all candidates.\nPython.'), [])
        self.assertEqual(extract_sections('Describe your experience.'), [])

    def test_empty_oversized_and_invalid_limits(self):
        self.assertEqual(extract_sections('Essential qualifications:\n\nAsset qualifications:\n'), [])
        self.assertEqual(extract_sections('Essential qualifications:\n' + 'x' * 20001), [])
        for limit in ('0', '100001'):
            self.assertIsNone(extract_sections('Essential qualifications:\nMaximum ' + limit + ' words.')[0]['limit'])

    def test_numbered_questions_keep_their_own_instructions_and_limits(self):
        content = ('Essential qualifications:\nQuestion 1: Describe Python experience.\n'
                   'Include dates and examples. Maximum 500 words.\n\n'
                   'Question 2:\nExplain your SQL experience.\nMaximum 1,000 characters.\n')
        rows = extract_sections(content)
        self.assertEqual(len(rows), 2)
        self.assertEqual([(row['limit'], row['limit_unit']) for row in rows], [(500, 'words'), (1000, 'characters')])
        self.assertIn('Include dates and examples.', rows[0]['question'])
        self.assertNotIn('SQL', rows[0]['question'])
        self.assertTrue(rows[1]['question'].startswith('Question 2:'))
        for row in rows:
            self.assertEqual(row['scope'], 'question')
            self.assertEqual(content[row['source_start']:row['source_end']], row['question'])

    def test_shared_instructions_and_uncertain_numbering_keep_section_intact(self):
        cases = [
            'Use examples.\nQuestion 1: Python?\nQuestion 2: SQL?',
            'Question 1: Python?\nQuestion 2: SQL?\nEach answer must be under 500 words.',
            'Question 1: Python?\nQuestion 3: SQL?',
            'Question 1: Python?\nQuestion 1: SQL?',
            'Question 1:\nQuestion 2: SQL?',
            '1. Python experience\n2. SQL experience',
        ]
        for body in cases:
            with self.subTest(body=body):
                rows = extract_sections('Essential qualifications:\n' + body)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['question'], body)
                self.assertEqual(rows[0]['scope'], 'section')



class ExtractionWorkflowTests(TestCase):
    setUp = support.ScreeningTests.setUp
    criterion = support.ScreeningTests.criterion

    def test_preview_and_review_do_not_save_any_questions_or_answers(self):
        response = self.client.post(self.url, {'action': 'extract'})
        self.assertContains(response, 'Review in question form')
        workspace = ensure_workspace(self.owner, self.app.pk)
        row = response.context['extracted'][0]
        self.assertFalse(workspace.criteria.exists())
        response = self.client.post(self.url, {'action': 'review_suggestion', 'suggestion': row['token']})
        initial = response.context['criterion_form'].initial
        self.assertEqual(initial['question'], 'Experience with Python.')
        self.assertFalse(workspace.criteria.exists())
        response = self.client.post(self.url, dict(initial, action='add', limit=''))
        self.assertEqual(response.status_code, 302)
        criterion = workspace.criteria.get()
        self.assertEqual(criterion.source_excerpt, 'Experience with Python.')
        self.assertFalse(criterion.answers.exists())
        response = self.client.post(self.url, {'action': 'review_suggestion', 'suggestion': row['token']})
        self.assertContains(response, 'no longer available')
        self.assertEqual(workspace.criteria.count(), 1)

    def test_frozen_source_used_after_job_description_edit(self):
        workspace = ensure_workspace(self.owner, self.app.pk)
        self.jd.content = 'Essential qualifications:\nChanged requirements.'
        self.jd.save()
        response = self.client.post(self.url, {'action': 'extract'})
        self.assertEqual(response.context['extracted'][0]['source_excerpt'], 'Experience with Python.')
        self.assertContains(response, 'The job description has changed')

    def test_tampering_and_cross_workspace_tokens_are_rejected(self):
        from resume.models import Application, JobDescription
        workspace = ensure_workspace(self.owner, self.app.pk)
        token = suggestions(self.owner, workspace)[0]['token']
        response = self.client.post(self.url, {'action': 'review_suggestion', 'suggestion': token + 'x'})
        self.assertContains(response, 'expired or is invalid')
        other_jd = JobDescription.objects.create(owner=self.owner, title='Other', content=self.jd.content)
        other_app = Application.objects.create(owner=self.owner, job_description=other_jd)
        response = self.client.post(reverse('screening_workspace', args=[other_app.pk]),
            {'action': 'review_suggestion', 'suggestion': token})
        self.assertContains(response, 'different source or workspace')
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.url, {'action': 'extract'}).status_code, 404)

    def test_empty_results_explain_limits_without_claiming_completeness(self):
        self.jd.content = 'Unstructured description'
        self.jd.save()
        response = self.client.post(self.url, {'action': 'extract'})
        self.assertContains(response, 'No new suggestions found')
        self.assertContains(response, 'not a completeness check')

    def test_saved_whole_section_suppresses_new_question_suggestions(self):
        self.jd.content = 'Essential qualifications:\nQuestion 1: Python?\nQuestion 2: SQL?'
        self.jd.save()
        self.criterion(source_excerpt='Question 1: Python?\nQuestion 2: SQL?')
        workspace = ensure_workspace(self.owner, self.app.pk)
        self.assertEqual(suggestions(self.owner, workspace), [])

    def test_saving_one_question_leaves_the_other_available(self):
        self.jd.content = 'Essential qualifications:\nQuestion 1: Python?\nQuestion 2: SQL?'
        self.jd.save()
        self.criterion(source_excerpt='Question 1: Python?')
        workspace = ensure_workspace(self.owner, self.app.pk)
        rows = suggestions(self.owner, workspace)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['question'], 'Question 2: SQL?')
