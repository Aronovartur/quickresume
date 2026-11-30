from django.contrib import admin
from .models import AnalysisRun, PostMortem, Suggestion


class SuggestionInline(admin.TabularInline):
    model = Suggestion
    extra = 0
    readonly_fields = [
        'suggestion_type', 'role_hint', 'original_text', 'suggested_bullet', 'rationale',
        'grounding', 'created_at',
    ]


@admin.register(AnalysisRun)
class AnalysisRunAdmin(admin.ModelAdmin):
    list_display = ['job_description', 'master_resume', 'owner', 'status', 'model_id', 'created_at']
    list_filter = ['status', 'owner']
    search_fields = ['job_description__title', 'master_resume__name', 'error']
    readonly_fields = ['created_at']
    inlines = [SuggestionInline]


@admin.register(PostMortem)
class PostMortemAdmin(admin.ModelAdmin):
    list_display = ['application', 'owner', 'status', 'model_id', 'created_at']
    list_filter = ['status', 'owner']
    search_fields = ['application__job_description__title', 'summary', 'error']
    readonly_fields = ['created_at']


@admin.register(Suggestion)
class SuggestionAdmin(admin.ModelAdmin):
    list_display = ['run', 'suggestion_type', 'role_hint', 'grounding', 'status', 'created_at']
    list_filter = ['suggestion_type', 'grounding', 'status']
    search_fields = ['suggested_bullet', 'original_text', 'rationale']
    readonly_fields = ['created_at']
