"""
Round-trips the tailored-resume markdown convention through a plain structure
the form editor edits (header lines, sections, roles, bullets) and back.

It mirrors the line markers resume_render.py reads - '## SECTION',
'### Company | Title', '@@ Location | Dates', '%% Tools', '- bullet' - so a
resume saved from the editor renders, prints and ATS-parses exactly like one
the model wrote. Inline **bold** / *italic* stay as raw text in each field.
Parsing then serializing normalizes layout (a tools line always follows the
role's dates, one blank line between roles and sections) but never rewrites
content.
"""
import re

from .resume_render import _is_bullet, _tools_payload

_BULLET_PREFIX = re.compile(r'^[-•*]\s*')


def _bullet_text(line):
    return _BULLET_PREFIX.sub('', line.strip())


def parse_resume(content):
    """-> {'header': [str], 'sections': [{'title', 'entries': [...]}]}"""
    lines = (content or '').replace('\r\n', '\n').split('\n')
    first_section = next((i for i, l in enumerate(lines) if l.lstrip().startswith('## ')), len(lines))
    header = [l.strip() for l in lines[:first_section] if l.strip()]
    body = lines[first_section:]

    sections = []
    section = None
    i, n = 0, len(body)
    while i < n:
        stripped = body[i].strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith('## '):
            section = {'title': stripped[3:].strip(), 'entries': []}
            sections.append(section)
            i += 1
            continue
        if section is None:  # unreachable: body starts at the first '## '
            i += 1
            continue
        if stripped.startswith('### '):
            role = {'type': 'role', 'title': stripped[4:].strip(), 'meta': '', 'tools': '', 'items': []}
            i += 1
            if i < n and body[i].strip().startswith('@@ '):
                role['meta'] = body[i].strip()[3:].strip()
                i += 1
            while i < n:
                nxt = body[i].strip()
                if not nxt:
                    i += 1
                    break
                if nxt.startswith('### ') or nxt.startswith('## '):
                    break
                tools = _tools_payload(_bullet_text(nxt) if _is_bullet(nxt) else nxt)
                if tools:
                    role['tools'] = tools
                elif _is_bullet(nxt):
                    role['items'].append({'kind': 'bullet', 'text': _bullet_text(nxt)})
                else:
                    role['items'].append({'kind': 'p', 'text': nxt})
                i += 1
            section['entries'].append(role)
            continue
        tools = _tools_payload(stripped)
        if tools:
            section['entries'].append({'type': 'p', 'text': f'Tools used: {tools}'})
        elif _is_bullet(stripped):
            section['entries'].append({'type': 'bullet', 'text': _bullet_text(stripped)})
        else:
            section['entries'].append({'type': 'p', 'text': stripped})
        i += 1
    return {'header': header, 'sections': sections}


def _clean(value):
    """One logical line: a stray newline in a form field must not forge a marker."""
    return re.sub(r'\s*\n\s*', ' ', str(value or '')).strip()


def serialize_resume(structure):
    header = [_clean(l) for l in structure.get('header', [])]
    out = [l for l in header if l]
    for section in structure.get('sections', []):
        title = _clean(section.get('title'))
        if not title:
            continue
        out.append('')
        out.append(f'## {title}')
        previous = None
        for entry in section.get('entries', []):
            kind = entry.get('type')
            if kind == 'role':
                role_title = _clean(entry.get('title'))
                if not role_title:
                    continue
                out.append('')
                out.append(f'### {role_title}')
                if _clean(entry.get('meta')):
                    out.append(f'@@ {_clean(entry["meta"])}')
                if _clean(entry.get('tools')):
                    out.append(f'%% {_clean(entry["tools"])}')
                for item in entry.get('items', []):
                    text = _clean(item.get('text'))
                    if text:
                        out.append(f'- {text}' if item.get('kind') == 'bullet' else text)
            elif kind in ('bullet', 'p'):
                text = _clean(entry.get('text'))
                if not text:
                    continue
                # Loose bullets stay together; a paragraph is set off by blank lines.
                if kind == 'p' or previous != 'bullet':
                    out.append('')
                out.append(f'- {text}' if kind == 'bullet' else text)
            else:
                continue
            previous = 'bullet' if kind == 'bullet' else kind
    return '\n'.join(out).strip('\n') + '\n'
