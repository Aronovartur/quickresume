import uuid

from django.conf import settings
from .fields import JSONTextField
from django.db import models
from django.utils import timezone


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
        ('implementation',   'Implementation'),
        ('consulting',       'Consulting'),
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
        'implementation':    '#22d3ee',
        'consulting':        '#c084fc',
        'other':             '#8892a4',
        '':                  '#8892a4',
    }

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='master_resumes',
    )
    name = models.CharField(max_length=200)
    target_role = models.CharField(
        max_length=40, choices=ROLE_CHOICES, blank=True, default='',
        help_text='The job family this resume version is optimised for.',
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(
        default=False,
        help_text='Used automatically for fit analysis whenever a new job description is '
                  'added. Only one master resume per owner can be the default.',
    )

    class Meta:
        ordering = ['target_role', '-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['owner'], condition=models.Q(is_default=True),
                name='unique_default_master_resume_per_owner',
            ),
        ]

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


class PromptTemplate(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='prompt_templates',
    )
    name = models.CharField(max_length=200)
    target_model = models.CharField(
        max_length=200, blank=True, default='',
        help_text=(
            'Exact OpenRouter model id this prompt is tuned for (e.g. anthropic/claude-opus-4). '
            'Leave blank to use this prompt as the default for any model with no specific match.'
        ),
    )
    content = models.TextField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_active', '-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['owner', 'target_model'], condition=models.Q(is_active=True),
                name='unique_active_prompt_template_per_model',
                violation_error_message=(
                    'You already have an active prompt for this model (or a general-purpose '
                    'active prompt, if left blank). Deactivate it first, or edit that one directly.'
                ),
            ),
        ]

    def __str__(self):
        if self.target_model:
            return f"{self.name} [{self.target_model}]"
        return self.name

    def clean(self):
        self.target_model = (self.target_model or '').strip().lower()


class JobDescription(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='job_descriptions',
    )
    title = models.CharField(max_length=200)
    company = models.CharField(max_length=200, blank=True)
    content = models.TextField()
    url = models.URLField(blank=True, max_length=2000)
    # Normalized role/title family inferred by a utility LLM call (e.g.
    # "Backend Engineer" for both "Senior Backend Engineer" and "Backend
    # Engineer II"), so a corpus of many JDs can be filtered to related
    # roles before an aggregate analysis (see
    # analysis.services.candidate_profile) instead of blending unrelated
    # job types together. Populated automatically on create/edit/push (see
    # resume.services.generation.infer_job_role) and by the
    # infer_job_roles management command for backfill; blank until then or
    # if no utility model is configured.
    inferred_role = models.CharField(max_length=100, blank=True, default='')
    role_inferred_at = models.DateTimeField(null=True, blank=True)
    # Coarse career-track bucket, classified into MasterResume's fixed
    # ROLE_CHOICES taxonomy rather than free text — inferred_role's exact
    # job titles vary too much across postings to filter by (e.g. every
    # differently-worded CSM title becomes its own value), so this exists
    # specifically to make a batch of JDs filterable into a small, stable
    # set of types (see analysis.services.candidate_profile). Populated by
    # the same infer_job_category hook as inferred_role.
    category = models.CharField(
        max_length=40, choices=MasterResume.ROLE_CHOICES, blank=True, default='',
    )
    category_inferred_at = models.DateTimeField(null=True, blank=True)
    # Best-guess match from a heuristic title/company/content similarity
    # scan against this owner's other JDs (see
    # resume.services.duplicates.find_possible_duplicate), run automatically
    # on create/edit. This is separate from the exact-URL check in
    # views.job_description_create/_edit: that one blocks submission unless
    # confirmed, while this is a soft, dismissible flag for near-duplicates
    # that don't share a URL (reposts, copy-pasted text, etc).
    possible_duplicate_of = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='possible_duplicates',
    )
    # Pay range for the role. Filled during resume generation (see
    # resume.services.salary.fill_salary_range): taken from the posting when it
    # states one ('posted'), otherwise a model-estimated fair market range
    # ('estimated') - the source is kept so an estimate is never mistaken
    # for a number the employer published.
    SALARY_SOURCE_CHOICES = [('posted', 'Posted'), ('estimated', 'Estimated')]
    salary_min = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    salary_max = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    salary_currency = models.CharField(max_length=3, blank=True, default='')
    salary_period = models.CharField(max_length=10, blank=True, default='')
    salary_source = models.CharField(max_length=10, choices=SALARY_SOURCE_CHOICES, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def salary_display(self):
        """'$110k-$130k/yr' style label, '' when no range is stored."""
        if self.salary_min is None and self.salary_max is None:
            return ''

        def money(value):
            if value is None:
                return ''
            value = float(value)
            if self.salary_period in ('', 'year', 'month') and value >= 1000:
                text = f'{value / 1000:g}k'
            else:
                text = f'{value:g}'
            return f'${text}'

        low, high = money(self.salary_min), money(self.salary_max)
        amount = low if low == high else '\u2013'.join(p for p in (low, high) if p)
        if self.salary_min is None:
            amount = f'up to {high}'
        elif self.salary_max is None:
            amount = f'{low}+'
        unit = {'year': '/yr', 'hour': '/hr', 'month': '/mo', 'week': '/wk'}.get(self.salary_period, '')
        currency = f' {self.salary_currency}' if self.salary_currency else ''
        return f'{amount}{unit}{currency}'

    def __str__(self):
        if self.company:
            return f"{self.title} at {self.company}"
        return self.title

    @property
    def category_color(self):
        return MasterResume.ROLE_COLORS.get(self.category, '#8892a4')


class FitAssessment(models.Model):
    """A quick LLM fit read on a job description, generated the moment it's
    added (see resume.services.generation.run_fit_assessment), against the
    owner's default master resume — before any tailored resume exists.

    Distinct from AtsReport's deterministic keyword-coverage score: this is a
    model judgment call (fit_level + the single biggest gap), the same kind
    of read finalize_tailored_resume_job() stores on TailoredResume.assessment
    after a resume is actually generated, just available immediately instead
    of only after generation.
    """
    FIT_LEVEL_CHOICES = [
        ('',         'Not assessed'),
        ('strong',   'Strong'),
        ('moderate', 'Moderate'),
        ('weak',     'Weak'),
    ]
    FIT_LEVEL_COLORS = {
        'strong':   '#3ecf8e',
        'moderate': '#f6a623',
        'weak':     '#e05260',
        '':         '#8892a4',
    }

    job_description = models.OneToOneField(
        JobDescription, on_delete=models.CASCADE, related_name='fit_assessment',
    )
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='fit_assessments',
    )
    fit_level = models.CharField(max_length=20, choices=FIT_LEVEL_CHOICES, blank=True, default='')
    critical_gap = models.TextField(blank=True, default='')
    model_used = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Fit assessment for {self.job_description} ({self.get_fit_level_display()})"

    @property
    def fit_level_color(self):
        return self.FIT_LEVEL_COLORS.get(self.fit_level, '#8892a4')

    @property
    def has_critical_gap(self):
        gap = (self.critical_gap or '').strip().lower()
        return bool(gap) and gap not in ('none identified', 'none identified.', 'none', 'n/a')


