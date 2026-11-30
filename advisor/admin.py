from django.contrib import admin
from .models import AdvisorSession, AdvisorMessage, JobRecommendation


@admin.register(AdvisorSession)
class AdvisorSessionAdmin(admin.ModelAdmin):
    list_display = ['title', 'owner', 'model_id', 'created_at', 'updated_at']
    list_filter = ['owner']
    search_fields = ['title', 'owner__username']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(AdvisorMessage)
class AdvisorMessageAdmin(admin.ModelAdmin):
    """Read-only audit surface for debugging tool-call payloads and history pruning."""

    list_display = ['session', 'role', 'tool_name', 'is_pruned', 'token_estimate', 'created_at']
    list_filter = ['role', 'tool_name', 'is_pruned']
    search_fields = ['content', 'session__title']
    readonly_fields = [
        'session', 'role', 'content', 'tool_calls', 'tool_call_id', 'tool_name',
        'is_pruned', 'token_estimate', 'created_at',
    ]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(JobRecommendation)
class JobRecommendationAdmin(admin.ModelAdmin):
    list_display = ['job', 'session', 'created_at']
    search_fields = ['job__title', 'job__company__name', 'rationale']
    readonly_fields = ['created_at']
