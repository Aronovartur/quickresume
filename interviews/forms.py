import os

from django import forms

from resume.models import Application

from .services.chunks import MAX_UPLOAD_BYTES, UPLOAD_EXTENSIONS


class _OwnerScopedForm(forms.Form):
    """Base: an optional application picker limited to the current user's applications."""

    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = owner
        for field in self.fields.values():
            if not isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault('class', 'form-control')
        self.fields['application'].queryset = (
            Application.objects.filter(owner=owner).select_related('job_description').order_by('-created_at')
        )


class RecordingDetailsForm(_OwnerScopedForm):
    title = forms.CharField(max_length=200)
    application = forms.ModelChoiceField(queryset=Application.objects.none(), required=False)
    meeting_url = forms.URLField(required=False, max_length=500)
    consent_confirmed = forms.BooleanField(required=True, error_messages={
        'required': 'Confirm that you are allowed to record this conversation.',
    })
    consent_note = forms.CharField(required=False, max_length=2000)


class RecordingEditForm(_OwnerScopedForm):
    title = forms.CharField(max_length=200)
    application = forms.ModelChoiceField(queryset=Application.objects.none(), required=False)
    meeting_url = forms.URLField(required=False, max_length=500)
    consent_note = forms.CharField(required=False, max_length=2000)


class UploadForm(RecordingDetailsForm):
    audio_mixed = forms.FileField(required=False)
    audio_them = forms.FileField(required=False)
    audio_you = forms.FileField(required=False)

    def clean(self):
        cleaned = super().clean()
        files = {k: cleaned.get(k) for k in ('audio_mixed', 'audio_them', 'audio_you')}
        if not any(files.values()):
            raise forms.ValidationError('Choose at least one audio or video file.')
        if files['audio_mixed'] and (files['audio_them'] or files['audio_you']):
            raise forms.ValidationError(
                'Upload either one file with everyone in it, or separate files for them and you — not both.'
            )
        for name, f in files.items():
            if not f:
                continue
            if os.path.splitext(f.name)[1].lower() not in UPLOAD_EXTENSIONS:
                self.add_error(name, f'"{f.name}" is not a supported audio or video file.')
            elif f.size > MAX_UPLOAD_BYTES:
                self.add_error(name, f'"{f.name}" is larger than {MAX_UPLOAD_BYTES // 1024 ** 2} MB.')
        return cleaned