class Application(models.Model):
    STAGE_CHOICES = [
        ('saved',        'Saved'),
        ('resume_ready', 'Resume Ready'),
        ('applied',      'Applied'),
        ('phone_screen', 'Phone Screen'),
        ('interview',    'Interview'),
        ('offer',        'Offer'),
        ('rejected',     'Rejected'),
        ('ghosted',      'Ghosted'),
    ]
    STAGE_COLORS = {
        'saved':        '#8892a4',
        'resume_ready': '#22d3ee',
        'applied':      '#38bdf8',
        'phone_screen': '#a78bfa',
        'interview':    '#f6a623',
        'offer':        '#3ecf8e',
        'rejected':     '#e05260',
        'ghosted':      '#64748b',
    }

    # Populated once a resume for this application has actually finished
    # generating (successfully or not) and reset to '' again — 'queued' and
    # 'generating' are the only states with anything waiting on them.
    GENERATION_STATUS_CHOICES = [
        ('',           'Not queued'),
        ('queued',     'Queued'),
        ('generating', 'Generating'),
        ('failed',     'Failed'),
        ('cancelled',  'Cancelled'),
    ]
    GENERATION_STATUS_COLORS = {
        'queued':     '#f6a623',
        'generating': '#38bdf8',
        'failed':     '#e05260',
        '':           '#8892a4',
    }

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='applications',
    )
    job_description = models.OneToOneField(
        JobDescription, on_delete=models.CASCADE, related_name='application',
    )
    stage = models.CharField(max_length=20, choices=STAGE_CHOICES, default='saved')
    stage_changed_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    # Self-reported: ticked when most of the tailoring was done by hand rather
    # than left to the generated resume. Unset means "mostly AI". Exists so the
    # Flow view can compare outcomes between the two approaches.
    manually_tailored = models.BooleanField(default=False)
    # Assigning this (see resume.services.queue.set_application_master_resume)
    # automatically queues tailored-resume generation for this application.
    master_resume = models.ForeignKey(
        'MasterResume', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='applications',
    )
    generation_status = models.CharField(
        max_length=20, choices=GENERATION_STATUS_CHOICES, blank=True, default='',
    )
    generation_error = models.TextField(blank=True, default='')
    generation_attempts = models.PositiveIntegerField(default=0)
    generation_worker = models.ForeignKey('surveillance.CronJobRun', null=True, blank=True,
                                          on_delete=models.SET_NULL, related_name='resume_queue_items')
    # FIFO order key for the auto-generation queue (resume/services/queue.py,
    # resume/management/commands/process_resume_queue.py): the most recently
    # queued application is the next one the worker picks up, ahead of
    # anything queued earlier and still waiting. Also just "when this became
    # queued" for display. None means "not currently queued."
    queued_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-stage_changed_at']

    def __str__(self):
        return f"{self.job_description} — {self.get_stage_display()}"

    @property
    def stage_color(self):
        return self.STAGE_COLORS.get(self.stage, '#8892a4')

    @property
    def generation_status_color(self):
        return self.GENERATION_STATUS_COLORS.get(self.generation_status, '#8892a4')


