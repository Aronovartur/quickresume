from django import forms
from django.contrib.auth.forms import PasswordChangeForm
from django.utils import timezone
from .models import (
    Application, ApplicationLogEntry, MasterResume, JobDescription, TailoredResume, ResumeLink, CoverLetter,
    PromptTemplate, CandidateEvidence,
)


class MasterResumeForm(forms.ModelForm):
    class Meta:
        model = MasterResume
        fields = ['name', 'target_role', 'content', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Implementation, Customer Success, Solutions Engineer',
            }),
            'target_role': forms.Select(attrs={'class': 'form-control'}),
            'content': forms.Textarea(attrs={
                'class': 'form-control monospace',
                'rows': 40,
                'placeholder': (
                    'Paste your full resume here in plain text.\n\n'
                    'Suggested format:\n'
                    'YOUR NAME\n'
                    'Email | Phone | Location | LinkedIn | GitHub\n\n'
                    'PROFESSIONAL SUMMARY\n'
                    'A brief 2-3 sentence summary...\n\n'
                    'WORK EXPERIENCE\n'
                    'Job Title — Company Name (Start – End)\n'
                    '- Accomplishment or responsibility\n'
                    '- Another key achievement\n\n'
                    'EDUCATION\n'
                    'Degree, Major — University (Year)\n\n'
                    'SKILLS\n'
                    'Python, Django, JavaScript, React, ...\n'
                ),
            }),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'name': 'Resume Name',
            'target_role': 'Target Role',
            'content': 'Resume Content (plain text)',
            'is_active': 'Active',
        }


class PromptTemplateForm(forms.ModelForm):
    class Meta:
        model = PromptTemplate
        fields = ['name', 'target_model', 'content', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Opus 4 — Tighter Bullets',
            }),
            'target_model': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. anthropic/claude-opus-4 (leave blank for any model)',
            }),
            'content': forms.Textarea(attrs={
                'class': 'form-control monospace',
                'rows': 40,
            }),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        labels = {
            'name': 'Prompt Name',
            'target_model': 'Target Model',
            'content': 'Prompt Content',
            'is_active': 'Active',
        }


class JobDescriptionForm(forms.ModelForm):
    class Meta:
        model = JobDescription
        fields = ['title', 'company', 'content', 'url']
        widgets = {
            'title': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Senior Software Engineer',
            }),
            'company': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Acme Corp (optional)',
            }),
            'content': forms.Textarea(attrs={
                'class': 'form-control monospace',
                'rows': 20,
                'placeholder': 'Paste the full job description here...',
            }),
            'url': forms.URLInput(attrs={
                'class': 'form-control',
                'placeholder': 'https://... (optional job posting URL)',
            }),
        }


class JobDescriptionBulkImportForm(forms.Form):
    json_file = forms.FileField(
        label='JSON File', required=False,
        widget=forms.ClearableFileInput(attrs={'class': 'form-control', 'accept': '.json,application/json'}),
    )
    json_text = forms.CharField(
        label='...or paste JSON', required=False,
        widget=forms.Textarea(attrs={'class': 'form-control monospace', 'rows': 10,
                                     'placeholder': '[{"title": "...", "company": "...", "content": "...", "url": "..."}]'}),
    )

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get('json_file') and not (cleaned.get('json_text') or '').strip():
            raise forms.ValidationError('Upload a JSON file or paste JSON.')
        return cleaned


