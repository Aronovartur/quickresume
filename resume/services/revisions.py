"""Revision writes serialize briefly; rendering and model calls never hold a row lock."""
import hashlib

from django.core.exceptions import ValidationError
from django.db import transaction

from resume.models import ResumeArtifact, ResumeRevision, TailoredResume
from workers.services.lifecycle import worker_write


class RevisionConflict(ValidationError):
    pass


def _ensure_revision(current, origin='legacy'):
    revision, created = ResumeRevision.objects.get_or_create(
        tailored_resume=current, number=current.revision_number,
        defaults={'content': current.content, 'notes': current.notes, 'origin': origin,
                  'content_hash': hashlib.sha256(current.content.encode('utf-8')).hexdigest()},
    )
    if created and current.pdf_file:
        ResumeArtifact.objects.create(
            revision=revision, pdf_file=current.pdf_file.name, verified=False,
            qa={field: getattr(current, field) for field in ('qa_status', 'qa_notes', 'qa_passed', 'qa_model')},
        )
    return revision


@transaction.atomic
def ensure_revision(resume, origin='legacy'):
    current = TailoredResume.objects.select_for_update().get(pk=resume.pk)
    return _ensure_revision(current, origin)


@transaction.atomic
def save_revision(resume, *, content, notes, expected_version, origin='edit'):
    current = TailoredResume.objects.select_for_update().get(pk=resume.pk, owner_id=resume.owner_id)
    if current.revision_number != expected_version:
        raise RevisionConflict('This resume changed in another window. Reload it before saving; your text has not been overwritten.')
    previous = _ensure_revision(current)
    if content == current.content:
        # Notes are application bookkeeping, not a document change.
        current.notes = notes
        current.save(update_fields=['notes'])
        return previous
    current.content = content
    current.notes = notes
    current.revision_number += 1
    current.ats_score = None
    current.qa_status = ''
    current.qa_notes = ''
    current.qa_model = ''
    current.qa_passed = None
    current.save(update_fields=['content', 'notes', 'revision_number', 'ats_score',
                                'qa_status', 'qa_notes', 'qa_model', 'qa_passed'])
    return ResumeRevision.objects.create(
        tailored_resume=current, number=current.revision_number, content=content, notes=notes,
        content_hash=hashlib.sha256(content.encode('utf-8')).hexdigest(), origin=origin,
    )


@transaction.atomic
def attach_pdf(resume, revision, filename):
    with worker_write():
        if revision.tailored_resume_id != resume.pk:
            raise ValidationError('PDF revision belongs to another resume.')
        artifact = ResumeArtifact.objects.create(revision=revision, pdf_file=filename)
        # A newer edit or render may win while rendering runs. Preserve this result
        # in history without overwriting the newer document's cached status.
        TailoredResume.objects.filter(pk=resume.pk, revision_number=revision.number, content=revision.content).update(
            pdf_file=filename, pdf_revision_number=revision.number,
            ats_score=None, qa_status='', qa_notes='', qa_passed=None, qa_model='',
        )
        resume.pdf_file = filename
        resume.pdf_revision_number = revision.number
        resume.revision_number = revision.number
        return artifact
