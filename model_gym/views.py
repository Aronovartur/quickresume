from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.contrib import messages
from django.db import transaction
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, render, redirect
from django.views.decorators.http import require_http_methods

from .models import EvalRun, ModelOutput, HumanReview
from .services.reporting import summarize, output_fingerprint, current_review, compare_runs


@login_required
@require_http_methods(['GET', 'POST'])
def dashboard(request, pk=None):
    if not request.user.is_staff:
        raise PermissionDenied
    if request.method == 'POST':
        if pk is None:
            raise PermissionDenied
        with transaction.atomic():
            output = get_object_or_404(ModelOutput.objects.select_for_update(of=('self',)).select_related('score', 'eval_run'),
                pk=request.POST.get('output_id') if request.POST.get('output_id', '').isdigit() else 0, eval_run_id=pk)
            fingerprint = output_fingerprint(output)
            notes = request.POST.get('notes', '').strip()
            verdict = request.POST.get('verdict')
            if (not fingerprint or request.POST.get('fingerprint') != fingerprint or not notes
                    or len(notes) > 10000 or verdict not in ('agree', 'disagree')):
                messages.error(request, 'Review was not saved. Reload the output and provide a verdict and notes (at most 10,000 characters).')
            else:
                HumanReview.objects.create(model_output=output, reviewer=request.user, fingerprint=fingerprint,
                    agrees_with_judge=verdict == 'agree', notes=notes)
                messages.success(request, 'Human spot-check saved for this exact output and judge result.')
        return redirect('eval_run_detail', pk=pk)
    runs = Paginator(EvalRun.objects.order_by('-pk'), 25).get_page(request.GET.get('page'))
    run = get_object_or_404(EvalRun, pk=pk) if pk is not None else None
    outputs, summary, comparison = [], [], None
    if run:
        outputs = list(run.outputs.select_related('test_case', 'score', 'eval_run').prefetch_related('human_reviews').order_by('test_case_id', 'model_name', 'pk'))
        snapshots = {case['id']: case for case in run.dataset_snapshot.get('cases', [])}
        for output in outputs:
            output.frozen_case = snapshots.get(output.test_case_id)
            output.review_fingerprint = output_fingerprint(output)
            output.current_review = current_review(output)
        summary = summarize(run, outputs)
        if request.GET.get('baseline', '').isdigit():
            baseline = get_object_or_404(EvalRun, pk=request.GET['baseline'])
            baseline_outputs = list(baseline.outputs.select_related('score', 'eval_run').prefetch_related('human_reviews'))
            comparison = compare_runs(baseline, run, baseline_outputs, outputs)
    return render(request, 'model_gym/dashboard.html', {
        'runs': runs, 'run': run, 'outputs': outputs, 'summary': summary, 'comparison': comparison,
    })
