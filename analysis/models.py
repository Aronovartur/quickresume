from django.conf import settings
from django.db import models


class AnalysisRun(models.Model):
    """One LLM pass comparing a JobDescription against a MasterResume,
    proposing new bullets the master resume could gain.

    Created two different ways: the manual "New Analysis" flow
    (analysis/views.py:run_new) calls the LLM inline and only creates this
    row once the call has already resolved, going straight to
    completed/failed with queued_at left None. An application moving to the
    'rejected' stage (resume/views.py:application_move_stage) instead queues
    this row via analysis/services/queue.py and lets
    analysis/management/commands/process_analysis_queue.py pick it up in the
    background — same queued/generating interim shape as
    resume.models.Application.generation_status, and for the same reason:
    the trigger is an AJAX call that must not block on an LLM round trip.
    """

    worker = models.ForeignKey('surveillance.CronJobRun', null=True, blank=True,
                              on_delete=models.SET_NULL, related_name='analysis_queue_items')

    STATUS_QUEUED = 'queued'
    STATUS_GENERATING = 'generating'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_QUEUED, 'Queued'),
        (STATUS_GENERATING, 'Generating'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='analysis_runs',
    )
    master_resume = models.ForeignKey(
        'resume.MasterResume', on_delete=models.CASCADE, related_name='analysis_runs',
    )
    job_description = models.ForeignKey(
        'resume.JobDescription', on_delete=models.CASCADE, related_name='analysis_runs',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    error = models.TextField(blank=True, default='')
    model_id = models.CharField(max_length=200, blank=True, default='')
    # Full unparsed model output, kept so a parsing regression is debuggable
    # after the fact without re-running the (paid) LLM call.
    raw_response = models.TextField(blank=True, default='')
    # FIFO order key for the auto-analysis queue (see
    # analysis/services/queue.py, analysis/management/commands/
    # process_analysis_queue.py). None for runs created via the synchronous
    # manual flow, which never sit in the queue at all.
    queued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Analysis of {self.job_description} vs {self.master_resume} (#{self.pk})'


class CandidateProfileRun(models.Model):
    """One LLM pass over the owner's whole JobDescription corpus, looking for
    patterns ACROSS postings rather than against any single master resume:
    the skills, tools, qualifications, seniority signals, and phrasing that
    recur, to describe the "ideal candidate" those JDs converge on.

    Unlike AnalysisRun (one JD vs one MasterResume, proposing resume edits),
    this produces no resume-specific suggestions — just an aggregate report
    the user reads and uses to inform how they update their master resumes
    generally. Always run inline (like AnalysisRun's manual flow); never
    queued, since it's user-triggered from its own page rather than fired
    off an application-stage transition.
    """

    STATUS_GENERATING = 'generating'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_GENERATING, 'Generating'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='candidate_profile_runs',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_GENERATING)
    error = models.TextField(blank=True, default='')
    model_id = models.CharField(max_length=200, blank=True, default='')
    # How many of the owner's JDs were fed into this run, so a past run
    # stays interpretable after more JDs are added later.
    job_description_count = models.PositiveIntegerField(default=0)
    # Full unparsed model output, kept so a parsing regression is debuggable
    # after the fact without re-running the (paid) LLM call.
    raw_response = models.TextField(blank=True, default='')
    # Parsed sections of the report. Lists arrive as one item per line
    # ('- ...' bullets) and are rendered as-is with linebreaks.
    summary = models.TextField(blank=True, default='')
    core_skills = models.TextField(blank=True, default='')
    tools_technologies = models.TextField(blank=True, default='')
    qualifications = models.TextField(blank=True, default='')
    keywords_phrasing = models.TextField(blank=True, default='')
    seniority_notes = models.TextField(blank=True, default='')
    outliers = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Candidate profile over {self.job_description_count} JDs (#{self.pk})'


class PostMortem(models.Model):
    """One LLM 'post mortem' over a rejected application: what can be
    learned from the rejection, what to do differently on future
    applications, and whether the tailoring prompt itself could be improved.

    Queued (never run inline) by an application moving to the 'rejected'
    stage — resume/views.py:application_move_stage calls
    analysis/services/queue.py:queue_post_mortem_for_application — and
    drained by the same background worker as AnalysisRun
    (analysis/management/commands/process_analysis_queue.py). Unlike the
    gap-analysis AnalysisRun, this does not need a master resume assigned:
    even an application with no tailored resume yields process lessons from
    the JD and the log.
    """

    worker = models.ForeignKey('surveillance.CronJobRun', null=True, blank=True,
                              on_delete=models.SET_NULL, related_name='post_mortem_queue_items')

    STATUS_QUEUED = 'queued'
    STATUS_GENERATING = 'generating'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_QUEUED, 'Queued'),
        (STATUS_GENERATING, 'Generating'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='post_mortems',
    )
    # FK, not OneToOne: an application can be un-rejected and rejected again
    # later, and each rejection deserves a fresh look. Views show the latest.
    application = models.ForeignKey(
        'resume.Application', on_delete=models.CASCADE, related_name='post_mortems',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    error = models.TextField(blank=True, default='')
    model_id = models.CharField(max_length=200, blank=True, default='')
    # Full unparsed model output, kept so a parsing regression is debuggable
    # after the fact without re-running the (paid) LLM call.
    raw_response = models.TextField(blank=True, default='')
    # Parsed sections of the report. Lists arrive as one item per line
    # ('- ...' bullets) and are rendered as-is with linebreaks.
    summary = models.TextField(blank=True, default='')
    lessons_learned = models.TextField(blank=True, default='')
    action_items = models.TextField(blank=True, default='')
    # Suggested edits to the tailoring prompt (see resume.models.PromptTemplate
    # and the base SYSTEM_PROMPT); empty when the model saw nothing to change.
    prompt_suggestions = models.TextField(blank=True, default='')
    # FIFO order key, same shape as AnalysisRun.queued_at.
    queued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Post mortem for {self.application} (#{self.pk})'


class Suggestion(models.Model):
    """One proposed new bullet (or one confirmation question) from an
    AnalysisRun.
    """

    GROUNDING_EXISTING = 'existing_content'
    GROUNDING_NEEDS_CONFIRMATION = 'needs_confirmation'
    GROUNDING_CHOICES = [
        (GROUNDING_EXISTING, 'Grounded in existing resume content'),
        (GROUNDING_NEEDS_CONFIRMATION, 'Needs user confirmation'),
    ]

    # ADDITION: a new bullet the resume doesn't have yet (fills a JD gap).
    # REWRITE: a reworded version of a bullet/summary line the resume already
    # has, to mirror the JD's language/emphasis without changing any fact.
    TYPE_ADDITION = 'addition'
    TYPE_REWRITE = 'rewrite'
    TYPE_CHOICES = [
        (TYPE_ADDITION, 'New bullet'),
        (TYPE_REWRITE, 'Reworded existing bullet'),
    ]

    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    run = models.ForeignKey(AnalysisRun, on_delete=models.CASCADE, related_name='suggestions')
    # Freeform, e.g. "Acme Corp | Senior Analyst"; blank for a general/
    # skills-section suggestion not tied to one role.
    role_hint = models.CharField(max_length=200, blank=True, default='')
    suggestion_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default=TYPE_ADDITION)
    # For TYPE_REWRITE only: the exact existing bullet/summary line being
    # reworded, verbatim from the master resume, so the UI can show a
    # before/after. Blank for TYPE_ADDITION, which has nothing to replace.
    original_text = models.TextField(blank=True, default='')
    # Already in house bullet format: '**Mini Title:** sentence.' — the
    # drafted new bullet (TYPE_ADDITION), the reworded line (TYPE_REWRITE),
    # or, for GROUNDING_NEEDS_CONFIRMATION items, the confirmation question
    # text instead of a finished bullet.
    suggested_bullet = models.TextField()
    rationale = models.TextField()
    grounding = models.CharField(max_length=20, choices=GROUNDING_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['run', 'id']

    def __str__(self):
        return f'Suggestion #{self.pk} for run #{self.run_id}'


class FollowUpDraft(models.Model):
    """A pre-written follow-up email for one application, plus the research behind it.

    Queued when an application moves to 'applied' (see
    resume.services.applications.transition_application) and drained by the
    same background worker as PostMortem. Never sent by QuickResume: it is a
    draft the candidate copies or opens in their own mail client, because the
    recipient is a best guess from public search results and the address is
    built from a guessed company email pattern, not a verified mailbox.
    """

    worker = models.ForeignKey('surveillance.CronJobRun', null=True, blank=True,
                              on_delete=models.SET_NULL, related_name='followup_queue_items')

    STATUS_QUEUED = 'queued'
    STATUS_GENERATING = 'generating'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_QUEUED, 'Queued'),
        (STATUS_GENERATING, 'Generating'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    CONFIDENCE_CHOICES = [
        ('none', 'No recipient found'),
        ('low', 'Low: name found, address pattern guessed'),
        ('medium', 'Medium: name found, pattern seen on public emails'),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='followup_drafts',
    )
    application = models.ForeignKey(
        'resume.Application', on_delete=models.CASCADE, related_name='followup_drafts',
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_QUEUED)
    error = models.TextField(blank=True, default='')
    model_id = models.CharField(max_length=200, blank=True, default='')

    recipient_name = models.CharField(max_length=200, blank=True, default='')
    recipient_title = models.CharField(max_length=200, blank=True, default='')
    recipient_source_url = models.URLField(max_length=1000, blank=True, default='')
    recipient_email = models.CharField(max_length=254, blank=True, default='')
    email_domain = models.CharField(max_length=200, blank=True, default='')
    email_pattern = models.CharField(max_length=20, blank=True, default='')
    confidence = models.CharField(max_length=10, choices=CONFIDENCE_CHOICES, blank=True, default='none')
    # URLs the research drew on, one per line, so the guess can be checked by hand.
    sources = models.TextField(blank=True, default='')

    subject = models.CharField(max_length=300, blank=True, default='')
    body = models.TextField(blank=True, default='')
    raw_response = models.TextField(blank=True, default='')

    # Earliest sensible day to send; the draft is shown as due from here.
    send_after = models.DateField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    dismissed = models.BooleanField(default=False)

    queued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Follow-up draft for {self.application} (#{self.pk})'
