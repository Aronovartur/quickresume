"""
The tailored-resume JSON schema the primary model is asked to fill, and the
deterministic renderer that turns a filled instance back into the plain-text
markdown convention resume_render.py / pdf_generator.py / the ATS parser
already expect ('## SECTION', '### Company | Title', '@@ Location | Dates',
'%% Tool, Tool', '- **Mini Title:** text').

The model used to be asked to write that text convention directly, and did
so inconsistently — a missed marker, a dropped blank line, an occasional
"===ASSESSMENT===" that never showed up. Structured-output mode
(response_format in openrouter.py) makes the provider itself enforce this
schema, so the model only ever has to fill fields; the exact text format is
produced here, by code, every time. Nothing downstream had to change because
this module's whole job is to reproduce that same text convention.
"""
import json
import re


TAILORED_RESUME_JSON_SCHEMA = {
    "name": "tailored_resume",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "contact": {
                "type": "object",
                "description": (
                    "The candidate's contact block, exactly as it appears at the top of the "
                    "original resume. Never invent a field that isn't in the source."
                ),
                "properties": {
                    "name": {"type": "string", "description": "The candidate's full name."},
                    "email": {
                        "type": ["string", "null"],
                        "description": "Email address, or null if the original resume has none.",
                    },
                    "phone": {
                        "type": ["string", "null"],
                        "description": "Phone number, or null if the original resume has none.",
                    },
                    "location": {
                        "type": ["string", "null"],
                        "description": (
                            "City and province/state, e.g. 'Toronto, ON' or 'Austin, TX'. Null "
                            "if the original resume does not state one — never invent one."
                        ),
                    },
                    "links": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Professional links (LinkedIn, portfolio, GitHub, etc.) exactly as "
                            "written in the original. Empty array if there are none."
                        ),
                    },
                },
                "required": ["name", "email", "phone", "location", "links"],
                "additionalProperties": False,
            },
            "summary": {
                "type": "string",
                "description": "The Professional Summary paragraph, 3-4 sentences per the rules above.",
            },
            "sections": {
                "type": "array",
                "description": (
                    "Every other section of the resume, in display order: WORK EXPERIENCE, "
                    "then PROJECTS if the original has one, then EDUCATION, then SKILLS, then "
                    "CERTIFICATIONS if the original has real ones, then any government-only "
                    "sections triggered by the rules above."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {
                            "type": "string",
                            "description": (
                                "The section's heading, ALL CAPS, e.g. 'WORK EXPERIENCE', "
                                "'EDUCATION', 'SKILLS'. For a projects section, reuse the "
                                "original resume's own heading wording (e.g. 'AI PROJECTS')."
                            ),
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["experience", "projects", "plain"],
                            "description": (
                                "'experience' for the reverse-chronological work-history "
                                "section — each entry gets a company/title header, location, "
                                "dates, and tools. 'projects' for a personal/technical projects "
                                "section — each entry gets a name/descriptor header and a prose "
                                "paragraph only (no location, dates, or tools — the paragraph "
                                "already covers that). 'plain' for everything else (education, "
                                "skills, certifications, language proficiency, security "
                                "clearance) — each entry is one paragraph with no header."
                            ),
                        },
                        "entries": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "header": {
                                        "type": ["string", "null"],
                                        "description": (
                                            "'Company Name | Job Title' for an experience "
                                            "entry, or 'Project Name | descriptor' for a "
                                            "projects entry (descriptor is whatever followed "
                                            "the dash in the source — a URL or a phrase, "
                                            "verbatim). Null for a plain entry."
                                        ),
                                    },
                                    "location": {
                                        "type": ["string", "null"],
                                        "description": (
                                            "That role's location, if the source states one. "
                                            "Null otherwise — never invent one. Always null for "
                                            "'projects' and 'plain' entries."
                                        ),
                                    },
                                    "dates": {
                                        "type": ["string", "null"],
                                        "description": (
                                            "'Month YYYY - Month YYYY' (or '- Present'). Null "
                                            "for 'projects' and 'plain' entries."
                                        ),
                                    },
                                    "tools": {
                                        "type": ["array", "null"],
                                        "items": {"type": "string"},
                                        "description": (
                                            "That role's tools line, verbatim and complete — "
                                            "see ROLE TOOLS LINE below. Null if that role has "
                                            "no tools line in the source, and always null for "
                                            "'projects' and 'plain' entries."
                                        ),
                                    },
                                    "bullets": {
                                        "type": "array",
                                        "description": (
                                            "Work-experience bullets for this entry. Empty for "
                                            "'projects' and 'plain' entries, which use "
                                            "'paragraph' instead."
                                        ),
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "mini_title": {
                                                    "type": ["string", "null"],
                                                    "description": (
                                                        "The bold 1-3 word mini-title, but "
                                                        "only if the instructions ask for "
                                                        "mini-titles. When they say bullets "
                                                        "carry no label or mini-title, "
                                                        "always null."
                                                    ),
                                                },
                                                "text": {
                                                    "type": "string",
                                                    "description": (
                                                        "The bullet's sentence after the "
                                                        "mini-title, starting with an action "
                                                        "verb."
                                                    ),
                                                },
                                            },
                                            "required": ["mini_title", "text"],
                                            "additionalProperties": False,
                                        },
                                    },
                                    "paragraph": {
                                        "type": ["string", "null"],
                                        "description": (
                                            "The entry's prose paragraph — a project's "
                                            "description, an education line, a skills list, a "
                                            "certification line. Null for 'experience' entries, "
                                            "which use 'bullets' instead."
                                        ),
                                    },
                                },
                                "required": [
                                    "header", "location", "dates", "tools", "bullets",
                                    "paragraph",
                                ],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["heading", "kind", "entries"],
                    "additionalProperties": False,
                },
            },
            "assessment": {
                "type": "object",
                "description": "For the candidate's eyes only — never shown on the resume or PDF.",
                "properties": {
                    "fit_level": {"type": "string", "enum": ["Strong", "Moderate", "Weak"]},
                    "strongest_angle": {
                        "type": "string",
                        "description": "1-2 sentences on the candidate's best-matching angle for this role.",
                    },
                    "critical_gap": {
                        "type": "string",
                        "description": (
                            "1-2 sentences on the single biggest gap between the resume and "
                            "the JD (when the instructions tier the requirements, an unmet "
                            "must_have only), or 'None identified' if there isn't a real one."
                        ),
                    },
                    "unquantified_bullets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "One entry per WORK EXPERIENCE bullet whose claim would land "
                            "harder with a real number but has none available in the original "
                            "resume, or whose scope the master leaves ambiguous. Use the entry "
                            "format the instructions give; if they give none, '[Role] - "
                            "[Mini Title]: [what kind of number would help]'. Never invent the "
                            "number itself; flag it here instead. Empty if every bullet is "
                            "already quantified or none lend themselves to a metric."
                        ),
                    },
                },
                "required": [
                    "fit_level", "strongest_angle", "critical_gap", "unquantified_bullets",
                ],
                "additionalProperties": False,
            },
        },
        "required": ["contact", "summary", "sections", "assessment"],
        "additionalProperties": False,
    },
}

