from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.db import models


class JobSource(models.Model):
    """A website to monitor for new job ads."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='job_sources',
    )
    name = models.CharField(max_length=200)
    base_url = models.URLField()
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Company(models.Model):
    """A company tracked for careers-board discovery and scraping.

    Shared across all users — not owned by any single account. Companies
    arrive from job descriptions users save, the bulk-add box, a CSV
    import, or the Brave sweep; enrichment resolves each one's careers
    page and ATS; the sync commands and the custom AI scraper then pull
    its open roles.
    """

    STATUS_PENDING = 'pending'
    STATUS_ENRICHED = 'enriched'
    STATUS_FLAGGED = 'flagged'
    STATUS_MANUAL_REVIEW = 'manual_review'
    ENRICHMENT_STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ENRICHED, 'Enriched'),
        (STATUS_FLAGGED, 'Flagged'),
        (STATUS_MANUAL_REVIEW, 'Manual Review'),
    ]

    name = models.CharField(max_length=200)

    # Normalized identity key derived from `name` — see
    # services/company_intake.normalize_company_name. "Acme Corp.",
    # "ACME, Inc." and "Acme Corporation" all reduce to "acme", so every
    # intake path (job descriptions, bulk add, CSV import, the Brave
    # sweep) lands on one row instead of three. Kept in sync by save()
    # below; not unique, because existing data predates it and a hard
    # constraint would turn a merge decision into a failed import.
    name_key = models.CharField(max_length=200, blank=True, db_index=True)

    city = models.CharField(max_length=100, blank=True)
    province = models.CharField(max_length=100, blank=True)
    website_url = models.URLField(blank=True)
    careers_url = models.URLField(blank=True)
    greenhouse_token = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)

    # The ATS the company's careers board actually runs on (Greenhouse, Lever,
    # Ashby, ...). Free text rather than a closed choice list — new sources
    # (CSV imports, future discovery) can introduce ATS names we don't want a
    # migration to gate on. Greenhouse, Lever, Ashby and Workday have native
    # scrapers that call the ATS API directly; every other ATS (and every
    # company on no ATS at all) is read by the custom AI scraper from
    # careers_url instead. ats_type is just what the company runs — which
    # pipeline handles it follows from that, see enrichment_status below.
    ats_type = models.CharField(max_length=100, blank=True)

    # Natural-language instructions for the AI-driven custom scraper, used
    # whenever careers_url isn't on an ATS with a native scraper. Seeded
    # automatically at enrichment time (see services/company_intake.
    # default_scrape_instructions) so these companies get scraped instead of
    # stalling; a human can replace the text from the company edit form.
    # This is a prompt fed to an LLM alongside the fetched page each run, NOT
    # executable code — no per-company code is ever run server-side.
    scrape_instructions = models.TextField(blank=True)

    # "enriched" means "we know how to scrape this company" — reached either
    # by resolving a native ATS token (Greenhouse/Lever/Ashby/Workday) or by
    # having a careers_url plus scrape_instructions for the custom AI
    # scraper. It is NOT a claim that the company runs a particular ATS, so
    # every native sync command filters on ats_type as well as this.
    enrichment_status = models.CharField(
        max_length=20, choices=ENRICHMENT_STATUS_CHOICES, default=STATUS_PENDING,
    )
    enrichment_attempts = models.PositiveIntegerField(default=0)
    last_enriched_at = models.DateTimeField(null=True, blank=True)
    last_scraped_at = models.DateTimeField(null=True, blank=True)
    last_job_count = models.PositiveIntegerField(default=0)
    consecutive_zero_scrapes = models.PositiveIntegerField(default=0)

    # Separate from enrichment_status (the Greenhouse-token pipeline state) —
    # this just tracks whether the LLM company-info lookup has run yet, so the
    # bulk "enrich unenriched companies" action knows what it hasn't touched.
    llm_enriched_at = models.DateTimeField(null=True, blank=True)

    # A human's "this is correct, stop touching it" flag — set after fixing a
    # bad auto-enrichment (e.g. a name that collides with an unrelated company,
    # like "ada.cx" resolving to the wrong "Ada"). While locked: the Brave
    # lookup, the JD-intake ATS auto-fill, and the CSV importer all refuse to
    # run or write to this company, and the edit form won't save changes to
    # its URL/ATS fields — see services/enrichment.py and views.py. Scraping
    # (pulling jobs from an already-known careers_url) is unaffected, since it
    # never touches these fields.
    is_locked = models.BooleanField(default=False)
    locked_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'Companies'
        indexes = [
            models.Index(fields=['enrichment_status']),
        ]

    def save(self, *args, **kwargs):
        # Derive name_key on every write so no caller can create or rename
        # a company without it. update_fields callers (the enrichment and
        # scrape pipelines, which save two or three fields at a time) only
        # get name_key added when the key actually changed, so a targeted
        # save stays targeted.
        from .services.company_intake import normalize_company_name

        new_key = normalize_company_name(self.name)
        if new_key != self.name_key:
            self.name_key = new_key
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = list(update_fields) + ['name_key']
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Job(models.Model):
    """A single job ad sourced from a company's careers board (native ATS sync or custom AI scrape)."""

    SOURCE_GREENHOUSE = 'greenhouse'
    SOURCE_LEVER = 'lever'
    SOURCE_ASHBY = 'ashby'
    SOURCE_WORKDAY = 'workday'
    SOURCE_BAMBOOHR = 'bamboohr'
    SOURCE_SMARTRECRUITERS = 'smartrecruiters'
    SOURCE_RIPPLING = 'rippling'
    SOURCE_CUSTOM = 'custom'
    SOURCE_CHOICES = [
        (SOURCE_GREENHOUSE, 'Greenhouse'),
        (SOURCE_LEVER, 'Lever'),
        (SOURCE_ASHBY, 'Ashby'),
        (SOURCE_WORKDAY, 'Workday'),
        (SOURCE_BAMBOOHR, 'BambooHR'),
        (SOURCE_SMARTRECRUITERS, 'SmartRecruiters'),
        (SOURCE_RIPPLING, 'Rippling'),
        (SOURCE_CUSTOM, 'Custom Scraper'),
    ]

    COMPENSATION_HOURLY = 'hourly'
    COMPENSATION_SALARY = 'salary'
    COMPENSATION_BOTH = 'both'
    COMPENSATION_TYPE_CHOICES = [
        (COMPENSATION_HOURLY, 'Hourly'),
        (COMPENSATION_SALARY, 'Salary'),
        (COMPENSATION_BOTH, 'Hourly + Salary'),
    ]

    PAY_PERIOD_HOUR = 'hour'
    PAY_PERIOD_WEEK = 'week'
    PAY_PERIOD_MONTH = 'month'
    PAY_PERIOD_YEAR = 'year'
    PAY_PERIOD_CHOICES = [
        (PAY_PERIOD_HOUR, 'Per Hour'),
        (PAY_PERIOD_WEEK, 'Per Week'),
        (PAY_PERIOD_MONTH, 'Per Month'),
        (PAY_PERIOD_YEAR, 'Per Year'),
    ]

    WORK_MODE_REMOTE = 'remote'
    WORK_MODE_HYBRID = 'hybrid'
    WORK_MODE_ONSITE = 'onsite'
    WORK_MODE_CHOICES = [
        (WORK_MODE_REMOTE, 'Remote'),
        (WORK_MODE_HYBRID, 'Hybrid'),
        (WORK_MODE_ONSITE, 'Onsite'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='jobs')
    # Greenhouse-native numeric id — only set for source=greenhouse.
    greenhouse_job_id = models.BigIntegerField(null=True, blank=True)
    # Generalized dedup key across any source: str(greenhouse_job_id) for
    # Greenhouse jobs, the ATS-native posting id for Lever/Ashby, the job's
    # own URL for custom-scraped ones.
    external_id = models.CharField(max_length=500, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_GREENHOUSE)
    title = models.CharField(max_length=300)
    # Multi-office listings (e.g. "Boston, MA; Chicago, IL; ...; Remote") can
    # run well past a couple hundred characters — 500 gives real headroom
    # (observed max in production data was 270) without being unbounded.
    location = models.CharField(max_length=500, blank=True)
    location_matches_company = models.BooleanField(default=False)
    url = models.URLField(blank=True)
    content = models.TextField(blank=True)

    # Best-effort extraction from `content`/`location` at scrape time — see
    # surveillance/services/comp_extract.py. Left blank/null whenever the
    # regex engine finds no usable signal; never guessed from nothing.
    compensation_type = models.CharField(max_length=20, choices=COMPENSATION_TYPE_CHOICES, blank=True)
    pay_min = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pay_max = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    pay_currency = models.CharField(max_length=3, blank=True)
    pay_period = models.CharField(max_length=10, choices=PAY_PERIOD_CHOICES, blank=True)
    # The exact matched substring (e.g. "$120,000 - $150,000") — kept
    # verbatim so a wrong parse is obvious at a glance rather than silently
    # trusted as clean structured data.
    pay_raw = models.CharField(max_length=200, blank=True)
    work_mode = models.CharField(max_length=10, choices=WORK_MODE_CHOICES, blank=True)

    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    # When the employer published the posting, as reported by the ATS itself
    # (see services/job_lifecycle.py) — null where the source doesn't say
    # (custom scrapes, and any job not re-synced since this was added). Unlike
    # first_seen_at it is not the day we happened to find it.
    posted_at = models.DateTimeField(null=True, blank=True)
    # Set when a successful native sync no longer lists the job (it was
    # filled or pulled); cleared if it reappears. Never set by custom scrapes.
    closed_at = models.DateTimeField(null=True, blank=True)

    # Postgres-maintained generated column — Django's GeneratedField tells the
    # ORM this is computed server-side, so it's correctly excluded from every
    # INSERT/UPDATE (a plain SearchVectorField would try to write NULL to it,
    # which Postgres rejects for a GENERATED ALWAYS column). Kept in sync by
    # Postgres itself on every write, across all scraper pipelines and admin edits.
    search_vector = models.GeneratedField(
        expression=SearchVector('title', 'content', config='english'),
        output_field=SearchVectorField(),
        db_persist=True,
    )

    class Meta:
        ordering = ['-last_seen_at']
        constraints = [
            models.UniqueConstraint(fields=['company', 'external_id'], name='unique_company_external_id'),
        ]
        indexes = [
            models.Index(fields=['work_mode', '-last_seen_at'], name='job_workmode_lastseen_idx'),
            GinIndex(fields=['search_vector'], name='job_search_vector_gin'),
        ]

    @property
    def is_stale(self):
        """
        Posted more than STALE_AFTER_DAYS ago, per the employer's own date. A
        job with no reported posting date is never called stale — first_seen_at
        only says when we found it, not how old the posting is.
        """
        from django.utils import timezone
        from .services.job_filters import STALE_AFTER_DAYS
        if self.posted_at is None:
            return False
        return (timezone.now() - self.posted_at).days > STALE_AFTER_DAYS

    def __str__(self):
        return f'{self.title} @ {self.company.name}'


class JobMatch(models.Model):
    """
    Cached keyword-coverage score of one sourced job against one master
    resume (see services/job_ranking.py). Pure cache: every field is
    recomputable, and a row is ignored — and overwritten — once the resume is
    edited (master_updated_at) or the posting's text changes (content_hash).
    """

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='matches')
    master_resume = models.ForeignKey(
        'resume.MasterResume', on_delete=models.CASCADE, related_name='job_matches',
    )
    coverage = models.FloatField(default=0.0)  # weighted share of the posting's terms the resume covers, 0-1
    matched_count = models.PositiveIntegerField(default=0)
    total_terms = models.PositiveIntegerField(default=0)
    content_hash = models.CharField(max_length=32)
    master_updated_at = models.DateTimeField()
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['job', 'master_resume'], name='unique_job_match_per_resume'),
        ]

    @property
    def percent(self):
        return round(self.coverage * 100)


