"""
Explicit, reviewed, one-way import of a MasterResume into the fact base.

1. start_import(): reads the master (never writes it) and proposes canonical
   text in the renderer's convention ('## SECTION', '### Company | Title',
   '@@ Location | Dates', '%% tools', '- bullet'). Masters are free-form
   markdown, so the proposal is a best effort the user corrects.
2. preview(): parses the (edited) proposal into what would be created.
3. apply_import(): creates the jobs, accomplishments and items.

The first import seeds the fact base. A later import merges: a bullet that
matches an existing accomplishment (same numbers, similar wording) becomes that
accomplishment's imported variant for the master's family; anything else is
added as a new accomplishment. Only work experience is merged; other sections
come from the seeding import.
"""
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from factbase.models import (
    MASTER_ROLE_TO_FAMILY, Accomplishment, AccomplishmentVariant, FactBaseImport, FactItem, FactJob,
)
from resume.services.resume_render import _is_bullet, _tools_payload
from resume.services.resume_structure import parse_resume
from resume.services.text_normalize import normalize_punctuation

from .facts import bare_numbers, extract_metric, extract_scope, normalize_key, similarity
from .tags import tag_text
from .variants import save_variant

MERGE_SIMILARITY = 0.45

_SECTION_KINDS = [
    ('experience', ('experience', 'employment', 'work history', 'career history', 'professional background',
                    'career')),
    ('summary', ('summary', 'profile', 'about', 'objective')),
    ('skills', ('skill', 'competenc', 'technolog', 'tools', 'expertise', 'tech stack')),
    ('education', ('education', 'academic', 'training')),
    ('certification', ('certification', 'certificate', 'license', 'licence', 'credential')),
    ('project', ('project', 'portfolio')),
]
_KNOWN_SECTION_RE = re.compile(
    r'^(?:(?:work|professional|relevant|employment|career)\s+)?(?:experience|employment(?: history)?|work history|'
    r'career history|summary|professional summary|profile|about(?: me)?|objective|skills|technical skills|'
    r'core competencies|competencies|key skills|technologies|tools|education|certifications?|certificates|'
    r'licenses?(?: (?:&|and) certifications)?|projects|side projects|personal projects|portfolio|volunteer(?:ing)?|'
    r'awards|publications|languages|interests)$', re.I,
)
_YEAR_RE = re.compile(r'\b(?:19|20)\d{2}\b')
_DATE_RANGE_RE = re.compile(
    r'(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+|\d{1,2}/)?(?:19|20)\d{2}\s*'
    r'(?:-|–|—|to|until)\s*(?:(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+|\d{1,2}/)?'
    r'(?:19|20)\d{2}|present|current|now|today)',
    re.I,
)


def section_kind(title):
    lowered = (title or '').lower()
    for kind, needles in _SECTION_KINDS:
        if any(n in lowered for n in needles):
            return kind
    return 'other'


def _strip_markup(text):
    return re.sub(r'\*\*|__|(?<!\w)[*_]|[*_](?!\w)', '', text or '').strip()


def _section_title(line):
    s = line.strip()
    m = re.match(r'^#{1,2}\s+(.+)$', s)
    if m:
        return _strip_markup(m.group(1)).rstrip(':').strip()
    if _is_bullet(s) or not s:
        return None
    plain = _strip_markup(s).rstrip(':').strip()
    if _KNOWN_SECTION_RE.match(plain):
        return plain.title() if plain.isupper() else plain
    words = plain.split()
    if plain.isupper() and 1 <= len(words) <= 4 and re.fullmatch(r"[A-Z &/'-]+", plain) and not _YEAR_RE.search(plain):
        return plain.title()
    return None


def _is_date_line(text):
    plain = _strip_markup(text)
    return bool(_YEAR_RE.search(plain)) and len(plain.split()) <= 12 and not _is_bullet(text)


def _split_dates(text):
    """'Acme | CSM | Jan 2020 - Present' -> ('Acme | CSM', 'Jan 2020 - Present')."""
    m = _DATE_RANGE_RE.search(text)
    if not m:
        return text, ''
    head = (text[:m.start()] + text[m.end():]).strip(' |,–—-\t')
    return head, m.group(0).strip()


def _role_heading(text):
    text = normalize_punctuation(_strip_markup(text)).strip()
    if '|' not in text:
        for sep in (' — ', ' – ', ' - ', ' at ', ' @ ', ', '):
            if sep in text:
                left, right = text.split(sep, 1)
                text = f'{left.strip()} | {right.strip()}'
                break
    return re.sub(r'\s*\|\s*', ' | ', text).strip(' |')


