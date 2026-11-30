"""
Claude-Sonnet-as-judge scoring for model_gym candidate outputs.

The judge is shown the job description, the source material, and one
candidate's output text — never the model that produced it — so the score
can't be biased by which model's "voice" the judge recognizes.

This project has no existing structured-JSON-output (response_format/
json_schema) integration to reuse: every OpenRouter call in
resume/services/openrouter.py returns plain chat text, and the closest
precedent (surveillance/services/company_brave_lookup.py) gets JSON out of a
model by asking for it in the prompt and parsing the reply with a regex
fallback. This module follows that same established pattern rather than
introducing a new response-format mechanism model_gym alone depends on.
"""
import json
import os
import re

from resume.services.openrouter import OpenRouterService

from .runners import MODEL_CLAUDE_SONNET_5

JUDGE_MODEL = MODEL_CLAUDE_SONNET_5

_SYSTEM_PROMPT = (
    "You are a blind evaluator scoring one candidate resume-tailoring output "
    "against its source material and job description. You are not told which "
    "model produced the output, and must not try to guess or mention one — "
    "score only what is on the page.\n\n"
    "Score each of these 1-5 (5 is best):\n"
    "- faithfulness: does the output invent any fact, skill, tool, metric, "
    "title, or experience that is not supported by SOURCE MATERIAL? This is "
    "a hard constraint, not a style preference — any invented claim, however "
    "small, must bring this score to 2 or below and set faithfulness_violation "
    "to true. 5 means every claim traces back to the source.\n"
    "- relevance_to_jd: does the output emphasize skills/experience that "
    "match JOB DESCRIPTION, without keyword-stuffing or forcing an unrelated "
    "match?\n"
    "- bullet_quality: do bullets lead with action verbs, quantify impact "
    "where the source supports it, and stay concise?\n"
    "- formatting_adherence: does the output follow a clean, consistent "
    "resume structure (sections, role headers, bullets) without stray "
    "commentary, gap analysis, or broken formatting mixed into the resume "
    "text itself?\n\n"
    "Respond with ONLY a JSON object, no other text, no markdown fences, in "
    "exactly this shape:\n"
    '{"faithfulness": <1-5>, "relevance_to_jd": <1-5>, "bullet_quality": <1-5>, '
    '"formatting_adherence": <1-5>, "faithfulness_violation": <true|false>, '
    '"reasoning": "<your reasoning, including any specific invented claims found>"}'
)


class JudgeError(Exception):
    """Raised when the judge call fails or its reply isn't usable JSON."""


def _parse_json_object(text):
    text = text.strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        text = re.sub(r'\s*```$', '', text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def score_output(job_description, source_material, candidate_output, judge_model=JUDGE_MODEL):
    """
    Scores one candidate output. Returns a dict matching the Score model's
    fields (minus model_output/created_at):
    {faithfulness, relevance_to_jd, bullet_quality, formatting_adherence,
     has_faithfulness_violation, overall_notes, judge_model}

    Raises JudgeError on an API failure or an unparseable/out-of-range reply
    — callers should catch this per ModelOutput so one bad judge call
    doesn't stop the rest of the eval run's scoring.
    """
    # See runners._run_via_openrouter — same no-per-user-context, read-the-
    # env-var-directly reasoning.
    service = OpenRouterService(user=None, api_key=os.environ.get('OPENROUTER_API_KEY', ''))
    messages = [
        {'role': 'system', 'content': _SYSTEM_PROMPT},
        {
            'role': 'user',
            'content': (
                f"SOURCE MATERIAL:\n{source_material}\n\n"
                f"JOB DESCRIPTION:\n{job_description}\n\n"
                f"CANDIDATE OUTPUT:\n{candidate_output}"
            ),
        },
    ]

    try:
        result = service.ask(messages, judge_model, temperature=0.0, max_tokens=1000, timeout=60)
    except Exception as exc:
        raise JudgeError(f'Judge call failed: {exc}') from exc

    data = _parse_json_object(result['content'])
    if data is None:
        raise JudgeError(f'Judge did not return valid JSON: {result["content"][:300]!r}')

    fields = ('faithfulness', 'relevance_to_jd', 'bullet_quality', 'formatting_adherence')
    scores = {field: data.get(field) for field in fields}
    if any(type(value) is not int or not 1 <= value <= 5 for value in scores.values()):
        raise JudgeError('Judge scores must be integers from 1 to 5.')
    if type(data.get('faithfulness_violation')) is not bool:
        raise JudgeError('Judge faithfulness_violation must be a JSON boolean.')

    return {
        **scores,
        'has_faithfulness_violation': data['faithfulness_violation'] or scores['faithfulness'] <= 2,
        'overall_notes': str(data.get('reasoning', '')),
        'judge_model': judge_model,
    }
