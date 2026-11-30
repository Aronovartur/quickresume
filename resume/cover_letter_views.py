import logging

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from resume.models import TailoredResume, CoverLetterRevision
from resume.services.cover_letters import letter_state, save_letter, approve_letter, render_letter_pdf
from resume.services.packets import packet_snapshot


logger = logging.getLogger(__name__)


class LetterForm(forms.Form):
    letter_id = forms.IntegerField(required=False, widget=forms.HiddenInput)
    version = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    resume_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    content = forms.CharField(required=False, strip=False, widget=forms.Textarea(attrs={'rows': 22, 'class': 'form-control'}))
    rationale = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}))
    action = forms.ChoiceField(choices=[('save', 'Save'), ('approve', 'Approve'), ('pdf', 'Render PDF')])


@login_required
@require_http_methods(['GET', 'POST'])
def cover_letter_editor(request, pk):
    get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    resume, letter, revision, source = letter_state(request.user, pk)
    form = LetterForm(request.POST if request.method == 'POST' else None, initial={
        'letter_id': letter.pk if letter else None, 'version': letter.revision_number if letter else 0,
        'resume_version': resume.revision_number, 'content': letter.content if letter else ''})
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            if data['action'] == 'save':
                save_letter(request.user, pk, content=data['content'], expected_letter_id=data['letter_id'],
                            expected_version=data['version'], resume_version=data['resume_version'])
                messages.success(request, 'Cover-letter revision saved. Review it before approving; render a new PDF for downloads.')
            else:
                if (not letter or data['letter_id'] != letter.pk or data['version'] != letter.revision_number
                        or data['resume_version'] != resume.revision_number
                        or data['content'].replace('\r\n', '\n') != letter.content.replace('\r\n', '\n')):
                    raise ValidationError('Save your edits and reload the current versions before reviewing or rendering.')
                if data['action'] == 'approve':
                    approve_letter(request.user, pk, letter_id=data['letter_id'], version=data['version'],
                                   resume_version=data['resume_version'], rationale=data['rationale'])
                    messages.success(request, 'Human consistency review saved for this cover letter and resume revision.')
                else:
                    try:
                        render_letter_pdf(request.user, pk, letter_id=data['letter_id'], version=data['version'])
                    except ValidationError:
                        raise
                    except Exception as exc:
                        logger.exception('Cover-letter PDF rendering failed for resume %s', pk)
                        raise ValidationError('PDF rendering failed. The saved letter is preserved; try rendering again.') from exc
                    messages.success(request, 'Cover-letter PDF rendered.')
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect('cover_letter_editor', pk=pk)
    selected = revision
    if request.method == 'GET' and request.GET.get('revision'):
        try:
            number = int(request.GET['revision'])
        except ValueError:
            number = 0
        if not letter:
            raise Http404('No cover-letter history.')
        selected = get_object_or_404(letter.revisions, number=number)
    approval = revision.approvals.filter(resume_revision=source).first() if revision else None
    approval_issue = ''
    if approval:
        try:
            packet_snapshot(request.user, pk, version=resume.revision_number)
        except ValidationError as exc:
            approval_issue = ' '.join(exc.messages)
    return render(request, 'resume/cover_letter_editor.html', {
        'resume': resume, 'letter': letter, 'revision': selected, 'form': form,
        'approval': approval, 'approval_issue': approval_issue,
        'historical': selected and revision and selected.pk != revision.pk,
        'revisions': letter.revisions.all() if letter else [],
        'prior_approvals': letter.revisions.filter(approvals__isnull=False).distinct() if letter else [],
    })


@login_required
@require_http_methods(['GET'])
def cover_letter_revision_pdf(request, pk, number):
    revision = get_object_or_404(CoverLetterRevision,
        cover_letter__tailored_resume_id=pk, cover_letter__tailored_resume__owner=request.user, number=number)
    if not revision.pdf_file:
        raise Http404('No PDF for this letter revision.')
    try:
        document = revision.pdf_file.open('rb')
    except OSError:
        raise Http404('PDF file not found.')
    response = FileResponse(document, content_type='application/pdf', as_attachment=True,
        filename=f'cover-letter-{revision.cover_letter_id}-r{number}.pdf')
    response['Cache-Control'] = 'private, no-store'
    return response
