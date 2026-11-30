from django.conf import settings
from django.db import models


class RemoteJobPosting(models.Model):
    """A single remote job posting from the Remotive public API.

    Mirrors govjobs.GovJobPosting in shape (shared, unowned pool; a handoff flag
    flipped on import; is_active/last_seen_at bookkeeping) but is its own table
    and its own page: these are postings from someone else's board, and most will
    never be applied to. Identity is (source, external_id) — Remotive's job id.

    Remotive's terms require a link back to `source_url` and naming Remotive as
    the source wherever a posting is shown, so both are always stored and shown.
    """

    SOURCE_REMOTIVE = 'remotive'
    SOURCE_CHOICES = [(SOURCE_REMOTIVE, 'Remotive (remotive.com)')]

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_REMOTIVE)
    external_id = models.CharField(max_length=64)
    title = models.CharField(max_length=500)
    company_name = models.CharField(max_length=255)
    company_logo_url = models.URLField(max_length=500, blank=True)
    category = models.CharField(max_length=255, blank=True)
    tags = models.JSONField(default=list, blank=True)
    # Remotive's own values (full_time, contract, freelance, ...); often empty.
    job_type = models.CharField(max_length=50, blank=True)
    candidate_required_location = models.CharField(max_length=500, blank=True)
    salary_raw = models.CharField(max_length=255, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    # Plain text, flattened from the HTML below: what scoring and import use.
    description = models.TextField(blank=True)
    description_html = models.TextField(blank=True)
    # The listing on remotive.com. Required attribution link, shown wherever the posting is.
    source_url = models.URLField(max_length=500)
    scraped_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # False once a complete fetch no longer returns the posting.
    is_active = models.BooleanField(default=True, db_index=True)
    # The handoff flag: True once the user has imported the posting into QuickResume.
    fed_to_quickresume = models.BooleanField(default=False, db_index=True)

    class Meta:
        unique_together = [('source', 'external_id')]
        ordering = ['-published_at', '-id']
        indexes = [
            models.Index(fields=['fed_to_quickresume', 'source'], name='remotejobs_unfed_by_source'),
        ]

    def __str__(self):
        return f'[{self.source}:{self.external_id}] {self.title}'


class PostingMatch(models.Model):
    """Cached keyword-coverage fit of one posting against one master resume (see services/fit.py)."""

    posting = models.ForeignKey(RemoteJobPosting, on_delete=models.CASCADE, related_name='matches')
    master_resume = models.ForeignKey(
        'resume.MasterResume', on_delete=models.CASCADE, related_name='remote_posting_matches',
    )
    coverage = models.FloatField(default=0.0)
    matched_count = models.PositiveIntegerField(default=0)
    total_terms = models.PositiveIntegerField(default=0)
    content_hash = models.CharField(max_length=32)
    master_updated_at = models.DateTimeField()
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['posting', 'master_resume'], name='unique_remote_posting_match_per_resume'),
        ]

    @property
    def percent(self):
        return round(self.coverage * 100)


class PostingEmbedding(models.Model):
    """Cached local-Ollama embedding of one posting, as a JSON list of unit-length floats."""

    posting = models.OneToOneField(RemoteJobPosting, on_delete=models.CASCADE, related_name='embedding')
    model = models.CharField(max_length=100)
    content_hash = models.CharField(max_length=32)
    vector = models.JSONField()
    computed_at = models.DateTimeField(auto_now=True)


class PostingAssessment(models.Model):
    """
    One user's model read of a posting (see services/assessment.py): Strong / Moderate / Weak
    plus the biggest gap. One row per (posting, owner), for good — it costs the owner tokens,
    so it is never refreshed — and private to its owner.
    """

    LEVEL_CHOICES = [('strong', 'Strong'), ('moderate', 'Moderate'), ('weak', 'Weak')]

    posting = models.ForeignKey(RemoteJobPosting, on_delete=models.CASCADE, related_name='assessment_records')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='remote_posting_assessments')
    master_resume = models.ForeignKey(
        'resume.MasterResume', null=True, on_delete=models.SET_NULL, related_name='remote_posting_assessments',
    )
    fit_level = models.CharField(max_length=10, choices=LEVEL_CHOICES)
    critical_gap = models.TextField(blank=True)
    model_used = models.CharField(max_length=200)
    computed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['posting', 'owner'], name='unique_remote_posting_assessment_per_owner'),
        ]


class RemoteJobsRunRequest(models.Model):
    """One "Queue run" click for Remote Jobs on the Background Work page (see services/pipeline.py)."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='remotejobs_run_requests')
    steps = models.JSONField(default=list)
    queued = models.BooleanField(default=False)
    cron_job_run = models.OneToOneField(
        'surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL, related_name='remotejobs_run_request',
    )
    results = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    @property
    def state(self):
        if self.cron_job_run_id:
            return self.cron_job_run.status
        return 'queued' if self.queued else 'pending'
