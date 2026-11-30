"""Reviewed screening form-copy files, optionally packaged with a cover letter."""
import hashlib
import json

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction

from resume.models import CandidateEvidence, CoverLetter, TailoredResume
from resume.services.screening import ensure_workspace, answer_issues, answer_length
from resume.services.packets import packet_snapshot, application_packet_snapshot

SALT = 'resume.screening.packet.v1'


def screening_version(workspace):
    rows = []
    for item in workspace.criteria.filter(archived_at__isnull=True).order_by('pk'):
        latest = item.answers.first()
        rows.append((item.pk, latest.pk if latest else None))
    return hashlib.sha256(json.dumps([workspace.pk, rows]).encode()).hexdigest()


def packet_choices(owner, workspace):
    version = screening_version(workspace)
    choices = []
    for resume in TailoredResume.objects.filter(owner=owner, application=workspace.application).order_by('-created_at'):
        letter = CoverLetter.objects.filter(tailored_resume=resume).first()
        selection = {'application_id': workspace.application_id, 'screening_version': version,
            'resume_id': resume.pk, 'resume_version': resume.revision_number,
            'letter_id': letter.pk if letter else None, 'letter_version': letter.revision_number if letter else None}
        choices.append((signing.dumps(selection, salt=SALT),
                        f'Resume {resume.pk} · revision {resume.revision_number} · {resume.model_used}'))
    return choices


@transaction.atomic
def screening_packet_snapshot(owner, application_id, *, token, include_letter=False):
    try:
        selected = signing.loads(token, salt=SALT)
    except signing.BadSignature as exc:
        raise ValidationError('Invalid packet selection. Reload the screening workspace.') from exc
    if selected['application_id'] != application_id:
        raise ValidationError('Select documents from this application.')
    workspace = ensure_workspace(owner, application_id)
    if selected['screening_version'] != screening_version(workspace):
        raise ValidationError('The questions or answers changed. Reload before exporting.')
    source = workspace.source_snapshot
    current = workspace.application.job_description.content.replace('\r\n', '\n').replace('\r', '\n')
    if source['content'] != current:
        raise ValidationError('The job description differs from the screening source. Resolve the source mismatch before exporting.')
    if hashlib.sha256(source['content'].encode()).hexdigest() != source['content_sha256']:
        raise ValidationError('The screening source failed its integrity check.')
    # Lock resume before evidence, matching the document review services. Lock the
    # owner's evidence in one order so resume and screening subsets cannot deadlock.
    resume = TailoredResume.objects.select_for_update().get(pk=selected['resume_id'], application_id=application_id, owner=owner)
    evidence = list(CandidateEvidence.objects.select_for_update().filter(owner=owner).order_by('pk'))
    current_ids = {item.pk for item in evidence if not item.corrections.exists()}
    if include_letter:
        snapshot = application_packet_snapshot(owner, resume.pk, version=selected['resume_version'],
            letter_id=selected['letter_id'], letter_version=selected['letter_version'])
    else:
        snapshot = packet_snapshot(owner, resume.pk, version=selected['resume_version'])
    questions = []
    criteria = sorted(workspace.criteria.filter(archived_at__isnull=True), key=lambda item: (item.kind != 'essential', item.pk))
    for criterion in criteria:
        answer = criterion.answers.first()
        issues = answer_issues(criterion, answer, current_ids)
        if issues or not answer.review_notes.strip():
            raise ValidationError(f'Question {criterion.pk} is not ready: ' + '; '.join(issues or ['Review notes missing']))
        if source['content'][criterion.source_start:criterion.source_end] != criterion.source_excerpt:
            raise ValidationError('A screening excerpt failed its source integrity check.')
        questions.append({'criterion_id': criterion.pk, 'kind': criterion.kind, 'question': criterion.question,
            'answer_id': answer.pk, 'answer_revision': answer.number, 'answer': answer.content,
            'answer_sha256': hashlib.sha256(answer.content.encode()).hexdigest(),
            'limit': criterion.limit, 'limit_unit': criterion.limit_unit, 'length': answer_length(criterion, answer.content),
            'reviewed_at': answer.created_at.isoformat()})
    if not questions:
        raise ValidationError('Add and review at least one active screening question before exporting.')
    snapshot['screening'] = {'workspace_id': workspace.pk, 'version': selected['screening_version'],
        'source_sha256': source['content_sha256'], 'listing_type': source['listing_type'],
        'deadline_metadata': source.get('deadline_metadata', {}),
        'deadline': source.get('deadline'), 'source_timezone': source.get('source_timezone'), 'questions': questions}
    return snapshot


def screening_files(screening, basename):
    """Keep private evidence statements and review notes out of employer-facing files."""
    files = {}
    entries = []
    for question in screening['questions']:
        name = f"{basename}-question-{question['criterion_id']}-r{question['answer_revision']}.txt"
        files[name] = question['answer'].encode('utf-8')
        entries.append(dict(question, answer_file=name))
    files[f'{basename}-questions.json'] = json.dumps({'schema_version': 1, 'questions': entries}, ensure_ascii=False, indent=2).encode('utf-8')
    return files
