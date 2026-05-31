from django.contrib import admin
from .models import (
    MasterResume, JobDescription, TailoredResume,
    ResumeLink, APIUsage, AppSettings
)


@admin.register(MasterResume)
class MasterResumeAdmin(admin.ModelAdmin):
    list_display = ['name', 'is_active', 'created_at', 'updated_at']
    list_filter = ['is_active']
    search_fields = ['name', 'content']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(JobDescription)
class JobDescriptionAdmin(admin.ModelAdmin):
    list_display = ['title', 'company', 'created_at']
    search_fields = ['title', 'company', 'content']
    readonly_fields = ['created_at']


class ResumeLinkInline(admin.TabularInline):
    model = ResumeLink
    extra = 1


@admin.register(TailoredResume)
class TailoredResumeAdmin(admin.ModelAdmin):
    list_display = ['job_description', 'master_resume', 'model_used', 'cost_usd', 'created_at']
    list_filter = ['model_used']
    search_fields = ['content', 'notes']
    readonly_fields = ['created_at', 'prompt_tokens', 'completion_tokens', 'cost_usd']
    inlines = [ResumeLinkInline]


@admin.register(ResumeLink)
class ResumeLinkAdmin(admin.ModelAdmin):
    list_display = ['label', 'link_type', 'url', 'tailored_resume', 'created_at']
    list_filter = ['link_type']
    search_fields = ['label', 'url']


@admin.register(APIUsage)
class APIUsageAdmin(admin.ModelAdmin):
    list_display = ['model', 'purpose', 'prompt_tokens', 'completion_tokens', 'cost_usd', 'created_at']
    list_filter = ['model', 'purpose']
    readonly_fields = ['created_at']


@admin.register(AppSettings)
class AppSettingsAdmin(admin.ModelAdmin):
    list_display = ['key', 'value', 'updated_at']
    readonly_fields = ['updated_at']