class ApplicationEvent(models.Model):
    """Append-only stage history. Baselines do not assert earlier transitions."""

    SOURCE_CHOICES = [
        ('baseline', 'History baseline'), ('manual', 'Manual'), ('gmail', 'Gmail'),
        ('generation', 'Resume generation'), ('submission', 'Submission'), ('admin', 'Admin'),
    ]
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name='events')
    from_stage = models.CharField(max_length=20, blank=True, choices=Application.STAGE_CHOICES)
    to_stage = models.CharField(max_length=20, choices=Application.STAGE_CHOICES)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    reason = models.TextField(blank=True)
    # Gmail message IDs (and submission IDs) make repeated ingestion idempotent.
    reference = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(
            fields=['application', 'source', 'reference'],
            condition=~models.Q(reference=''), name='unique_application_event_reference',
        )]


class Submission(models.Model):
    """User-confirmed packet; snapshots survive edits/deletion of draft documents."""

    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name='submissions')
    confirmation_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    submitted_on = models.DateField()
    destination = models.CharField(max_length=5000)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)
    resume = models.ForeignKey('TailoredResume', null=True, blank=True, on_delete=models.SET_NULL)
    cover_letter = models.ForeignKey('CoverLetter', null=True, blank=True, on_delete=models.SET_NULL)
    snapshot = JSONTextField(default=dict)
    resume_pdf = models.FileField(upload_to='submissions/', blank=True)
    cover_letter_pdf = models.FileField(upload_to='submissions/', blank=True)

    class Meta:
        ordering = ['-submitted_on', '-created_at', '-pk']


class ApplicationLogEntry(models.Model):
    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name='log_entries',
    )
    content = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Application log entries'

    def __str__(self):
        return f"Log entry on {self.application} ({self.created_at.strftime('%Y-%m-%d %H:%M')})"


