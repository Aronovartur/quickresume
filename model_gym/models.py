"""
Data models for controlled LLM comparisons on the resume-tailoring task.
See model_gym/services/runners.py for how ModelOutput rows get produced and
model_gym/services/judge.py for how Score rows get produced.
"""
from django.db import models


class TestCase(models.Model):
    """A fixed (job description, source resume/background) pair used for
    evaluation. Reusable across eval runs — created once via
    `seed_test_cases`, never regenerated per run."""

    name = models.CharField(max_length=200)
    job_description = models.TextField()
    source_material = models.TextField(help_text="The candidate's raw background/resume text.")
    # Runs the case through the government prompt rules, as production does
    # for a posting marked as a government job.
    is_government_job = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class EvalRun(models.Model):
    """One full comparison pass across a set of test cases and models."""

    created_at = models.DateTimeField(auto_now_add=True)
    notes = models.TextField(blank=True, default='')
    models_tested = models.JSONField(default=list, blank=True)
    dataset_snapshot = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return f'EvalRun #{self.pk} ({self.created_at:%Y-%m-%d %H:%M})'


class ModelOutput(models.Model):
    """One model's output for one test case within one eval run."""

    eval_run = models.ForeignKey(EvalRun, on_delete=models.CASCADE, related_name='outputs')
    test_case = models.ForeignKey(TestCase, on_delete=models.CASCADE, related_name='outputs')
    model_name = models.CharField(max_length=100)
    output_text = models.TextField(blank=True, default='')
    latency_seconds = models.FloatField(null=True, blank=True)
    prompt_tokens = models.IntegerField(default=0)
    completion_tokens = models.IntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=10, decimal_places=6, default=0)
    raw_response = models.JSONField(null=True, blank=True)
    # Runners never raise past run_eval — a failed call lands here instead of
    # in output_text, so one model's outage doesn't kill the rest of the run.
    error = models.TextField(blank=True, default='')
    judge_error = models.TextField(blank=True, default='')
    # Deterministic checks against the source (see services/checks.py): what
    # the prompt dropped and code had to restore, numbers kept, fidelity
    # issues. Empty for runs recorded before these existed.
    checks = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['eval_run', 'model_name'])]

    def __str__(self):
        return f'{self.model_name} / {self.test_case.name} (run #{self.eval_run_id})'

    @property
    def succeeded(self):
        return not self.error


class Score(models.Model):
    """The judge's evaluation of one ModelOutput."""

    model_output = models.OneToOneField(ModelOutput, on_delete=models.CASCADE, related_name='score')
    faithfulness = models.IntegerField(help_text='1-5. No invented facts/experience beyond source_material.')
    relevance_to_jd = models.IntegerField(help_text='1-5. Keyword/skill alignment without stuffing.')
    bullet_quality = models.IntegerField(help_text='1-5. Action verbs, quantified impact, conciseness.')
    formatting_adherence = models.IntegerField(help_text='1-5. Respects structure/gap-suppression rules.')
    # Faithfulness is the hard constraint — surfaced as its own flag so a
    # violation can't get buried in an otherwise-decent average score.
    has_faithfulness_violation = models.BooleanField(default=False)
    overall_notes = models.TextField(blank=True, default='', help_text="Judge's raw reasoning, for spot-checking.")
    judge_model = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Score for {self.model_output} (F{self.faithfulness}/R{self.relevance_to_jd}/B{self.bullet_quality}/{self.formatting_adherence})'

    @property
    def overall_score(self):
        return (self.faithfulness + self.relevance_to_jd + self.bullet_quality + self.formatting_adherence) / 4


class HumanReview(models.Model):
    """Append-only spot-check tied to the exact output and judge result."""
    model_output = models.ForeignKey(ModelOutput, on_delete=models.CASCADE, related_name='human_reviews')
    reviewer = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True)
    fingerprint = models.CharField(max_length=64)
    agrees_with_judge = models.BooleanField()
    notes = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-pk']
