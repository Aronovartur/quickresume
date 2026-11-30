import difflib
import uuid
from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from resume.models import AppSettings, CandidateEvidence, ResumeSectionProposal, SectionGenerationRequest, TailoredResume
from resume.services.revisions import ensure_revision
from resume.services.tailoring import sections, propose_section, decide_section, proposal_span


class SectionForm(forms.Form):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    section_index = forms.TypedChoiceField(coerce=int, widget=forms.HiddenInput)
    replacement = forms.CharField(required=False, strip=False, widget=forms.Textarea(attrs={'rows': 14}), label='Proposed section text (including its heading)')
    rationale = forms.CharField(widget=forms.Textarea(attrs={'rows': 3}), label='Relevance to the job and factual basis')
    evidence = forms.ModelMultipleChoiceField(queryset=CandidateEvidence.objects.none(), required=False)

    def __init__(self, *args, resume, rows, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['section_index'].choices = [(row['index'], row['title']) for row in rows]
        self.fields['evidence'].queryset = CandidateEvidence.objects.filter(owner=resume.owner, corrections__isnull=True)
        self.fields['evidence'].label_from_instance = lambda item: item.title
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


class SectionAIForm(forms.Form):
    request_id = forms.UUIDField(widget=forms.HiddenInput)
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    section_index = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    model_id = forms.CharField(max_length=300, label='Model ID')
    instruction = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={'rows': 3}), label='What should this section emphasize or improve?')
    evidence = forms.ModelMultipleChoiceField(queryset=CandidateEvidence.objects.none(), required=False)

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['evidence'].queryset = CandidateEvidence.objects.filter(owner=owner, corrections__isnull=True)
        self.fields['evidence'].label_from_instance = lambda item: item.title
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


@login_required
def tailoring_editor(request, pk):
    resume = get_object_or_404(TailoredResume.objects.select_related('master_resume', 'application__job_description'), pk=pk, owner=request.user)
    revision = ensure_revision(resume)
    rows = sections(revision.content)
    try:
        selected_index = int(request.POST.get('section_index', 0) if request.method == 'POST' else request.GET.get('section', 0))
    except ValueError:
        selected_index = 0
    selected = next((row for row in rows if row['index'] == selected_index), rows[0])
    is_ai = request.method == 'POST' and request.POST.get('action') == 'generate'
    ai_form = SectionAIForm(request.POST if is_ai else None, owner=request.user, auto_id="ai_%s", initial={
        'request_id': uuid.uuid4(), 'version': revision.number, 'section_index': selected['index'],
        'model_id': AppSettings.get('default_model', '', user=request.user),
    })
    if is_ai and ai_form.is_valid():
        from resume.services.section_generation import create_section_request
        from workers.services.runner import launch_section_generation
        data = ai_form.cleaned_data
        try:
            suggestion, _ = create_section_request(request.user, pk, request_id=data['request_id'],
                version=data['version'], section_index=data['section_index'], model_id=data['model_id'],
                instruction=data['instruction'], evidence_ids=[item.pk for item in data['evidence']])
            launch_section_generation(suggestion, request.user)
        except ValidationError as exc:
            ai_form.add_error(None, exc)
        else:
            messages.success(request, 'Section suggestion requested. Refresh this page to see the result; the draft will not change until you accept a proposal.')
            return redirect('tailoring_editor', pk=pk)
    form = SectionForm(request.POST if request.method == 'POST' and not is_ai else None, resume=resume, rows=rows,
                       initial={'version': revision.number, 'section_index': selected['index'], 'replacement': selected['text']})
    if request.method == 'POST' and not is_ai and form.is_valid():
        data = form.cleaned_data
        try:
            propose_section(request.user, pk, version=data['version'], section_index=data['section_index'],
                replacement=data['replacement'], rationale=data['rationale'], evidence_ids=[item.pk for item in data['evidence']])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Proposal saved for review. The draft has not changed.')
            return redirect('tailoring_editor', pk=pk)
    proposals = ResumeSectionProposal.objects.filter(revision__tailored_resume=resume).select_related('revision', 'result_revision', 'accepted_base_revision', 'undo_revision')
    page = Paginator(proposals, 20).get_page(request.GET.get('page'))
    for proposal in page:
        original = proposal.revision.content[proposal.start:proposal.end]
        proposal.diff = '\n'.join(difflib.unified_diff(original.splitlines(), proposal.replacement.splitlines(), fromfile='Original section', tofile='Proposed section', lineterm=''))
        proposal.can_accept = proposal.status == 'pending' and proposal_span(proposal, revision.content) is not None
        proposal.rebased = proposal.can_accept and proposal.revision.number != revision.number
        proposal.can_undo = proposal.status == 'accepted' and proposal_span(proposal, revision.content, undo=True) is not None
    inputs = resume.generation_inputs or {}
    return render(request, 'resume/tailoring_editor.html', {
        'resume': resume, 'revision': revision, 'rows': rows, 'selected': selected, 'form': form, 'page': page, 'ai_form': ai_form,
        'suggestion_requests': SectionGenerationRequest.objects.filter(revision__tailored_resume=resume).select_related('worker', 'revision', 'proposal')[:20],
        'source': inputs.get('master_resume', {}).get('content', resume.master_resume.content if resume.master_resume else ''),
        'source_captured': 'master_resume' in inputs,
        'job': inputs.get('job_description', {}).get('content', resume.application.job_description.content),
        'job_captured': 'job_description' in inputs,
    })


@login_required
@require_POST
def tailoring_decision(request, pk, proposal_pk):
    get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    get_object_or_404(ResumeSectionProposal, pk=proposal_pk, revision__tailored_resume_id=pk)
    try:
        version = int(request.POST.get('version', ''))
        decide_section(request.user, pk, proposal_pk, version=version, action=request.POST.get('action'))
    except (ValueError, ValidationError) as exc:
        messages.error(request, ' '.join(exc.messages) if isinstance(exc, ValidationError) else 'Invalid revision.')
    else:
        messages.success(request, 'Proposal decision saved. Accepted changes and undo create a new revision; regenerate the PDF and review claims again.')
    return redirect('tailoring_editor', pk=pk)


@login_required
@require_POST
def recover_section_suggestion(request, pk, request_id):
    from resume.services.section_generation import finish_section_request
    suggestion = get_object_or_404(SectionGenerationRequest, pk=request_id, revision__tailored_resume_id=pk, revision__tailored_resume__owner=request.user)
    try:
        finish_section_request(suggestion.pk, owner=request.user)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    else:
        messages.success(request, 'Saved response recovered as a proposal without another model call.')
    return redirect('tailoring_editor', pk=pk)
