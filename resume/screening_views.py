from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from resume.services.screening_extraction import suggestions, review_suggestion
from resume.models import Application, CandidateEvidence, ScreeningCriterion, ScreeningAnswerRevision
from resume.services.screening import ensure_workspace, add_criterion, save_answer, answer_issues, answer_length, set_criterion_archived


def _style_form(form):
    for field in form.fields.values():
        if not isinstance(field.widget, (forms.HiddenInput, forms.CheckboxInput)):
            field.widget.attrs['class'] = 'form-control'


class CriterionForm(forms.Form):
    kind = forms.ChoiceField(choices=ScreeningCriterion.KINDS)
    question = forms.CharField(strip=False, widget=forms.Textarea(attrs={'rows': 3}))
    source_excerpt = forms.CharField(strip=False, widget=forms.Textarea(attrs={'rows': 3}), label='Exact posting excerpt')
    limit = forms.IntegerField(required=False, min_value=1, max_value=100000, label='Supplied answer limit (leave blank if unknown)')
    limit_unit = forms.ChoiceField(choices=[('characters', 'Characters'), ('words', 'Words')])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style_form(self)


class AnswerForm(forms.Form):
    criterion_id = forms.IntegerField(widget=forms.HiddenInput)
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    content = forms.CharField(required=False, strip=False, widget=forms.Textarea(attrs={'rows': 7}), label='Answer')
    evidence = forms.ModelMultipleChoiceField(queryset=CandidateEvidence.objects.none(), required=False)
    review_notes = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 2}), label='How the evidence supports this answer')
    reviewed = forms.BooleanField(required=False, label='I checked the saved answer against the selected evidence and supplied limit')

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['evidence'].queryset = CandidateEvidence.objects.filter(owner=owner, corrections__isnull=True)
        self.fields['evidence'].label_from_instance = lambda item: item.title
        _style_form(self)


@login_required
@require_http_methods(['GET', 'POST'])
def screening_workspace(request, pk):
    app = get_object_or_404(Application.objects.select_related('job_description'), pk=pk, owner=request.user)
    workspace = ensure_workspace(request.user, pk)
    action = request.POST.get('action') if request.method == 'POST' else None
    criterion_form = CriterionForm(request.POST if action == 'add' else None, initial={'limit_unit': 'characters'})
    extracted = None
    if action == 'extract':
        extracted = suggestions(request.user, workspace)
    if action == 'review_suggestion':
        try:
            initial = review_suggestion(request.user, workspace, request.POST.get('suggestion', ''))
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            criterion_form = CriterionForm(initial=initial)
            messages.info(request, 'Review the suggested section below. Confirm the employer’s question wording, classification and limit before adding it. Split multiple questions manually.')
    answer_form = AnswerForm(request.POST, owner=request.user) if action == 'answer' else None
    if action in ('archive', 'restore'):
        try:
            set_criterion_archived(request.user, pk, int(request.POST.get('criterion_id', '')),
                expected_version=int(request.POST.get('version', '')), archived=action == 'archive')
        except (ValueError, ValidationError) as exc:
            messages.error(request, ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Invalid question version.')
        else:
            messages.success(request, 'Question status updated. Its wording and answer history are preserved.')
        return redirect('screening_workspace', pk=pk)
    form = criterion_form if action == 'add' else answer_form
    if request.method == 'POST' and action not in ('extract', 'review_suggestion'):
        if form is None:
            raise Http404('Unknown screening action.')
        if form.is_valid():
            data = form.cleaned_data
            try:
                if action == 'add':
                    add_criterion(request.user, pk, **data)
                    messages.success(request, 'Question and posting excerpt saved. Add evidence and draft your answer.')
                else:
                    save_answer(request.user, pk, data['criterion_id'], expected_version=data['version'],
                        content=data['content'], evidence_ids=[item.pk for item in data['evidence']],
                        review_notes=data['review_notes'], reviewed=data['reviewed'])
                    messages.success(request, 'Answer revision saved. No application was submitted.')
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect('screening_workspace', pk=pk)
    current_ids = set(CandidateEvidence.objects.filter(owner=request.user, corrections__isnull=True).values_list('pk', flat=True))
    groups = []
    criteria = list(workspace.criteria.prefetch_related('answers').all())
    for kind, label in ScreeningCriterion.KINDS:
        rows = []
        for criterion in criteria:
            if criterion.kind != kind or criterion.archived_at:
                continue
            answers = list(criterion.answers.all())
            latest = answers[0] if answers else None
            bound = answer_form is not None and request.POST.get('criterion_id') == str(criterion.pk)
            row_form = answer_form if bound else AnswerForm(owner=request.user, initial={
                'criterion_id': criterion.pk, 'version': latest.number if latest else 0,
                'content': latest.content if latest else '',
                'evidence': [item['id'] for item in latest.evidence_snapshots if item['id'] in current_ids] if latest else [],
                'review_notes': latest.review_notes if latest else '',
                # Editing requires an explicit new attestation rather than carrying approval forward.
                'reviewed': False})
            # HTML ids must be unique, but submitted names stay shared per independent form.
            row_form.auto_id = f'question_{criterion.pk}_%s'
            rows.append({'criterion': criterion, 'answer': latest, 'form': row_form, 'history': answers,
                         'issues': answer_issues(criterion, latest, current_ids),
                         'length': answer_length(criterion, latest.content) if latest else 0})
        groups.append({'label': label, 'rows': rows})
    historical = None
    if request.GET.get('answer'):
        historical = get_object_or_404(ScreeningAnswerRevision,
            pk=request.GET['answer'] if request.GET['answer'].isdigit() else 0, criterion__workspace=workspace)
    from resume.services.screening_packets import packet_choices
    return render(request, 'resume/screening_workspace.html', {'application': app, 'workspace': workspace,
        'packet_choices': packet_choices(request.user, workspace),
        'extracted': extracted, 'extraction_requested': action == 'extract',
        'source': workspace.source_snapshot, 'groups': groups, 'criterion_form': criterion_form,
        'archived_criteria': [item for item in criteria if item.archived_at],
        'unplaced_answer_form': answer_form if answer_form is not None and not any(
            str(item.pk) == request.POST.get('criterion_id') and not item.archived_at for item in criteria) else None,
        'answer_errors': answer_form.errors if answer_form is not None else None, 'historical': historical,
        'source_changed': workspace.source_snapshot['content'] != app.job_description.content.replace('\r\n', '\n').replace('\r', '\n')})