class GenerateResumeForm(forms.Form):
    evidence = forms.ModelMultipleChoiceField(
        queryset=CandidateEvidence.objects.none(), required=False,
        label='Candidate evidence (optional)',
        widget=forms.SelectMultiple(attrs={'class': 'form-control', 'size': 6}),
        help_text='Select up to 20 relevant entries you confirm are accurate. Only selected statements and source excerpts are sent to the chosen provider. Review the generated claims afterward.',
    )

    def clean_evidence(self):
        from .services.evidence import generation_evidence
        selected = self.cleaned_data['evidence']
        generation_evidence(self.user, [item.pk for item in selected])
        return selected

    master_resume = forms.ModelChoiceField(
        queryset=MasterResume.objects.filter(is_active=True),
        empty_label='— Select a master resume —',
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Master Resume',
    )
    job_description = forms.ModelChoiceField(
        queryset=JobDescription.objects.all(),
        empty_label='— Select a job description —',
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Job Description',
    )
    model_id = forms.CharField(
        max_length=300,
        label='AI Model',
        widget=forms.Select(attrs={'class': 'form-control'}),
    )
    is_government_job = forms.BooleanField(
        required=False,
        label='Government Job',
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        help_text='Check this if the job is a government/federal position.',
    )
    notes = forms.CharField(
        required=False,
        label='Notes (optional)',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 3,
            'placeholder': 'Any notes about this application...',
        }),
    )

    def __init__(self, *args, model_choices=None, initial_jd=None, initial_mr=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['master_resume'].queryset = MasterResume.objects.filter(
            is_active=True, owner=user
        )
        self.user = user
        self.fields['evidence'].queryset = CandidateEvidence.objects.filter(owner=user, corrections__isnull=True)
        self.fields['evidence'].label_from_instance = lambda item: f'{item.title} — {item.statement[:120]}'
        self.fields['job_description'].queryset = JobDescription.objects.filter(owner=user)
        if model_choices:
            self.fields['model_id'].widget = forms.Select(
                choices=model_choices,
                attrs={'class': 'form-control'},
            )
        else:
            self.fields['model_id'].widget = forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Enter model ID (e.g. anthropic/claude-3-5-sonnet)',
            })
        if initial_jd:
            self.fields['job_description'].initial = initial_jd
        if initial_mr:
            self.fields['master_resume'].initial = initial_mr


class SubmissionDocumentChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        if isinstance(obj, CoverLetter):
            label = f'Cover letter #{obj.pk} for resume #{obj.tailored_resume_id}'
        else:
            label = f'Resume #{obj.pk}'
        return f'{label} — {timezone.localtime(obj.created_at):%Y-%m-%d %H:%M} — {obj.model_used}'


class SubmissionForm(forms.Form):
    confirmation_id = forms.UUIDField(widget=forms.HiddenInput)
    submitted_on = forms.DateField(
        label='Date submitted', initial=timezone.localdate,
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
    )
    destination = forms.CharField(
        max_length=5000, label='Where you submitted',
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Employer portal, email, or URL'}),
    )
    resume = SubmissionDocumentChoiceField(
        queryset=TailoredResume.objects.none(), required=False,
        empty_label='Not recorded / used an external resume',
        widget=forms.Select(attrs={'class': 'form-control'}),
    )
    cover_letter = SubmissionDocumentChoiceField(
        queryset=CoverLetter.objects.none(), required=False, empty_label='No cover letter recorded',
        widget=forms.Select(attrs={'class': 'form-control'}),
    )

    def __init__(self, *args, application, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['resume'].queryset = application.tailored_resumes.filter(owner=application.owner)
        self.fields['cover_letter'].queryset = CoverLetter.objects.filter(
            tailored_resume__application=application, tailored_resume__owner=application.owner,
        )

    def clean(self):
        data = super().clean()
        if data.get('submitted_on') and data['submitted_on'] > timezone.localdate():
            self.add_error('submitted_on', 'The submission date cannot be in the future.')
        letter, resume = data.get('cover_letter'), data.get('resume')
        if letter and (not resume or letter.tailored_resume_id != resume.pk):
            self.add_error('cover_letter', 'Select the cover letter for the selected resume.')
        return data


class ApplicationLogEntryForm(forms.ModelForm):
    class Meta:
        model = ApplicationLogEntry
        fields = ['content']
        widgets = {
            'content': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 3,
                'placeholder': 'e.g. Called recruiter, phone screen scheduled for next Tuesday...',
            }),
        }
        labels = {
            'content': '',
        }


