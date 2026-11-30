"""
Read a Markdown resume into a master resume's text, changing as little as
possible. Masters are written for the tailoring prompt, which expects the
author's own structure: heading levels, role lines exactly as written (case
included), "(optional role)" markers, "A [tag]" bullet priorities. So headings
keep their "#" markers and their case; only the noise is tidied: line endings,
alternate bullet characters, horizontal rules and runs of blank lines.
"""
import re

_BULLET = re.compile(r'^(\s*)[*+\u2022]\s+')
_RULE = re.compile(r'^\s*([-*_])(\s*\1){2,}\s*$')


def parse_markdown(file_obj) -> str:
    raw = file_obj.read()
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8-sig', errors='replace')

    lines = []
    for line in raw.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if _RULE.match(line):
            continue
        lines.append(_BULLET.sub(r'\1- ', line).rstrip())

    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()
