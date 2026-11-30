"""
Builds the prompt for, and parses the response from, the rejection
"post mortem" LLM call — a retrospective over one rejected application:
what to learn from it, what to do differently next time, and whether the
resume-tailoring prompt itself (see resume.services.openrouter.SYSTEM_PROMPT
/ resume.models.PromptTemplate) could be improved.

Complements analysis/services/suggestions.py, which looks at the master
resume's content gaps; this looks at the application as a whole — the JD,
the tailored resume actually sent (including the exact system prompt that
generated it), ATS/QA outcomes, and the user's own log entries.
"""
from django.utils import timezone

from resume.models import AppSettings
from resume.services.openrouter import OpenRouterService, OPENROUTER_UTILITY_TIMEOUT

POST_MORTEM_SYSTEM_PROMPT = (
    "You are a job-application post-mortem analyst. A candidate's application was rejected, and "
    "you write a short, honest retrospective so their NEXT applications go better.\n\n"
    "INPUTS:\n"
    "You will receive [JOB DESCRIPTION], [APPLICATION TIMELINE] (which stage the application "
    "reached before rejection, and how long it took), and — when they exist — [TAILORED RESUME] "
    "(the recorded submitted resume, or when no submission is recorded, the latest generated resume, which is assumed to be the one sent), [TAILORING SYSTEM PROMPT] (the exact prompt that generated that "
    "resume), [ATS/QA RESULTS], and [CANDIDATE LOG] (the candidate's own notes on the process).\n\n"
    "RULES:\n"
    "- When [SUBMISSION] says no submission is recorded, treat the latest generated [TAILORED RESUME] as the resume "
    "that was sent and evaluate it normally; you may note once, briefly, that this is an assumption. "
    "Do not infer unrecorded stages or a cause of rejection from a stage alone.\n"
    "- Be concrete and honest, not consoling. No filler like 'keep your head up'. Rejections are "
    "often not the candidate's fault — say so when the evidence points that way (e.g. rejected at "
    "the applied stage with a strong resume match usually means volume/competition/internal "
    "candidates, not a resume problem), and do NOT invent flaws just to have something to say.\n"
    "- Ground every claim in the inputs. Never speculate about things the inputs cannot show "
    "(you cannot see the interviewer, other candidates, or the company's internals). If the "
    "evidence is thin, say the honest lesson is about process (e.g. follow-up cadence, stage "
    "reached) rather than content.\n"
    "- Weigh how far the application got: rejected before any human contact points at "
    "resume/ATS/targeting; rejected after a phone screen or interview points at preparation or "
    "fit, and the resume did its job.\n"
    "- ACTIONS must be things the candidate can actually do on FUTURE applications (targeting, "
    "resume content, follow-up habits, preparation), each starting with a verb.\n"
    "- PROMPT_SUGGESTIONS is ONLY for changes to the [TAILORING SYSTEM PROMPT]: concrete wording "
    "or rule changes, each with the evidence from THIS application that motivates it. If the "
    "prompt was not provided, or nothing in this rejection implicates it, leave the section "
    "empty — an empty section is a perfectly good answer.\n"
    "- At most 4 lessons, 4 actions, and 3 prompt suggestions. Fewer, well-grounded items beat "
    "padded lists.\n\n"
    "OUTPUT FORMAT (mandatory — output nothing else, no intro/outro commentary):\n"
    "===SUMMARY===\n"
    "<2-3 sentences: the most likely story of this rejection, given the evidence>\n"
    "===LESSONS===\n"
    "- <one lesson per line, each starting with '- '>\n"
    "===ACTIONS===\n"
    "- <one concrete step for future applications per line, each starting with '- '>\n"
    "===PROMPT_SUGGESTIONS===\n"
    "- <one suggested tailoring-prompt change per line, each starting with '- ', or leave this "
    "section empty>"
)

_SECTION_LABELS = {
    'SUMMARY': 'summary',
    'LESSONS': 'lessons_learned',
    'ACTIONS': 'action_items',
    'PROMPT_SUGGESTIONS': 'prompt_suggestions',
}


def _application_timeline(application):
    lines = [
        f'Application created: {application.created_at:%Y-%m-%d}',
        f'Current stage: {application.get_stage_display()}'
        f' (since {application.stage_changed_at:%Y-%m-%d})',
    ]
    days_open = (timezone.now() - application.created_at).days
    lines.append(f'Days from creation to now: {days_open}')
    lines.append('Only recorded events below are known; do not infer missing stages or rejection reasons.')
    for event in application.events.order_by('created_at', 'pk'):
        if event.source == 'baseline':
            lines.append(f'{event.created_at:%Y-%m-%d}: history baseline at {event.get_to_stage_display()}; earlier history unknown')
        else:
            lines.append(f'{event.created_at:%Y-%m-%d}: {event.get_from_stage_display()} -> {event.get_to_stage_display()} ({event.get_source_display()})')
    return '\n'.join(lines)


