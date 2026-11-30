from django import forms
from .models import JobSource, Company
from .services.company_intake import normalize_company_name


class JobSourceForm(forms.ModelForm):
    class Meta:
        model = JobSource
        fields = ['name', 'base_url', 'is_active', 'notes']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Indeed, LinkedIn, Company Careers Page',
            }),
            'base_url': forms.URLInput(attrs={
                'class': 'form-control',
                'placeholder': 'https://example.com/jobs',
            }),
            'is_active': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'notes': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 4,
                'placeholder': 'Optional notes, e.g. search filters or keywords to use for this source.',
            }),
        }
        labels = {
            'name': 'Source Name',
            'base_url': 'Website URL',
            'is_active': 'Actively Monitored',
            'notes': 'Notes',
        }


class CompanyForm(forms.ModelForm):
    def clean_name(self):
        """
        Reject a name that normalizes onto a company already on the list —
        "Acme Inc" when "Acme Corp." exists is the same company, and a
        duplicate row means a duplicate paid enrichment lookup and two sets
        of the same jobs. Points at the existing row rather than silently
        merging, since only the person typing knows which they meant.
        """
        name = self.cleaned_data['name']
        existing = Company.objects.filter(name_key=normalize_company_name(name))
        if self.instance.pk:
            existing = existing.exclude(pk=self.instance.pk)
        match = existing.first()
        if match is not None:
            raise forms.ValidationError(
                f'"{match.name}" is already on the company list — it normalizes to the '
                f'same name. Edit that company instead.'
            )
        return name

    class Meta:
        model = Company
        fields = ['name', 'city', 'province', 'website_url']
        widgets = {
            'name': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Acme Corp',
            }),
            'city': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. Toronto',
            }),
            'province': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'e.g. ON',
            }),
            'website_url': forms.URLInput(attrs={
                'class': 'form-control',
                'placeholder': 'https://example.com',
            }),
        }
        labels = {
            'name': 'Company Name',
            'city': 'City',
            'province': 'Province',
            'website_url': 'Website URL',
        }


class CompanyEditForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = [
            'name', 'city', 'province', 'website_url', 'careers_url',
            'ats_type', 'greenhouse_token', 'scrape_instructions',
        ]
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'city': forms.TextInput(attrs={'class': 'form-control'}),
            'province': forms.TextInput(attrs={'class': 'form-control'}),
            'website_url': forms.URLInput(attrs={
                'class': 'form-control', 'placeholder': 'https://example.com',
            }),
            'careers_url': forms.URLInput(attrs={
                'class': 'form-control', 'placeholder': 'https://example.com/careers',
            }),
            'ats_type': forms.TextInput(attrs={
                'class': 'form-control', 'list': 'known-ats-types', 'placeholder': 'e.g. Greenhouse',
            }),
            'greenhouse_token': forms.TextInput(attrs={
                'class': 'form-control monospace', 'placeholder': 'e.g. mongodb',
            }),
            'scrape_instructions': forms.Textarea(attrs={
                'class': 'form-control',
                'rows': 6,
                'placeholder': (
                    'Plain-English instructions for finding job postings on this page, e.g.: '
                    '"Job listings are under the Careers heading, each with a title and a '
                    '\'View Role\' link. Ignore internship and contractor postings."'
                ),
            }),
        }
        labels = {
            'name': 'Company Name',
            'city': 'City',
            'province': 'Province',
            'website_url': 'Website URL',
            'careers_url': 'Careers URL',
            'ats_type': 'ATS',
            'greenhouse_token': 'Greenhouse Board Token',
            'scrape_instructions': 'Custom Scraper Instructions',
        }
        help_texts = {
            'careers_url': 'Where the AI scraper looks for job postings, if this company isn\'t on a supported ATS.',
            'ats_type': (
                'The applicant tracking system this company actually uses. Leave blank to '
                'auto-fill from the careers URL above; set it explicitly to override that.'
            ),
            'greenhouse_token': (
                'The slug from their boards.greenhouse.io URL (e.g. "mongodb" from '
                'boards.greenhouse.io/mongodb). Setting this with ATS "Greenhouse" marks the '
                'company enriched so the scrape pipeline picks it up.'
            ),
            'scrape_instructions': (
                'Natural-language instructions read by an AI model each time this company is '
                'scraped — not executable code. Leave blank to skip custom scraping for this company.'
            ),
        }


class BulkCompanyForm(forms.Form):
    names = forms.CharField(
        label='Company Names',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 6,
            'placeholder': 'Acme Corp, Globex, Initech, Soylent Corp',
        }),
        help_text='Comma-separated company names. Each one is added as pending, ready for token discovery.',
    )


class CompanyDiscoveryPromptForm(forms.Form):
    prompt = forms.CharField(
        label='What companies are you looking for?',
        widget=forms.Textarea(attrs={
            'class': 'form-control',
            'rows': 5,
            'placeholder': 'e.g. Series A-C fintech startups in Austin, Texas',
        }),
        help_text=(
            'Describe them in plain English. An AI turns this into search queries, runs them, '
            'and creates pending Company rows for whatever it finds that matches.'
        ),
    )
    use_perplexity = forms.BooleanField(
        label='Use Perplexity instead of Brave Search',
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        help_text='Off by default (uses Brave Search).',
    )


class CompanyCsvImportForm(forms.Form):
    csv_file = forms.FileField(
        label='CSV File',
        widget=forms.ClearableFileInput(attrs={'class': 'form-control', 'accept': '.csv'}),
        help_text='Required columns: company, city, detected_ats, matched_url, matched_slug',
    )


class CompanyJsonImportForm(forms.Form):
    MODE_AUGMENT = 'augment'
    MODE_OVERRIDE = 'override'
    MODE_CHOICES = [
        (MODE_AUGMENT, "Augment — only add companies that don't already exist; leave existing ones untouched"),
        (MODE_OVERRIDE, 'Override — overwrite matching existing companies with the file, and add new ones'),
    ]

    json_file = forms.FileField(
        label='JSON File',
        widget=forms.ClearableFileInput(attrs={'class': 'form-control', 'accept': '.json'}),
        help_text='A JSON array of company objects, as produced by the "Export JSON" button.',
    )
    mode = forms.ChoiceField(
        label='Import Mode',
        choices=MODE_CHOICES,
        initial=MODE_AUGMENT,
        widget=forms.RadioSelect,
    )
