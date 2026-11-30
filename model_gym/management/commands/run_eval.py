"""
Runs a full model_gym comparison across the test-case set.

Usage:
    python manage.py run_eval
    python manage.py run_eval --models gpt-oss,claude-sonnet
    python manage.py run_eval --test-case-ids 1,3,5
    python manage.py run_eval --dry-run
    python manage.py run_eval --notes "after prompt tweak for bullet length"
"""
import os

from django.core.management.base import BaseCommand, CommandError

from resume.services.keyword_tiers import parse_keyword_tiers
from resume.services.openrouter import OpenRouterService

from model_gym.models import EvalRun, ModelOutput, Score, TestCase
from model_gym.services import runners
from model_gym.services.reporting import dataset_snapshot, summarize
from model_gym.services.checks import apply_preservation, summarize_checks
from model_gym.services.cost import calculate_cost
from model_gym.services.judge import JudgeError, score_output

# Short flags accepted by --models, mapped to (model_id, runner).
MODEL_CHOICES = {
    'gpt-oss': (runners.MODEL_GPT_OSS_120B, lambda jd, sm, **kw: runners.run_gpt_oss(jd, sm, **kw)),
    'claude-haiku': (
        runners.MODEL_CLAUDE_HAIKU_4_5,
        lambda jd, sm, **kw: runners.run_claude(jd, sm, runners.MODEL_CLAUDE_HAIKU_4_5, **kw),
    ),
    'claude-sonnet': (
        runners.MODEL_CLAUDE_SONNET_5,
        lambda jd, sm, **kw: runners.run_claude(jd, sm, runners.MODEL_CLAUDE_SONNET_5, **kw),
    ),
}