_FENCE_RE = re.compile(r'^```(?:json)?\s*|\s*```$', re.I)


def parse_tailored_resume(raw_content):
    """
    Parse the primary model's response as a TAILORED_RESUME_JSON_SCHEMA
    instance. Strips a stray code fence defensively — response_format with
    strict:true should never produce one, but providers vary in how tightly
    they enforce it. Raises ValueError with a clear message on anything that
    isn't valid JSON.
    """
    text = _FENCE_RE.sub('', (raw_content or '').strip()).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"Model response was not valid JSON: {e}") from e


def render_tailored_resume(data):
    """
    Deterministically render a parsed tailored-resume object (see
    TAILORED_RESUME_JSON_SCHEMA) into (content_text, assessment_text) using
    the exact plain-text convention resume_render.py / pdf_generator.py / the
    ATS parser already expect. Raises ValueError if a required field is
    missing or the wrong shape — the caller decides how to handle that.
    """
    try:
        return _render(data)
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"Model JSON did not match the expected resume schema: {e}") from e


def _render(data):
    contact = data['contact']
    lines = [contact['name'].strip()]

    contact_line = ' | '.join(
        value for value in (contact.get('email'), contact.get('phone')) if value
    )
    if contact_line:
        lines.append(contact_line)
    if contact.get('location'):
        lines.append(contact['location'].strip())
    links = [link.strip() for link in (contact.get('links') or []) if link]
    if links:
        lines.append(' | '.join(links))

    lines.append('')
    lines.append('## PROFESSIONAL SUMMARY')
    lines.append(data['summary'].strip())

    for section in data['sections']:
        lines.append('')
        lines.append(f"## {section['heading'].strip().upper()}")
        for index, entry in enumerate(section['entries']):
            if index:
                lines.append('')
            lines.extend(_render_entry(entry))

    content = '\n'.join(lines).strip() + '\n'

    assessment = data['assessment']
    unquantified = [line.strip() for line in (assessment.get('unquantified_bullets') or []) if line]
    assessment_lines = [
        f"FIT LEVEL: {assessment['fit_level']}",
        f"STRONGEST ANGLE: {assessment['strongest_angle'].strip()}",
        f"CRITICAL GAP: {assessment['critical_gap'].strip()}",
    ]
    if unquantified:
        assessment_lines.append('UNQUANTIFIED BULLETS:')
        assessment_lines.extend(unquantified)
    else:
        assessment_lines.append('UNQUANTIFIED BULLETS: None')

    return content, '\n'.join(assessment_lines).strip()


def _render_entry(entry):
    out = []
    header = entry.get('header')
    if header:
        out.append(f"### {header.strip()}")
        meta = [part.strip() for part in (entry.get('location'), entry.get('dates')) if part]
        if meta:
            out.append('@@ ' + ' | '.join(meta))
        tools = [tool.strip() for tool in (entry.get('tools') or []) if tool]
        if tools:
            out.append('%% ' + ', '.join(tools))

    for bullet in entry.get('bullets') or []:
        text = bullet['text'].strip()
        mini_title = bullet.get('mini_title')
        out.append(f"- **{mini_title.strip()}:** {text}" if mini_title else f"- {text}")

    paragraph = entry.get('paragraph')
    if paragraph:
        out.append(paragraph.strip())

    return out
