from django.contrib import admin

from .models import EvalRun, ModelOutput, Score, TestCase


@admin.register(TestCase)
class TestCaseAdmin(admin.ModelAdmin):
    list_display = ['name', 'created_at']
    search_fields = ['name', 'job_description', 'source_material']
    readonly_fields = ['created_at']


@admin.register(EvalRun)
class EvalRunAdmin(admin.ModelAdmin):
    list_display = ['id', 'created_at', 'models_tested', 'notes']
    readonly_fields = ['created_at', 'dataset_snapshot']


class ScoreInline(admin.StackedInline):
    model = Score
    extra = 0
    readonly_fields = [
        'faithfulness', 'relevance_to_jd', 'bullet_quality', 'formatting_adherence',
        'has_faithfulness_violation', 'overall_notes', 'judge_model', 'created_at',
    ]
    can_delete = False


@admin.register(ModelOutput)
class ModelOutputAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'eval_run', 'test_case', 'model_name', 'succeeded',
        'latency_seconds', 'prompt_tokens', 'completion_tokens', 'cost_usd', 'created_at',
    ]
    list_filter = ['model_name', 'eval_run']
    search_fields = ['output_text', 'error', 'test_case__name']
    readonly_fields = [
        'eval_run', 'test_case', 'model_name', 'latency_seconds', 'prompt_tokens',
        'completion_tokens', 'cost_usd', 'raw_response', 'error', 'created_at',
    ]
    inlines = [ScoreInline]

    @admin.display(boolean=True)
    def succeeded(self, obj):
        return obj.succeeded


@admin.register(Score)
class ScoreAdmin(admin.ModelAdmin):
    list_display = [
        'id', 'model_output', 'faithfulness', 'relevance_to_jd', 'bullet_quality',
        'formatting_adherence', 'has_faithfulness_violation', 'judge_model', 'created_at',
    ]
    list_filter = ['judge_model', 'has_faithfulness_violation']
    search_fields = ['overall_notes', 'model_output__test_case__name']
    readonly_fields = ['created_at']