class ResumeLinkForm(forms.ModelForm):
    class Meta:
        model = ResumeLink
        fields = ['label', 'url', 'link_type']
        widgets = {
            'label': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. My GitHub Profile',
            }),
            'url': forms.URLInput(attrs={
                'class': 'form-control',
                'placeholder': 'https://...',
            }),
            'link_type': forms.Select(attrs={'class': 'form-control'}),
        }


class TailoredResumeEditForm(forms.ModelForm):
    expected_version = forms.IntegerField(widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['expected_version'].initial = self.instance.revision_number

    class Meta:
        model = TailoredResume
        fields = ['content', 'notes']
        widgets = {
            'content': forms.Textarea(attrs={
                'class': 'form-control monospace',
                'rows': 40,
            }),
            'notes': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 4,
                'placeholder': 'Any notes about this application...',
            }),
        }
        labels = {
            'content': 'Resume Content',
            'notes': 'Notes',
        }


class SettingsForm(forms.Form):
    gmail_auto_accept = forms.BooleanField(required=False, label='Automatically apply confident Gmail stage updates')
    gmail_label_rejections = forms.BooleanField(required=False, label='Label accepted rejection emails in Gmail')
    gmail_archive_rejections = forms.BooleanField(required=False, label='Archive accepted rejection emails from the inbox')
    fit_assessment_enabled = forms.BooleanField(
        required=False,
        label='Generate a fit assessment when a job description is added',
    )
    gap_analysis_enabled = forms.BooleanField(
        required=False,
        label='Run a gap analysis when an application is moved to Rejected',
    )
    postmortem_enabled = forms.BooleanField(
        required=False,
        label='Write a post mortem when an application is moved to Rejected',
    )
    followup_drafts_enabled = forms.BooleanField(
        required=False,
        label='Draft a follow-up email when an application is moved to Applied',
    )
    generation_method = forms.ChoiceField(
        required=False, label='Resume generation method',
        choices=[
            ('current', 'Current (default): one tailoring call, then restore, page fit and checks in code'),
            ('new', 'New (beta): fact base with role-family variants, scoring and selection in code'),
        ],
        widget=forms.Select(attrs={'class': 'form-control'}),
    )
    ollama_base_url = forms.CharField(
        required=False, label='Ollama server address',
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'http://localhost:11434'}),
    )

    def clean_ollama_base_url(self):
        from .services.ollama import validate_base_url
        value = self.cleaned_data['ollama_base_url']
        if not value:
            return ''
        try:
            return validate_base_url(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc))

    openrouter_api_key = forms.CharField(
        required=False,
        label='OpenRouter API Key',
        widget=forms.PasswordInput(
            render_value=True,
            attrs={
                'class': 'form-control',
                'placeholder': 'sk-or-...',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Powers resume/cover-letter generation (Primary Model below), JD preprocessing '
            '(Utility Model below), and DeepSeek company discovery in Surveillance — billed '
            'per-token by OpenRouter, tracked in the Local API Spend Tally below. Stored in the '
            'database, scoped to your account only.'
        ),
    )
    brave_search_api_key = forms.CharField(
        required=False,
        label='Brave Search API Key',
        widget=forms.PasswordInput(
            render_value=True,
            attrs={
                'class': 'form-control',
                'placeholder': 'BSA...',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Powers Brave-backed search in Surveillance: Greenhouse token discovery, Workday URL '
            'discovery, the Discover Companies sweep, and the default search backend for Discover '
            'via AI company discovery (unless Perplexity is selected there). Has a free tier. '
            'Stored in the database, scoped to your account only.'
        ),
    )
    perplexity_api_key = forms.CharField(
        required=False,
        label='Perplexity API Key',
        widget=forms.PasswordInput(
            render_value=True,
            attrs={
                'class': 'form-control',
                'placeholder': 'pplx-...',
                'autocomplete': 'off',
            }
        ),
        help_text=(
            'Powers Perplexity-backed lookups in Surveillance: writing company descriptions '
            '(enrich_description), and — only when explicitly selected on the Discover via AI '
            'page — an alternative to Brave Search for company discovery. Stored in the '
            'database, scoped to your account only.'
        ),
    )
    default_model = forms.CharField(
        required=False,
        label='Primary Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. anthropic/claude-opus-4',
        }),
        help_text=(
            'The model that actually writes your tailored resume and cover letter — pick your '
            'most capable model here (format: provider/model-name, e.g. anthropic/claude-opus-4). '
            'See the OpenRouter Models card for live pricing and a ranked suggestion list.'
        ),
    )
    batch_model = forms.CharField(
        required=False,
        label='Batch Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. anthropic/claude-haiku-4.5',
        }),
        help_text=(
            'Model used for every resume in a Batch Generate run, instead of the Primary Model '
            'above. Use a normal model id (e.g. anthropic/claude-haiku-4.5) to run each resume '
            'through the fast synchronous API like normal, just with a different model. Use a '
            '":batch"-suffixed id (e.g. anthropic/claude-opus-4.1:batch) to route the whole run '
            "through OpenRouter's async Batch API instead — required for some models, and "
            'usually ~50% cheaper, at the cost of results arriving anywhere from minutes to 24 '
            'hours later instead of immediately (the batch detail page checks automatically). '
            'Leave blank to fall back to the Primary Model.'
        ),
    )
    utility_model = forms.CharField(
        required=False,
        label='Utility Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. meta-llama/llama-3.1-8b-instruct',
        }),
        help_text=(
            'Cheap/fast model used for three things: preprocessing during generation (strips JD '
            'boilerplate, extracts a keyword list — skipped entirely if this is left blank), '
            'auto-selecting which master resume fits a job description (falls back to keyword '
            'matching on resume names if blank), and QA-checking the finished resume PDF for '
            'garbled or truncated text (always runs, falling back to a free model if this is '
            'blank). Good picks: meta-llama/llama-3.1-8b-instruct, google/gemini-flash-1.5-8b, '
            'mistralai/mistral-7b-instruct.'
        ),
    )
    vision_model = forms.CharField(
        required=False,
        label='Vision Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. google/gemini-2.5-flash-lite',
        }),
        help_text=(
            'Model that reads job postings from photos (Add Job Description > Scan from photo). '
            'Must accept images. Leave blank to use google/gemini-2.5-flash-lite (about $0.001 per posting). Cheaper to try: qwen/qwen3.7-flash.'
        ),
    )
    gmail_sync_model = forms.CharField(
        required=False,
        label='Gmail Sync Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. meta-llama/llama-3.2-3b-instruct:free',
        }),
        help_text=(
            'Model used to classify each scanned email and decide whether it moves an '
            'application\'s stage. Runs once per matched email, so a cheap/free model is '
            'plenty — leave blank to use meta-llama/llama-3.2-3b-instruct:free.'
        ),
    )
    advisor_model = forms.CharField(
        required=False,
        label='Advisor Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. anthropic/claude-opus-4',
        }),
        help_text=(
            'Model used by the Advisor chat (tool-calling loop over your applications and '
            'job search). Set this if you want the Advisor on a different model than the '
            'Primary Model above — e.g. a cheaper/faster model for a long back-and-forth, or '
            'a model with stronger tool-calling. Applied to new Advisor sessions only — '
            'existing sessions keep whatever model they were created with. Leave blank to '
            'fall back to the Primary Model.'
        ),
    )
    search_model = forms.CharField(
        required=False,
        label='Search Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. perplexity/sonar or openai/gpt-4o-mini:online',
        }),
        help_text=(
            'Model used for lookups that need current facts rather than text you hand it — '
            'currently, filling in a company\'s website, careers URL, ATS and description when '
            'migrating companies from your applications into Surveillance. Pick a model that '
            'can search the web (e.g. perplexity/sonar, or any model id with the ":online" '
            'suffix). Leave blank to fall back to the Utility Model.'
        ),
    )
    govt_fit_model = forms.CharField(
        required=False,
        label='Govt Fit Scoring Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. google/gemini-2.5-flash-lite',
        }),
        help_text=(
            'Model that reads a government posting against your default master resume and '
            'returns Strong / Moderate / Weak plus the biggest gap (Government JDs > Reader). '
            'Used only for that, and only when you press Assess or run assess_postings. '
            'Leave blank to turn the model read off: it never falls back to another model.'
        ),
    )


