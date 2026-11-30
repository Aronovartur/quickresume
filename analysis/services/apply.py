"""
Apply an accepted Suggestion to the MasterResume's text content.

MasterResume.content is freeform text, so edits are plain string surgery:
a REWRITE swaps the verbatim original line for the new one; an ADDITION is
inserted after the last bullet of the role section matched by role_hint
(or appended to the end when no section matches).
"""
import re

from ..models import Suggestion

_BULLET_RE = re.compile(r'^\s*([-*•])\s+')


class ApplyError(Exception):
    """The suggestion can't be located in the master resume."""


def _bullet_prefix(lines):
    for line in lines:
        m = _BULLET_RE.match(line)
        if m:
            return line[:m.end()]
    return '- '


def _apply_rewrite(content, suggestion):
    original = suggestion.original_text.strip()
    if not original:
        raise ApplyError('This rewrite has no original text to replace.')
    lines = content.split('\n')
    for i, line in enumerate(lines):
        body = _BULLET_RE.sub('', line, count=1).strip()
        if body == original or line.strip() == original:
            prefix = line[:len(line) - len(line.lstrip())]
            m = _BULLET_RE.match(line)
            if m:
                prefix = line[:m.end()]
            lines[i] = prefix + suggestion.suggested_bullet.strip()
            return '\n'.join(lines)
    if content.count(original) == 1:
        return content.replace(original, suggestion.suggested_bullet.strip())
    raise ApplyError(
        'The original bullet was not found in the master resume (it may have been edited since the analysis).'
    )


def _apply_addition(content, suggestion):
    lines = content.split('\n')
    bullet = suggestion.suggested_bullet.strip()
    hint = suggestion.role_hint.strip().lower()
    new_line = _bullet_prefix(lines) + bullet

    if hint:
        # Match on the whole hint, then on its parts ("Acme Corp | Analyst").
        needles = [hint] + [p.strip() for p in re.split(r'[|–—]', hint) if p.strip()]
        for needle in needles:
            for i, line in enumerate(lines):
                if _BULLET_RE.match(line) or needle not in line.lower():
                    continue
                last = None
                for j in range(i + 1, len(lines)):
                    if _BULLET_RE.match(lines[j]):
                        last = j
                    elif lines[j].strip() and (last is not None or lines[j].lstrip().startswith('#')):
                        break
                if last is None:
                    last = i
                lines.insert(last + 1, new_line)
                return '\n'.join(lines)

    return content.rstrip('\n') + '\n' + new_line + '\n'


def apply_suggestion(master_resume, suggestion):
    """Edit master_resume.content in place and save. Raises ApplyError."""
    if suggestion.suggestion_type == Suggestion.TYPE_REWRITE:
        new_content = _apply_rewrite(master_resume.content, suggestion)
    else:
        new_content = _apply_addition(master_resume.content, suggestion)
    master_resume.content = new_content
    master_resume.save(update_fields=['content', 'updated_at'])
