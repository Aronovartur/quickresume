"""
Propose-then-approve edits to master resumes.

The Advisor chat and connected agents can *suggest* a change; only the owner, from the Resume
edits page, can apply it. A proposal is a handful of exact find/replace pairs, each of which must
match the resume exactly once, so the owner reviews a small before/after rather than a rewrite,
and a stale proposal (the resume moved on) is refused instead of guessed at.
"""
from django.db import transaction
from django.utils import timezone

from resume.models import MasterResume

from ..models import MasterResumeEdit

MAX_EDITS = 10
MAX_FIND = 2000
MAX_REPLACE = 4000
MAX_RATIONALE = 500
MAX_RESUME_CHARS = 60000


class EditError(Exception):
    """The proposal is invalid or can no longer be applied; the message is safe to show."""


def master_for(owner, master_resume_id):
    master = MasterResume.objects.filter(pk=master_resume_id, owner=owner, is_active=True).first()
    if master is None:
        raise EditError('No matching active master resume.')
    return master


def apply_edits(content, edits):
    """The text after applying every edit in order; raises EditError unless each `find` is unique."""
    for number, edit in enumerate(edits, 1):
        count = content.count(edit['find'])
        if count == 0:
            raise EditError(f'Edit {number}: the text to replace was not found in the resume.')
        if count > 1:
            raise EditError(f'Edit {number}: the text to replace appears {count} times; include more context so it is unique.')
        content = content.replace(edit['find'], edit['replace'], 1)
    if len(content) > MAX_RESUME_CHARS:
        raise EditError('The edited resume would be too long.')
    return content


def _clean_edits(raw):
    if not isinstance(raw, list) or not raw:
        raise EditError('edits must be a non-empty list of {find, replace} objects.')
    if len(raw) > MAX_EDITS:
        raise EditError(f'At most {MAX_EDITS} edits per proposal.')
    cleaned = []
    for number, item in enumerate(raw, 1):
        if not isinstance(item, dict) or set(item) - {'find', 'replace'}:
            raise EditError(f'Edit {number} must be an object with only "find" and "replace".')
        find, replace = item.get('find'), item.get('replace', '')
        if not isinstance(find, str) or not isinstance(replace, str):
            raise EditError(f'Edit {number}: find and replace must be strings.')
        if not find.strip():
            raise EditError(f'Edit {number}: find must not be empty.')
        if len(find) > MAX_FIND or len(replace) > MAX_REPLACE:
            raise EditError(f'Edit {number} is too long.')
        if find == replace:
            raise EditError(f'Edit {number} changes nothing.')
        cleaned.append({'find': find, 'replace': replace})
    return cleaned


@transaction.atomic
def propose(owner, master_resume_id, edits, rationale, source):
    """Validate against the resume as it is now and store a pending proposal."""
    master = MasterResume.objects.select_for_update().filter(
        pk=master_resume_id, owner=owner, is_active=True,
    ).first()
    if master is None:
        raise EditError('No matching active master resume.')
    cleaned = _clean_edits(edits)
    apply_edits(master.content, cleaned)  # raises if any edit does not match exactly once
    pending = MasterResumeEdit.objects.filter(owner=owner, status=MasterResumeEdit.STATUS_PENDING)
    if pending.count() >= MasterResumeEdit.MAX_PENDING_PER_OWNER:
        raise EditError('There are already too many proposals waiting for review. Ask the owner to review them first.')
    return MasterResumeEdit.objects.create(
        owner=owner, master_resume=master, edits=cleaned,
        rationale=(rationale or '').strip()[:MAX_RATIONALE], source=source[:120],
    )


def preview(proposal):
    """Per-edit before/after plus whether the proposal still applies to the resume as it is now."""
    try:
        apply_edits(proposal.master_resume.content, proposal.edits)
        return {'applies': True, 'problem': ''}
    except EditError as exc:
        return {'applies': False, 'problem': str(exc)}


@transaction.atomic
def approve(proposal):
    locked = MasterResumeEdit.objects.select_for_update().get(pk=proposal.pk, owner_id=proposal.owner_id)
    if locked.status != MasterResumeEdit.STATUS_PENDING:
        raise EditError('This proposal has already been decided.')
    master = MasterResume.objects.select_for_update().get(pk=locked.master_resume_id)
    try:
        new_content = apply_edits(master.content, locked.edits)
    except EditError:
        locked.status = MasterResumeEdit.STATUS_STALE
        locked.decided_at = timezone.now()
        locked.save(update_fields=['status', 'decided_at'])
        return locked, False
    locked.content_before = master.content
    locked.content_after = new_content
    locked.status = MasterResumeEdit.STATUS_APPLIED
    locked.decided_at = timezone.now()
    locked.save(update_fields=['content_before', 'content_after', 'status', 'decided_at'])
    master.content = new_content
    master.save(update_fields=['content', 'updated_at'])
    return locked, True


@transaction.atomic
def reject(proposal):
    locked = MasterResumeEdit.objects.select_for_update().get(pk=proposal.pk, owner_id=proposal.owner_id)
    if locked.status != MasterResumeEdit.STATUS_PENDING:
        raise EditError('This proposal has already been decided.')
    locked.status = MasterResumeEdit.STATUS_REJECTED
    locked.decided_at = timezone.now()
    locked.save(update_fields=['status', 'decided_at'])
    return locked


@transaction.atomic
def undo(proposal):
    """Restore the text from before an applied proposal, only if nothing has changed since."""
    locked = MasterResumeEdit.objects.select_for_update().get(pk=proposal.pk, owner_id=proposal.owner_id)
    if locked.status != MasterResumeEdit.STATUS_APPLIED:
        raise EditError('Only an applied proposal can be undone.')
    master = MasterResume.objects.select_for_update().get(pk=locked.master_resume_id)
    if master.content != locked.content_after:
        raise EditError('The resume has changed since this edit, so it cannot be undone automatically.')
    master.content = locked.content_before
    master.save(update_fields=['content', 'updated_at'])
    locked.status = MasterResumeEdit.STATUS_UNDONE
    locked.decided_at = timezone.now()
    locked.save(update_fields=['status', 'decided_at'])
    return locked
