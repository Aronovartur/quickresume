from django.conf import settings
from django.db import models

from .services import listing_type


class GovJobPosting(models.Model):
    """A single government job posting, normalised across sources.

    Deliberately source-agnostic: the scrapers do the per-site work and hand
    back rows in this shape, so QuickResume only ever has to understand one
    table. Identity is (source, external_id) — the source's own job ID, which
    both sites expose in the detail URL.
    """

    SOURCE_GOJOBS_ON = 'gojobs_on'
    SOURCE_GC_JOBS = 'gc_jobs'
    SOURCE_CHOICES = [
        (SOURCE_GOJOBS_ON, 'Ontario Public Service (gojobs.gov.on.ca)'),
        (SOURCE_GC_JOBS, 'Government of Canada (GC Jobs)'),
    ]

    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    external_id = models.CharField(max_length=64)
    title = models.CharField(max_length=500)
    department_or_ministry = models.CharField(max_length=255)
    division = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=255, blank=True)
    region = models.CharField(max_length=255, blank=True)
    job_term = models.CharField(max_length=255, blank=True)
    # A candidate inventory or a standing recruitment programme is not a
    # vacancy, and comparing one against a dated competition compares things
    # that are not alike. Kept alongside the posting rather than filtered out,
    # because an inventory is still worth applying to.
    listing_type = models.CharField(
        max_length=20,
        choices=listing_type.CHOICES,
        default=listing_type.REGULAR,
        db_index=True,
    )
    salary_raw = models.CharField(max_length=255, blank=True)
    salary_min = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    salary_max = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    category = models.CharField(max_length=255, blank=True)
    language_requirement = models.CharField(max_length=100, blank=True)
    apply_by = models.DateTimeField(null=True, blank=True)
    deadline_metadata = models.JSONField(default=dict, blank=True)
    posted_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=100, blank=True)
    description = models.TextField(blank=True)
    source_url = models.URLField(max_length=500)
    # Where the employer actually hosts the posting, for the minority that GC
    # Jobs only points at. Long because some of these carry session tokens.
    external_url = models.URLField(max_length=1000, blank=True)
    # Filled in on demand at import time, never by a scrape — so a later run
    # refreshing the hand-off note cannot overwrite it.
    external_description = models.TextField(blank=True)
    # Bookkeeping for backfill_external_descriptions, so a page that will never
    # yield a posting (robots.txt, JS-only ATS) is not asked for every night.
    # Like external_description, no scrape ever writes these.
    external_fetch_attempts = models.PositiveSmallIntegerField(default=0)
    external_fetch_attempted_at = models.DateTimeField(null=True, blank=True)
    external_fetch_error = models.CharField(max_length=300, blank=True)
    scraped_at = models.DateTimeField(auto_now_add=True)
    # scraped_at is first-seen (auto_now_add fires once). last_seen_at is the
    # other end: the most recent run that still found this posting on the board.
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # False once a complete walk of the source no longer turns this posting up.
    # A history that cannot say what is still open is a worse input to ranking
    # than a snapshot, which is the whole reason for keeping expired rows.
    is_active = models.BooleanField(default=True, db_index=True)

    # The handoff flag. QuickResume's pipeline selects fed_to_quickresume=False,
    # processes the row, then flips it — so neither side needs to know anything
    # about the other's internals beyond this column.
    fed_to_quickresume = models.BooleanField(default=False, db_index=True)

    class Meta:
        unique_together = [('source', 'external_id')]
        ordering = ['-scraped_at', '-id']
        indexes = [
            # The exact shape of QuickResume's polling query.
            models.Index(fields=['fed_to_quickresume', 'source'], name='govjobs_unfed_by_source'),
        ]

    def __str__(self):
        return f'[{self.source}:{self.external_id}] {self.title}'


class PostingMatch(models.Model):
    """
    Cached keyword-coverage fit of one posting against one master resume (see
    services/fit.py). Pure cache: every field is recomputable, and a row is
    ignored and overwritten once the resume is edited (master_updated_at) or the
    posting's text changes (content_hash).
    """

    posting = models.ForeignKey(GovJobPosting, on_delete=models.CASCADE, related_name='matches')
    master_resume = models.ForeignKey(
        'resume.MasterResume', on_delete=models.CASCADE, related_name='posting_matches',
    )
    coverage = models.FloatField(default=0.0)  # weighted share of the posting's terms the resume covers, 0-1
    matched_count = models.PositiveIntegerField(default=0)
    total_terms = models.PositiveIntegerField(default=0)
    content_hash = models.CharField(max_length=32)
    master_updated_at = models.DateTimeField()
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['posting', 'master_resume'], name='unique_posting_match_per_resume'),
        ]

    @property
    def percent(self):
        return round(self.coverage * 100)


class PostingEmbedding(models.Model):
    """
    Cached text embedding of one posting from the user's local Ollama server.

    A plain JSON list of unit-length floats rather than a vector column, like
    surveillance.JobEmbedding: at this scale (hundreds of postings) comparing in
    Python is instant, and no Postgres extension is needed. Pure cache, replaced
    when the embedding model or the posting's text changes.
    """

    posting = models.OneToOneField(GovJobPosting, on_delete=models.CASCADE, related_name='embedding')
    model = models.CharField(max_length=100)
    content_hash = models.CharField(max_length=32)
    vector = models.JSONField()
    computed_at = models.DateTimeField(auto_now=True)


class PostingAssessment(models.Model):
    """
    One user's model read of a posting, from that user's own "Govt Fit Scoring Model" setting
    and API key (see services/assessment.py): Strong / Moderate / Weak plus the biggest gap.

    One row per (posting, owner), for good. It costs the owner tokens, so it is never refreshed
    because the resume was edited, the text changed or the model setting changed; the unique
    constraint is what makes a second run impossible rather than merely unlikely. It is private
    to its owner: it is made from their resume with their key, so other accounts neither see it
    nor are blocked by it. `master_resume` and `model_used` record what the read was made with
    and are informational only.
    """

    LEVEL_CHOICES = [('strong', 'Strong'), ('moderate', 'Moderate'), ('weak', 'Weak')]

    posting = models.ForeignKey(GovJobPosting, on_delete=models.CASCADE, related_name='assessment_records')
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='posting_assessments')
    # SET_NULL, not CASCADE: deleting a resume must not delete the read and invite a paid re-run.
    master_resume = models.ForeignKey(
        'resume.MasterResume', null=True, on_delete=models.SET_NULL, related_name='posting_assessments',
    )
    fit_level = models.CharField(max_length=10, choices=LEVEL_CHOICES)
    critical_gap = models.TextField(blank=True)
    model_used = models.CharField(max_length=200)
    computed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['posting', 'owner'], name='unique_posting_assessment_per_owner'),
        ]


class GovJobsRunRequest(models.Model):
    """
    One "Queue run" click on the Background Work page: which steps to run, in what state.

    The steps (see services/pipeline.py) run one after another in a single background job,
    `run_govjobs_steps`. Only one such job runs at a time, so a request made while another is
    running waits (`queued`) and is started when that one finishes. Its state is read off the
    linked CronJobRun; `results` records each step's outcome as it completes.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='govjobs_run_requests')
    steps = models.JSONField(default=list)
    queued = models.BooleanField(default=False)
    cron_job_run = models.OneToOneField(
        'surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL, related_name='govjobs_run_request',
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
