"""Private screening preparation, with frozen source text and append-only answers."""
import hashlib
from datetime import timezone as datetime_timezone

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from resume.models import (Application, CandidateEvidence, ScreeningWorkspace,
                           ScreeningCriterion, ScreeningAnswerRevision)


def source_snapshot(application, posting=None):
    jd = application.job_description
    content = jd.content.replace('\r\n', '\n').replace('\r', '\n')
    snapshot = {'job_description_id': jd.pk, 'title': jd.title, 'company': jd.company,
                'url': jd.url, 'content': content,
                'content_sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
                'listing_type': 'unknown', 'deadline': None, 'source_timezone': 'Not retained by import'}
    if posting:
        snapshot.update(posting_id=posting.pk, source=posting.source,
            external_id=posting.external_id, listing_type=posting.listing_type,
            listing_type_label=posting.get_listing_type_display(),
            deadline=posting.apply_by.isoformat() if posting.apply_by else None,
            deadline_display=posting.apply_by.astimezone(datetime_timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if posting.apply_by else '',
            deadline_metadata=posting.deadline_metadata,
            source_timezone=(posting.deadline_metadata.get('source_timezone') or 'Not supplied or recognized')
                if posting.deadline_metadata else 'Not retained by import',
            is_active=posting.is_active)
    return snapshot


@transaction.atomic
def ensure_workspace(owner, application_id, *, posting=None):
    app = Application.objects.select_for_update().select_related('job_description').get(pk=application_id, owner=owner)
    workspace, _ = ScreeningWorkspace.objects.get_or_create(application=app,
        defaults={'source_snapshot': source_snapshot(app, posting)})
    return workspace


@transaction.atomic
def add_criterion(owner, application_id, *, kind, question, source_excerpt, limit=None, limit_unit='characters'):
    workspace = ensure_workspace(owner, application_id)
    content = workspace.source_snapshot['content']
    source_excerpt = source_excerpt.replace('\r\n', '\n').replace('\r', '\n')
    if kind not in dict(ScreeningCriterion.KINDS) or not question.strip():
        raise ValidationError('Select a qualification type and enter the exact screening question.')
    if not source_excerpt.strip() or source_excerpt not in content:
        raise ValidationError('Paste an exact excerpt from the saved posting below.')
    if limit_unit not in ('characters', 'words') or (limit is not None and (limit < 1 or limit > 100000)):
        raise ValidationError('Enter a positive limit of at most 100,000 characters or words, or leave it blank.')
    start = content.index(source_excerpt)
    return ScreeningCriterion.objects.create(workspace=workspace, kind=kind, question=question,
        source_excerpt=source_excerpt, source_start=start, source_end=start + len(source_excerpt),
        limit=limit, limit_unit=limit_unit)


def answer_length(criterion, content):
    # Match browser textarea line endings, count Unicode code points, and split words on whitespace.
    text = content.replace('\r\n', '\n').replace('\r', '\n')
    return len(text.split()) if criterion.limit_unit == 'words' else len(text)


@transaction.atomic
def save_answer(owner, application_id, criterion_id, *, expected_version, content,
                evidence_ids, review_notes='', reviewed=False):
    workspace = ensure_workspace(owner, application_id)
    criterion = ScreeningCriterion.objects.filter(pk=criterion_id, workspace=workspace, archived_at__isnull=True).first()
    if not criterion:
        raise ValidationError('This question is unavailable in your screening workspace.')
    previous = criterion.answers.first()
    if expected_version != (previous.number if previous else 0):
        raise ValidationError('This answer changed in another window. Reload before saving; your entered text has not been overwritten.')
    evidence_ids = sorted(set(evidence_ids))
    if len(evidence_ids) > 20:
        raise ValidationError('Choose at most 20 evidence items for one answer.')
    evidence = list(CandidateEvidence.objects.select_for_update().filter(owner=owner, pk__in=evidence_ids).order_by('pk'))
    if len(evidence) != len(evidence_ids) or any(item.corrections.exists() for item in evidence):
        raise ValidationError('Choose current evidence from your own library. Corrected or missing evidence cannot be linked.')
    content = content.replace('\r\n', '\n').replace('\r', '\n')
    if reviewed:
        if not content.strip() or not evidence or not review_notes.strip():
            raise ValidationError('A reviewed answer needs text, current supporting evidence and notes explaining your check.')
        if criterion.limit and answer_length(criterion, content) > criterion.limit:
            raise ValidationError('The answer exceeds the supplied limit. Shorten it or save it as a draft.')
    snapshots = [{'id': item.pk, 'title': item.title, 'statement': item.statement, 'source': item.source}
                 for item in evidence]
    return ScreeningAnswerRevision.objects.create(criterion=criterion, number=expected_version + 1,
        content=content, evidence_snapshots=snapshots, review_notes=review_notes,
        reviewed=reviewed, actor=owner)


def answer_issues(criterion, answer, current_evidence_ids):
    if not answer:
        return ['Answer and evidence missing']
    issues = []
    if not answer.content.strip():
        issues.append('Answer missing')
    if not answer.evidence_snapshots:
        issues.append('Supporting evidence missing')
    elif any(item['id'] not in current_evidence_ids for item in answer.evidence_snapshots):
        issues.append('Evidence corrected or removed; review again')
    if criterion.limit and answer_length(criterion, answer.content) > criterion.limit:
        issues.append('Over the supplied length limit')
    if not answer.reviewed:
        issues.append('Human review pending')
    return issues


@transaction.atomic
def set_criterion_archived(owner, application_id, criterion_id, *, expected_version, archived):
    workspace = ensure_workspace(owner, application_id)
    criterion = ScreeningCriterion.objects.filter(pk=criterion_id, workspace=workspace).first()
    if not criterion:
        raise ValidationError('This question is unavailable in your screening workspace.')
    latest = criterion.answers.first()
    if expected_version != (latest.number if latest else 0):
        raise ValidationError('This answer changed. Reload before changing the question status.')
    criterion.archived_at = timezone.now() if archived else None
    criterion.save(update_fields=['archived_at'])