class JobEmbedding(models.Model):
    """
    Cached text embedding of one sourced job (see services/semantic_ranking.py).

    Stored as a plain JSON list of unit-length floats rather than in a vector
    column, so no Postgres extension is needed: at self-hosted scale (a few
    thousand postings) comparing them in Python is fast enough. Pure cache —
    ignored and overwritten when the embedding model or the posting's text
    changes.
    """

    job = models.OneToOneField(Job, on_delete=models.CASCADE, related_name='embedding')
    model = models.CharField(max_length=100)
    content_hash = models.CharField(max_length=32)
    vector = models.JSONField()
    computed_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.model} embedding of job {self.job_id}'


class EnrichmentLog(models.Model):
    """Audit trail of every Company.enrichment_status transition."""

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='enrichment_logs')
    old_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Company {self.company_id}: {self.old_status} -> {self.new_status}'


class CronJobRun(models.Model):
    """One execution of a pipeline management command, launched from the Cron Jobs page.

    Tracked in the database rather than in-process state because gunicorn
    runs multiple worker processes — a later "check progress" request can
    land on a different worker than the one that triggered the job, so
    in-memory state wouldn't be visible. pid is a real OS process id
    (see surveillance/services/job_runner.py), used to actually stop a run.
    """

    STATUS_RUNNING = 'running'
    STATUS_SUCCEEDED = 'succeeded'
    STATUS_FAILED = 'failed'
    STATUS_STOPPED = 'stopped'
    STATUS_CHOICES = [
        (STATUS_RUNNING, 'Running'),
        (STATUS_SUCCEEDED, 'Succeeded'),
        (STATUS_FAILED, 'Failed'),
        (STATUS_STOPPED, 'Stopped'),
    ]

    command_name = models.CharField(max_length=100)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    pid = models.IntegerField(null=True, blank=True)
    worker_token = models.UUIDField(null=True, blank=True, editable=False)
    worker_host = models.CharField(max_length=255, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    # Progress, updated in place by the running subprocess via ProgressReporter.
    current = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(null=True, blank=True)
    current_label = models.CharField(max_length=200, blank=True)

    error_message = models.TextField(blank=True)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
    )
    # Set only for single-company runs (scrape_company), which read it to
    # know which company to work on.
    target_company = models.ForeignKey(
        'Company', null=True, blank=True, on_delete=models.CASCADE, related_name='cron_runs',
    )

    class Meta:
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['command_name', 'status']),
        ]

    def __str__(self):
        return f'{self.command_name} ({self.status}) started {self.started_at}'