class TailoredResume(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='tailored_resumes',
    )
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tailored_resumes'
    )
    application = models.ForeignKey(
        Application, on_delete=models.CASCADE,
        related_name='tailored_resumes',
    )
    content = models.TextField()  # generated resume content (structured text)
    # Template and formatting chosen in the editor (see services/resume_templates.py).
    # Empty keeps the original look; formatting is not part of a content revision.
    template_settings = JSONTextField(default=dict, blank=True)
    revision_number = models.PositiveIntegerField(default=1)
    pdf_revision_number = models.PositiveIntegerField(null=True, blank=True)
    generation_inputs = JSONTextField(default=dict, blank=True)
    assessment = models.TextField(blank=True)  # post-resume fit analysis from the model
    system_prompt = models.TextField(
        blank=True, default='',
        help_text='Exact system prompt resolved and sent for this generation (template + any '
                   'government supplement) — kept so past runs stay analyzable after prompts change.',
    )
    pdf_file = models.FileField(upload_to='resumes/', blank=True)
    # Headline number from the most recent AtsReport, denormalised so list views
    # need no join. The report itself is the source of truth.
    ats_score = models.PositiveSmallIntegerField(null=True, blank=True)
    # `qa_status` is the source of truth. `qa_passed` is kept in sync as a
    # nullable bool for the CSV export and anything else reading it, but it
    # cannot express "the checker answered in a form we could not read", which
    # is a different thing from a resume that failed and must not be shown as
    # one.
    QA_STATUS_CHOICES = [
        ('',             'Not checked'),
        ('passed',       'Passed'),
        ('failed',       'Failed'),
        ('flagged',      'Formatting issues'),
        ('inconclusive', 'Inconclusive'),
    ]
    qa_status = models.CharField(
        max_length=20, choices=QA_STATUS_CHOICES, blank=True, default='',
    )
    qa_notes = models.TextField(
        blank=True, default='',
        help_text="The checker's own words. Without these a failed check is an "
                  "assertion with no evidence behind it.",
    )
    qa_passed = models.BooleanField(null=True, blank=True)   # None = not checked or inconclusive
    qa_model = models.CharField(max_length=200, blank=True)  # model that ran the QA check
    model_used = models.CharField(max_length=200)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True)
    # Which pipeline produced this resume (Settings > Resume generation method).
    GENERATION_METHOD_CHOICES = [
        ('current', 'Current'),
        ('new', 'New (fact base)'),
    ]
    generation_method = models.CharField(
        max_length=10, choices=GENERATION_METHOD_CHOICES, default='current',
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Resume for {self.application.job_description} ({self.created_at.strftime('%Y-%m-%d')})"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


    @property
    def pdf_is_stale(self):
        return bool(self.pdf_file and (
            (self.pdf_revision_number is None and self.revision_number > 1)
            or (self.pdf_revision_number is not None and self.pdf_revision_number != self.revision_number)
        ))


class ResumeRevision(models.Model):
    tailored_resume = models.ForeignKey(TailoredResume, on_delete=models.CASCADE, related_name='revisions')
    number = models.PositiveIntegerField()
    content = models.TextField()
    content_hash = models.CharField(max_length=64)
    notes = models.TextField(blank=True)
    origin = models.CharField(max_length=20, default='legacy')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-number']
        constraints = [models.UniqueConstraint(fields=['tailored_resume', 'number'], name='unique_resume_revision')]


class ResumeArtifact(models.Model):
    revision = models.ForeignKey(ResumeRevision, on_delete=models.CASCADE, related_name='artifacts')
    pdf_file = models.FileField(upload_to='resumes/')
    verified = models.BooleanField(default=True)
    qa = JSONTextField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-pk']


class AtsReport(models.Model):
    """A deterministic parse-check + JD-coverage report for one resume.

    The whole report is stored as JSON rather than normalised into rows: the
    rule catalog *is* the schema, reports are immutable once written, and you
    will want to diff two reports far more often than query across findings.
    `engine_version` lets a future catalog change coexist with old reports
    instead of silently reinterpreting them — bump it whenever a threshold or a
    weight moves.
    """
    tailored_resume = models.ForeignKey(
        'TailoredResume', on_delete=models.CASCADE, related_name='ats_reports',
        null=True, blank=True,
    )
    artifact = models.ForeignKey(ResumeArtifact, null=True, blank=True, on_delete=models.SET_NULL, related_name='ats_reports')
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.CASCADE, related_name='ats_reports',
        null=True, blank=True,
    )
    # Set together with master_resume for a fit analysis: how well that resume
    # covers one specific posting, generated automatically when the posting is
    # added. Left null for the parse-check-only reports created on import and
    # for tailored-resume reports (those reach their JD via the application).
    job_description = models.ForeignKey(
        'JobDescription', on_delete=models.CASCADE, related_name='fit_analyses',
        null=True, blank=True,
    )
    engine_version = models.PositiveSmallIntegerField(default=1)
    score = models.PositiveSmallIntegerField()
    capped_by = models.JSONField(default=list)
    categories = models.JSONField(default=list)
    findings = models.JSONField(default=list)
    tips = models.JSONField(default=list)
    skipped = models.JSONField(default=list)
    applicable_checks = models.PositiveSmallIntegerField(default=0)
    passed_checks = models.PositiveSmallIntegerField(default=0)
    skipped_checks = models.PositiveSmallIntegerField(default=0)
    # Feature 2 payload. Deliberately *not* folded into `score`: one measures
    # whether software can read the file, the other whether this posting's
    # vocabulary appears in it.
    jd_coverage = models.JSONField(null=True, blank=True)
    source = models.CharField(
        max_length=20, default='pdf',
        help_text="Which text this report was computed from: 'pdf' or 'content'.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.CheckConstraint(
                condition=models.Q(tailored_resume__isnull=False)
                        | models.Q(master_resume__isnull=False),
                name='ats_report_has_a_subject',
            ),
        ]

    def __str__(self):
        subject = self.tailored_resume or self.master_resume
        return f"ATS report for {subject} — {self.score}"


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
    revision_number = models.PositiveIntegerField(default=1)
    pdf_revision_number = models.PositiveIntegerField(null=True, blank=True)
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
        return f"Cover Letter for {self.tailored_resume.application.job_description}"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class CoverLetterRevision(models.Model):
    cover_letter = models.ForeignKey(CoverLetter, on_delete=models.CASCADE, related_name='revisions')
    number = models.PositiveIntegerField()
    content = models.TextField()
    content_hash = models.CharField(max_length=64)
    source_resume_revision = models.ForeignKey('ResumeRevision', null=True, blank=True, on_delete=models.SET_NULL)
    origin = models.CharField(max_length=20, default='legacy')
    generation_inputs = JSONTextField(default=dict, blank=True)
    pdf_file = models.FileField(upload_to='cover_letters/', blank=True)
    pdf_verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-number']
        constraints = [models.UniqueConstraint(fields=['cover_letter', 'number'], name='unique_cover_letter_revision')]


