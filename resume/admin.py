from django.contrib import admin
from .models import (
    Application, ApplicationLogEntry, HarnessKey, JDPushToken, MasterResume, JobDescription, PromptTemplate,
    PromptAnalysisReport, TailoredResume, ResumeLink, APIUsage, AppSettings
)


@admin.register(MasterResume)
class MasterResumeAdmin(admin.ModelAdmin):
    list_display = ['name', 'owner', 'is_active', 'created_at', 'updated_at']
    list_filter = ['is_active', 'owner']
    search_fields = ['name', 'content']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(PromptTemplate)
class PromptTemplateAdmin(admin.ModelAdmin):
    list_display = ['name', 'target_model', 'owner', 'is_active', 'updated_at']
    list_filter = ['is_active', 'owner']
    search_fields = ['name', 'target_model', 'content']
    readonly_fields = ['created_at', 'updated_at']


@admin.register(JobDescription)
class JobDescriptionAdmin(admin.ModelAdmin):
    list_display = ['title', 'company', 'owner', 'created_at']
    list_filter = ['owner']
    search_fields = ['title', 'company', 'content']
    readonly_fields = ['created_at']


class ApplicationLogEntryInline(admin.TabularInline):
    model = ApplicationLogEntry
    extra = 1
    readonly_fields = ['created_at']


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = [
        'job_description', 'stage', 'owner', 'master_resume', 'generation_status',
        'stage_changed_at', 'created_at',
    ]
    list_filter = ['stage', 'generation_status', 'owner']
    readonly_fields = ['created_at', 'stage_changed_at']
    inlines = [ApplicationLogEntryInline]

    def save_model(self, request, obj, form, change):
        from .services.applications import transition_application
        if change:
            stage = obj.stage
            current = Application.objects.select_for_update().get(pk=obj.pk)
            obj.stage = current.stage
            obj.stage_changed_at = current.stage_changed_at
            super().save_model(request, obj, form, change)
            transition_application(obj, stage, source='admin', actor=request.user)
        else:
            super().save_model(request, obj, form, change)


class ResumeLinkInline(admin.TabularInline):
    model = ResumeLink
    extra = 1


@admin.register(TailoredResume)
class TailoredResumeAdmin(admin.ModelAdmin):
    list_display = ['application', 'owner', 'master_resume', 'model_used', 'cost_usd', 'created_at']
    list_filter = ['model_used', 'owner']
    search_fields = ['content', 'notes']
    readonly_fields = ['created_at', 'prompt_tokens', 'completion_tokens', 'cost_usd',
                       'content', 'revision_number', 'pdf_revision_number', 'pdf_file',
                       'generation_inputs', 'system_prompt', 'assessment', 'ats_score',
                       'qa_status', 'qa_notes', 'qa_passed', 'qa_model']
    inlines = [ResumeLinkInline]

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields if obj else [name for name in fields if name != 'content']

    def save_model(self, request, obj, form, change):
        if change:
            # Editable metadata must not overwrite content/artifact fields that
            # a concurrent editor or worker changed after the admin form loaded.
            fields = [name for name in form.changed_data if name not in self.readonly_fields]
            if fields:
                obj.save(update_fields=fields)
        else:
            super().save_model(request, obj, form, change)


@admin.register(JDPushToken)
class JDPushTokenAdmin(admin.ModelAdmin):
    list_display = ['user', 'token', 'created_at']
    readonly_fields = ['created_at']


@admin.register(HarnessKey)
class HarnessKeyAdmin(admin.ModelAdmin):
    list_display = ['user', 'key_hint', 'created_at', 'last_used_at', 'suspended_at']
    readonly_fields = ['user', 'key_hash', 'key_hint', 'created_at', 'last_used_at']


@admin.register(ResumeLink)
class ResumeLinkAdmin(admin.ModelAdmin):
    list_display = ['label', 'link_type', 'url', 'tailored_resume', 'created_at']
    list_filter = ['link_type']
    search_fields = ['label', 'url']


@admin.register(PromptAnalysisReport)
class PromptAnalysisReportAdmin(admin.ModelAdmin):
    list_display = ['owner', 'model_used', 'resume_count', 'cost_usd', 'created_at']
    list_filter = ['owner', 'model_used']
    readonly_fields = ['created_at', 'prompt_tokens', 'completion_tokens', 'cost_usd']


@admin.register(APIUsage)
class APIUsageAdmin(admin.ModelAdmin):
    list_display = ['model', 'owner', 'purpose', 'prompt_tokens', 'completion_tokens', 'cost_usd', 'created_at']
    list_filter = ['owner', 'model', 'purpose']
    readonly_fields = ['created_at']


@admin.register(AppSettings)
class AppSettingsAdmin(admin.ModelAdmin):
    list_display = ['key', 'owner', 'updated_at']
    list_filter = ['owner']
    readonly_fields = ['updated_at']
