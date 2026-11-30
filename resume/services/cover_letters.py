"""Versioned cover-letter edits and human consistency review against an exact resume."""
import hashlib
from pathlib import Path
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction

from resume.models import CoverLetter, CoverLetterRevision, CoverLetterApproval, TailoredResume
from resume.services.revisions import _ensure_revision


def _hash(content):
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _ensure_letter(letter):
    revision, _ = CoverLetterRevision.objects.get_or_create(
        cover_letter=letter, number=letter.revision_number,
        defaults={'content': letter.content, 'content_hash': _hash(letter.content),
                  'pdf_file': letter.pdf_file.name, 'pdf_verified': letter.pdf_revision_number == letter.revision_number})
    if revision.content != letter.content or revision.content_hash != _hash(revision.content):
        raise ValidationError('The cover letter differs from its saved revision. Reload and resolve the document integrity error.')
    return revision


@transaction.atomic
def letter_state(owner, resume_id):
    resume = TailoredResume.objects.select_for_update().get(pk=resume_id, owner=owner)
    source = _ensure_revision(resume)
    letter = CoverLetter.objects.filter(tailored_resume=resume).first()
    revision = _ensure_letter(letter) if letter else None
    return resume, letter, revision, source


@transaction.atomic
def save_letter(owner, resume_id, *, content, expected_letter_id, expected_version,
                resume_version, origin='edit', generation_inputs=None, usage=None):
    resume, letter, previous, source = letter_state(owner, resume_id)
    if (resume.revision_number != resume_version or
            (letter.pk if letter else None) != expected_letter_id or
            (letter.revision_number if letter else 0) != expected_version):
        raise ValidationError('The resume or cover letter changed in another window. Reload before saving; no newer text was overwritten.')
    if not content.strip():
        raise ValidationError('Enter cover-letter text before saving.')
    if source.content != resume.content:
        raise ValidationError('The resume differs from its saved revision. Save it through the resume editor first.')
    if previous and previous.content == content and origin != 'generation':
        return previous
    if letter is None:
        letter = CoverLetter(tailored_resume=resume, model_used='manual')
    else:
        letter.revision_number += 1
    letter.content = content
    # Preserve old files in history; the current PDF must be rendered again.
    letter.pdf_file = ''
    letter.pdf_revision_number = None
    if usage:
        for field in ('model_used', 'prompt_tokens', 'completion_tokens', 'cost_usd'):
            setattr(letter, field, usage[field])
        letter.gaps_identified = ''
    letter.save()
    return CoverLetterRevision.objects.create(cover_letter=letter, number=letter.revision_number,
        content=content, content_hash=_hash(content), source_resume_revision=source,
        origin=origin, generation_inputs=generation_inputs or {})


@transaction.atomic
def approve_letter(owner, resume_id, *, letter_id, version, resume_version, rationale):
    resume, letter, revision, source = letter_state(owner, resume_id)
    if not letter or letter.pk != letter_id or letter.revision_number != version or resume.revision_number != resume_version:
        raise ValidationError('The resume or cover letter changed. Reload and review the current versions.')
    if not revision.content.strip():
        raise ValidationError('Save a non-empty cover letter before approving it.')
    if not rationale.strip():
        raise ValidationError('Explain how you checked contact details and factual claims against the resume and source evidence.')
    # Reuse the complete resume approval and evidence freshness gate.
    from resume.services.packets import packet_snapshot
    packet_snapshot(owner, resume_id, version=resume_version)
    approval, _ = CoverLetterApproval.objects.get_or_create(revision=revision, resume_revision=source,
        defaults={'actor': owner, 'rationale': rationale.strip()})
    return approval


def render_letter_pdf(owner, resume_id, *, letter_id, version):
    from resume.services.pdf_generator import generate_cover_letter_pdf
    resume, letter, revision, _ = letter_state(owner, resume_id)
    if not letter or letter.pk != letter_id or revision.number != version:
        raise ValidationError('The cover letter changed. Reload before rendering.')
    name = f'cover_letters/letter-{letter.pk}-r{version}-{uuid.uuid4().hex}.pdf'
    path = Path(settings.MEDIA_ROOT) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    job = resume.application.job_description
    try:
        generate_cover_letter_pdf(revision.content, str(path), job_title=job.title, company=job.company)
        with transaction.atomic():
            # Serialize with edits, deletion and generation; keep older renders in history.
            TailoredResume.objects.select_for_update().get(pk=resume_id, owner=owner)
            saved = CoverLetterRevision.objects.get(pk=revision.pk)
            saved.pdf_file = name
            saved.pdf_verified = True
            saved.save(update_fields=['pdf_file', 'pdf_verified'])
            CoverLetter.objects.filter(pk=letter.pk, revision_number=version, content=revision.content).update(
                pdf_file=name, pdf_revision_number=version)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return name