class CoverLetterApproval(models.Model):
    revision = models.ForeignKey(CoverLetterRevision, on_delete=models.CASCADE, related_name='approvals')
    resume_revision = models.ForeignKey('ResumeRevision', on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    rationale = models.TextField()
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['revision', 'resume_revision'], name='unique_letter_resume_approval')]


class PromptAnalysisReport(models.Model):
    """
    A single AI-generated review of the export bundle (master resumes,
    system prompts, generated resume/JD pairs) — findings and suggested
    edits to the master prompt, from a specific model at a point in time.
    """
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='prompt_analysis_reports',
    )
    model_used = models.CharField(max_length=200)
    resume_count = models.IntegerField(default=0)  # how many generated resumes were included
    content = models.TextField()
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Prompt analysis ({self.resume_count} resumes, {self.created_at.strftime('%Y-%m-%d %H:%M')})"

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens


class APIUsage(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, blank=True,
        related_name='api_usage',
        help_text='User whose private workflow incurred this usage; blank for shared system jobs.',
    )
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
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='app_settings',
    )
    key = models.CharField(max_length=100)
    value = models.TextField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'App Setting'
        verbose_name_plural = 'App Settings'
        constraints = [
            models.UniqueConstraint(fields=['owner', 'key'], name='unique_user_app_setting'),
        ]

    def __str__(self):
        return f"{self.key} ({self.owner})"

    @classmethod
    def get(cls, key, default=None, *, user=None):
        if user is None or not getattr(user, 'is_authenticated', False):
            return default
        try:
            return cls.objects.get(owner=user, key=key).value
        except cls.DoesNotExist:
            return default

    @classmethod
    def set(cls, key, value, *, user):
        if user is None or not getattr(user, 'is_authenticated', False):
            raise ValueError('A logged-in user is required to save app settings.')
        obj, _ = cls.objects.update_or_create(
            owner=user, key=key, defaults={'value': value},
        )
        return obj


class BatchResumeGenerationRequest(models.Model):
    """One "Batch Generate" submission.

    Generating N tailored resumes in the request/response cycle guarantees a
    timeout past 1-2 items (each LLM call alone can take up to
    OPENROUTER_RESPONSE_TIMEOUT seconds). So the selection made on the Batch
    Generate form is captured here, then run as a detached subprocess (see
    surveillance/services/job_runner.py:launch_batch_resume_generation) the
    same way surveillance's CompanyDiscoveryRequest does. Status/progress
    live on cron_job_run; `results` is appended to as each item finishes so
    the detail page can show partial progress while the job is still running.
    """
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
    )
    model_id = models.CharField(max_length=200)
    is_government_job = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    # [{'job_description_id': int, 'master_resume_id': int|None}, ...] in submission order.
    items = models.JSONField(default=list)
    # One entry per item processed so far: {'job_description_id', 'ok',
    # 'tailored_resume_id'?, 'pdf_error'?, 'error'?}.
    results = models.JSONField(default=list, blank=True)
    # Set when model_id is a ":batch"-only model id, which OpenRouter refuses
    # to run synchronously (a "This model is only available through the
    # Batch API" error) and instead processes async over up to a 24h window.
    # The subprocess that submits the batch exits immediately afterward so
    # it doesn't hold the system-wide single-job lock (see job_runner.py)
    # for that whole window; poll_and_finalize_openrouter_batch() (called
    # from the detail page) checks on it later and finishes the job once
    # OpenRouter reports it done.
    openrouter_batch_id = models.CharField(max_length=100, blank=True)
    batch_api_status = models.CharField(max_length=20, blank=True)
    # One entry per item submitted to the OpenRouter batch that hasn't been
    # finalized into `results` yet: {'custom_id', 'job_description_id',
    # 'master_resume_id', 'notes', 'system_prompt'}.
    pending_batch_items = models.JSONField(default=list, blank=True)
    cron_job_run = models.OneToOneField(
        'surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='batch_resume_request',
    )
    # True while this request is waiting for the same user's earlier
    # generation job to finish; it gets a cron_job_run (and this flips back to
    # False) once launch_batch_resume_generation actually starts it.
    queued = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Batch generation #{self.pk} ({len(self.items)} item(s))'


