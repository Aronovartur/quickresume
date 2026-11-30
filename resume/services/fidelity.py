"""
Deterministic fidelity check of a tailored resume against its master resume.

SYSTEM_PROMPT *asks* the model not to invent employers, credentials, tools or
numbers; this module checks, with no model call and no tokens. It reads the text
convention resume_json.py renders ('## SECTION', '### Company | Title',
'@@ Location | Dates', '%% Tool, Tool', '- **Mini Title:** text') and flags
content that cannot be traced to the master text:

    critical   an employer/entry name, certification, or year that is not in the master
    warning    a job title, skill/tool, or number that is not in the master

Findings are review hints, not proof either way: a tool named only in the JD
still shows up here (which is the point), and a legitimately reworded skill can
too. Nothing here blocks or edits a resume.

Adapted from Resume Matcher (https://github.com/srbhr/Resume-Matcher, Apache
License 2.0): validate_master_alignment() in apps/backend/app/services/refiner.py
and verify_diff_result() in apps/backend/app/services/improver.py. See NOTICE.
"""
import re
import unicodedata
from dataclasses import dataclass

CRITICAL = 'critical'
WARNING = 'warning'

_MAX_EXAMPLES = 5

_SECTION_RE = re.compile(r'^##\s+(.*\S)\s*$')
_ENTRY_RE = re.compile(r'^###\s+(.*\S)\s*$')
_TOOLS_RE = re.compile(r'^%%\s*(.*\S)\s*$')
_BULLET_RE = re.compile(r'^\s*(?:[-*•]\s+)')
_BOLD_RE = re.compile(r'\*+')
_LABEL_RE = re.compile(r'^[A-Za-z][A-Za-z &/]{0,40}:\s+')

# 30%, $1.5M, 2x, 50k, 1,200, 2021. Unit is part of the identity: a master that
# says "30 clients" does not support "30%".
# The unit must sit on the same line as its number (only spaces/tabs between), and a
# '%%' tools marker is never a percent sign: otherwise a dates line ending in a year,
# followed by a '%%' line, reads as '2018%' in raw text but '2018' line by line.
_NUMBER_RE = re.compile(r'(?<![\w.])(\$?)(\d[\d,]*(?:\.\d+)?)[^\S\r\n]?(%(?!%)|x\b|[kmb]\b)?', re.I)
_YEAR_RE = re.compile(r'^(?:19|20)\d{2}$')


@dataclass(frozen=True)
class FidelityIssue:
    severity: str
    code: str
    message: str

    def as_dict(self):
        return {'severity': self.severity, 'code': self.code, 'message': self.message}


def _normalize(text):
    """Lowercase, fold Unicode, keep letters/digits and the + # . that name tools (C++, C#, Node.js)."""
    text = unicodedata.normalize('NFKC', text or '').lower()
    text = re.sub(r'[^a-z0-9+#.\s]', ' ', text)
    text = re.sub(r'\.(?=\s|$)', '', text)
    return ' '.join(text.split())


def _in_master(item, master_norm):
    item = _normalize(item)
    return bool(item) and f' {item} ' in f' {master_norm} '


def _numbers(text):
    found = set()
    for dollar, digits, unit in _NUMBER_RE.findall(text or ''):
        found.add((digits.replace(',', ''), '$' if dollar else (unit or '').lower()))
    return found


def _split_items(text):
    """'Python (Django, Flask), SQL; Docker' -> Python, Django, Flask, SQL, Docker."""
    return [p.strip() for p in re.split(r'[,;|()/]', text) if p.strip()]


def _line_items(line, strip_label):
    """The skill/credential names on one line of a SKILLS or CERTIFICATIONS section."""
    text = _BOLD_RE.sub('', _BULLET_RE.sub('', line.strip()))
    if strip_label:
        text = _LABEL_RE.sub('', text)  # 'Languages: Python, SQL' -> 'Python, SQL'
    return _split_items(text)


def _parse(tailored):
    """Yield (section, kind, text) rows; kind is 'entry', 'meta', 'tools', or 'line'. Contact block is skipped."""
    section = None
    for raw in (tailored or '').splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _SECTION_RE.match(line)
        if m:
            section = m.group(1).strip()
            continue
        if section is None:
            continue
        m = _ENTRY_RE.match(line)
        if m:
            yield section, 'entry', m.group(1)
            continue
        m = _TOOLS_RE.match(line)
        if m:
            yield section, 'tools', m.group(1)
            continue
        if line.startswith('@@'):
            yield section, 'meta', line[2:].strip()
            continue
        yield section, 'line', line


def _examples(items):
    shown = ', '.join(f'"{i}"' for i in items[:_MAX_EXAMPLES])
    more = len(items) - _MAX_EXAMPLES
    return shown + (f' (+{more} more)' if more > 0 else '')


def check_fidelity(master_text, tailored_text):
    """Return a list of FidelityIssue (empty means every checked element traces to the master)."""
    master_norm = _normalize(master_text)
    master_numbers = _numbers(master_text)

    new_entries, new_titles = [], []
    new_certs, new_skills = [], []
    body_lines = []

    for section, kind, text in _parse(tailored_text):
        heading = section.lower()
        if kind == 'entry':
            parts = [p.strip() for p in text.split('|')]
            if parts[0] and not _in_master(parts[0], master_norm):
                new_entries.append(parts[0])
            elif len(parts) > 1 and parts[1] and not _in_master(parts[1], master_norm):
                new_titles.append(parts[1])
            continue
        body_lines.append(text)
        if kind == 'meta':
            continue
        if kind == 'tools' or 'skill' in heading or 'technolog' in heading:
            items = _split_items(text) if kind == 'tools' else _line_items(text, strip_label=True)
            new_skills.extend(i for i in items if not _in_master(i, master_norm))
        elif 'certif' in heading or 'licen' in heading:
            new_certs.extend(i for i in _line_items(text, strip_label=False) if not _in_master(i, master_norm))

    new_years, new_numbers = [], []
    for digits, unit in sorted(_numbers('\n'.join(body_lines)) - master_numbers):
        shown = f'{"$" if unit == "$" else ""}{digits}{"" if unit == "$" else unit}'
        (new_years if _YEAR_RE.match(digits) and not unit else new_numbers).append(shown)

    def dedupe(items):
        return list(dict.fromkeys(items))

    issues = []
    if new_entries:
        issues.append(FidelityIssue(CRITICAL, 'entry_not_in_master',
                                    f'Entry name not in the master resume: {_examples(dedupe(new_entries))}'))
    if new_certs:
        issues.append(FidelityIssue(CRITICAL, 'certification_not_in_master',
                                    f'Certification or license not in the master resume: {_examples(dedupe(new_certs))}'))
    if new_years:
        issues.append(FidelityIssue(CRITICAL, 'year_not_in_master',
                                    f'Year not in the master resume: {_examples(new_years)}'))
    if new_titles:
        issues.append(FidelityIssue(WARNING, 'title_not_in_master',
                                    f'Job title not in the master resume: {_examples(dedupe(new_titles))}'))
    if new_skills:
        issues.append(FidelityIssue(WARNING, 'skill_not_in_master',
                                    f'Skill or tool not in the master resume: {_examples(dedupe(new_skills))}'))
    if new_numbers:
        issues.append(FidelityIssue(WARNING, 'number_not_in_master',
                                    f'Number or metric not in the master resume: {_examples(new_numbers)}'))
    return issues


def format_issues(issues):
    """One line per issue, for a notes field or a log."""
    return '\n'.join(f'{i.severity.upper()}: {i.message}' for i in issues)
