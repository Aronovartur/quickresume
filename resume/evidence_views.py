from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render

from resume.models import CandidateEvidence, JobDescription, MasterResume, ResumeClaimApproval, TailoredResume
from resume.services.evidence_coverage import evidence_coverage
from resume.services.evidence import add_evidence, approve_claims, claims, review_claim
from resume.services.revisions import ensure_revision


class EvidenceForm(forms.Form):
    title = forms.CharField(max_length=200)
    statement = forms.CharField(widget=forms.Textarea(attrs={'rows': 3}))
    master = forms.ModelChoiceField(queryset=MasterResume.objects.none(), required=False, label='Source resume')
    quote = forms.CharField(required=False, strip=False, widget=forms.Textarea(attrs={'rows': 3}), label='Exact source excerpt')
    supersedes = forms.ModelChoiceField(queryset=CandidateEvidence.objects.none(), required=False, label='Corrects existing evidence')

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['master'].queryset = MasterResume.objects.filter(owner=owner)
        self.fields['supersedes'].queryset = CandidateEvidence.objects.filter(owner=owner, corrections__isnull=True)
        self.fields['master'].label_from_instance = lambda obj: obj.name
        self.fields['supersedes'].label_from_instance = lambda obj: obj.title
        for field in self.fields.values():
            field.widget.attrs['class'] = 'form-control'


class ReviewForm(forms.Form):
    version = forms.IntegerField(min_value=1)
    line_number = forms.IntegerField(min_value=1, required=False)
    evidence_id = forms.IntegerField(min_value=1, required=False)
    rationale = forms.CharField(required=False)
    action = forms.ChoiceField(choices=[('review', 'Review'), ('approve', 'Approve')])


@login_required
def evidence_library(request):
    form = EvidenceForm(request.POST or None, owner=request.user)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            add_evidence(request.user, title=data['title'], statement=data['statement'],
                         master_id=data['master'].pk if data['master'] else None, quote=data['quote'],
                         supersedes_id=data['supersedes'].pk if data['supersedes'] else None)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Evidence saved. Earlier versions and review snapshots are preserved.')
            return redirect('evidence_library')
    items = CandidateEvidence.objects.filter(owner=request.user).prefetch_related('corrections')
    return render(request, 'resume/evidence_library.html', {'form': form, 'page': Paginator(items, 25).get_page(request.GET.get('page'))})


@login_required
def claim_review(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    if request.method == 'POST':
        form = ReviewForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                if data['action'] == 'approve':
                    approve_claims(request.user, pk, version=data['version'])
                    messages.success(request, 'Human claim review approved for this revision.')
                else:
                    review_claim(request.user, pk, version=data['version'], line_number=data['line_number'],
                                 evidence_id=data['evidence_id'], rationale=data['rationale'])
                    messages.success(request, 'Claim review saved.')
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
        else:
            messages.error(request, 'Invalid review fields. Reload and try again.')
        return redirect('claim_review', pk=pk)
    revision = ensure_revision(resume)
    if request.GET.get('revision'):
        try:
            number = int(request.GET['revision'])
        except ValueError:
            number = 0
        revision = get_object_or_404(resume.revisions, number=number)
    reviews = {r.line_number: r for r in revision.claim_reviews.all()}
    rows = claims(revision.content)
    superseded = set(CandidateEvidence.objects.filter(owner=request.user, corrections__isnull=False).values_list('pk', flat=True))
    for row in rows:
        row['review'] = reviews.get(row['number'])
        row['outdated'] = bool(row['review'] and row['review'].evidence_snapshot.get('id') in superseded)
    return render(request, 'resume/claim_review.html', {
        'resume': resume, 'revision': revision, 'rows': rows,
        'historical': revision.number != resume.revision_number,
        'revisions': resume.revisions.all(),
        'approval': ResumeClaimApproval.objects.filter(revision=revision).first(),
        'unreviewed': sum(not row['review'] for row in rows),
        'evidence': CandidateEvidence.objects.filter(owner=request.user, corrections__isnull=True),
    })


@login_required
def jd_evidence_coverage(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk, owner=request.user)
    return render(request, 'resume/jd_evidence_coverage.html', {'jd': jd, 'coverage': evidence_coverage(request.user, jd)})