class StyledPasswordChangeForm(PasswordChangeForm):
    """PasswordChangeForm with the same widget styling as the rest of the
    settings page's forms — the stock form has no CSS classes on its fields."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['old_password'].widget.attrs.update({
            'class': 'form-control', 'autocomplete': 'current-password',
        })
        self.fields['new_password1'].widget.attrs.update({
            'class': 'form-control', 'autocomplete': 'new-password',
        })
        self.fields['new_password2'].widget.attrs.update({
            'class': 'form-control', 'autocomplete': 'new-password',
        })


class UserStoryForm(forms.Form):
    content = forms.CharField(
        required=False,
        label='Your Story',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 14,
            'placeholder': (
                'Tell the AI about yourself — career goals, tone preferences, things to '
                'emphasize or avoid, personal constraints, etc.\n\n'
                'Example: "I am transitioning from law to tech. Emphasize my analytical '
                'skills and cross-functional communication. Never mention that my law '
                'experience was at a small regional firm — just say \'legal practice\'. '
                'I prefer a confident, direct tone over corporate filler."'
            ),
        }),
        help_text=(
            'Free-form context injected into every LLM call as candidate background. '
            'Use it for anything the AI should always know: career pivot narrative, '
            'tone preferences, things to omit, constraints, or personal priorities.'
        ),
    )


class GmailReviewForm(forms.Form):
    application = forms.ModelChoiceField(queryset=Application.objects.none(), widget=forms.Select(attrs={'class': 'form-control'}))
    stage = forms.ChoiceField(choices=[], widget=forms.Select(attrs={'class': 'form-control'}))
    allow_regression = forms.BooleanField(required=False, label='I confirm moving this application backwards if the selected stage is earlier.')
    state_token = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args, user, proposal, **kwargs):
        from django.core import signing
        from .models import Application
        from .services.gmail import EMAIL_TARGET_STAGES
        super().__init__(*args, **kwargs)
        self.user = user
        applications = list(Application.objects.filter(owner=user).select_related('job_description'))
        self.fields['application'].queryset = Application.objects.filter(owner=user).select_related('job_description')
        self.fields['application'].label_from_instance = lambda app: f'{app.job_description} — currently {app.get_stage_display()}'
        self.fields['stage'].choices = [('', 'Choose a stage')] + [(k, v) for k, v in Application.STAGE_CHOICES if k in EMAIL_TARGET_STAGES]
        self.initial.update(application=proposal.application_id, stage=proposal.proposed_stage,
            state_token=signing.dumps({'owner': user.pk, 'states': {str(app.pk): [app.stage, app.stage_changed_at.isoformat()] for app in applications}}, salt='gmail-review'))

    def clean(self):
        from django.core import signing
        data = super().clean()
        try:
            snapshot = signing.loads(data.get('state_token', ''), salt='gmail-review', max_age=86400)
            if snapshot['owner'] != self.user.pk:
                raise ValueError()
            if data.get('application'):
                data['expected_state'] = snapshot['states'][str(data['application'].pk)]
        except (signing.BadSignature, ValueError, KeyError, TypeError):
            raise forms.ValidationError('This review expired or its application list changed. Reload the page.')
        return data