def build_messages(application):
    """
    Assemble the user message from whatever this application actually has.
    Optional sections (tailored resume, its system prompt, ATS/QA results,
    log entries) are simply omitted when absent — the system prompt tells
    the model they may be missing.
    """
    jd = application.job_description
    parts = [
        f'[JOB DESCRIPTION]\nTitle: {jd}\n{jd.content}',
        f'[APPLICATION TIMELINE]\n{_application_timeline(application)}',
    ]

    submission = application.submissions.first()
    resume = None if submission else application.tailored_resumes.order_by('-created_at').first()
    if submission:
        snapshot = submission.snapshot
        jd_snapshot = snapshot.get('job_description', {})
        parts[0] = f"[JOB DESCRIPTION]\nTitle: {jd_snapshot.get('title', '')}\n{jd_snapshot.get('content', '')}"
        parts.append(f'[SUBMISSION]\nConfirmed submission on {submission.submitted_on} to {submission.destination}.')
        if snapshot.get('resume'):
            parts.append('[TAILORED RESUME]\n' + snapshot['resume']['content'])
            if snapshot['resume'].get('system_prompt'):
                parts.append('[TAILORING SYSTEM PROMPT]\n' + snapshot['resume']['system_prompt'])
        else:
            parts.append('Submitted resume version not recorded. Do not substitute the latest draft.')
    else:
        parts.append('[SUBMISSION]\nNo submission is recorded. The resume below is the latest generated resume for this application; treat it as the resume that was sent.')
    if resume is not None:
        parts.append(f'[TAILORED RESUME]\n{resume.content}')
        if resume.system_prompt:
            parts.append(f'[TAILORING SYSTEM PROMPT]\n{resume.system_prompt}')
        ats_qa_lines = []
        if resume.ats_score is not None:
            ats_qa_lines.append(f'ATS score: {resume.ats_score}/100')
        if resume.qa_status:
            ats_qa_lines.append(f'QA check: {resume.get_qa_status_display()}')
            if resume.qa_notes:
                ats_qa_lines.append(f'QA notes: {resume.qa_notes}')
        if resume.assessment:
            ats_qa_lines.append(f'Model fit assessment at generation time: {resume.assessment}')
        if ats_qa_lines:
            parts.append('[ATS/QA RESULTS]\n' + '\n'.join(ats_qa_lines))

    log_entries = list(application.log_entries.order_by('created_at'))
    if log_entries:
        log_text = '\n'.join(
            f'{entry.created_at:%Y-%m-%d}: {entry.content}' for entry in log_entries
        )
        parts.append(f'[CANDIDATE LOG]\n{log_text}')

    return [
        {'role': 'system', 'content': POST_MORTEM_SYSTEM_PROMPT},
        {'role': 'user', 'content': '\n\n'.join(parts)},
    ]


def parse_post_mortem(raw_content):
    """
    Parse '===SECTION==='-labelled output into
    {summary, lessons_learned, action_items, prompt_suggestions}.

    Tolerant of missing sections (fall back to '') and of the model
    reordering them. Text before the first recognized label is ignored;
    an unrecognized ===LABEL=== ends the previous section rather than
    bleeding into it.
    """
    fields = {key: '' for key in _SECTION_LABELS.values()}
    current_key = None
    buffers = {}
    for line in raw_content.splitlines():
        stripped = line.strip()
        if stripped.startswith('===') and stripped.endswith('===') and len(stripped) > 6:
            label = stripped.strip('=').strip().upper()
            current_key = _SECTION_LABELS.get(label)
            if current_key is not None:
                buffers.setdefault(current_key, [])
            continue
        if current_key is not None:
            buffers[current_key].append(line)
    for key, lines in buffers.items():
        fields[key] = '\n'.join(lines).strip()
    return fields


def postmortem_enabled(user):
    """Off unless the user opted in from Settings: every post mortem is a paid model call."""
    return AppSettings.get('postmortem_enabled', '', user=user) == '1'


def run_post_mortem(application, model_id, user=None):
    """
    Calls the LLM synchronously and returns a dict:
    {status, model_id, raw_response, sections, error} where sections is the
    parse_post_mortem dict.

    Never raises for expected failure modes (missing API key, HTTP error,
    timeout, network error — the documented failure modes of
    OpenRouterService.ask) — callers persist the PostMortem either way.
    """
    if user is not None and not postmortem_enabled(user):
        return {
            'status': 'failed', 'model_id': model_id, 'raw_response': '',
            'sections': parse_post_mortem(''), 'error': 'Post mortems are turned off in Settings.',
        }
    service = OpenRouterService(user=user)
    messages = build_messages(application)
    try:
        result = service.ask(messages, model_id, temperature=0.2, timeout=OPENROUTER_UTILITY_TIMEOUT)
    except (ValueError, RuntimeError) as e:
        return {
            'status': 'failed', 'model_id': model_id, 'raw_response': '',
            'sections': parse_post_mortem(''), 'error': str(e),
        }

    raw = result['content']
    return {
        'status': 'completed', 'model_id': model_id, 'raw_response': raw,
        'sections': parse_post_mortem(raw), 'error': '',
    }