class CompanyDiscoveryRequest(models.Model):
    """One user-submitted "find me companies like X" run.

    Status/progress/error live on cron_job_run (set once the background job
    is launched — see services/job_runner.py:launch_company_discovery) rather
    than being duplicated here.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
    )
    prompt = models.TextField()
    use_perplexity = models.BooleanField(default=False)
    cron_job_run = models.OneToOneField(
        CronJobRun, null=True, blank=True, on_delete=models.SET_NULL, related_name='discovery_request',
    )

    # LLM-generated search queries from `prompt`.
    generated_queries = models.JSONField(default=list, blank=True)
    # One entry per query actually run: {query, source, result_count, results: [...]}.
    search_log = models.JSONField(default=list, blank=True)
    # DeepSeek's raw structured output: [{name, website_url, city, reason}, ...].
    discovered_payload = models.JSONField(default=list, blank=True)

    created_companies = models.ManyToManyField(Company, blank=True, related_name='discovery_requests')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Discovery request #{self.pk}: {self.prompt[:60]!r}'


class WorkerHeartbeat(models.Model):
    """Last observed pass of a long-running recovery watchdog, including idle passes."""
    name = models.CharField(max_length=80, primary_key=True)
    seen_at = models.DateTimeField()
    healthy = models.BooleanField(default=True)
