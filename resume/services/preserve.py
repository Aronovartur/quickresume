"""
Deterministic preservation of the master resume's role tools lines and its
projects section in a tailored resume.

The generation prompt used to spend thousands of characters insisting that
the model keep both intact, and it still dropped them often enough that the
rules kept growing. Both are content the candidate wants carried through
verbatim, so this module copies them from the master after generation
instead of asking:

  - every tailored role that matches a master role with a tools line gets
    that line back, complete and in the master's order;
  - if the master has a projects section, the tailored resume gets it back
    under the master's own heading, right after work experience, with each
    project's header and paragraph restored from the master. The model may
    still choose the order and, when the master lists more than
    MAX_PROJECTS, which of them to keep.

It works on the rendered text convention ('## SECTION', '### A | B',
'%% tools') through resume_structure.parse_resume()/serialize_resume(), so it
runs in the same place as the other post-generation steps. The master is the
candidate's own markdown, which is not in that convention, so it is read
leniently here. A role or project that cannot be matched with confidence is
left as the model wrote it: this only ever restores, it never removes.
"""
import re
import unicodedata
from dataclasses import dataclass, field

from .resume_render import _is_bullet, _tools_payload
from .resume_structure import parse_resume, serialize_resume
from .text_normalize import normalize_punctuation

MAX_PROJECTS = 4

TOOLS = 'tools'
PROJECTS = 'projects'


class Repair(str):
    """One change preserve_master_content() made: the message, plus a `kind` (TOOLS or PROJECTS)."""

    def __new__(cls, kind, message):
        repair = super().__new__(cls, message)
        repair.kind = kind
        return repair

_PROJECTS_RE = re.compile(r'\b(projects?|portfolio)\b', re.I)
_EXPERIENCE_RE = re.compile(r'\b(experience|employment|work history|career)\b', re.I)
# Headings that end a projects section in the master when they appear on
# their own line (with or without markdown heading/bold markup).
_SECTION_WORDS_RE = re.compile(
    r'^(professional\s+)?(summary|profile|objective|experience|work experience|employment|'
    r'work history|education|skills|technical skills|certifications?|licen[cs]es|publications|'
    r'interests|awards|volunteer(ing)?|languages|references|achievements|honou?rs|'
    r'training|courses|activities)$',
    re.I,
)
_HEADING_MARK_RE = re.compile(r'^\s*#{1,6}\s+')
_BOLD_LINE_RE = re.compile(r'^\s*\*\*([^*]+)\*\*\s*:?\s*$')
_BULLET_PREFIX_RE = re.compile(r'^\s*[-*•]\s+')
# '**Name** - descriptor', '### Name — descriptor', '- **Name**: descriptor'
_PROJECT_HEADER_RE = re.compile(
    r'^\s*(?:[-*•]\s+)?(?:#{1,6}\s+)?\*\*(?P<name>[^*]+?)\*\*\s*'
    r'(?:[-–—|:]\s*(?P<rest>.*))?$'
)
_PROJECT_HASH_HEADER_RE = re.compile(r'^\s*#{3,6}\s+(?P<body>.+)$')
_DASH_SPLIT_RE = re.compile(r'\s+[-–—|]\s+|\s*:\s+')
_EMPHASIS_RE = re.compile(r'(\*\*|__|(?<!\w)[*_]|[*_](?!\w))')
_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\(([^)]+)\)')


@dataclass
class MasterProject:
    name: str
    descriptor: str
    paragraph: str

    @property
    def header(self):
        return f'{self.name} | {self.descriptor}' if self.descriptor else self.name


@dataclass
class MasterProjects:
    heading: str
    entries: list = field(default_factory=list)


@dataclass
class MasterToolsLine:
    context: str  # the role header block above the tools line, normalized
    tools: list


def _norm(text):
    text = unicodedata.normalize('NFKC', text or '').lower()
    text = re.sub(r'[^a-z0-9+#]+', ' ', text)
    return ' '.join(text.split())


def _strip_markup(text):
    text = _MD_LINK_RE.sub(r'\1', text or '')
    text = _HEADING_MARK_RE.sub('', text)
    text = _EMPHASIS_RE.sub('', text)
    return ' '.join(text.split())


def _heading_text(line):
    """The heading's words if `line` is a standalone section heading, else None."""
    stripped = line.strip()
    if not stripped:
        return None
    if _HEADING_MARK_RE.match(stripped):
        return _strip_markup(stripped)
    bold = _BOLD_LINE_RE.match(stripped)
    if bold:
        return bold.group(1).strip()
    plain = _strip_markup(stripped).rstrip(':')
    if plain and len(plain) <= 40 and plain.upper() == plain and re.search(r'[A-Z]', plain):
        return plain
    return None