class JDPushToken(models.Model):
    """
    Per-user secret used by the browser extension to authenticate JD pushes
    (no Django session available from the extension's background worker).
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='jd_push_token',
    )
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"JD push token for {self.user}"


class HarnessKey(models.Model):
    """
    Credential for the agentic harness API (/api/v1/), separate from the
    extension's JDPushToken so each can be rotated, revoked or suspended
    without touching the other. Only a SHA-256 hash is stored; the raw key is
    shown once at creation. One key per user.
    """
    PREFIX = 'qrh_'

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='harness_key',
    )
    key_hash = models.CharField(max_length=64, unique=True)
    key_hint = models.CharField(max_length=16, blank=True)  # first characters, for recognition only
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    # Set when the generation rate limit trips. Cleared only by the owner from
    # Settings (or an admin); never by anything the key itself can call.
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=300, blank=True)

    def __str__(self):
        return f"Harness key {self.key_hint}… for {self.user}"

    @staticmethod
    def hash_key(raw):
        import hashlib
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def issue(cls, user):
        """Create or replace the user's key; returns (instance, raw_key). Replacing clears any suspension."""
        import secrets
        raw = cls.PREFIX + secrets.token_urlsafe(32)
        instance, _ = cls.objects.update_or_create(user=user, defaults={
            'key_hash': cls.hash_key(raw), 'key_hint': raw[:8],
            'last_used_at': None, 'suspended_at': None, 'suspension_reason': '',
        })
        return instance, raw

    @classmethod
    def lookup(cls, raw):
        if not raw or not raw.startswith(cls.PREFIX):
            return None
        return cls.objects.filter(key_hash=cls.hash_key(raw)).select_related('user').first()


class HarnessUsage(models.Model):
    """Audit trail of harness API calls; 'generation' rows drive the rate limit."""
    KIND_CHOICES = [
        ('request', 'Request'),
        ('generation', 'Generation'),
        ('suspension', 'Suspension'),
        ('override', 'Manual override'),
    ]
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='harness_usage',
    )
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default='request')
    method = models.CharField(max_length=8, blank=True)
    path = models.CharField(max_length=200, blank=True)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['user', 'kind', '-created_at'])]


class GmailConnection(models.Model):
    """
    One user's linked Gmail account (Google OAuth2 tokens) used to scan for
    application-status emails. access_token/refresh_token come back from
    Google's token endpoint and are opaque to us — refresh_token is long-lived,
    access_token is refreshed on demand via resume.services.gmail.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='gmail_connection',
    )
    email_address = models.EmailField(blank=True)
    access_token = models.TextField(blank=True)
    refresh_token = models.TextField(blank=True)
    token_expires_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Gmail connection for {self.user} ({self.email_address or 'unlinked'})"


class GmailProcessedMessage(models.Model):
    """
    Records every Gmail message a sync pass has already looked at, so re-runs
    never re-classify (and never re-flip a stage from) the same email twice —
    Gmail's search only has day-level granularity, so a rerun's query window
    can easily overlap the previous one.
    """
    connection = models.ForeignKey(
        GmailConnection, on_delete=models.CASCADE, related_name='processed_messages',
    )
    gmail_message_id = models.CharField(max_length=64)
    application = models.ForeignKey(
        Application, on_delete=models.SET_NULL, null=True, blank=True, related_name='gmail_messages',
    )
    new_stage = models.CharField(max_length=20, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['connection', 'gmail_message_id'], name='unique_gmail_message_per_connection',
            ),
        ]

    def __str__(self):
        return f"Gmail msg {self.gmail_message_id} ({self.connection.user})"


class DataExportRequest(models.Model):
    """One "Export My Data" run — a full backup of everything the owner has
    created across the app, as a downloadable zip (JSON + the actual resume/
    cover-letter PDFs). Same async pattern as BatchResumeGenerationRequest:
    building it can mean reading/zipping a lot of PDFs, so it runs as a
    detached subprocess (see resume/services/data_export.py and
    surveillance/services/job_runner.py:launch_data_export) rather than
    blocking the request that triggers it. Status/progress live on
    cron_job_run.
    """
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='data_export_requests',
    )
    export_file = models.FileField(upload_to='exports/', blank=True)
    file_size = models.PositiveIntegerField(null=True, blank=True)
    cron_job_run = models.OneToOneField(
        'surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='data_export_request',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Data export #{self.pk} for {self.owner}'


class GenerationCheckpoint(models.Model):
    """One primary-model attempt, its immutable response and published output."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    dedupe_key = models.CharField(max_length=255, unique=True, null=True, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name='generation_checkpoints')
    master_resume = models.ForeignKey(MasterResume, on_delete=models.SET_NULL, null=True)
    worker = models.ForeignKey('surveillance.CronJobRun', on_delete=models.SET_NULL, null=True)
    model_id = models.CharField(max_length=200)
    inputs = JSONTextField(default=dict)
    system_prompt = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    response = JSONTextField(default=dict)
    output = models.OneToOneField(TailoredResume, on_delete=models.SET_NULL, null=True, related_name='generation_checkpoint')
    artifact = models.OneToOneField(ResumeArtifact, on_delete=models.SET_NULL, null=True, related_name='generation_checkpoint')
    qa_started = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    response_saved_at = models.DateTimeField(null=True)
    finalized_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def can_finish(self):
        if self.finalized_at and not self.output_id:
            return False
        return bool(self.response_saved_at and (not self.worker_id or self.worker.status != 'running'
                    or (self.worker.lease_expires_at and self.worker.lease_expires_at <= timezone.now())))


