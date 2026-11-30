"""
Stage 5: assemble the resume in code from the selection and the fact base.

Header, summary, skills, education and certifications are carried through
verbatim, so no certification can appear that the fact base does not hold.
Every role keeps its dates and tools line. Projects are always included (at
most MAX_PROJECTS, in fact-base order). Output is the renderer's canonical
text, so PDF, page fit, ATS and the editor treat it like any other resume.
"""
from resume.services.preserve import MAX_PROJECTS
from resume.services.resume_structure import parse_resume, serialize_resume

SECTION_ORDER = ('summary', 'experience', 'project', 'skills', 'education', 'certification', 'other')
DEFAULT_TITLES = {'summary': 'Summary', 'experience': 'Experience', 'project': 'Projects', 'skills': 'Skills',
                  'education': 'Education', 'certification': 'Certifications', 'other': 'Additional'}


def _item_entries(item):
    if item.heading:
        body = parse_resume(f'## x\n### {item.heading}\n' + (f'@@ {item.meta}\n' if item.meta else '')
                            + item.text)['sections'][0]['entries']
        return body
    entries = []
    for line in item.text.split('\n'):
        line = line.strip()
        if not line:
            continue
        if line.startswith('- '):
            entries.append({'type': 'bullet', 'text': line[2:].strip()})
        else:
            entries.append({'type': 'p', 'text': line})
    return entries


def _role_entry(job, texts):
    return {'type': 'role', 'title': job.heading, 'meta': job.meta, 'tools': job.tools,
            'items': [{'kind': 'bullet', 'text': t} for t in texts]}


def build_structure(jobs, items, chosen_texts):
    """
    jobs: FactJob list in page order. items: FactItem list.
    chosen_texts: {job_id: [bullet text, ...]} - roles missing from it are left out.
    """
    header = []
    grouped = {kind: [] for kind in SECTION_ORDER}
    titles = {}
    for item in items:
        if item.kind == 'header':
            header.extend(line for line in item.text.split('\n') if line.strip())
            continue
        kind = item.kind if item.kind in grouped else 'other'
        grouped[kind].append(item)
        titles.setdefault(kind, item.section_title or DEFAULT_TITLES[kind])
    experience = [_role_entry(job, chosen_texts[job.pk]) for job in jobs if job.pk in chosen_texts]
    titles.setdefault('experience', next((j.section_title for j in jobs if j.section_title), 'Experience'))

    sections = []
    for kind in SECTION_ORDER:
        if kind == 'experience':
            if experience:
                sections.append({'title': titles['experience'], 'entries': experience})
            continue
        kind_items = grouped[kind][:MAX_PROJECTS] if kind == 'project' else grouped[kind]
        entries = [entry for item in kind_items for entry in _item_entries(item)]
        if entries:
            sections.append({'title': titles[kind], 'entries': entries})
    return {'header': header, 'sections': sections}


def assemble(jobs, items, chosen_texts):
    return serialize_resume(build_structure(jobs, items, chosen_texts))


def fact_base_text(jobs, items):
    """Everything the fact base holds, every phrasing included: the 'master' the checks trace against."""
    chosen = {}
    for job in jobs:
        texts = []
        for acc in job.accomplishments.all():
            texts.append(acc.fact)
            texts.extend(v.text for v in acc.variants.all() if v.is_active)
        chosen[job.pk] = texts
    structure = build_structure(jobs, items, chosen)
    text = serialize_resume(structure)
    # Written as 'Tools used:' rather than '%%': the fidelity check's number pattern reads a year
    # followed on the next line by '%%' as a percentage ('2022%'), which then fails to match.
    text = '\n'.join(f'Tools used: {line[3:]}' if line.startswith('%% ') else line for line in text.split('\n'))
    # Projects past the cap are still facts.
    return text + '\n' + '\n'.join(f'{i.heading}\n{i.text}' for i in items if i.kind == 'project')