class Command(BaseCommand):
    help = 'Runs candidate models against the model_gym test-case set, scores each output with the judge, and prints a cost/quality summary.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--models', type=str, default=','.join(MODEL_CHOICES),
            help=f'Comma-separated subset of: {", ".join(MODEL_CHOICES)} (default: all).',
        )
        parser.add_argument(
            '--test-case-ids', type=str, default='',
            help='Comma-separated TestCase ids to run (default: all TestCase rows).',
        )
        parser.add_argument(
            '--notes', type=str, default='', help='Free-text note stored on the EvalRun.',
        )
        parser.add_argument(
            '--utility-model', type=str, default='',
            help='OpenRouter model id used to extract tiered keywords from each JD, as production '
                 'does with the utility model. Extracted once per case and shared by every '
                 'candidate model. Default: no keywords (the keyword prompt rules go untested).',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Run only the first test case, for a quick smoke test before a full run.',
        )

    def handle(self, *args, **options):
        model_keys = list(dict.fromkeys(m.strip() for m in options['models'].split(',') if m.strip()))
        unknown = [m for m in model_keys if m not in MODEL_CHOICES]
        if unknown:
            raise CommandError(f'Unknown model(s) in --models: {unknown}. Choices: {list(MODEL_CHOICES)}')
        if not model_keys:
            raise CommandError('--models resolved to an empty list.')

        test_cases = TestCase.objects.all().order_by('id')
        if options['test_case_ids']:
            ids = [int(i) for i in options['test_case_ids'].split(',') if i.strip()]
            test_cases = test_cases.filter(id__in=ids)
        if options['dry_run']:
            test_cases = test_cases[:1]

        test_cases = list(test_cases)
        if not test_cases:
            raise CommandError('No TestCase rows to run. Seed some first with seed_test_cases, or check --test-case-ids.')

        model_ids_tested = [MODEL_CHOICES[k][0] for k in model_keys]
        eval_run = EvalRun.objects.create(notes=options['notes'], models_tested=model_ids_tested,
            dataset_snapshot=dataset_snapshot(test_cases))
        self.stdout.write(self.style.NOTICE(
            f'Created {eval_run} - {len(test_cases)} test case(s) x {len(model_keys)} model(s)'
            + (' [dry run]' if options['dry_run'] else '')
        ))

        for test_case in test_cases:
            keywords = self._keywords(test_case, options['utility_model'])
            for key in model_keys:
                model_id, run_fn = MODEL_CHOICES[key]
                self.stdout.write(f'  {test_case.name} / {model_id} ... ', ending='')
                model_output = self._run_one(eval_run, test_case, model_id, run_fn, keywords)
                if model_output.error:
                    self.stdout.write(self.style.ERROR(f'FAILED ({model_output.error[:120]})'))
                    continue
                self.stdout.write(self.style.SUCCESS(f'ok ({model_output.latency_seconds:.1f}s, ${model_output.cost_usd})'))
                self._score_one(model_output)

        self._print_summary(eval_run)

    def _keywords(self, test_case, utility_model):
        if not utility_model:
            return None
        try:
            service = OpenRouterService(user=None, api_key=os.environ.get('OPENROUTER_API_KEY', ''))
            return parse_keyword_tiers(service.extract_keywords(test_case.job_description, utility_model)['content'])
        except Exception as exc:
            self.stdout.write(self.style.WARNING(f'  {test_case.name}: keyword extraction failed ({exc}); running without'))
            return None

    def _run_one(self, eval_run, test_case, model_id, run_fn, keywords=None):
        try:
            output_text, latency_seconds, prompt_tokens, completion_tokens, raw_response = run_fn(
                test_case.job_description, test_case.source_material,
                keywords=keywords, is_government_job=test_case.is_government_job,
            )
            cost_usd = calculate_cost(model_id, prompt_tokens, completion_tokens)
            # Score what the candidate would actually receive: production
            # restores dropped tools lines and projects before saving, and the
            # checks record how much restoring the prompt left to code.
            try:
                output_text, checks = apply_preservation(test_case.source_material, output_text)
            except Exception as exc:  # a checks bug must not discard a paid-for output
                checks = {'error': str(exc)}
            raw_response = {**(raw_response or {}), 'keywords': keywords}
            return ModelOutput.objects.create(
                eval_run=eval_run, test_case=test_case, model_name=model_id,
                output_text=output_text, latency_seconds=latency_seconds,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                cost_usd=cost_usd, raw_response=raw_response, checks=checks,
            )
        except Exception as exc:
            return ModelOutput.objects.create(
                eval_run=eval_run, test_case=test_case, model_name=model_id, error=str(exc),
            )

    def _score_one(self, model_output):
        try:
            scored = score_output(
                model_output.test_case.job_description,
                model_output.test_case.source_material,
                model_output.output_text,
            )
            Score.objects.create(model_output=model_output, **scored)
        except JudgeError as exc:
            model_output.judge_error = str(exc)
            model_output.save(update_fields=['judge_error'])
            self.stdout.write(self.style.WARNING(f'    judge failed: {exc}'))

    def _print_summary(self, eval_run):
        outputs = list(eval_run.outputs.select_related('score'))
        self.stdout.write(f'\nSummary for {eval_run}')
        for row in summarize(eval_run, outputs):
            means = ', '.join('unknown' if value is None else f'{value:.2f}' for value in row['means'])
            self.stdout.write(
                f"{row['model']}: {row['status']} | {row['attempted']}/{row['expected']} attempts | "
                f"failures={row['failures']} unscored/invalid={row['unscored']} "
                f"scored={row['scored']} faithfulness concerns={row['violations']} | "
                f"faith/relevance/bullets/format={means} | "
                f"recorded candidate cost=${row['cost']:.6f}"
            )
        for model in sorted({item.model_name for item in outputs}):
            totals = summarize_checks([item for item in outputs if item.model_name == model])
            if totals:
                self.stdout.write(
                    f"{model} checks: tools lines dropped {totals['tools_lines_repaired']}/{totals['tools_lines_expected']}, "
                    f"project repairs {totals['projects_repaired']} (of {totals['projects_expected']} projects), "
                    f"numbers kept {totals['numbers_kept']}/{totals['numbers_expected']}, "
                    f"fidelity critical={totals['fidelity_critical']} warning={totals['fidelity_warning']}"
                )
        self.stdout.write(f'Inspect outputs and human spot-checks at /evaluations/{eval_run.pk}/')
