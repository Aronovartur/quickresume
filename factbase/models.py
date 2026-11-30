"""
Fact base for the "new" resume generation method (docs/specs/new-generation-method.md).

The master resume becomes a set of structured items with IDs instead of one
block of text. The unit of experience is an Accomplishment: one bullet's worth
of fact. Its metric, scope and the job's dates live on the accomplishment and
job; per-family Variants only rephrase it and are checked against those facts
in code (factbase.services.variants.check_variant_text).

Seeded from an existing MasterResume by an explicit, reviewed, one-way import
(FactBaseImport). The master itself is never written to.
"""
from django.conf import settings
from django.db import models
from django.utils import timezone

# Role families a variant can be written for. Fixed in code for v1 (decision
# recorded in the spec); anything else uses the accomplishment's default phrasing.
FAMILY_CHOICES = [
    ('implementation', 'Implementation'),
    ('csm', 'Customer Success (CSM)'),
    ('consulting', 'Consulting'),
    ('developer', 'Developer'),
]
FAMILIES = [key for key, _label in FAMILY_CHOICES]

# MasterResume.target_role -> family, used to label an imported master's phrasing.
MASTER_ROLE_TO_FAMILY = {
    'implementation': 'implementation',
    'csm': 'csm',
    'consulting': 'consulting',
    'software_engineer': 'developer',
}


class FactBaseImport(models.Model):
    """One reviewed import of a master resume into the fact base."""
    STATUS_CHOICES = [
        ('pending', 'Awaiting review'),
        ('applied', 'Applied'),
        ('discarded', 'Discarded'),
    ]
    MODE_CHOICES = [
        ('base', 'Seed the fact base'),
        ('merge', 'Merge into the existing fact base'),
    ]
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='factbase_imports')
    master_resume = models.ForeignKey('resume.MasterResume', on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='factbase_imports')
    master_name = models.CharField(max_length=200, blank=True)
    # The master's text as it was when the import started. The master is never edited by an import.
    master_snapshot = models.TextField(blank=True)
    # Canonical text ('## SECTION', '### Company | Title', '@@ Location | Dates', '%% tools', '- bullet')
    # proposed from the master and corrected by the user before applying.
    proposal = models.TextField(blank=True)
    family = models.CharField(max_length=20, choices=FAMILY_CHOICES, blank=True, default='',
                              help_text='Family this master was written for; merged phrasings become its variants.')
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default='base')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    summary = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'Import of {self.master_name or "master"} ({self.status})'


class FactJob(models.Model):
    """A role in work experience."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='fact_jobs')
    section_title = models.CharField(max_length=200, default='Experience')
    heading = models.CharField(max_length=500, help_text="Role header as shown: 'Company | Title'.")
    company = models.CharField(max_length=300, blank=True)
    title = models.CharField(max_length=300, blank=True)
    meta = models.CharField(max_length=300, blank=True, help_text="'Location | Dates' line.")
    tools = models.TextField(blank=True, help_text='Tools line, carried through verbatim.')
    order = models.PositiveIntegerField(default=0)
    source_import = models.ForeignKey(FactBaseImport, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='jobs')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['order', 'pk']

    def __str__(self):
        return self.heading


class Accomplishment(models.Model):
    """One bullet's worth of fact. `fact` is the default phrasing."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='accomplishments')
    job = models.ForeignKey(FactJob, on_delete=models.CASCADE, related_name='accomplishments')
    fact = models.TextField()
    metric = models.CharField(max_length=500, blank=True,
                              help_text='Numbers every phrasing must keep, separated by ";".')
    scope = models.CharField(max_length=500, blank=True)
    tools = models.CharField(max_length=500, blank=True)
    tags = models.JSONField(default=list, blank=True)
    evidence = models.ManyToManyField('resume.CandidateEvidence', blank=True, related_name='accomplishments')
    order = models.PositiveIntegerField(default=0)
    is_archived = models.BooleanField(default=False)
    source_import = models.ForeignKey(FactBaseImport, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='accomplishments')
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['job__order', 'order', 'pk']

    def __str__(self):
        return f'{self.code}: {self.fact[:60]}'

    @property
    def code(self):
        return f'A{self.pk}'

    def active_variant(self, family):
        if not family:
            return None
        return next((v for v in self.variants.all() if v.family == family and v.is_active), None)


