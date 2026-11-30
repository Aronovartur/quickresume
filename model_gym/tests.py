import io
from unittest.mock import patch
from django.contrib.auth.models import User
from django.core.management import call_command, CommandError
from django.test import TestCase as DjangoTestCase, override_settings
from django.urls import reverse

from .models import TestCase, EvalRun, ModelOutput, Score, HumanReview
from .services.reporting import dataset_snapshot, summarize, output_fingerprint, compare_runs
from .services.judge import score_output, JudgeError


@override_settings(LOCAL_MODE=False)
class EvaluationTests(DjangoTestCase):
    def setUp(self):
        self.staff = User.objects.create_user('evaluator', is_staff=True)
        self.user = User.objects.create_user('candidate')
        self.case = TestCase.objects.create(name='Fixture', job_description='Python role', source_material='Built Python tools')
        self.run = self.new_run()
        self.client.force_login(self.staff)

    def new_run(self):
        return EvalRun.objects.create(models_tested=['model'], dataset_snapshot=dataset_snapshot([self.case]))

    def output(self, run=None, **kwargs):
        return ModelOutput.objects.create(eval_run=run or self.run, test_case=self.case,
            model_name='model', output_text='Built Python tools', **kwargs)

    def score(self, output, **kwargs):
        fields = dict(faithfulness=5, relevance_to_jd=4, bullet_quality=4, formatting_adherence=4, judge_model='judge')
        fields.update(kwargs)
        return Score.objects.create(model_output=output, **fields)

    def review(self, output, agree=True):
        return HumanReview.objects.create(model_output=output, reviewer=self.staff,
            fingerprint=output_fingerprint(output), agrees_with_judge=agree, notes='Checked each claim against source.')

    def test_staff_only_and_no_provider_calls_on_view(self):
        with patch('model_gym.services.judge.OpenRouterService') as provider:
            self.assertEqual(self.client.get(reverse('eval_dashboard')).status_code, 200)
            self.assertEqual(self.client.get(reverse('eval_run_detail', args=[self.run.pk])).status_code, 200)
            provider.assert_not_called()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('eval_dashboard')).status_code, 403)
        self.assertEqual(self.client.post(reverse('eval_run_detail', args=[self.run.pk])).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('eval_dashboard')).status_code, 302)

    def test_failure_and_unscored_outputs_are_visible_without_fake_averages(self):
        item = self.output(error='Unavailable')
        row = summarize(self.run, [item])[0]
        self.assertEqual(row['status'], 'Blocked')
        self.assertEqual(row['failures'], 1)
        self.assertEqual(row['means'], [None] * 4)
        self.assertIsNone(row['latency'])
        item.error = ''
        row = summarize(self.run, [item])[0]
        self.assertEqual(row['unscored'], 1)
        self.assertEqual(row['status'], 'Incomplete')

    def test_flags_and_low_faithfulness_block_even_with_high_other_scores(self):
        item = self.output()
        self.score(item, faithfulness=2, relevance_to_jd=5, bullet_quality=5, formatting_adherence=5)
        row = summarize(self.run, [item])[0]
        self.assertEqual(row['violations'], 1)
        self.assertEqual(row['status'], 'Blocked')

    def test_missing_and_duplicate_case_results_cannot_be_ready(self):
        self.assertEqual(summarize(self.run, [])[0]['status'], 'Incomplete')
        items = [self.output(), self.output()]
        for item in items:
            self.score(item)
        self.assertEqual(summarize(self.run, items)[0]['status'], 'Incomplete')

    def test_frozen_source_and_legacy_unknown_provenance(self):
        self.output()
        self.case.source_material = 'NEW PRIVATE CONTENT'
        self.case.save()
        response = self.client.get(reverse('eval_run_detail', args=[self.run.pk]))
        self.assertContains(response, 'Built Python tools')
        self.assertNotContains(response, 'NEW PRIVATE CONTENT')
        self.run.dataset_snapshot = {}
        self.run.save()
        response = self.client.get(reverse('eval_run_detail', args=[self.run.pk]))
        self.assertContains(response, 'Legacy run')
        self.assertNotContains(response, 'NEW PRIVATE CONTENT')

    def test_spot_checks_are_append_only_and_stale_forms_rejected(self):
        item = self.output()
        self.score(item)
        url = reverse('eval_run_detail', args=[self.run.pk])
        data = dict(output_id=item.pk, fingerprint=output_fingerprint(item), verdict='agree', notes='Source supports claims')
        self.client.post(url, data)
        self.client.post(url, dict(data, verdict='disagree', notes='Reconsidered a claim'))
        self.assertEqual(item.human_reviews.count(), 2)
        item.output_text = 'Changed'
        item.save()
        self.client.post(url, data)
        self.assertEqual(item.human_reviews.count(), 2)

    def test_gate_requires_human_checks_and_blocks_dimension_regression(self):
        other = self.new_run()
        before, after = self.output(), self.output(other)
        self.score(before)
        self.score(after)
        self.assertEqual(compare_runs(self.run, other, [before], [after])['status'], 'Blocked')
        self.review(before)
        self.review(after)
        self.assertEqual(compare_runs(self.run, other, [before], [after])['status'], 'Pass')
        after.score.bullet_quality = 3
        after.score.save()
        result = compare_runs(self.run, other, [before], [after])
        self.assertEqual(result['status'], 'Blocked')
        self.assertTrue(any('bullet_quality decreased' in text for text in result['reasons']))
        with self.assertRaises(CommandError):
            call_command('check_eval_regression', baseline=self.run.pk, candidate=other.pk, stdout=io.StringIO())

    def test_different_dataset_or_judge_is_not_comparable(self):
        other = self.new_run()
        before, after = self.output(), self.output(other)
        self.score(before)
        self.score(after, judge_model='other judge')
        self.review(before)
        self.review(after)
        self.assertEqual(compare_runs(self.run, other, [before], [after])['status'], 'Blocked')
        other.dataset_snapshot = {}
        self.assertEqual(compare_runs(self.run, other, [before], [after])['status'], 'Incomparable')

    def test_run_command_snapshots_inputs_and_persists_judge_failure(self):
        with patch('model_gym.management.commands.run_eval.runners.run_gpt_oss', return_value=('Resume', 1.0, 10, 20, {})), patch(
                'model_gym.management.commands.run_eval.score_output', side_effect=JudgeError('Invalid JSON')):
            call_command('run_eval', models='gpt-oss', stdout=io.StringIO())
        run = EvalRun.objects.latest('pk')
        self.assertEqual(run.dataset_snapshot['cases'][0]['source_material'], self.case.source_material)
        self.assertEqual(run.outputs.get().judge_error, 'Invalid JSON')

    def test_judge_rejects_string_boolean_and_fractional_scores(self):
        import json
        valid = dict(faithfulness=5, relevance_to_jd=4, bullet_quality=4, formatting_adherence=4, faithfulness_violation=False)
        for invalid in (dict(valid, faithfulness_violation='false'), dict(valid, faithfulness=4.5)):
            with patch('model_gym.services.judge.OpenRouterService') as service:
                service.return_value.ask.return_value = {'content': json.dumps(invalid)}
                with self.assertRaises(JudgeError):
                    score_output('job', 'source', 'output')

    def test_cli_passes_only_after_current_agreeing_spot_checks(self):
        other = self.new_run()
        before, after = self.output(), self.output(other)
        for item in (before, after):
            self.score(item)
            self.review(item)
        out = io.StringIO()
        call_command('check_eval_regression', baseline=self.run.pk, candidate=other.pk, stdout=out)
        self.assertIn('Pass', out.getvalue())
        self.review(after, agree=False)
        with self.assertRaises(CommandError):
            call_command('check_eval_regression', baseline=self.run.pk, candidate=other.pk, stdout=io.StringIO())

    def test_detail_comparison_and_source_markup_are_escaped(self):
        item = self.output()
        self.score(item, overall_notes='<script>alert(1)</script>')
        response = self.client.get(reverse('eval_run_detail', args=[self.run.pk]), {'baseline': self.run.pk})
        self.assertContains(response, 'Incomparable')
        self.assertContains(response, '&lt;script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')

    def test_review_cannot_target_output_in_another_run(self):
        other = self.new_run()
        item = self.output(other)
        self.score(item)
        response = self.client.post(reverse('eval_run_detail', args=[self.run.pk]),
            dict(output_id=item.pk, fingerprint=output_fingerprint(item), verdict='agree', notes='Checked'))
        self.assertEqual(response.status_code, 404)
        self.assertFalse(HumanReview.objects.exists())

    def test_run_command_restores_dropped_tools_and_records_checks(self):
        self.case.source_material = (
            '## Experience\n### Acme | Analyst\n- Cut costs by 40%\n*Tools used: Python, SQL*\n')
        self.case.is_government_job = True
        self.case.save()
        output = '## WORK EXPERIENCE\n\n### Acme | Analyst\n- **Costs:** Cut costs\n'
        with patch('model_gym.management.commands.run_eval.runners.run_gpt_oss',
                   return_value=(output, 1.0, 10, 20, {})) as runner, patch(
                'model_gym.management.commands.run_eval.score_output', side_effect=JudgeError('skip')):
            call_command('run_eval', models='gpt-oss', stdout=io.StringIO())
        self.assertEqual(runner.call_args.kwargs, {'keywords': None, 'is_government_job': True})
        saved = EvalRun.objects.latest('pk').outputs.get()
        self.assertIn('%% Python, SQL', saved.output_text)
        self.assertEqual(saved.checks['tools_lines_expected'], 1)
        self.assertEqual(saved.checks['tools_lines_repaired'], 1)
        self.assertEqual((saved.checks['numbers_expected'], saved.checks['numbers_kept']), (1, 0))
        self.assertEqual(saved.checks['numbers_dropped'], ['40%'])

    def test_gate_blocks_when_deterministic_checks_regress(self):
        other = self.new_run()
        checks = {'version': 1, 'tools_lines_repaired': 0, 'projects_repaired': 0,
                  'fidelity_critical': 0, 'numbers_kept': 3}
        before = self.output(checks=checks)
        after = self.output(other, checks=dict(checks, numbers_kept=2, tools_lines_repaired=1))
        for item in (before, after):
            self.score(item)
            self.review(item)
        result = compare_runs(self.run, other, [before], [after])
        self.assertEqual(result['status'], 'Blocked')
        self.assertTrue(any('tools lines the model dropped rose' in r for r in result['reasons']))
        self.assertTrue(any('numbers kept from the master fell' in r for r in result['reasons']))
        # Runs recorded before checks existed still compare on the judge alone.
        legacy = self.output(other)
        self.score(legacy)
        self.review(legacy)
        self.assertEqual(compare_runs(self.run, other, [before], [legacy])['status'], 'Pass')
