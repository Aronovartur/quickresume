"""Application packets rendered from frozen, human-approved document revisions."""
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import unicodedata
import zipfile
from docx import Document
from pypdf import PdfReader
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from resume.models import CandidateEvidence, ResumeClaimApproval, TailoredResume, CoverLetter
from resume.services.evidence import claims
from resume.services.revisions import _ensure_revision
from resume.services.pdf_generator import generate_ats_resume_pdf, generate_cover_letter_pdf
from resume.services.cover_letter_documents import cover_letter_blocks, cover_letter_docx, cover_letter_plain_text
from resume.services.resume_documents import resume_blocks, resume_docx, resume_plain_text


def sha256(data):
    return hashlib.sha256(data).hexdigest()


@transaction.atomic
def packet_snapshot(owner, resume_id, *, version):
    resume = TailoredResume.objects.select_for_update(of=('self',)).select_related('application__job_description').get(pk=resume_id, owner=owner)
    if resume.revision_number != version:
        raise ValidationError('The draft changed. Reload before exporting its approved packet.')
    revision = _ensure_revision(resume)
    if resume.content != revision.content:
        raise ValidationError('The current draft differs from its saved revision. Save and review a new revision before exporting.')
    approval = ResumeClaimApproval.objects.filter(revision=revision).first()
    reviews = {review.line_number: review for review in revision.claim_reviews.all()}
    rows = claims(revision.content)
    if (not approval or not rows or any(row['number'] not in reviews or reviews[row['number']].claim != row['text'] for row in rows)):
        raise ValidationError('Complete and approve claim review for this revision before exporting a packet.')
    evidence_ids = sorted({review.evidence_snapshot['id'] for review in reviews.values() if review.evidence_snapshot.get('kind') == 'library'})
    evidence = list(CandidateEvidence.objects.select_for_update().filter(owner=owner, pk__in=evidence_ids).order_by('pk'))
    if len(evidence) != len(evidence_ids) or any(item.corrections.exists() for item in evidence):
        raise ValidationError('Approved claims reference corrected or missing evidence. Update the draft and review a new revision before exporting a packet.')
    if sha256(revision.content.encode('utf-8')) != revision.content_hash:
        raise ValidationError('The saved revision failed its content integrity check.')
    job = resume.application.job_description
    return {'content': revision.content, 'content_sha256': revision.content_hash,
            'resume_id': resume.pk, 'revision_id': revision.pk, 'revision_number': revision.number,
            'approved_at': approval.approved_at.isoformat(),
            'job': {'id': job.pk, 'title': job.title, 'company': job.company}}


@transaction.atomic
def application_packet_snapshot(owner, resume_id, *, version, letter_id, letter_version):
    # Resume locking serializes with both document editors and pair approval.
    snapshot = packet_snapshot(owner, resume_id, version=version)
    letter = CoverLetter.objects.filter(pk=letter_id, tailored_resume_id=resume_id,
                                        tailored_resume__owner=owner).first()
    if not letter or letter.revision_number != letter_version:
        raise ValidationError('The cover letter changed or is unavailable. Reload and review the current pair.')
    from resume.services.cover_letters import _ensure_letter
    revision = _ensure_letter(letter)
    approval = revision.approvals.filter(resume_revision_id=snapshot['revision_id']).first()
    if not approval or not revision.content.strip():
        raise ValidationError('Approve this exact cover letter and resume pair before exporting an application packet.')
    snapshot['cover_letter'] = {
        'letter_id': letter.pk, 'revision_id': revision.pk, 'revision_number': revision.number,
        'content': revision.content, 'content_sha256': revision.content_hash,
        'approval_id': approval.pk, 'approved_at': approval.approved_at.isoformat(),
        'approved_resume_revision_id': approval.resume_revision_id,
    }
    return snapshot


def _normalized(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text).replace('•', '').replace('\u00ad', ''))


def _verify_formats(blocks, word, pdf):
    # Compare complete ordered text, not keyword coverage or a screening score.
    expected = ''.join(block['text'] for block in blocks)
    word_text = ''.join(paragraph.text for paragraph in Document(io.BytesIO(word)).paragraphs)
    try:
        reader = PdfReader(io.BytesIO(pdf))
        pdf_text = ''.join(page.extract_text() or '' for page in reader.pages)
    except Exception as exc:
        raise ValidationError('The packet PDF could not be read. No packet was exported.') from exc
    if word_text != expected or _normalized(pdf_text) != _normalized(expected):
        raise ValidationError('Export text verification failed. No packet was exported; inspect the documents for unsupported characters or formatting.')
    return {'docx_ordered_text_matches': True, 'pdf_normalized_ordered_text_matches': True, 'pdf_pages': len(reader.pages)}


