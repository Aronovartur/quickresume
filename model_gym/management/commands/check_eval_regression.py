from django.core.management.base import BaseCommand, CommandError
from model_gym.models import EvalRun
from model_gym.services.reporting import compare_runs


class Command(BaseCommand):
    help = 'Compare saved eval runs without model calls; exit nonzero unless the regression gate passes.'

    def add_arguments(self, parser):
        parser.add_argument('--baseline', type=int, required=True)
        parser.add_argument('--candidate', type=int, required=True)

    def handle(self, *args, **options):
        try:
            baseline = EvalRun.objects.get(pk=options['baseline'])
            candidate = EvalRun.objects.get(pk=options['candidate'])
        except EvalRun.DoesNotExist as exc:
            raise CommandError('Evaluation run not found.') from exc
        def outputs(run):
            return list(run.outputs.select_related('score', 'eval_run').prefetch_related('human_reviews'))
        result = compare_runs(baseline, candidate, outputs(baseline), outputs(candidate))
        self.stdout.write(result['status'] + '\n' + '\n'.join(result['reasons']))
        if result['status'] != 'Pass':
            raise CommandError('Evaluation regression gate did not pass.')