def normalize_master(master_text):
    """Best-effort canonical text from a free-form markdown master. Never raises."""
    lines = normalize_punctuation(master_text or '').replace('\r\n', '\n').split('\n')
    out = []
    kind = None
    role = None  # {'has_meta': bool, 'has_items': bool, 'index': int}

    def next_nonblank(i):
        for j in range(i + 1, len(lines)):
            if lines[j].strip():
                return lines[j].strip()
        return ''

    for i, raw in enumerate(lines):
        s = raw.strip()
        if re.fullmatch(r'[-*_=]{3,}', s):
            continue
        title = _section_title(s) if s else None
        if title and kind is None and not out and s.startswith('#') and not _KNOWN_SECTION_RE.match(title):
            title = None  # '# Jane Doe' at the top is the name, not a section
        if title:
            kind = section_kind(title)
            role = None
            out.extend(['', f'## {title}'])
            continue
        if kind is None:  # header block
            if s:
                out.append(_strip_markup(re.sub(r'^#+\s*', '', s)))
            continue
        if not s:
            if kind != 'experience':
                out.append('')
                role = None
            continue
        if s.startswith('@@ ') and role and not role['has_meta']:
            out.insert(role['index'] + 1, s)  # already canonical
            role['has_meta'] = True
            continue
        tools = _tools_payload(s[2:] if _is_bullet(s) else s)
        if tools:
            out.append(f'%% {tools}')
            if role:
                role['has_items'] = True
            continue
        if _is_bullet(s):
            out.append(f'- {s[2:].strip()}')
            if role:
                role['has_items'] = True
            continue
        hashed = re.match(r'^#{3,}\s+(.+)$', s)
        bold_line = bool(re.fullmatch(r'(\*\*|__).+?(\*\*|__)(\s*[|,–—-].*)?', s))
        nxt = next_nonblank(i)
        looks_like_header = hashed or bold_line or (
            kind == 'experience' and len(s) < 150
            and (_is_bullet(nxt) or _is_date_line(nxt) or _tools_payload(nxt) is not None))
        if role and not role['has_items'] and not hashed and kind == 'experience':
            # Lines between a role header and its first bullet: dates, the title, or a description.
            plain = _strip_markup(s)
            head, dates = _split_dates(plain)
            if dates and not role['has_meta']:
                out.insert(role['index'] + 1, f'@@ {re.sub(r"\s*[|,]?\s*$", "", plain)}')
                role['has_meta'] = True
                continue
            if _is_date_line(s) and not role['has_meta']:
                out.insert(role['index'] + 1, f'@@ {plain}')
                role['has_meta'] = True
                continue
            if plain.endswith('.') or len(plain.split()) > 10:
                out.append(s)
                role['has_items'] = True
                continue
            out[role['index']] += f' | {_role_heading(plain)}'
            continue
        if looks_like_header:
            text = hashed.group(1) if hashed else s
            head, dates = _split_dates(_strip_markup(text))
            if kind == 'experience':
                out.append('')
            out.append(f'### {_role_heading(head) if kind == "experience" else _strip_markup(head)}')
            role = {'has_meta': False, 'has_items': False, 'index': len(out) - 1}
            if dates:
                out.append(f'@@ {dates}')
                role['has_meta'] = True
            continue
        if role and _is_date_line(s) and not role['has_meta'] and not role['has_items']:
            out.insert(role['index'] + 1, f'@@ {_strip_markup(s)}')
            role['has_meta'] = True
            continue
        out.append(s)
        if role:
            role['has_items'] = True
    text = '\n'.join(out)
    text = re.sub(r'\n{3,}', '\n\n', text).strip()
    return text + '\n'


def _job_fields(heading):
    company, _, title = heading.partition('|')
    return company.strip(), title.strip()


def preview(proposal):
    """What applying `proposal` would create: {'header', 'jobs', 'items', 'warnings'}."""
    structure = parse_resume(proposal)
    jobs, items, warnings = [], [], []
    for section in structure['sections']:
        kind = section_kind(section['title'])
        for entry in section['entries']:
            if kind == 'experience':
                if entry['type'] != 'role':
                    warnings.append(f'"{entry["text"][:70]}" in {section["title"]} is not under a role '
                                    "header ('### Company | Title') and will be skipped.")
                    continue
                accomplishments = [
                    {'text': item['text'], 'metric': extract_metric(item['text']), 'tags': tag_text(item['text'])}
                    for item in entry['items']
                ]
                if not entry['meta']:
                    warnings.append(f'Role "{entry["title"]}" has no dates line (@@ Location | Dates).')
                jobs.append({'section': section['title'], 'heading': entry['title'], 'meta': entry['meta'],
                             'tools': entry['tools'], 'accomplishments': accomplishments})
            else:
                items.append({'kind': 'project' if kind == 'project' else kind, 'section': section['title'],
                              'label': entry.get('title') or entry.get('text', '')})
    if not jobs:
        warnings.append('No roles found. Mark each role with a line starting "### Company | Title".')
    return {'header': structure['header'], 'jobs': jobs, 'items': items, 'warnings': warnings}


def fact_base_is_empty(user):
    return not FactJob.objects.filter(owner=user).exists() and not FactItem.objects.filter(owner=user).exists()


def start_import(user, master_resume):
    if master_resume.owner_id != user.pk:
        raise ValidationError('That master resume is not yours.')
    return FactBaseImport.objects.create(
        owner=user, master_resume=master_resume, master_name=master_resume.name,
        master_snapshot=master_resume.content, proposal=normalize_master(master_resume.content),
        family=MASTER_ROLE_TO_FAMILY.get(master_resume.target_role, ''),
        mode='base' if fact_base_is_empty(user) else 'merge',
    )


