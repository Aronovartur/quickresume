from django import forms
from .models import MasterResume, JobDescription, TailoredResume, ResumeLink, CoverLetter


class MasterResumeForm(forms.ModelForm):
    class Meta:
        model = MasterResume
        fields = ['name', 'target_role', 'content', 'is_active']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. CSM Resume — Jane Doe',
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


class GenerateResumeForm(forms.Form):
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

    def __init__(self, *args, model_choices=None, initial_jd=None, initial_mr=None, **kwargs):
        super().__init__(*args, **kwargs)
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
        help_text='Your OpenRouter API key. Stored in the database.',
    )
    default_model = forms.CharField(
        required=False,
        label='Primary Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. anthropic/claude-opus-4',
        }),
        help_text='The capable model used to write resumes.',
    )
    utility_model = forms.CharField(
        required=False,
        label='Utility Model',
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': 'e.g. meta-llama/llama-3.1-8b-instruct',
        }),
        help_text=(
            'Cheap model for preprocessing: strips JD boilerplate and extracts keywords '
            'before the primary model sees the input. Leave blank to skip preprocessing.'
        ),
    )
    resume_system_prompt = forms.CharField(
        required=False,
        label='Resume System Prompt',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 20,
            'style': 'font-family:monospace;font-size:13px;',
        }),
        help_text=(
            'The system prompt sent to the primary model when generating a tailored resume. '
            'Leave blank to use the built-in default.'
        ),
    )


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
