"""Shared application transitions and explicit, immutable submission records."""
import hashlib
import uuid

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from analysis.services.queue import (
    queue_analysis_for_application, queue_followup_for_application, queue_post_mortem_for_application,
)
from workers.services.runner import launch_analysis_queue_worker
from resume.models import Application, ApplicationEvent, CoverLetter, Submission, TailoredResume


def _baseline(application):
    if not application.events.exists():
        ApplicationEvent.objects.create(
            application=application, to_stage=application.stage, source='baseline',
            reason='State when history recording began. Earlier transitions and submissions are unknown.',
        )


@transaction.atomic
def transition_application(application, stage, *, source, actor=None, reason='', reference='',
                           expected_stage=None, queue_rejection_analysis=True):
    """Serialize transitions; automatic callers can decline to overwrite a newer state."""
    if stage not in dict(Application.STAGE_CHOICES) or source not in dict(ApplicationEvent.SOURCE_CHOICES):
        raise ValidationError('Invalid application transition.')
    current = Application.objects.select_for_update().get(pk=application.pk)
    if actor is not None and actor.pk != current.owner_id and not (source == 'admin' and actor.is_staff):
        raise ValidationError('This application belongs to another user.')
    application.stage = current.stage
    application.stage_changed_at = current.stage_changed_at
    if expected_stage is not None and current.stage != expected_stage:
        return None
    if reference and current.events.filter(source=source, reference=reference).exists():
        return None
    if current.stage == stage:
        return None
    _baseline(current)
    event = ApplicationEvent.objects.create(
        application=current, from_stage=current.stage, to_stage=stage, source=source,
        actor=actor, reason=reason, reference=reference,
    )
    current.stage = stage
    current.stage_changed_at = event.created_at
    current.save(update_fields=['stage', 'stage_changed_at'])
    application.stage = current.stage
    application.stage_changed_at = current.stage_changed_at
    if stage == 'rejected' and queue_rejection_analysis:
        queue_analysis_for_application(current, wake_worker=False)
        queue_post_mortem_for_application(current, wake_worker=False)
        transaction.on_commit(launch_analysis_queue_worker, robust=True)
    elif stage == 'applied' and not current.followup_drafts.exists():
        # One automatic draft per application; later ones are requested by hand.
        queue_followup_for_application(current, wake_worker=False)
        transaction.on_commit(launch_analysis_queue_worker, robust=True)
    return event


def record_submission(application, *, actor, submitted_on, destination, confirmation_id,
                      resume=None, cover_letter=None):
    """Copy selected artifacts before committing; repeated form POSTs reuse the same record."""
    if actor.pk != application.owner_id:
        raise ValidationError('This application belongs to another user.')
    if submitted_on > timezone.localdate():
        raise ValidationError('The submission date cannot be in the future.')
    if not destination.strip() or len(destination) > 500:
        raise ValidationError('Enter a destination of at most 500 characters.')
    confirmation_id = uuid.UUID(str(confirmation_id))
    written_files = []
    try:
        with transaction.atomic():
            current = Application.objects.select_for_update().select_related('job_description').get(
                pk=application.pk, owner=actor,
            )
            existing = Submission.objects.filter(confirmation_id=confirmation_id).first()
            if existing:
                if existing.application_id != current.pk:
                    raise ValidationError('Invalid submission confirmation.')
                return existing
            if resume is not None:
                resume = TailoredResume.objects.select_for_update().filter(
                    pk=resume.pk, application=current, owner=actor,
                ).first()
                if resume is None:
                    raise ValidationError('Select a resume belonging to this application.')
                if resume.pdf_is_stale:
                    raise ValidationError('The selected resume PDF is out of date. Regenerate it before recording submission.')
            if cover_letter is not None:
                cover_letter = CoverLetter.objects.select_for_update().filter(
                    pk=cover_letter.pk, tailored_resume=resume, tailored_resume__owner=actor,
                ).first()
                if cover_letter is None:
                    raise ValidationError('Select a cover letter for the selected resume.')
                if (cover_letter.pdf_file and cover_letter.pdf_revision_number is not None
                        and cover_letter.pdf_revision_number != cover_letter.revision_number):
                    raise ValidationError('The cover-letter PDF is out of date. Render the current letter first.')
            jd = current.job_description
            snapshot = {'version': 1, 'job_description': {
                'id': jd.pk, 'title': jd.title, 'company': jd.company, 'content': jd.content, 'url': jd.url,
            }}
            submission = Submission(
                application=current, recorded_by=actor, submitted_on=submitted_on,
                destination=destination.strip(), confirmation_id=confirmation_id,
                resume=resume, cover_letter=cover_letter, snapshot=snapshot,
            )
            for key, document in [('resume', resume), ('cover_letter', cover_letter)]:
                if document is None:
                    continue
                snapshot[key] = {'id': document.pk, 'content': document.content,
                                 'model_used': document.model_used}
                snapshot[key]['revision_number'] = document.revision_number
                snapshot[key]['pdf_revision_number'] = document.pdf_revision_number
                if key == 'resume':
                    snapshot[key]['system_prompt'] = document.system_prompt
                    snapshot[key]['generation_inputs'] = document.generation_inputs
                if document.pdf_file:
                    try:
                        with document.pdf_file.open('rb') as original:
                            data = original.read()
                    except OSError as exc:
                        raise ValidationError('A selected PDF is missing. Regenerate it before recording submission.') from exc
                    field = getattr(submission, key + '_pdf')
                    field.save(f'{confirmation_id}_{key}.pdf', ContentFile(data), save=False)
                    written_files.append((field.storage, field.name))
                    snapshot[key]['pdf_sha256'] = hashlib.sha256(data).hexdigest()
            _baseline(current)
            submission.save()
            # Recording an older submission must not move an interview/rejected application backwards.
            if current.stage in ('saved', 'resume_ready'):
                transition_application(current, 'applied', source='submission', actor=actor,
                                       reason=f'Submission recorded for {submitted_on}.',
                                       reference=str(confirmation_id))
            return submission
    except Exception:
        for storage, name in written_files:
            storage.delete(name)
        raise
