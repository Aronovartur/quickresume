from django.conf import settings
from django.db import models


class AdvisorSession(models.Model):
    """One chat conversation between a user and the job-advisor agent."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='advisor_sessions',
    )
    # Set when the session was started from an application's "Ask Advisor"
    # button — lets the system prompt point the agent at that application's
    # resume/JD without the user having to name it. SET_NULL (not CASCADE) so
    # deleting the application doesn't wipe out the chat history discussing it.
    linked_application = models.ForeignKey(
        'resume.Application', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='advisor_sessions',
    )
    title = models.CharField(max_length=200, blank=True)
    # Snapshot of AppSettings.advisor_model (falling back to default_model) at
    # session creation, so a later settings change doesn't retroactively alter
    # an open chat.
    model_id = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return self.title or f'Advisor session #{self.pk}'


class AdvisorMessage(models.Model):
    """One turn in an AdvisorSession's conversation, mirroring the OpenAI
    chat-completions message shape closely so the agent loop can rebuild the
    `messages` array sent to the model without a lossy translation layer.
    """

    ROLE_SYSTEM = 'system'
    ROLE_USER = 'user'
    ROLE_ASSISTANT = 'assistant'
    ROLE_TOOL = 'tool'
    ROLE_CHOICES = [
        (ROLE_SYSTEM, 'System'),
        (ROLE_USER, 'User'),
        (ROLE_ASSISTANT, 'Assistant'),
        (ROLE_TOOL, 'Tool'),
    ]

    session = models.ForeignKey(AdvisorSession, on_delete=models.CASCADE, related_name='messages')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    # Text turns for user/assistant; stringified JSON tool-result payload for role=tool.
    content = models.TextField(blank=True)
    # Assistant's requested calls for this turn: [{id, name, arguments}, ...].
    tool_calls = models.JSONField(null=True, blank=True)
    # role=tool only: which call this message answers / which tool ran.
    tool_call_id = models.CharField(max_length=100, blank=True)
    tool_name = models.CharField(max_length=100, blank=True)
    # True once a superseded tool-result payload has been collapsed to a
    # short placeholder to keep it out of future turns' token budget.
    is_pruned = models.BooleanField(default=False)
    token_estimate = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['session', 'created_at']),
        ]

    def __str__(self):
        return f'{self.role} message in session #{self.session_id}'


class JobRecommendation(models.Model):
    """A job the advisor agent has shortlisted for the user within a session."""

    session = models.ForeignKey(AdvisorSession, on_delete=models.CASCADE, related_name='recommendations')
    job = models.ForeignKey('surveillance.Job', on_delete=models.CASCADE, related_name='advisor_recommendations')
    rationale = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['session', 'job'], name='unique_session_job_recommendation'),
        ]

    def __str__(self):
        return f'{self.job.title} shortlisted in session #{self.session_id}'


class AgentConnection(models.Model):
    """
    One external agent (a Claude Code or Codex CLI session, say) allowed to call this user's
    QuickResume MCP endpoint (/mcp/). One row per agent, so each can be revoked, narrowed or
    suspended on its own.

    The key is a bearer secret: only its SHA-256 hash is stored and the raw value is shown once
    at creation. What a key can do is the list of `scopes` and nothing else; the MCP tools
    themselves (advisor/services/mcp.py) expose a fixed set of task-shaped operations, never raw
    data, so a leaked key is bounded by its scopes and by what those tools return.
    """

    PREFIX = 'qra_'
    MAX_ACTIVE_PER_USER = 10

    SCOPE_READ = 'read'
    SCOPE_GENERATE = 'generate'
    SCOPE_WRITE = 'write'
    SCOPE_JOBS = 'jobs'
    SCOPE_RESUME = 'resume'
    SCOPE_CHOICES = [
        (SCOPE_READ, 'Read applications'),
        (SCOPE_GENERATE, 'Queue resume generation'),
        (SCOPE_WRITE, 'Update stage and notes'),
        (SCOPE_JOBS, 'Job search'),
        (SCOPE_RESUME, 'Propose master resume edits'),
    ]
    SCOPE_HELP = {
        SCOPE_READ: 'List applications and see their stage, generation status and notes. Never resume text, settings or tokens.',
        SCOPE_GENERATE: 'Queue a tailored resume through your own OpenRouter workflow (rate limited). Uses your credits.',
        SCOPE_WRITE: 'Change an application\'s stage and add notes. Cannot delete anything.',
        SCOPE_JOBS: 'Search the shared Jobs, Government JDs and Remote Jobs tables. Public data only.',
        SCOPE_RESUME: 'Read the text of your master resumes and PROPOSE edits to them. Nothing changes until you approve it on the Resume edits page.',
    }
    DEFAULT_SCOPES = [SCOPE_READ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='agent_connections',
    )
    name = models.CharField(max_length=80)
    key_hash = models.CharField(max_length=64, unique=True)
    key_hint = models.CharField(max_length=16, blank=True)  # first characters, for recognition only
    scopes = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    # A revoked connection is kept (not deleted) so its history still has a name to point at.
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Set when the generation rate limit trips. Cleared only by the owner from the Agent page;
    # never by anything the key itself can call.
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'Agent "{self.name}" ({self.key_hint}…) for {self.owner}'

    @property
    def is_active(self):
        return self.revoked_at is None

    def has_scope(self, scope):
        return scope in (self.scopes or [])

    @staticmethod
    def hash_key(raw):
        import hashlib
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def clean_scopes(cls, scopes):
        """Only known scopes, in a stable order, no duplicates."""
        wanted = set(scopes or [])
        return [value for value, _label in cls.SCOPE_CHOICES if value in wanted]

    @classmethod
    def issue(cls, owner, name, scopes=None):
        """Create a connection; returns (instance, raw_key). The raw key is not recoverable later."""
        import secrets
        raw = cls.PREFIX + secrets.token_urlsafe(32)
        instance = cls.objects.create(
            owner=owner, name=(name or '').strip()[:80] or 'Agent',
            key_hash=cls.hash_key(raw), key_hint=raw[:8],
            scopes=cls.clean_scopes(cls.DEFAULT_SCOPES if scopes is None else scopes),
        )
        return instance, raw

    @classmethod
    def lookup(cls, raw):
        """The live (not revoked) connection for a raw key, or None."""
        if not raw or not raw.startswith(cls.PREFIX):
            return None
        return cls.objects.filter(
            key_hash=cls.hash_key(raw), revoked_at__isnull=True,
        ).select_related('owner').first()


class MasterResumeEdit(models.Model):
    """
    A *proposed* change to one of the owner's master resumes, made by the Advisor chat or a
    connected agent. Nothing here touches the resume: the change is applied only when the owner
    approves it on the Resume edits page, and only if the text it targets is still there.

    `edits` is a list of {"find": ..., "replace": ...} pairs. Each `find` must occur exactly once
    in the resume, so a proposal is a small, reviewable diff rather than a full rewrite.
    """

    STATUS_PENDING = 'pending'
    STATUS_APPLIED = 'applied'
    STATUS_REJECTED = 'rejected'
    STATUS_STALE = 'stale'
    STATUS_UNDONE = 'undone'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_APPLIED, 'Applied'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_STALE, 'No longer applies'),
        (STATUS_UNDONE, 'Undone'),
    ]
    MAX_PENDING_PER_OWNER = 10

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='master_resume_edits',
    )
    master_resume = models.ForeignKey(
        'resume.MasterResume', on_delete=models.CASCADE, related_name='proposed_edits',
    )
    edits = models.JSONField(default=list)
    rationale = models.CharField(max_length=500, blank=True)
    # "Advisor chat" or 'Agent "<name>"'; shown to the owner so they know who asked.
    source = models.CharField(max_length=120)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    # Kept when applied so the owner can undo (only while the resume is still as this left it).
    content_before = models.TextField(blank=True)
    content_after = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'Edit #{self.pk} to "{self.master_resume}" ({self.status})'