def build_resume_packet(snapshot):
    """Render a frozen snapshot outside database locks; no provider or state changes."""
    blocks = resume_blocks(snapshot['content'])
    if not blocks:
        raise ValidationError('The approved revision has no exportable resume text.')
    word = resume_docx(blocks)
    plain = resume_plain_text(blocks).encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='quickresume-packet-') as directory:
        path = Path(directory) / 'resume.pdf'
        generate_ats_resume_pdf(snapshot['content'], str(path))
        pdf = path.read_bytes()
    resume_checks = _verify_formats(blocks, word, pdf)
    job_label = slugify(f"{snapshot['job']['company']}-{snapshot['job']['title']}")[:70] or f"job-{snapshot['job']['id']}"
    basename = f"{job_label}-resume-{snapshot['resume_id']}-r{snapshot['revision_number']}"
    files = {f'{basename}.pdf': pdf, f'{basename}.docx': word, f'{basename}.txt': plain}
    letter_snapshot = snapshot.get('cover_letter')
    letter_checks = None
    if letter_snapshot:
        letter_blocks = cover_letter_blocks(letter_snapshot['content'])
        if not letter_blocks:
            raise ValidationError('The approved cover letter has no exportable text.')
        letter_word = cover_letter_docx(letter_blocks)
        letter_plain = cover_letter_plain_text(letter_blocks).encode('utf-8')
        with tempfile.TemporaryDirectory(prefix='quickresume-letter-packet-') as directory:
            path = Path(directory) / 'cover-letter.pdf'
            generate_cover_letter_pdf(letter_snapshot['content'], str(path), include_header=False)
            letter_pdf = path.read_bytes()
        letter_checks = _verify_formats(letter_blocks, letter_word, letter_pdf)
        letter_basename = f"{job_label}-cover-letter-{letter_snapshot['letter_id']}-r{letter_snapshot['revision_number']}"
        files.update({f'{letter_basename}.pdf': letter_pdf, f'{letter_basename}.docx': letter_word,
                      f'{letter_basename}.txt': letter_plain})
    screening = snapshot.get('screening')
    if screening:
        from resume.services.screening_packets import screening_files
        files.update(screening_files(screening, f"{job_label}-screening-{screening['workspace_id']}"))
    manifest = {key: value for key, value in snapshot.items() if key not in ('content', 'cover_letter', 'screening')}
    manifest.update(schema_version=1, packet_type='resume', created_at=timezone.now().isoformat(),
        approval_scope='Human claim review; not independent factual verification',
        checks=resume_checks,
        files=[{'name': name, 'sha256': sha256(data), 'bytes': len(data)} for name, data in files.items()],
        omitted=['cover_letter'], notes='Resume formats share one approved revision. Pagination may differ. Download does not record submission.')
    if letter_snapshot:
        manifest.update(schema_version=2, packet_type='application', omitted=[],
            cover_letter={key: value for key, value in letter_snapshot.items() if key != 'content'},
            approval_scope='Human resume claim review and cover-letter consistency attestation; not independent factual verification',
            notes='Formats share one approved document pair. Cover-letter files contain only the reviewed text. Pagination may differ. Download does not record submission.')
        manifest['checks']['cover_letter'] = letter_checks
    if screening:
        manifest.update(schema_version=3, packet_type='screening_application',
            screening={key: value for key, value in screening.items() if key != 'questions'})
        manifest['screening']['answers'] = [{key: value for key, value in question.items() if key not in ('answer', 'question')}
                                           for question in screening['questions']]
        manifest['notes'] += ' Screening answers are human-reviewed form-copy text, not proof of eligibility or submission.'
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    packet_basename = basename
    if letter_snapshot:
        packet_basename += f"-letter-{letter_snapshot['letter_id']}-r{letter_snapshot['revision_number']}"
    if screening:
        packet_basename += f"-screening-{screening['version'][:12]}"
    return output.getvalue(), f'{packet_basename}-packet.zip'
