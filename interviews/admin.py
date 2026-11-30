from django.contrib import admin

from .models import InterviewRecording, InterviewTrack


class InterviewTrackInline(admin.TabularInline):
    model = InterviewTrack
    extra = 0
    readonly_fields = ('speaker', 'audio', 'mime_type', 'chunk_count', 'bytes')
    can_delete = False


@admin.register(InterviewRecording)
class InterviewRecordingAdmin(admin.ModelAdmin):
    list_display = ('title', 'owner', 'status', 'source', 'duration_seconds', 'created_at')
    list_filter = ('status', 'source')
    readonly_fields = ('token', 'transcript', 'stats', 'analysis')
    inlines = [InterviewTrackInline]
