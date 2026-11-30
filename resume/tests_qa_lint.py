from unittest.mock import patch

from django.test import SimpleTestCase

from resume.services.openrouter import OpenRouterService
from resume.services.qa_lint import find_formatting_issues

CLEAN = (
    "## EXPERIENCE\n### Acme | Engineer\n@@ Toronto | 2020 - 2023\n"
    "- **Led:** built *fast* APIs (Django), cut cost 30%.\n%% Python, SQL\n"
)


class FormattingLintTests(SimpleTestCase):
    def test_clean_resume_has_no_issues(self):
        self.assertEqual(find_formatting_issues(CLEAN), [])

    def test_square_brackets_flagged(self):
        issues = find_formatting_issues(CLEAN + "- Worked at [Company Name]\n")
        self.assertTrue(any('square brackets' in i for i in issues))

    def test_markdown_link_flagged(self):
        self.assertTrue(find_formatting_issues("- see [site](http://x.com)\n"))

    def test_unclosed_bold_flagged(self):
        self.assertTrue(any('unclosed' in i for i in find_formatting_issues("- did **thing\n")))

    def test_bad_heading_flagged(self):
        self.assertTrue(any('heading' in i for i in find_formatting_issues("##Skills\n")))

    def test_template_and_fence_flagged(self):
        self.assertTrue(find_formatting_issues("{{name}}\n"))
        self.assertTrue(find_formatting_issues("```\nx\n```\n"))

    def test_preamble_flagged(self):
        self.assertTrue(find_formatting_issues("Sure, here is your resume:\n" + CLEAN))


class QaCheckLintReportingTests(SimpleTestCase):
    def _service(self):
        service = OpenRouterService.__new__(OpenRouterService)
        service.user = None
        return service

    def _run(self, text, reply):
        with patch.object(OpenRouterService, '_call_model') as call:
            call.return_value = {'content': reply, 'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0}
            return self._service().qa_check_resume(text, 'm')

    def test_lint_issues_flag_but_do_not_fail(self):
        result = self._run("- at [Company]\n", 'PASS')
        self.assertEqual(result['status'], 'flagged')
        self.assertIsNone(result['passed'])
        self.assertIn('square brackets', result['notes'])

    def test_llm_fail_keeps_both_reports(self):
        result = self._run("- at [Company]\n", 'FAIL: truncated')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('square brackets', result['notes'])
        self.assertIn('truncated', result['notes'])

    def test_clean_text_passes(self):
        result = self._run(CLEAN, 'PASS')
        self.assertEqual(result['status'], 'passed')