def _heading_words(line):
    text = _heading_text(line)
    return None if text is None else _strip_markup(text).rstrip(':').strip()


def _is_known_section(line, include_projects=True):
    """A heading line naming a standard resume section ('## Education', 'SKILLS', '**Projects**')."""
    words = _heading_words(line)
    if not words:
        return False
    if _SECTION_WORDS_RE.match(words):
        return True
    return include_projects and bool(_PROJECTS_RE.search(words)) and len(words.split()) <= 4


def _is_projects_heading(line):
    words = _heading_words(line)
    return bool(words) and bool(_PROJECTS_RE.search(words)) and len(words.split()) <= 4


def _is_top_heading(line):
    """'#'/'##' headings are sections; '###' and deeper are usually role or project headers."""
    return bool(re.match(r'^\s*#{1,2}\s', line))


def _tools_from_line(line):
    payload = _tools_payload(_BULLET_PREFIX_RE.sub('', line.strip()))
    if not payload:
        return None
    return [t.strip() for t in re.split(r'\s*[,;]\s*', _strip_markup(payload)) if t.strip()]


# ---------------------------------------------------------------- master

def master_tools_lines(master_text):
    """Every role tools line in the master, with the role header block above it."""
    lines = (master_text or '').replace('\r\n', '\n').split('\n')
    found = []
    for index, line in enumerate(lines):
        tools = _tools_from_line(line)
        if not tools:
            continue
        # Walk up past the role's bullets (when the tools line follows them)
        # to the header block: the run of plain lines directly above.
        j = index - 1
        while j >= 0 and (not lines[j].strip() or _is_bullet(lines[j])):
            j -= 1
        block = []
        while j >= 0 and lines[j].strip() and not _is_bullet(lines[j]) \
                and not _tools_from_line(lines[j]) and not _is_known_section(lines[j]) \
                and len(block) < 4:
            block.append(lines[j])
            if _HEADING_MARK_RE.match(lines[j]):
                break  # a markdown heading opens the role; nothing above it belongs to it
            j -= 1
        if block:
            found.append(MasterToolsLine(_norm(' '.join(reversed(block))), tools))
    return found


def master_projects(master_text):
    """The master's projects section, or None if it has none."""
    lines = (master_text or '').replace('\r\n', '\n').split('\n')
    start = next((i for i, line in enumerate(lines) if _is_projects_heading(line)), None)
    if start is None:
        return None
    heading = _heading_words(lines[start])
    # Inside the section a project may itself be called 'Portfolio Site', so
    # only a standard section name or a top-level heading ends it.
    end = next((i for i in range(start + 1, len(lines))
                if _is_known_section(lines[i], include_projects=False) or _is_top_heading(lines[i])),
               len(lines))
    body = [line for line in lines[start + 1:end] if not re.fullmatch(r'\s*[-*_]{3,}\s*', line)]

    def header_match(stripped):
        header = _PROJECT_HEADER_RE.match(stripped)
        if header:
            return header.group('name'), header.group('rest') or ''
        hashed = _PROJECT_HASH_HEADER_RE.match(stripped)
        if hashed:
            parts = _DASH_SPLIT_RE.split(_strip_markup(hashed.group('body')), maxsplit=1)
            return parts[0], parts[1] if len(parts) > 1 else ''
        return None

    def new_project(name, rest):
        name = _strip_markup(name).rstrip(':').strip()
        rest = _strip_markup(rest).strip()
        # '**Name** - Built a tool that ...' carries its prose on the header
        # line itself; a short phrase or URL is a descriptor.
        if len(rest.split()) > 12:
            return MasterProject(name, '', rest)
        return MasterProject(name, rest, '')

    def add_text(project, line):
        text = _strip_markup(_BULLET_PREFIX_RE.sub('', line.strip()))
        project.paragraph = f'{project.paragraph} {text}'.strip()

    entries = []
    if any(header_match(line.strip()) for line in body):
        current, current_bulleted = None, False
        for line in body:
            stripped = line.strip()
            if not stripped:
                continue
            match = header_match(stripped)
            bulleted = _is_bullet(stripped)
            # '- **Impact:** ...' under a non-bulleted project header is part
            # of that project, not the start of another.
            if match and not (bulleted and current is not None and not current_bulleted):
                current, current_bulleted = new_project(*match), bulleted
                entries.append(current)
            elif current is not None:
                add_text(current, stripped)
    else:
        # No bold or '###' headers: entries are blank-line-separated blocks,
        # a name line (optionally '- descriptor') followed by prose.
        block = []
        for line in body + ['']:
            if line.strip():
                block.append(line)
                continue
            if block:
                first = _strip_markup(_BULLET_PREFIX_RE.sub('', block[0].strip()))
                parts = _DASH_SPLIT_RE.split(first, maxsplit=1)
                project = new_project(parts[0], parts[1] if len(parts) > 1 else '')
                for rest in block[1:]:
                    add_text(project, rest)
                entries.append(project)
                block = []

    for project in entries:
        project.paragraph = normalize_punctuation(' '.join(project.paragraph.split()))
    entries = [e for e in entries if e.name]
    if not entries:
        return None
    return MasterProjects(normalize_punctuation(heading), [
        MasterProject(normalize_punctuation(e.name), normalize_punctuation(e.descriptor), e.paragraph)
        for e in entries
    ])


