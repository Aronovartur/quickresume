from django.db import models


class MasterResume(models.Model):
    ROLE_CHOICES = [
        ('',                 'General / Unspecified'),
        ('csm',              'Customer Success Manager (CSM)'),
        ('sales',            'Sales'),
        ('customer_service', 'Customer Service / Support'),
        ('software_engineer','Software Engineer'),
        ('data',             'Data Analyst / Scientist'),
        ('marketing',        'Marketing'),
        ('product',          'Product Manager'),
        ('hr',               'Human Resources'),
        ('finance',          'Finance / Accounting'),
        ('operations',       'Operations'),
        ('other',            'Other'),
    ]

    # Badge colours matched to roles — used in templates
    ROLE_COLORS = {
        'csm':               '#3ecf8e',
        'sales':             '#f6a623',
        'customer_service':  '#38bdf8',
        'software_engineer': '#6c63ff',
        'data':              '#a78bfa',
        'marketing':         '#fb7185',
        'product':           '#34d399',
        'hr':                '#fbbf24',
        'finance':           '#60a5fa',
        'operations':        '#94a3b8',
        'other':             '#8892a4',
        '':                  '#8892a4',
    }

    name = models.CharField(max_length=200)
    target_role = models.CharField(
        max_length=40, choices=ROLE_CHOICES, blank=True, default='',
        help_text='The job family this resume version is optimised for.',
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['target_role', '-updated_at']

    def __str__(self):
        if self.target_role:
            return f"{self.name} [{self.get_target_role_display()}]"
        return self.name

    @property
    def char_count(self):
        return len(self.content)

    @property
    def role_color(self):
        return self.ROLE_COLORS.get(self.target_role, '#8892a4')


class JobDescription(models.Model):
    title = models.CharField(max_length=200)
    company = models.CharField(max_length=200, blank=True)
    content = models.TextField()
    url = models.URLField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        if self.company:
            return f"{self.title} at {self.company}"
        return self.title


class TailoredResume(models.Model):
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tailored_resumes'
    )
    job_description = models.ForeignKey(
        JobDescription, on_delete=models.CASCADE,
        related_name='tailored_resumes'
    )
    content = models.TextField()  # generated resume content (structured text)
    assessment = models.TextField(blank=True)  # post-resume fit analysis from the model
    pdf_file = models.FileField(upload_to='resumes/', blank=True)
    qa_passed = models.BooleanField(null=True, blank=True)   # None = not yet checked
    qa_model = models.CharField(max_length=200, blank=True)  # model that ran the QA check
    model_used = models.CharField(max_length=200)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Resume for {self.job_description} ({self.created_at.strftime('%Y-%m-%d')})"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class ResumeLink(models.Model):
    LINK_TYPES = [
        ('github', 'GitHub'),
        ('linkedin', 'LinkedIn'),
        ('portfolio', 'Portfolio'),
        ('application', 'Application'),
        ('other', 'Other'),
    ]
    tailored_resume = models.ForeignKey(
        TailoredResume, on_delete=models.CASCADE, related_name='links'
    )
    label = models.CharField(max_length=200)
    url = models.URLField()
    link_type = models.CharField(max_length=20, choices=LINK_TYPES, default='other')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['link_type', 'label']

    def __str__(self):
        return f"{self.label} ({self.get_link_type_display()})"


class CoverLetter(models.Model):
    tailored_resume = models.OneToOneField(
        TailoredResume, on_delete=models.CASCADE, related_name='cover_letter'
    )
    content = models.TextField()
    pdf_file = models.FileField(upload_to='cover_letters/', blank=True)
    gaps_identified = models.TextField(blank=True)  # raw output from utility model gap analysis
    model_used = models.CharField(max_length=200)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Cover Letter for {self.tailored_resume.job_description}"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class APIUsage(models.Model):
    model = models.CharField(max_length=200)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=8, default=0)
    purpose = models.CharField(max_length=200, default='resume_generation')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.model} — ${self.cost_usd} ({self.created_at.strftime('%Y-%m-%d %H:%M')})"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class AppSettings(models.Model):
    key = models.CharField(max_length=100, unique=True)
    value = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'App Setting'
        verbose_name_plural = 'App Settings'

    def __str__(self):
        return f"{self.key} = {self.value[:50]}"

    @classmethod
    def get(cls, key, default=None):
        try:
            return cls.objects.get(key=key).value
        except cls.DoesNotExist:
            return default

    @classmethod
    def set(cls, key, value):
        obj, _ = cls.objects.update_or_create(key=key, defaults={'value': value})
        return obj
