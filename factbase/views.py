from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Prefetch
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from resume.models import AppSettings, JobDescription, MasterResume

from .models import (
    FAMILY_CHOICES, Accomplishment, AccomplishmentVariant, FactBaseImport, FactGenerationRun, FactItem, FactJob,
)
from .services.analysis import analyze_jd
from .services.scoring import select
from .services.facts import bare_numbers, extract_metric, extract_scope
from .services.importer import apply_import, fact_base_is_empty, preview, start_import
from .services.method import get_generation_method
from .services.pipeline import create_run, decide_drafts, launch_run
from .services.tags import TAGS, clean_tags, tag_text
from .services.variants import check_variant_text, save_variant


def _jobs_for(user):
    return FactJob.objects.filter(owner=user).prefetch_related(Prefetch(
        'accomplishments',
        queryset=Accomplishment.objects.filter(is_archived=False).annotate(
            evidence_count=Count('evidence')).prefetch_related('variants'),
    ))


def home(request):
    jobs = list(_jobs_for(request.user))
    for job in jobs:
        for acc in job.accomplishments.all():
            acc.active_by_family = {v.family: v for v in acc.variants.all() if v.is_active}
    return render(request, 'factbase/home.html', {
        'jobs': jobs,
        'items': FactItem.objects.filter(owner=request.user),
        'imports': FactBaseImport.objects.filter(owner=request.user)[:20],
        'families': FAMILY_CHOICES,
        'method': get_generation_method(request.user),
        'is_empty': fact_base_is_empty(request.user),
    })


def import_start(request):
    masters = MasterResume.objects.filter(owner=request.user, is_active=True)
    if request.method == 'POST':
        master = get_object_or_404(MasterResume, pk=request.POST.get('master_resume'), owner=request.user)
        imp = start_import(request.user, master)
        return redirect('factbase:import_review', pk=imp.pk)
    return render(request, 'factbase/import_start.html', {
        'masters': masters, 'is_empty': fact_base_is_empty(request.user),
    })


def import_review(request, pk):
    imp = get_object_or_404(FactBaseImport, pk=pk, owner=request.user)
    if request.method == 'POST' and imp.status == 'pending':
        action = request.POST.get('action')
        if action == 'discard':
            imp.status = 'discarded'
            imp.save(update_fields=['status'])
            messages.info(request, 'Import discarded. Nothing was added to the fact base.')
            return redirect('factbase:home')
        imp.proposal = request.POST.get('proposal', imp.proposal)
        family = request.POST.get('family', '')
        imp.family = family if family in dict(FAMILY_CHOICES) else ''
        imp.save(update_fields=['proposal', 'family'])
        if action == 'apply':
            try:
                counts = apply_import(imp)
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                messages.success(request, (
                    f"Imported {counts['jobs']} role(s), {counts['accomplishments']} accomplishment(s), "
                    f"{counts['variants']} variant(s) and {counts['items']} other item(s). "
                    f"{counts['duplicates']} duplicate(s) skipped. Your master resume was not changed."))
                return redirect('factbase:home')
        return redirect('factbase:import_review', pk=imp.pk)
    return render(request, 'factbase/import_review.html', {
        'imp': imp, 'preview': preview(imp.proposal), 'families': FAMILY_CHOICES,
    })


def accomplishment_edit(request, pk):
    acc = get_object_or_404(Accomplishment.objects.select_related('job'), pk=pk, owner=request.user)
    variant_errors = []
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'save':
            fact = ' '.join(request.POST.get('fact', '').split())
            metric = request.POST.get('metric', '').strip()
            if not fact:
                messages.error(request, 'The default phrasing cannot be empty.')
            elif not bare_numbers(metric) <= bare_numbers(fact):
                messages.error(request, 'Every number in the metric must appear in the default phrasing.')
            else:
                changed_fact = fact != acc.fact
                acc.fact = fact
                acc.metric = metric if not changed_fact or request.POST.get('keep_metric') else extract_metric(fact)
                acc.scope = request.POST.get('scope', '').strip() if not changed_fact else extract_scope(fact)
                raw_tags = request.POST.get('tags', '')
                acc.tags = clean_tags(raw_tags.split(',')) if raw_tags.strip() else tag_text(fact)
                acc.save()
                stale = [v for v in acc.variants.filter(is_active=True) if check_variant_text(acc, v.text)]
                if stale:
                    messages.warning(request, f'{len(stale)} variant(s) no longer match the facts; '
                                              'they will not be used until replaced.')
                messages.success(request, f'{acc.code} saved.')
                return redirect('factbase:accomplishment_edit', pk=acc.pk)
        elif action == 'variant':
            family = request.POST.get('family', '')
            text = ' '.join(request.POST.get('text', '').split())
            if family not in dict(FAMILY_CHOICES):
                variant_errors.append('Choose a role family.')
            else:
                variant_errors = check_variant_text(acc, text)
            if not variant_errors:
                save_variant(acc, family, text, provenance='hand_written')
                messages.success(request, f'Saved the {dict(FAMILY_CHOICES)[family]} phrasing for {acc.code}.')
                return redirect('factbase:accomplishment_edit', pk=acc.pk)
    variants = AccomplishmentVariant.objects.filter(accomplishment=acc).select_related('source_application__job_description')
    return render(request, 'factbase/accomplishment_edit.html', {
        'acc': acc, 'variants': variants, 'families': FAMILY_CHOICES, 'all_tags': TAGS,
        'variant_errors': variant_errors,
        'posted_family': request.POST.get('family', ''), 'posted_text': request.POST.get('text', ''),
    })


