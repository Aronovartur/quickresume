"""
Builds the prompt for, and parses the response from, the gap/alignment
analysis LLM call — the reverse of resume.services.openrouter's tailoring
prompt: this one proposes ADDITIONS and REWRITES a candidate could make to
their master resume, rather than trimming an existing one down to fit a JD.
"""
from resume.models import AppSettings
from resume.services.openrouter import OpenRouterService, OPENROUTER_UTILITY_TIMEOUT

from ..models import Suggestion

# CORE RULES 1-5 were copied from an earlier, longer version of
# resume.services.openrouter.SYSTEM_PROMPT (whose HONESTY section now states
# the same policy more briefly). Kept here as a literal string so this
# prompt's wording doesn't shift when the tailoring prompt is edited.
CORE_RULES = (
    "CORE RULES:\n"
    "1. NEVER invent experience, metrics, tools, certifications, or job titles that are not in "
    "the original resume.\n"
    "2. NEVER add a certification section unless the original resume contains actual "
    "certifications. Demonstrated expertise through work is NOT a certification.\n"
    "3. Every bullet must be defensible in a 30-second interview answer. If the candidate could "
    "not give a concrete, specific answer to 'tell me about your experience with X,' then X does "
    "not appear on the resume.\n"
    "4. Do not inflate scope. If the original says 'team of 5,' do not write 'team of up to 20.' "
    "If the original says 'small claims cases,' do not write 'court documents' as if the "
    "candidate worked inside a court.\n"
    "5. Adjacent experience is OK to frame as transferable, but must be labeled honestly.\n\n"
)

SUGGESTION_SYSTEM_PROMPT = (
    "You are a resume alignment analyst. You propose two kinds of changes a candidate could make "
    "to their master resume to read as a more seamless fit for a job description (JD): brand-new "
    "bullets (ADDITION) and reworded versions of bullets/summary lines the resume already has "
    "(REWRITE). You never silently rewrite the resume yourself — every change is a proposal the "
    "candidate reviews and accepts or rejects.\n\n"
    "INPUTS:\n"
    "You will receive [MASTER RESUME] and [JOB DESCRIPTION].\n\n"
    + CORE_RULES +
    "TYPE 1 — ADDITION (fills a gap):\n"
    "- The JD may want things the resume doesn't yet explicitly demonstrate. For each such gap, "
    "you have exactly two allowed moves — never a third:\n"
    "  (a) EXISTING_CONTENT: the resume already implies this truthfully somewhere, just not as "
    "its own bullet under the right role — e.g., a tool named only in a role's tools line but "
    "never given its own bullet, or an achievement mentioned in passing under one role that would "
    "land harder as a bullet under the most relevant role. Draft the new bullet using ONLY facts "
    "already present elsewhere in the resume.\n"
    "  (b) NEEDS_CONFIRMATION: the JD wants something the resume gives no basis for at all. Do "
    "NOT draft a bullet as if it were fact. Instead output a direct question to the candidate, "
    "e.g. 'Do you have experience with X? If so, describe it (what you did, scale, outcome) and a "
    "bullet can be drafted from your answer.'\n"
    "- Never fabricate a bullet for case (b). This is the single most important rule in this "
    "prompt: when in doubt about whether something is grounded, treat it as (b).\n\n"
    "TYPE 2 — REWRITE (aligns the narrative, no new facts):\n"
    "- Look for bullets or summary lines that already cover what the JD wants, but in language, "
    "framing, or emphasis that doesn't echo the JD — generic phrasing where the JD uses a specific "
    "term, a buried achievement the JD's priorities would put front and center, a verb or keyword "
    "mismatch (e.g. resume says 'oversaw', JD repeatedly says 'led'), or a bullet that leads with "
    "an activity when the JD cares about the outcome it produced.\n"
    "- A REWRITE only rephrases and re-emphasizes facts already stated in that exact line. It must "
    "describe the same scope, metrics, and outcome as the original — it may not add a number, "
    "tool, or claim that wasn't already there. If making it fit the JD would require adding a new "
    "fact, that's an ADDITION or NEEDS_CONFIRMATION case, not a REWRITE.\n"
    "- REWRITE suggestions are always GROUNDING: existing_content — a rewording never needs "
    "confirmation, since it introduces nothing new to confirm.\n"
    "- Quote the ORIGINAL line verbatim, exactly as it appears in the resume (so it can be matched "
    "and diffed against the source) — do not paraphrase or truncate it.\n\n"
    "SHARED RULES:\n"
    "- Every suggestion must cite which JD requirement it addresses in its rationale.\n"
    "- Use the same bullet format as a real resume: '**Mini Title:** Action-verb sentence "
    "describing the achievement and result.' (mini-title is a short noun phrase, sentence after "
    "the colon starts with an action verb, at most ~24 words). For NEEDS_CONFIRMATION items, put "
    "the question itself in place of the bullet — do not force question text into mini-title "
    "format.\n"
    "- Do not propose more than 8 suggestions total, combining both types. Prioritize the JD's "
    "most important/most frequently repeated requirements first.\n"
    "- If a suggestion applies to a specific role in the resume, name that role in ROLE_HINT "
    "exactly as it appears in the resume (e.g. 'Company | Job Title'). If it's a general/"
    "skills-section suggestion not tied to one role, leave ROLE_HINT blank.\n\n"
    "OUTPUT FORMAT (mandatory — output nothing else, no intro/outro commentary):\n"
    "For each suggestion, output a block in exactly this form, with each label on its own line:\n"
    "===SUGGESTION===\n"
    "TYPE: addition|rewrite\n"
    "ROLE_HINT: <role, or blank>\n"
    "GROUNDING: existing_content|needs_confirmation\n"
    "ORIGINAL: <for TYPE rewrite only, the exact existing line being reworded; blank for addition>\n"
    "BULLET: <the drafted/reworded bullet text, or the confirmation question if GROUNDING is "
    "needs_confirmation>\n"
    "RATIONALE: <1-2 sentences: what JD requirement this addresses, and why it is grounded or "
    "why it needs confirmation>\n"
    "Repeat the ===SUGGESTION=== block for each suggestion, one after another. If there is "
    "nothing worth suggesting, output no blocks at all."
)

