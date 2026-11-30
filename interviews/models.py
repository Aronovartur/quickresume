import os
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


def track_upload_path(instance, filename):
    """Unguessable per-recording folder; the client's filename is never used."""
    ext = os.path.splitext(filename)[1].lower()
    return f'interviews/{instance.recording.token.hex}/{instance.speaker}{ext}'


class InterviewRecording(models.Model):
    """
    One recorded interview: its audio tracks, the transcript made from them, and
    (later) an AI analysis. Audio stays on disk under MEDIA_ROOT and is served only
    through the owner-checked views in interviews/views.py.

    Created two ways: the browser recorder (source='browser') opens a row in
    'recording' state and streams chunks into it; the upload form (source='upload')
    creates it already holding whole files. Either way, once audio is complete it
    goes 'queued' and the process_interview_queue worker transcribes it — same
    queued/in-flight/done shape as analysis.models.AnalysisRun.
    """

    STATUS_RECORDING = 'recording'
    STATUS_QUEUED = 'queued'
    STATUS_TRANSCRIBING = 'transcribing'
    STATUS_READY = 'ready'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_RECORDING, 'Recording'),
        (STATUS_QUEUED, 'Queued'),
        (STATUS_TRANSCRIBING, 'Transcribing'),
        (STATUS_READY, 'Ready'),
        (STATUS_FAILED, 'Failed'),
    ]

    SOURCE_BROWSER = 'browser'
    SOURCE_UPLOAD = 'upload'
    SOURCE_CHOICES = [(SOURCE_BROWSER, 'Browser recorder'), (SOURCE_UPLOAD, 'Uploaded file')]

    # A transcription that dies (OOM, killed worker) is retried this many times
    # in total; unlike a paid LLM call, replaying it costs nothing but time.
    MAX_ATTEMPTS = 3

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='interview_recordings')
    application = models.ForeignKey(
        'resume.Application', null=True, blank=True, on_delete=models.SET_NULL, related_name='interview_recordings',
    )
    title = models.CharField(max_length=200)
    meeting_url = models.URLField(blank=True, max_length=500)

    # The person recording states they are entitled to record this conversation.
    # Laws differ by place (one-party vs all-party consent) and some employers'
    # interview terms forbid it, so the decision is recorded, not assumed.
    consent_confirmed = models.BooleanField(default=False)
    consent_note = models.TextField(blank=True)

    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_BROWSER)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_RECORDING)
    progress = models.PositiveSmallIntegerField(default=0)  # transcription, percent
    error = models.TextField(blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    token = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    duration_seconds = models.FloatField(null=True, blank=True)
    language = models.CharField(max_length=10, blank=True)

    # [{"speaker": "you"|"them"|"speaker", "start": s, "end": s, "text": "..."}], ordered by start.
    transcript = models.JSONField(default=list, blank=True)
    # Deterministic numbers computed from the transcript (interviews/services/stats.py).
    stats = models.JSONField(default=dict, blank=True)
    # Reserved for the AI analysis (interviews/services/analysis.py) — not produced yet.
    analysis = models.JSONField(default=dict, blank=True)

    worker = models.ForeignKey(
        'surveillance.CronJobRun', null=True, blank=True, on_delete=models.SET_NULL, related_name='interview_queue_items',
    )
    last_chunk_at = models.DateTimeField(null=True, blank=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.title

    # A browser recording that hasn't sent a chunk for this long is treated as
    # interrupted (tab closed, laptop slept) and offered "finish with what we have".
    STALE_AFTER_SECONDS = 120

    @property
    def is_stale(self):
        if self.status != self.STATUS_RECORDING:
            return False
        last = self.last_chunk_at or self.created_at
        return (timezone.now() - last).total_seconds() > self.STALE_AFTER_SECONDS

    @property
    def in_progress(self):
        return self.status in (self.STATUS_RECORDING, self.STATUS_QUEUED, self.STATUS_TRANSCRIBING)


class InterviewTrack(models.Model):
    """One audio stream of a recording: your microphone, the other side, or a single mixed file."""

    SPEAKER_YOU = 'you'
    SPEAKER_THEM = 'them'
    SPEAKER_MIXED = 'mixed'
    SPEAKER_CHOICES = [(SPEAKER_YOU, 'You'), (SPEAKER_THEM, 'Them'), (SPEAKER_MIXED, 'Mixed')]

    recording = models.ForeignKey(InterviewRecording, on_delete=models.CASCADE, related_name='tracks')
    speaker = models.CharField(max_length=10, choices=SPEAKER_CHOICES)
    audio = models.FileField(upload_to=track_upload_path, blank=True, max_length=300)
    mime_type = models.CharField(max_length=60, blank=True)
    chunk_count = models.PositiveIntegerField(default=0)
    bytes = models.BigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['recording', 'speaker'], name='unique_track_per_speaker')]
        ordering = ['speaker']

    def __str__(self):
        return f'{self.recording_id}/{self.speaker}'
