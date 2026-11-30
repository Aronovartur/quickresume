"""
Tool-calling chat loop for the advisor. Each turn:
  1. Collapses prior turns' tool-result JSON to a short placeholder (token trim).
  2. Saves the user's message.
  3. Calls the model with tools available, executing any tool_calls it requests
     and feeding results back, up to MAX_TOOL_ITERATIONS.
  4. Yields the final plain-text reply token by token once the model stops
     calling tools (or is forced to via tool_choice='none' if the iteration
     cap is hit).

run_turn is a generator so the view can stream progress to the browser as it
happens instead of blocking on the whole turn: {'type': 'status', 'text': ...}
while a tool call is in flight, {'type': 'token', 'text': ...} for each
fragment of the final answer, and a terminal {'type': 'result', 'reply': ...,
'new_recommendation_ids': [...]} once the turn is done.
"""
import json

from resume.models import AppSettings, APIUsage
from resume.services.openrouter import OpenRouterService
from resume.services.token_utils import token_estimate

from advisor.models import AdvisorMessage
from advisor.services.prompts import build_system_prompt
from advisor.services.tools import TOOL_SCHEMAS, dispatch_tool

MAX_TOOL_ITERATIONS = 6

TOOL_STATUS_TEXT = {
    'search_jobs': 'Searching jobs…',
    'get_job_details': 'Looking up job details…',
    'shortlist_job': 'Shortlisting job…',
    'list_my_applications': 'Checking your applications…',
    'get_resume_jd_context': 'Reading your resume and job description…',
}


def run_turn(session, user_text):
    AdvisorMessage.objects.create(
        session=session, role=AdvisorMessage.ROLE_USER, content=user_text,
        token_estimate=token_estimate(user_text),
    )
    # Every un-pruned tool message that exists at this point belongs to a
    # prior turn (this turn hasn't made any tool calls yet) — collapse them
    # all before this turn's own (potentially bulky) tool results join history.
    _prune_superseded_tool_results(session)

    service = OpenRouterService(session.owner)
    model_id = session.model_id or AppSettings.get(
        'advisor_model', '', user=session.owner,
    ) or AppSettings.get('default_model', '', user=session.owner)
    if not model_id:
        raise ValueError('No model configured. Set a default model in Settings first.')

    new_recommendation_ids = []

    for _ in range(MAX_TOOL_ITERATIONS):
        result = yield from _stream_call(service, session, model_id, TOOL_SCHEMAS)
        _log_usage(session.owner, model_id, result)

        if not result['tool_calls']:
            AdvisorMessage.objects.create(
                session=session, role=AdvisorMessage.ROLE_ASSISTANT, content=result['content'],
                token_estimate=token_estimate(result['content']),
            )
            yield {'type': 'result', 'reply': result['content'], 'new_recommendation_ids': new_recommendation_ids}
            return

        AdvisorMessage.objects.create(
            session=session, role=AdvisorMessage.ROLE_ASSISTANT, content=result['content'] or '',
            tool_calls=result['tool_calls'],
        )

        for call in result['tool_calls']:
            tool_result = dispatch_tool(call['name'], call['arguments'], session)
            if call['name'] == 'shortlist_job' and tool_result.get('status') == 'shortlisted':
                new_recommendation_ids.append(tool_result['job_id'])
            payload = json.dumps(tool_result)
            AdvisorMessage.objects.create(
                session=session, role=AdvisorMessage.ROLE_TOOL, tool_call_id=call['id'],
                tool_name=call['name'], content=payload, token_estimate=token_estimate(payload),
            )

    # Iteration cap hit — force a plain-text answer so the turn never hangs.
    final = yield from _stream_call(service, session, model_id, TOOL_SCHEMAS, tool_choice='none')
    _log_usage(session.owner, model_id, final)
    AdvisorMessage.objects.create(
        session=session, role=AdvisorMessage.ROLE_ASSISTANT, content=final['content'],
        token_estimate=token_estimate(final['content']),
    )
    yield {'type': 'result', 'reply': final['content'], 'new_recommendation_ids': new_recommendation_ids}


def _stream_call(service, session, model_id, tools, tool_choice='auto'):
    """Runs one streamed model call, re-yielding UI-facing 'status'/'token'
    events as they arrive, and returns the same {content, tool_calls, ...}
    shape ask_with_tools() gives synchronously — via generator `return`, so
    callers do `result = yield from _stream_call(...)`."""
    result = None
    for event in service.ask_with_tools_stream(_build_api_messages(session), model_id, tools=tools, tool_choice=tool_choice):
        if event['type'] == 'content':
            yield {'type': 'token', 'text': event['text']}
        elif event['type'] == 'tool_call':
            yield {'type': 'status', 'text': TOOL_STATUS_TEXT.get(event['name'], f"Running {event['name']}…")}
        elif event['type'] == 'result':
            result = event
    return result


def _log_usage(owner, model_id, result):
    APIUsage.objects.create(
        owner=owner,
        model=model_id, prompt_tokens=result['prompt_tokens'], completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'], purpose='advisor_chat',
    )


def _prune_superseded_tool_results(session):
    """Collapse every still-live role=tool message — called right after the new
    user message is saved and before this turn makes any tool calls of its own,
    so everything un-pruned at this point is from a prior, now-superseded turn."""
    stale = session.messages.filter(role=AdvisorMessage.ROLE_TOOL, is_pruned=False)
    for m in stale:
        m.is_pruned = True
        m.content = f'[pruned: superseded {m.tool_name or "tool"} result]'
        m.token_estimate = token_estimate(m.content)
        m.save(update_fields=['is_pruned', 'content', 'token_estimate'])


def _build_api_messages(session):
    messages = [{'role': 'system', 'content': build_system_prompt(session)}]
    for m in session.messages.order_by('created_at'):
        if m.role == AdvisorMessage.ROLE_USER:
            messages.append({'role': 'user', 'content': m.content})
        elif m.role == AdvisorMessage.ROLE_ASSISTANT:
            entry = {'role': 'assistant', 'content': m.content or None}
            if m.tool_calls:
                entry['tool_calls'] = [
                    {
                        'id': call['id'],
                        'type': 'function',
                        'function': {'name': call['name'], 'arguments': json.dumps(call['arguments'])},
                    }
                    for call in m.tool_calls
                ]
            messages.append(entry)
        elif m.role == AdvisorMessage.ROLE_TOOL:
            messages.append({'role': 'tool', 'tool_call_id': m.tool_call_id, 'content': m.content})
    return messages