class GmailUpdateProposal(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    email_address = models.EmailField()
    gmail_message_id = models.CharField(max_length=64)
    application = models.ForeignKey(Application, null=True, blank=True, on_delete=models.SET_NULL)
    suggested_application_id = models.PositiveBigIntegerField(null=True)
    observed_stage = models.CharField(max_length=20, blank=True)
    accepted_stage = models.CharField(max_length=20, blank=True)
    proposed_stage = models.CharField(max_length=20, blank=True)
    sender = models.CharField(max_length=500, blank=True)
    subject = models.CharField(max_length=1000, blank=True)
    summary = models.TextField(blank=True)
    rationale = models.TextField(blank=True)
    received_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=20, default='pending', choices=[
        ('pending', 'Needs review'), ('accepted', 'Accepted'), ('dismissed', 'Dismissed'), ('undone', 'Undone')])
    accepted_event = models.OneToOneField(ApplicationEvent, null=True, on_delete=models.SET_NULL, related_name='gmail_acceptance')
    undo_event = models.OneToOneField(ApplicationEvent, null=True, on_delete=models.SET_NULL, related_name='gmail_undo')
    decided_at = models.DateTimeField(null=True)
    label_rejection = models.BooleanField(default=False)
    archive_rejection = models.BooleanField(default=False)
    filing_status = models.CharField(max_length=20, blank=True)
    filing_error = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['owner', 'email_address', 'gmail_message_id'], name='unique_gmail_review_message')]


