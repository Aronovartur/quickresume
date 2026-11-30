"""Section edits splice exact source spans; all decisions serialize with revision writes."""
import re
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from resume.models import CandidateEvidence, ResumeSectionProposal, TailoredResume
from resume.services.evidence import generation_evidence
from resume.services.revisions import _ensure_revision, save_revision


def sections(content):
    boundaries = [match.start() for match in re.finditer(r'^## [^\r\n]+', content, re.M)]
    if not boundaries or boundaries[0] != 0:
        boundaries.insert(0, 0)
    rows = []
    for index, start in enumerate(boundaries):
        end = boundaries[index + 1] if index + 1 < len(boundaries) else len(content)
        text = content[start:end]
        title = text.splitlines()[0][3:] if text.startswith('## ') else 'Contact / introduction'
        rows.append({'index': index, 'start': start, 'end': end, 'title': title, 'text': text})
    return rows


def unchanged_span(base_content, current_content, start, end):
    """Relocate only a whole, uniquely named, byte-for-byte unchanged section.

    Ambiguous headings and structural edits require an exact document match.
    Never use fuzzy text matching to guess where a user's edit belongs.
    """
    if current_content == base_content:
        return start, end
    baseline = sections(base_content)
    selected = next((row for row in baseline if row['start'] == start and row['end'] == end), None)
    if not selected or not selected['text']:
        return None
    def identity(row):
        return ('heading', row['title'].strip().casefold()) if row['text'].startswith('## ') else ('preamble', '')
    key = identity(selected)
    if sum(identity(row) == key for row in baseline) != 1:
        return None
    candidates = [row for row in sections(current_content) if identity(row) == key]
    if len(candidates) != 1 or candidates[0]['text'] != selected['text']:
        return None
    return candidates[0]['start'], candidates[0]['end']


def proposal_span(proposal, content, *, undo=False):
    if undo:
        if not proposal.result_revision:
            return None
        start = proposal.applied_start if proposal.applied_start is not None else proposal.start
        return unchanged_span(proposal.result_revision.content, content, start, start + len(proposal.replacement))
    return unchanged_span(proposal.revision.content, content, proposal.start, proposal.end)


@transaction.atomic
def propose_section(owner, resume_id, *, version, section_index, replacement, rationale, evidence_ids=None):
    resume = TailoredResume.objects.select_for_update().get(pk=resume_id, owner=owner)
    if resume.revision_number != version:
        raise ValidationError('The draft changed. Reload before proposing a section change.')
    revision = _ensure_revision(resume)
    row = next((row for row in sections(revision.content) if row['index'] == section_index), None)
    if row is None or not rationale.strip():
        raise ValidationError('Choose a section and explain the change’s relevance and factual basis.')
    # Section boundaries must remain separated when a following section exists.
    if replacement and row['end'] < len(revision.content) and not replacement.endswith('\n'):
        replacement += '\n'
    if replacement == row['text']:
        raise ValidationError('This proposal does not change the section.')
    if not (revision.content[:row['start']] + replacement + revision.content[row['end']:]).strip():
        raise ValidationError('A resume cannot be empty.')
    return ResumeSectionProposal.objects.create(revision=revision, section_index=section_index,
        section_title=row['title'][:300], start=row['start'], end=row['end'], replacement=replacement,
        rationale=rationale.strip(), evidence=generation_evidence(owner, evidence_ids))


@transaction.atomic
def decide_section(owner, resume_id, proposal_id, *, version, action):
    resume = TailoredResume.objects.select_for_update().get(pk=resume_id, owner=owner)
    proposal = ResumeSectionProposal.objects.select_for_update(of=('self',)).select_related('revision', 'result_revision').get(
        pk=proposal_id, revision__tailored_resume=resume)
    if action not in ('accept', 'reject', 'undo'):
        raise ValidationError('Choose accept, reject or undo.')
    # Repeated delivery of the same action is harmless, even after later edits.
    if (action, proposal.status) in (('accept', 'accepted'), ('reject', 'rejected'), ('undo', 'undone')):
        return proposal
    if action == 'reject':
        if proposal.status != 'pending':
            raise ValidationError('Only pending proposals can be rejected.')
        proposal.status = 'rejected'
    else:
        if resume.revision_number != version:
            raise ValidationError('The draft changed. Reload before applying this action.')
        if action == 'accept':
            span = proposal_span(proposal, resume.content)
            if proposal.status != 'pending' or span is None:
                raise ValidationError('The target section changed or cannot be uniquely located. Create a fresh proposal.')
            # Corrected evidence must be reconsidered before publication.
            evidence_ids = [item['id'] for item in proposal.evidence]
            list(CandidateEvidence.objects.select_for_update().filter(owner=owner, pk__in=evidence_ids).order_by('pk'))
            generation_evidence(owner, evidence_ids)
            start, end = span
            content = resume.content[:start] + proposal.replacement + resume.content[end:]
            if not content.strip():
                raise ValidationError('A resume cannot be empty.')
            proposal.accepted_base_revision = _ensure_revision(resume)
            proposal.applied_start = start
            proposal.result_revision = save_revision(resume, content=content, notes=resume.notes,
                                                      expected_version=version, origin='section')
            proposal.status = 'accepted'
        else:
            span = proposal_span(proposal, resume.content, undo=True)
            if proposal.status != 'accepted' or span is None:
                raise ValidationError('The applied section changed or cannot be uniquely located. Use revision history to inspect earlier text.')
            start, end = span
            original = proposal.revision.content[proposal.start:proposal.end]
            content = resume.content[:start] + original + resume.content[end:]
            proposal.undo_revision = save_revision(resume, content=content, notes=resume.notes,
                                                   expected_version=version, origin='section_undo')
            proposal.status = 'undone'
    proposal.decided_at = timezone.now()
    proposal.save(update_fields=['status', 'result_revision', 'decided_at', 'applied_start', 'accepted_base_revision', 'undo_revision'])
    return proposal
