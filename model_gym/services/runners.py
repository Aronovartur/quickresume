"""
Model-specific call wrappers for the eval harness.

These deliberately do NOT reimplement prompt construction, RAG/context
building, or resume-formatting rules — they call straight into
resume.services.openrouter.OpenRouterService.generate_tailored_resume, the
same pipeline the main app uses to generate a tailored resume, and only
swap which model_id gets sent to OpenRouter. That keeps every model under
test on identical prompts, so differences in output are attributable to the
model rather than to prompt drift between runners.

Every model in this project — including Claude — is called through
OpenRouter (see resume/services/openrouter.py); there is no direct
Anthropic SDK integration anywhere in this codebase, and no ANTHROPIC_API_KEY
setting to reuse. Routing Claude calls through OpenRouter here matches that
existing pattern rather than introducing a second API client and a second
key just for model_gym.

Each function returns (output_text, latency_seconds, prompt_tokens,
completion_tokens, raw_response) on success, or raises on failure — callers
(management/commands/run_eval.py) are responsible for catching per-call
errors so one model's outage doesn't kill the rest of the eval run.
"""
import os
import time

from resume.services.openrouter import OpenRouterService

# OpenRouter model-id constants. Add a new candidate by adding a constant
# here (and a pricing row in services/cost.py) — do not hardcode model
# strings inside the call functions below.
#
# NOTE: verify these exact slugs against OpenRouter's live model list
# (OpenRouterService().get_models(), or https://openrouter.ai/models) before
# a real eval run — OpenRouter's naming for very recently released models
# can lag or differ slightly from Anthropic's own model id.
MODEL_GPT_OSS_120B = 'openai/gpt-oss-120b'
MODEL_CLAUDE_HAIKU_4_5 = 'anthropic/claude-haiku-4.5'
MODEL_CLAUDE_SONNET_5 = 'anthropic/claude-sonnet-5'

DEFAULT_MODELS = [MODEL_GPT_OSS_120B, MODEL_CLAUDE_HAIKU_4_5, MODEL_CLAUDE_SONNET_5]


def _run_via_openrouter(job_description, source_material, model_id, keywords=None, is_government_job=False):
    # `keywords` (a parsed keyword-tier dict) and `is_government_job` are the
    # same arguments production passes, so a case can exercise the keyword
    # and government prompt rules too.
    #
    # No per-user context here — this harness is run offline by whoever
    # operates the server, never from a request — so it reads the shared
    # OPENROUTER_API_KEY env var itself rather than relying on any implicit
    # fallback inside OpenRouterService (there is none: every other caller
    # is billed to its own AppSettings-stored key or gets a clear error).
    service = OpenRouterService(user=None, api_key=os.environ.get('OPENROUTER_API_KEY', ''))

    start = time.perf_counter()
    result = service.generate_tailored_resume(
        master_resume_content=source_material,
        job_description_content=job_description,
        model_id=model_id,
        keywords=keywords,
        is_government_job=is_government_job,
    )
    latency_seconds = time.perf_counter() - start

    raw_response = {
        'assessment': result.get('assessment', ''),
        'system_prompt': result.get('system_prompt', ''),
        'service_reported_cost_usd': str(result.get('cost_usd', '')),
    }

    return (
        result['content'],
        latency_seconds,
        result['prompt_tokens'],
        result['completion_tokens'],
        raw_response,
    )


def run_gpt_oss(job_description, source_material, **options):
    """Runs the gpt-oss-120B candidate. Same return shape as run_claude."""
    return _run_via_openrouter(job_description, source_material, MODEL_GPT_OSS_120B, **options)


def run_claude(job_description, source_material, model_name, **options):
    """
    Runs a Claude candidate. `model_name` is the OpenRouter model id to call
    (e.g. MODEL_CLAUDE_HAIKU_4_5 or MODEL_CLAUDE_SONNET_5) — pass a new
    constant here to test another Claude model without touching this
    function's body.
    """
    return _run_via_openrouter(job_description, source_material, model_name, **options)