class CandidateEvidence(models.Model):
    """Append-only evidence versions; corrections preserve earlier review context."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    title = models.CharField(max_length=200)
    statement = models.TextField()
    source = JSONTextField(default=dict)
    supersedes = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='corrections')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at', '-pk']


class ResumeClaimReview(models.Model):
    revision = models.ForeignKey(ResumeRevision, on_delete=models.CASCADE, related_name='claim_reviews')
    line_number = models.PositiveIntegerField()
    claim = models.TextField()
    evidence_snapshot = JSONTextField(default=dict)
    rationale = models.TextField()
    reviewed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['revision', 'line_number'], name='unique_revision_claim_line')]


class ResumeClaimApproval(models.Model):
    revision = models.OneToOneField(ResumeRevision, on_delete=models.CASCADE, related_name='claim_approval')
    approved_at = models.DateTimeField(default=timezone.now)


class ResumeSectionProposal(models.Model):
    revision = models.ForeignKey(ResumeRevision, on_delete=models.CASCADE, related_name='section_proposals')
    section_index = models.PositiveIntegerField()
    section_title = models.CharField(max_length=300)
    start = models.PositiveIntegerField()
    end = models.PositiveIntegerField()
    replacement = models.TextField(blank=True)
    rationale = models.TextField()
    evidence = JSONTextField(default=list)
    status = models.CharField(max_length=12, default='pending', choices=[('pending', 'Pending'), ('accepted', 'Accepted'), ('rejected', 'Rejected'), ('undone', 'Undone')])
    result_revision = models.ForeignKey(ResumeRevision, null=True, blank=True, on_delete=models.SET_NULL, related_name='applied_section_proposals')
    applied_start = models.PositiveIntegerField(null=True, blank=True)
    accepted_base_revision = models.ForeignKey(ResumeRevision, null=True, blank=True, on_delete=models.SET_NULL, related_name='section_acceptances')
    undo_revision = models.ForeignKey(ResumeRevision, null=True, blank=True, on_delete=models.SET_NULL, related_name='section_undos')
    created_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class SectionGenerationRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    revision = models.ForeignKey(ResumeRevision, on_delete=models.CASCADE, related_name='section_generation_requests')
    worker = models.OneToOneField('surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL, related_name='section_request')
    proposal = models.OneToOneField(ResumeSectionProposal, null=True, blank=True, on_delete=models.SET_NULL, related_name='generation_request')
    model_id = models.CharField(max_length=300)
    inputs = JSONTextField(default=dict)
    response = JSONTextField(default=dict)
    started_at = models.DateTimeField(null=True, blank=True)
    response_saved_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at']


class ScreeningWorkspace(models.Model):
    application = models.OneToOneField(Application, on_delete=models.CASCADE, related_name='screening_workspace')
    source_snapshot = JSONTextField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ScreeningCriterion(models.Model):
    KINDS = [('essential', 'Essential'), ('asset', 'Asset')]
    workspace = models.ForeignKey(ScreeningWorkspace, on_delete=models.CASCADE, related_name='criteria')
    kind = models.CharField(max_length=20, choices=KINDS)
    question = models.TextField()
    source_excerpt = models.TextField()
    source_start = models.PositiveIntegerField()
    source_end = models.PositiveIntegerField()
    limit = models.PositiveIntegerField(null=True, blank=True)
    limit_unit = models.CharField(max_length=10, choices=[('characters', 'Characters'), ('words', 'Words')], default='characters')
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['pk']


class ScreeningAnswerRevision(models.Model):
    criterion = models.ForeignKey(ScreeningCriterion, on_delete=models.CASCADE, related_name='answers')
    number = models.PositiveIntegerField()
    content = models.TextField(blank=True)
    evidence_snapshots = JSONTextField(default=list)
    review_notes = models.TextField(blank=True)
    reviewed = models.BooleanField(default=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-number']
        constraints = [models.UniqueConstraint(fields=['criterion', 'number'], name='unique_screening_answer_revision')]


class InterviewPrep(models.Model):
    """Interview preparation generated from one tailored resume revision.

    A regenerable study aid, not a submitted document, so it keeps only the latest
    result and records which resume revision it was written from (the page says so
    when the resume has since changed).
    """
    tailored_resume = models.OneToOneField(
        TailoredResume, on_delete=models.CASCADE, related_name='interview_prep'
    )
    content = JSONTextField(default=dict)
    resume_revision_number = models.PositiveIntegerField()
    model_used = models.CharField(max_length=200)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Interview prep for {self.tailored_resume.application.job_description}"


class MasterResumeShare(models.Model):
    """A revocable, expiring public link to a master resume.

    Anyone holding the URL can read the resume until `expires_at` or until the
    owner revokes it. The token is the only credential, so it is long and random;
    it is stored in the clear because the owner needs to see the URL and QR code
    again on the management page.
    """
    master_resume = models.ForeignKey(
        MasterResume, on_delete=models.CASCADE, related_name='shares',
    )
    token = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)
    last_viewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Share of {self.master_resume} (expires {self.expires_at:%Y-%m-%d %H:%M})"

    @property
    def is_active(self):
        return self.revoked_at is None and self.expires_at > timezone.now()

    @property
    def status(self):
        if self.revoked_at is not None:
            return 'revoked'
        return 'active' if self.expires_at > timezone.now() else 'expired'


class JobDescriptionShare(models.Model):
    """A revocable public link to a job description, served at /jds/<token>/.

    The random UUID is the only credential, so it is stored in the clear: the
    owner needs to see the URL again. `expires_at` is optional (null = until
    revoked). Only the posting itself is exposed, never the owner's fit
    assessment, application, resumes or notes.
    """
    job_description = models.ForeignKey(
        JobDescription, on_delete=models.CASCADE, related_name='shares',
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)
    last_viewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Share of {self.job_description}"

    @property
    def is_active(self):
        return self.revoked_at is None and (self.expires_at is None or self.expires_at > timezone.now())

    @property
    def status(self):
        if self.revoked_at is not None:
            return 'revoked'
        return 'active' if self.is_active else 'expired'