def _body_lines(entry):
    lines = []
    if entry.get('tools'):
        lines.append(f'Tools used: {entry["tools"]}')
    previous = None
    for item in entry.get('items', []):
        if item['kind'] == 'bullet':
            lines.append(f'- {item["text"]}')
        elif previous == 'p' and lines:
            lines[-1] = f'{lines[-1]} {item["text"]}'  # a wrapped paragraph is one paragraph
        else:
            lines.append(item['text'])
        previous = item['kind']
    return '\n'.join(lines)


def _new_accomplishment(user, job, text, order, imp):
    tools = [t.strip() for t in re.split(r'[,;]', job.tools or '') if t.strip()]
    used = [t for t in tools if re.search(rf'(?<!\w){re.escape(t)}(?!\w)', text, re.I)]
    return Accomplishment.objects.create(
        owner=user, job=job, fact=text, metric=extract_metric(text), scope=extract_scope(text),
        tools=', '.join(used), tags=tag_text(f'{text} {", ".join(used)}'), order=order, source_import=imp,
    )


def _match_job(user, heading):
    key = normalize_key(heading)
    company = normalize_key(_job_fields(heading)[0])
    jobs = list(FactJob.objects.filter(owner=user))
    exact = next((j for j in jobs if normalize_key(j.heading) == key), None)
    if exact:
        return exact
    return next((j for j in jobs if company and normalize_key(j.company) == company), None)


def _match_accomplishment(job, text):
    numbers = bare_numbers(text)
    best, best_score = None, 0.0
    for acc in job.accomplishments.all():
        if bare_numbers(acc.fact) != numbers:
            continue
        score = similarity(acc.fact, text)
        if score > best_score:
            best, best_score = acc, score
    return best if best_score >= MERGE_SIMILARITY else None


@transaction.atomic
def apply_import(imp):
    imp = FactBaseImport.objects.select_for_update().get(pk=imp.pk)
    if imp.status != 'pending':
        raise ValidationError('This import was already applied or discarded.')
    user = imp.owner
    if imp.mode == 'base' and not fact_base_is_empty(user):
        imp.mode = 'merge'
    structure = parse_resume(imp.proposal)
    counts = {'jobs': 0, 'accomplishments': 0, 'variants': 0, 'items': 0, 'duplicates': 0, 'skipped_sections': []}
    job_order = FactJob.objects.filter(owner=user).count()
    item_order = FactItem.objects.filter(owner=user).count()

    if imp.mode == 'base' and structure['header']:
        FactItem.objects.create(owner=user, kind='header', text='\n'.join(structure['header']),
                                order=item_order, source_import=imp)
        item_order += 1
        counts['items'] += 1

    for section in structure['sections']:
        kind = section_kind(section['title'])
        if kind != 'experience':
            if imp.mode == 'merge':
                counts['skipped_sections'].append(section['title'])
                continue
            for entry in section['entries']:
                if entry['type'] == 'role':
                    FactItem.objects.create(owner=user, kind=kind, section_title=section['title'],
                                            heading=entry['title'], meta=entry['meta'], text=_body_lines(entry),
                                            tags=tag_text(f'{entry["title"]} {_body_lines(entry)}'),
                                            order=item_order, source_import=imp)
                else:
                    text = f'- {entry["text"]}' if entry['type'] == 'bullet' else entry['text']
                    FactItem.objects.create(owner=user, kind=kind, section_title=section['title'], text=text,
                                            tags=tag_text(entry['text']), order=item_order, source_import=imp)
                item_order += 1
                counts['items'] += 1
            continue

        for entry in section['entries']:
            if entry['type'] != 'role':
                continue
            job = _match_job(user, entry['title']) if imp.mode == 'merge' else None
            if job is None:
                company, title = _job_fields(entry['title'])
                job = FactJob.objects.create(
                    owner=user, section_title=section['title'], heading=entry['title'], company=company,
                    title=title, meta=entry['meta'], tools=entry['tools'], order=job_order, source_import=imp)
                job_order += 1
                counts['jobs'] += 1
            next_order = job.accomplishments.count()
            for item in entry['items']:
                text = ' '.join(item['text'].split())
                if not text:
                    continue
                match = _match_accomplishment(job, text) if imp.mode == 'merge' else None
                if match is not None:
                    if normalize_key(match.fact) == normalize_key(text) or not imp.family:
                        counts['duplicates'] += 1
                        continue
                    if AccomplishmentVariant.objects.filter(accomplishment=match, family=imp.family,
                                                            is_active=True).exists():
                        counts['duplicates'] += 1
                        continue
                    save_variant(match, imp.family, text, provenance='imported', source_import=imp)
                    counts['variants'] += 1
                    continue
                _new_accomplishment(user, job, text, next_order, imp)
                next_order += 1
                counts['accomplishments'] += 1

    imp.status = 'applied'
    imp.applied_at = timezone.now()
    imp.summary = counts
    imp.save(update_fields=['status', 'applied_at', 'summary', 'mode'])
    return counts