@require_POST
def accomplishment_archive(request, pk):
    acc = get_object_or_404(Accomplishment, pk=pk, owner=request.user)
    acc.is_archived = not acc.is_archived
    acc.save(update_fields=['is_archived'])
    messages.info(request, f'{acc.code} {"archived" if acc.is_archived else "restored"}.')
    return redirect('factbase:home')


def score_preview(request):
    """Stages 1-2 for one job, computed live in code: analysis, scores, selection. No model calls."""
    jds = JobDescription.objects.filter(owner=request.user).order_by('-created_at')[:200]
    jd = None
    context = {'jds': jds, 'families': FAMILY_CHOICES}
    if request.GET.get('jd', '').isdigit():
        jd = get_object_or_404(JobDescription, pk=int(request.GET['jd']), owner=request.user)
        jobs = list(_jobs_for(request.user))
        analysis = analyze_jd(jd.title, jd.content)
        result = select(jobs, analysis)
        accs = {a.pk: a for job in jobs for a in job.accomplishments.all()}
        selected = {item['id'] for job in result['jobs'] for item in job['items']}
        rows = []
        for job in jobs:
            for acc in job.accomplishments.all():
                score = result['scores'][str(acc.pk)]
                rows.append({'acc': acc, 'job': job, 'score': score, 'selected': acc.pk in selected})
        context.update(jd=jd, analysis=analysis, result=result, rows=rows, accs=accs,
                       mix=sorted(analysis['family_mix'].items(), key=lambda kv: -kv[1]),
                       drafts=[{'acc': accs[d['id']], 'family': dict(FAMILY_CHOICES)[d['family']]}
                               for d in result['drafts_needed']])
    return render(request, 'factbase/score_preview.html', context)


def generate(request):
    """Single-resume generation with the new method."""
    jds = JobDescription.objects.filter(owner=request.user).order_by('-created_at')[:200]
    default_model = AppSettings.get('default_model', '', user=request.user)
    if request.method == 'POST':
        jd = get_object_or_404(JobDescription, pk=request.POST.get('job_description'), owner=request.user)
        try:
            run = create_run(request.user, jd, request.POST.get('model_id') or default_model)
            launch_run(run, request.user)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            return redirect('factbase:run_detail', pk=run.pk)
    initial_jd = request.GET.get('jd', '')
    return render(request, 'factbase/generate.html', {
        'jds': jds, 'initial_jd': int(initial_jd) if initial_jd.isdigit() else None,
        'default_model': default_model, 'is_empty': fact_base_is_empty(request.user),
        'runs': FactGenerationRun.objects.filter(owner=request.user).select_related('job_description')[:15],
    })


def run_detail(request, pk):
    run = get_object_or_404(FactGenerationRun.objects.select_related('job_description', 'tailored_resume'),
                            pk=pk, owner=request.user)
    drafts = list(run.drafts.select_related('accomplishment__job'))
    accs = {a.pk: a for a in Accomplishment.objects.filter(owner=request.user)}
    selection = []
    for job in (run.selection or {}).get('jobs', []):
        selection.append({'heading': job['heading'], 'items': [
            dict(item, code=f"A{item['id']}", reason=run.selection['scores'].get(str(item['id']), {}).get('reason', ''))
            for item in job['items']]})
    return render(request, 'factbase/run_detail.html', {
        'run': run, 'drafts': drafts, 'selection': selection, 'families': dict(FAMILY_CHOICES),
        'mix': sorted((run.analysis or {}).get('family_mix', {}).items(), key=lambda kv: -kv[1]),
        'dropped': [dict(d, acc=accs.get(d['id'])) for d in (run.selection or {}).get('dropped', [])],
    })


@require_POST
def run_decide(request, pk):
    run = get_object_or_404(FactGenerationRun, pk=pk, owner=request.user)
    approve_all = request.POST.get('approve_all')
    decisions = {}
    for draft in run.drafts.filter(status='pending'):
        action = 'approve' if approve_all else request.POST.get(f'action_{draft.pk}')
        if action in ('approve', 'reject'):
            decisions[draft.pk] = (action, request.POST.get(f'text_{draft.pk}', draft.text))
    try:
        errors = decide_drafts(run, decisions)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
        return redirect('factbase:run_detail', pk=run.pk)
    for error in errors:
        messages.error(request, error)
    run.refresh_from_db()
    if run.status == 'assembling':
        launch_run(run, request.user)
        messages.success(request, 'Saved your decisions. Assembling the resume now.')
    return redirect('factbase:run_detail', pk=run.pk)
