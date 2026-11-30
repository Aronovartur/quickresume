"""
Automatic tailored-resume generation queue.

Assigning a master resume to an Application (see set_application_master_
resume, called from resume/views.py:application_set_master_resume) pushes it
onto a FIFO queue processed by a single background worker subprocess — see
resume/management/commands/process_resume_queue.py for the consumer and
surveillance/services/job_runner.py:launch_resume_queue_worker for how it's
spawned. There's no separate queue table: Application.generation_status ==
'queued', ordered oldest-first by queued_at, IS the queue.
"""
from django.utils import timezone

from workers.services.runner import launch_resume_queue_worker


def set_application_master_resume(application, master_resume):
    """
    Set (or clear) an application's master resume. Assigning one — from
    empty, or switching to a different one — pushes it onto the FIFO
    auto-generation queue, behind items already waiting. Clearing it back to none pulls
    the application back out of the queue if generation hadn't started yet.
    """
    new_id = master_resume.pk if master_resume else None
    changed = application.master_resume_id != new_id
    application.master_resume = master_resume

    if not changed:
        application.save(update_fields=['master_resume'])
        return

    if master_resume is not None:
        application.generation_status = 'queued'
        application.generation_error = ''
        application.queued_at = timezone.now()
        application.save(update_fields=[
            'master_resume', 'generation_status', 'generation_error', 'queued_at',
        ])
        launch_resume_queue_worker()
    else:
        update_fields = ['master_resume']
        # Only a not-yet-started item can be pulled back out of the queue —
        # one already being generated keeps running against the master
        # resume it was claimed with.
        if application.generation_status == 'queued':
            application.generation_status = ''
            application.queued_at = None
            update_fields += ['generation_status', 'queued_at']
        application.save(update_fields=update_fields)
