"""
Renders tailored-resume content (the custom markdown produced by the LLM
prompt in resume/services/openrouter.py) into readable HTML for on-screen
display. Pure string/regex parsing - no LLM call involved.

Recognized line markers (see SYSTEM_PROMPT in openrouter.py):
  ## SECTION NAME              -> section header
  ### Company Name | Job Title -> role header
  @@ Location | Dates          -> role meta line (must follow a role header)
  %% Tool, Tool, Tool          -> role tools line ('Tools used:' label supplied here;
                                  a bare '*Tools used: ...*' line reads the same)
  - bullet text                -> bullet (supports leading **Mini Title:**)
  (anything else)              -> plain paragraph
Inline **bold** and *italic* are also converted.
"""
import datetime
import re
from html import escape


def _inline(text):
    """Escape HTML then convert **bold** and *italic* to tags."""
    safe = escape(text.strip())
    safe = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', safe)
    safe = re.sub(r'\*(.+?)\*', r'<em>\1</em>', safe)
    return safe


def _is_bullet(line):
    stripped = line.strip()
    return stripped.startswith('- ') or stripped.startswith('• ') or stripped.startswith('* ')


_TOOLS_WORDS = r'tools\s*(?:used|&\s*technologies|and\s*technologies)?|tech(?:nologies)?|stack|environment'

# The prompt asks for the payload only ('%% Python, Django') and lets this
# renderer supply the label, so the label's wording lives in one place. Models
# write the label in anyway often enough that it has to be stripped here, or
# the line renders as "Tools used: Tools used: Python, Django".
_TOOLS_LABEL_RE = re.compile(rf'^(?:{_TOOLS_WORDS})\s*:\s*', re.I)

# A tools line written without the '%%' marker, i.e. copied through in the
# master resume's own '*Tools used: ...*' style. Recognized so the line still
# renders as the role's tools line rather than as a stray italic paragraph -
# whatever prompt produced the resume, including an older or custom one.
_UNMARKED_TOOLS_RE = re.compile(rf'^[*_\s]*(?:{_TOOLS_WORDS})\s*:', re.I)


def _tools_payload(line):
    """
    Return the tool list from a role tools line, or None if it isn't one.

    Accepts the '%%' marker the prompt asks for and a bare
    '*Tools used: ...*' line alike, stripping the source's markdown emphasis
    and its own label either way. The master resume writes these in italics
    and sometimes omits the closing marker, so emphasis is stripped from each
    end independently rather than as a matched pair.
    """
    stripped = line.strip()
    if stripped.startswith('%%'):
        body = stripped[2:]
    elif _UNMARKED_TOOLS_RE.match(stripped):
        body = stripped
    else:
        return None
    body = body.strip().strip('*_').strip()
    payload = _TOOLS_LABEL_RE.sub('', body).strip().strip('*_').strip()
    return payload or None


def _tools_html(line):
    """Render a role tools line, or return None if `line` isn't one."""
    payload = _tools_payload(line)
    if payload is None:
        return None
    return (
        f'<div class="rr-role-tools">'
        f'<span class="rr-tools-label">Tools used:</span> {_inline(payload)}'
        f'</div>'
    )


def _role_title_html(text, rich):
    """'Company | Title'; rich mode wraps the halves so templates can style them apart."""
    if not rich or ' | ' not in text:
        return _inline(text)
    company, _, title = text.partition(' | ')
    return (f'<span class="rr-co">{_inline(company)}</span><span class="rr-sep"> | </span>'
            f'<span class="rr-ti">{_inline(title)}</span>')


def _role_meta_html(text, rich):
    """'Location | Dates'; rich mode splits them so templates can right-align the dates."""
    if not rich:
        return _inline(text)
    location, sep, dates = text.rpartition('|')
    if not sep:
        return f'<span class="rr-dates">{_inline(text)}</span>'
    return (f'<span class="rr-loc">{_inline(location)}</span><span class="rr-sep"> | </span> '
            f'<span class="rr-dates">{_inline(dates)}</span>')