# ---------------------------------------------------------------- tailored

def _role_parts(title):
    company, _, rest = title.partition('|')
    return _norm(company), _norm(rest)


def _match_score(company, title, context):
    if not company or f' {company} ' not in f' {context} ':
        return 0
    title_tokens = set(title.split())
    overlap = len(title_tokens & set(context.split())) / len(title_tokens) if title_tokens else 0
    return 1 + overlap


def _restore_tools(structure, master_text, repairs):
    lines = master_tools_lines(master_text)
    if not lines:
        return
    roles = [entry for section in structure['sections']
             if not _PROJECTS_RE.search(section['title'])
             for entry in section['entries'] if entry.get('type') == 'role']
    candidates = []
    for r_index, role in enumerate(roles):
        company, title = _role_parts(role['title'])
        for m_index, line in enumerate(lines):
            score = _match_score(company, title, line.context)
            if score:
                candidates.append((score, r_index, m_index))
    used_roles, used_lines = set(), set()
    for score, r_index, m_index in sorted(candidates, key=lambda c: (-c[0], c[1], c[2])):
        if r_index in used_roles or m_index in used_lines:
            continue
        used_roles.add(r_index)
        used_lines.add(m_index)
        role, wanted = roles[r_index], normalize_punctuation(', '.join(lines[m_index].tools))
        if _norm(role.get('tools')) != _norm(wanted):
            role['tools'] = wanted
            repairs.append(Repair(TOOLS, f"Restored the tools line for {role['title']}"))


def _project_entry(project):
    return {'type': 'role', 'title': project.header, 'meta': '', 'tools': '',
            'items': [{'kind': 'p', 'text': project.paragraph}] if project.paragraph else []}


def _restore_projects(structure, master_text, repairs):
    projects = master_projects(master_text)
    if projects is None:
        return
    sections = structure['sections']
    heading = projects.heading.upper()
    section = next((s for s in sections if _norm(s['title']) == _norm(heading)), None) \
        or next((s for s in sections if _PROJECTS_RE.search(s['title'])), None)

    if section is None:
        section = {'title': heading, 'entries': [_project_entry(p) for p in projects.entries[:MAX_PROJECTS]]}
        after = next((i for i, s in enumerate(sections) if _EXPERIENCE_RE.search(s['title'])), None)
        sections.insert(0 if after is None else after + 1, section)
        repairs.append(Repair(PROJECTS, f'Restored the {heading} section ({len(section["entries"])} project(s))'))
        return

    if section['title'] != heading:
        repairs.append(Repair(PROJECTS, f"Renamed section {section['title']} back to {heading}"))
        section['title'] = heading

    by_name = {_norm(p.name): p for p in projects.entries}
    kept, seen = [], set()
    for entry in section['entries']:
        title = entry.get('title') or entry.get('text') or ''
        project = by_name.get(_norm(title.partition('|')[0]))
        if project is None or _norm(project.name) in seen:
            kept.append(entry)
            continue
        seen.add(_norm(project.name))
        restored = _project_entry(project)
        if (_norm(entry.get('title')) != _norm(restored['title'])
                or _norm(' '.join(i.get('text', '') for i in entry.get('items', [])))
                != _norm(project.paragraph)):
            repairs.append(Repair(PROJECTS, f'Restored project {project.name} as written in the master'))
        kept.append(restored)

    target = min(len(projects.entries), MAX_PROJECTS)
    for project in projects.entries:
        if len(seen) >= target:
            break
        if _norm(project.name) not in seen:
            seen.add(_norm(project.name))
            kept.append(_project_entry(project))
            repairs.append(Repair(PROJECTS, f'Restored missing project {project.name}'))
    section['entries'] = kept


def preserve_master_content(master_text, tailored_text):
    """
    Return (tailored_text, repairs). `repairs` lists each change made, and is
    empty when the model kept everything; the text is then returned untouched.
    """
    if not master_text or not tailored_text:
        return tailored_text, []
    structure = parse_resume(tailored_text)
    repairs = []
    _restore_tools(structure, master_text, repairs)
    _restore_projects(structure, master_text, repairs)
    if not repairs:
        return tailored_text, []
    return serialize_resume(structure), repairs


def format_repairs(repairs):
    return '\n'.join(f'- {r}' for r in repairs)