class AccomplishmentVariant(models.Model):
    """A per-family phrasing. One active per family; replaced ones stay as history."""
    PROVENANCE_CHOICES = [
        ('hand_written', 'Hand-written'),
        ('imported', 'Imported'),
        ('drafted', 'Drafted for an application'),
    ]
    accomplishment = models.ForeignKey(Accomplishment, on_delete=models.CASCADE, related_name='variants')
    family = models.CharField(max_length=20, choices=FAMILY_CHOICES)
    text = models.TextField()
    provenance = models.CharField(max_length=20, choices=PROVENANCE_CHOICES)
    source_application = models.ForeignKey('resume.Application', on_delete=models.SET_NULL, null=True, blank=True,
                                           related_name='drafted_variants')
    source_import = models.ForeignKey(FactBaseImport, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='variants')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    replaced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['family', '-created_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['accomplishment', 'family'], condition=models.Q(is_active=True),
                                    name='unique_active_variant_per_family'),
        ]

    def __str__(self):
        return f'{self.accomplishment.code} [{self.family}] {self.text[:50]}'


class FactItem(models.Model):
    """Non-experience content: header, summary, skills, education, certifications, projects, other."""
    KIND_CHOICES = [
        ('header', 'Header'),
        ('summary', 'Summary'),
        ('skills', 'Skills'),
        ('education', 'Education'),
        ('certification', 'Certification'),
        ('project', 'Project'),
        ('other', 'Other'),
    ]
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='fact_items')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    section_title = models.CharField(max_length=200, blank=True)
    # For entries with their own header ('### Name | Descriptor' + '@@ meta'); blank for loose lines.
    heading = models.CharField(max_length=500, blank=True)
    meta = models.CharField(max_length=300, blank=True)
    # Body lines in the canonical convention ('- bullet' or plain paragraph), newline separated.
    text = models.TextField(blank=True)
    tags = models.JSONField(default=list, blank=True)
    order = models.PositiveIntegerField(default=0)
    source_import = models.ForeignKey(FactBaseImport, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name='items')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['order', 'pk']

    def __str__(self):
        return f'{self.kind}: {(self.heading or self.text)[:60]}'

    @property
    def code(self):
        return f'I{self.pk}'


class FactGenerationRun(models.Model):
    """One resume generated by the new method, through its stages."""
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('analyzing', 'Analyzing and selecting'),
        ('needs_approval', 'Waiting for your approval'),
        ('assembling', 'Assembling and checking'),
        ('done', 'Done'),
        ('failed', 'Failed'),
    ]
    ACTIVE = ('queued', 'analyzing', 'assembling')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='fact_runs')
    job_description = models.ForeignKey('resume.JobDescription', on_delete=models.CASCADE, related_name='fact_runs')
    application = models.ForeignKey('resume.Application', on_delete=models.CASCADE, related_name='fact_runs')
    model_id = models.CharField(max_length=200)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    analysis = models.JSONField(default=dict, blank=True)
    adjustments = models.JSONField(default=dict, blank=True)
    selection = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)
    error = models.TextField(blank=True)
    worker = models.ForeignKey('surveillance.CronJobRun', on_delete=models.SET_NULL, null=True, blank=True,
                               related_name='fact_runs')
    tailored_resume = models.OneToOneField('resume.TailoredResume', on_delete=models.SET_NULL, null=True,
                                           blank=True, related_name='fact_run')
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'Run {self.pk} for {self.job_description} ({self.status})'

    @property
    def is_active(self):
        return self.status in self.ACTIVE


class VariantDraft(models.Model):
    """A model-drafted phrasing waiting for the user. Only approved drafts become variants."""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    run = models.ForeignKey(FactGenerationRun, on_delete=models.CASCADE, related_name='drafts')
    accomplishment = models.ForeignKey(Accomplishment, on_delete=models.CASCADE, related_name='drafts')
    family = models.CharField(max_length=20, choices=FAMILY_CHOICES)
    model_text = models.TextField(blank=True)
    text = models.TextField(blank=True)
    problems = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    variant = models.ForeignKey(AccomplishmentVariant, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='drafts')
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['pk']
