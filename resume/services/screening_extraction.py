"""Conservative, local suggestions from explicit qualification sections.

Split only consecutive explicit Question N labels without shared instructions.
Other sections stay together so instructions and limits remain attached. Nothing
is saved here.
"""
import re

from django.core import signing
from django.core.exceptions import ValidationError

_SALT = 'resume.screening-extraction.v1'
_HEADINGS = {
    'essential qualifications': 'essential',
    'essential criteria': 'essential',
    'asset qualifications': 'asset',
    'asset criteria': 'asset',
}
_STOP_HEADINGS = {
    'language requirements', 'conditions of employment', 'operational requirements',
    'organizational needs', 'other information', 'how to apply', 'duties',
    'work environment', 'intent of the process', 'who can apply',
}
_LIMIT = re.compile(r'\b(?:maximum(?: of)?|max\.?|limit(?: of)?|up to)\s*:?\s*([\d,]+)\s+(words|characters)\b', re.I)

_QUESTION = re.compile(r'^[ \t]*Question[ \t]+(\d{1,3})(?:[ \t]*[:.)][ \t]*|[ \t]*(?=\r?$))', re.I | re.M)
_SHARED = re.compile(r'\b(?:all|each|every|both)\s+(?:of\s+the\s+)?(?:questions?|answers?|responses?)\b', re.I)


def _question_spans(excerpt):
    """Fail closed to one section when question boundaries are uncertain."""
    markers = list(_QUESTION.finditer(excerpt))
    if len(markers) < 2 or excerpt[:markers[0].start()].strip() or _SHARED.search(excerpt):
        return [(0, len(excerpt))]
    numbers = [int(marker.group(1)) for marker in markers]
    if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        return [(0, len(excerpt))]
    spans = [(marker.start(), markers[index + 1].start() if index + 1 < len(markers) else len(excerpt))
             for index, marker in enumerate(markers)]
    if any(not excerpt[marker.end():end].strip() for marker, (_, end) in zip(markers, spans)):
        return [(0, len(excerpt))]
    return spans


def extract_sections(content):
    """Return exact contiguous excerpts only under recognized explicit headings."""
    sections = []
    kind, start, offset = None, None, 0

    def append(end):
        if kind is None:
            return
        raw = content[start:end]
        excerpt = raw.strip()
        if not excerpt or len(excerpt) > 20000:
            return
        source_start = start + len(raw) - len(raw.lstrip())
        spans = _question_spans(excerpt)
        for begin, finish in spans:
            raw_question = excerpt[begin:finish]
            question = raw_question.strip()
            question_start = source_start + begin + len(raw_question) - len(raw_question.lstrip())
            matches = list(_LIMIT.finditer(question))
            # Multiple supplied limits may refer to different questions. Review manually.
            limit, unit = None, 'characters'
            if len(matches) == 1:
                value = int(matches[0].group(1).replace(',', ''))
                if 1 <= value <= 100000:
                    limit, unit = value, matches[0].group(2).lower()
            sections.append({'kind': kind, 'question': question, 'source_excerpt': question,
                             'source_start': question_start, 'source_end': question_start + len(question),
                             'limit': limit, 'limit_unit': unit,
                             'scope': 'question' if len(spans) > 1 else 'section'})

    for line in content.splitlines(keepends=True):
        heading = line.strip().strip('#* ').rstrip(':').strip().lower()
        is_heading = heading in _HEADINGS or heading in _STOP_HEADINGS
        # An unknown Markdown heading also ends the current section.
        if is_heading or re.match(r'^\s*#{1,6}\s', line):
            append(offset)
            kind = _HEADINGS.get(heading)
            start = offset + len(line)
        offset += len(line)
    append(len(content))
    return sections[:20]


def suggestions(owner, workspace):
    existing = list(workspace.criteria.values_list('source_start', 'source_end'))
    rows = []
    for row in extract_sections(workspace.source_snapshot['content']):
        if any(row['source_start'] < end and row['source_end'] > start for start, end in existing):
            continue
        token = signing.dumps({'owner': owner.pk, 'workspace': workspace.pk,
            'source': workspace.source_snapshot['content_sha256'],
            'start': row['source_start'], 'end': row['source_end']}, salt=_SALT)
        rows.append(dict(row, token=token))
    return rows


def review_suggestion(owner, workspace, token):
    try:
        selected = signing.loads(token, salt=_SALT, max_age=3600)
    except signing.BadSignature as exc:
        raise ValidationError('This suggestion expired or is invalid. Find suggestions again.') from exc
    if (selected.get('owner') != owner.pk or selected.get('workspace') != workspace.pk
            or selected.get('source') != workspace.source_snapshot['content_sha256']):
        raise ValidationError('This suggestion belongs to a different source or workspace. Find suggestions again.')
    for row in suggestions(owner, workspace):
        if row['source_start'] == selected.get('start') and row['source_end'] == selected.get('end'):
            return {key: row[key] for key in ('kind', 'question', 'source_excerpt', 'limit', 'limit_unit')}
    raise ValidationError('This suggestion is no longer available. It may already have been added.')