def render_resume_html(content, *, rich=False):
    """Convert resume markdown text into a readable HTML string (safe to mark_safe).

    `rich` adds inner spans to role lines for the selectable templates; the
    text and its order are unchanged, so the default output stays as it was.
    """
    if not content:
        return ''

    lines = content.split('\n')

    first_section = next(
        (i for i, l in enumerate(lines) if l.lstrip().startswith('## ')),
        len(lines)
    )
    header_lines = [l for l in lines[:first_section] if l.strip()]
    body_lines = lines[first_section:]

    out = ['<div class="resume-render">']

    if header_lines:
        out.append(f'<div class="rr-name">{_inline(header_lines[0])}</div>')
        for line in header_lines[1:]:
            out.append(f'<div class="rr-contact">{_inline(line)}</div>')
        out.append('<hr class="rr-hr">')

    i = 0
    n = len(body_lines)
    section_open = False

    while i < n:
        stripped = body_lines[i].strip()

        if not stripped:
            i += 1
            continue

        if stripped.startswith('## '):
            if section_open:
                out.append('</div>')
            out.append(f'<div class="rr-section">')
            out.append(f'<h2 class="rr-h2">{_inline(stripped[3:])}</h2>')
            section_open = True
            i += 1
            continue

        if stripped.startswith('### '):
            out.append('<div class="rr-role">')
            out.append(f'<div class="rr-role-title">{_role_title_html(stripped[4:], rich)}</div>')
            i += 1

            if i < n and body_lines[i].strip().startswith('@@ '):
                out.append(f'<div class="rr-role-meta">{_role_meta_html(body_lines[i].strip()[3:], rich)}</div>')
                i += 1

            if i < n:
                tools = _tools_html(body_lines[i])
                if tools:
                    out.append(tools)
                    i += 1

            bullets = []
            while i < n:
                nxt = body_lines[i].strip()
                if not nxt:
                    i += 1
                    break
                if nxt.startswith('### ') or nxt.startswith('## '):
                    break

                # A tools line can arrive marked ('%% ...'), bare
                # ('*Tools used: ...*'), or bulleted, and can sit above or
                # below the bullets. All of those render as the role's tools
                # line - never as a bullet, and never as a paragraph that
                # would print a raw '%%' onto the resume.
                tools = _tools_html(re.sub(r'^[-•*]\s*', '', nxt) if _is_bullet(nxt) else nxt)
                if tools:
                    if bullets:
                        out.append('<ul class="rr-bullets">')
                        out.extend(f'<li>{_inline(b)}</li>' for b in bullets)
                        out.append('</ul>')
                        bullets = []
                    out.append(tools)
                    i += 1
                    continue

                if _is_bullet(nxt):
                    bullets.append(re.sub(r'^[-•*]\s*', '', nxt))
                else:
                    if bullets:
                        out.append('<ul class="rr-bullets">')
                        out.extend(f'<li>{_inline(b)}</li>' for b in bullets)
                        out.append('</ul>')
                        bullets = []
                    out.append(f'<p class="rr-p">{_inline(nxt)}</p>')
                i += 1

            if bullets:
                out.append('<ul class="rr-bullets">')
                out.extend(f'<li>{_inline(b)}</li>' for b in bullets)
                out.append('</ul>')

            out.append('</div>')  # .rr-role
            continue

        stray_tools = _tools_html(stripped)
        if stray_tools:
            out.append(stray_tools)
            i += 1
            continue

        if _is_bullet(stripped):
            bullets = [re.sub(r'^[-•*]\s*', '', stripped)]
            i += 1
            while i < n and _is_bullet(body_lines[i].strip()):
                bullets.append(re.sub(r'^[-•*]\s*', '', body_lines[i].strip()))
                i += 1
            out.append('<ul class="rr-bullets">')
            out.extend(f'<li>{_inline(b)}</li>' for b in bullets)
            out.append('</ul>')
            continue

        out.append(f'<p class="rr-p">{_inline(stripped)}</p>')
        i += 1

    if section_open:
        out.append('</div>')  # last .rr-section

    out.append('</div>')  # .resume-render
    return '\n'.join(out)


_CLOSING_RE = re.compile(
    r'^(sincerely|best regards|regards|yours|warm regards|respectfully)', re.I
)


def render_cover_letter_html(content, job_title='', company='', *, include_header=True):
    """Convert plain-paragraph cover letter text into HTML for the PDF template."""
    out = ['<div class="cover-letter-render">']

    if include_header:
        today = datetime.date.today().strftime('%B %d, %Y')
        out.append(f'<div class="cl-date">{escape(today)}</div>')

        out.append('<div class="cl-recipient">Hiring Manager</div>')
        if company:
            out.append(f'<div class="cl-recipient">{escape(company)}</div>')

        if job_title or company:
            subject = 'RE: '
            if job_title:
                subject += job_title
            if company and job_title:
                subject += f' — {company}'
            elif company:
                subject += company
            out.append(f'<div class="cl-subject">{escape(subject)}</div>')

    raw_paragraphs = re.split(r'\n\s*\n', content.strip())
    for para in raw_paragraphs:
        para = para.strip()
        if not para:
            continue
        safe = '<br>'.join(_inline(line) for line in para.split('\n'))
        if _CLOSING_RE.match(para):
            out.append(f'<div class="cl-closing">{safe}</div>')
        elif re.match(r'^dear ', para, re.I):
            out.append(f'<div class="cl-salutation">{safe}</div>')
        else:
            out.append(f'<p class="cl-p">{safe}</p>')

    out.append('</div>')  # .cover-letter-render
    return '\n'.join(out)
