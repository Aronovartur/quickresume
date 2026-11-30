from unittest.mock import Mock

from django.contrib.auth.models import User
from django.test import TestCase

from resume.models import AppSettings, JobDescription
from resume.services.salary import fill_salary_range


def _service(content):
    service = Mock()
    service._call_model.return_value = {
        'content': content, 'prompt_tokens': 10, 'completion_tokens': 5, 'cost_usd': 0,
    }
    return service


class FillSalaryRangeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('pay')
        AppSettings.set('utility_model', 'util/model', user=self.user)

    def _jd(self, content):
        return JobDescription.objects.create(owner=self.user, title='Backend Engineer', company='Acme', content=content)

    def test_posted_range_is_parsed_without_calling_a_model(self):
        jd = self._jd('Great job.\nSalary range: $110,000 - $130,000 per year\nPerks.')
        service = _service('')
        self.assertEqual(fill_salary_range(jd, service), 'posted')
        jd.refresh_from_db()
        self.assertEqual((jd.salary_min, jd.salary_max, jd.salary_period, jd.salary_source), (110000, 130000, 'year', 'posted'))
        service._call_model.assert_not_called()
        self.assertEqual(jd.salary_display, '$110k–$130k/yr USD')

    def test_missing_range_is_estimated_and_marked_estimated(self):
        jd = self._jd('No pay mentioned here.')
        service = _service('Sure: {"min": 95000, "max": 120000, "currency": "cad", "period": "year"}')
        self.assertEqual(fill_salary_range(jd, service), 'estimated')
        jd.refresh_from_db()
        self.assertEqual((jd.salary_min, jd.salary_max, jd.salary_currency, jd.salary_source), (95000, 120000, 'CAD', 'estimated'))
        self.assertEqual(service._call_model.call_args.args[1], 'util/model')

    def test_estimate_is_not_repeated_but_a_posted_range_overrides_it(self):
        jd = self._jd('No pay mentioned here.')
        fill_salary_range(jd, _service('{"min": 90000, "max": 100000, "currency": "USD", "period": "year"}'))
        again = _service('{"min": 1, "max": 2}')
        self.assertEqual(fill_salary_range(jd, again), 'estimated')
        again._call_model.assert_not_called()
        jd.content = 'Compensation: $150,000 - $170,000 per year'
        self.assertEqual(fill_salary_range(jd, again), 'posted')

    def test_garbage_or_implausible_estimates_are_rejected(self):
        for reply in ('no idea', '{"min": 5, "max": 9, "period": "year"}', '{"min": "x", "max": 2}'):
            jd = self._jd('Nothing about pay.')
            self.assertIsNone(fill_salary_range(jd, _service(reply)))
            jd.refresh_from_db()
            self.assertEqual(jd.salary_source, '')

    def test_model_failure_is_swallowed(self):
        service = Mock()
        service._call_model.side_effect = RuntimeError('boom')
        self.assertIsNone(fill_salary_range(self._jd('Nothing.'), service))