_LABELS = {
    'TYPE': 'suggestion_type',
    'ROLE_HINT': 'role_hint',
    'GROUNDING': 'grounding',
    'ORIGINAL': 'original_text',
    'BULLET': 'suggested_bullet',
    'RATIONALE': 'rationale',
}


def build_messages(master_resume_content, job_description_content):
    return [
        {'role': 'system', 'content': SUGGESTION_SYSTEM_PROMPT},
        {
            'role': 'user',
            'content': (
                f"MASTER RESUME:\n{master_resume_content}\n\n"
                f"JOB DESCRIPTION:\n{job_description_content}"
            ),
        },
    ]


def parse_suggestions(raw_content):
    """
    Parse '===SUGGESTION==='-delimited blocks into a list of dicts:
    [{suggestion_type, role_hint, grounding, original_text, suggested_bullet,
      rationale}, ...]

    Tolerant of the model omitting a label, misordering lines within a
    block, or wrapping a field across multiple lines — falls back to '' for
    any missing field rather than raising, since a partially-malformed
    suggestion is still better surfaced than the whole run failing.
    """
    suggestions = []
    for block in raw_content.split('===SUGGESTION==='):
        block = block.strip()
        if not block:
            continue

        fields = {
            'suggestion_type': '', 'role_hint': '', 'grounding': '',
            'original_text': '', 'suggested_bullet': '', 'rationale': '',
        }
        current_key = None
        for line in block.splitlines():
            stripped = line.strip()
            matched_key = None
            for label, key in _LABELS.items():
                prefix = f'{label}:'
                if stripped.upper().startswith(prefix):
                    fields[key] = stripped.split(':', 1)[1].strip()
                    matched_key = key
                    break
            if matched_key:
                current_key = matched_key
            elif current_key and stripped:
                # Continuation line (model wrapped a field across lines).
                fields[current_key] = f"{fields[current_key]} {stripped}".strip()

        suggestion_type = fields['suggestion_type'].strip().lower()
        if suggestion_type not in (Suggestion.TYPE_ADDITION, Suggestion.TYPE_REWRITE):
            # Unlabeled or unrecognized — addition was the only type before
            # rewrites existed, so it's the backward-compatible default.
            suggestion_type = Suggestion.TYPE_ADDITION
        fields['suggestion_type'] = suggestion_type

        grounding = fields['grounding'].strip().lower()
        if grounding not in (Suggestion.GROUNDING_EXISTING, Suggestion.GROUNDING_NEEDS_CONFIRMATION):
            # Model didn't emit a recognized value. A rewrite never adds a
            # new fact, so there's nothing to confirm — default it to
            # grounded. An addition's unlabeled claim gets the skeptical
            # default instead of being silently trusted as fact.
            grounding = (
                Suggestion.GROUNDING_EXISTING if suggestion_type == Suggestion.TYPE_REWRITE
                else Suggestion.GROUNDING_NEEDS_CONFIRMATION
            )
        fields['grounding'] = grounding

        if fields['suggested_bullet']:
            suggestions.append(fields)
    return suggestions


def gap_analysis_enabled(user):
    """Off unless the user opted in from Settings: every gap analysis is a paid model call."""
    return AppSettings.get('gap_analysis_enabled', '', user=user) == '1'


def run_analysis(master_resume, job_description, model_id, user=None):
    """
    Calls the LLM synchronously and returns a dict:
    {status, model_id, raw_response, suggestions, error}

    Never raises for expected failure modes (missing API key, HTTP error,
    timeout, network error — the documented failure modes of
    OpenRouterService.ask) — callers persist an AnalysisRun either way.
    """
    if user is not None and not gap_analysis_enabled(user):
        return {
            'status': 'failed', 'model_id': model_id, 'raw_response': '',
            'suggestions': [], 'error': 'Gap analysis is turned off in Settings.',
        }
    service = OpenRouterService(user=user)
    messages = build_messages(master_resume.content, job_description.content)
    try:
        result = service.ask(messages, model_id, temperature=0.2, timeout=OPENROUTER_UTILITY_TIMEOUT)
    except (ValueError, RuntimeError) as e:
        return {
            'status': 'failed', 'model_id': model_id, 'raw_response': '',
            'suggestions': [], 'error': str(e),
        }

    raw = result['content']
    return {
        'status': 'completed', 'model_id': model_id, 'raw_response': raw,
        'suggestions': parse_suggestions(raw), 'error': '',
    }
