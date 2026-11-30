"""
Automatic gap-analysis and post-mortem queues.

An Application moving into the 'rejected' stage (see
resume/views.py:application_move_stage) pushes an AnalysisRun (gap
analysis) and a PostMortem (rejection retrospective) onto FIFO queues
processed by a single background worker subprocess — see
analysis/management/commands/process_analysis_queue.py for the consumer and
surveillance/services/job_runner.py:launch_analysis_queue_worker for how
it's spawned. There's no separate queue table: each model's status ==
'queued', ordered oldest-first by queued_at, IS its queue (same shape as
resume/services/queue.py's use of Application itself).
"""
from django.utils import timezone

from workers.services.runner import launch_analysis_queue_worker

from ..models import AnalysisRun, FollowUpDraft, PostMortem
from .followup import default_send_after, followup_enabled
from .post_mortem import postmortem_enabled
from .suggestions import gap_analysis_enabled


def queue_analysis_for_application(application, *, wake_worker=True):
    """
    Create a queued AnalysisRun for this application's (master_resume,
    job_description) pair and wake the queue worker. No-ops if the
    application has no master resume assigned — there's nothing to run gap
    analysis against — or if the owner has not turned gap analysis on.
    """
    if not gap_analysis_enabled(application.owner):
        return None
    if application.master_resume_id is None:
        return None

    run = AnalysisRun.objects.create(
        owner=application.owner,
        master_resume=application.master_resume,
        job_description=application.job_description,
        status=AnalysisRun.STATUS_QUEUED,
        queued_at=timezone.now(),
    )
    if wake_worker:
        launch_analysis_queue_worker()
    return run


def queue_post_mortem_for_application(application, *, wake_worker=True):
    """
    Create a queued PostMortem for this application and wake the queue
    worker. Unlike queue_analysis_for_application there's no master-resume
    precondition — even a resume-less application yields process lessons.
    No-ops (returning the existing row) if a post mortem for this
    application is already waiting or in flight, so dragging a card out of
    and back into 'rejected' doesn't pay for the same analysis twice. Returns None for a
    user who has not turned post mortems on in Settings, since each one is a paid model call.
    """
    if not postmortem_enabled(application.owner):
        return None
    pending = application.post_mortems.filter(
        status__in=[PostMortem.STATUS_QUEUED, PostMortem.STATUS_GENERATING],
    ).first()
    if pending is not None:
        return pending

    post_mortem = PostMortem.objects.create(
        owner=application.owner,
        application=application,
        status=PostMortem.STATUS_QUEUED,
        queued_at=timezone.now(),
    )
    if wake_worker:
        launch_analysis_queue_worker()
    return post_mortem


def queue_followup_for_application(application, *, wake_worker=True):
    """
    Create a queued FollowUpDraft and wake the queue worker. Returns the existing row
    instead if one is already waiting or in flight, so a stage bounce or a double click
    doesn't pay for the same research twice. Does nothing for an application without a
    company name, since there is no one to research, and for a user who has not turned
    follow-up drafts on in Settings, since each one spends search and model credits.
    """
    if not followup_enabled(application.owner) or not application.job_description.company.strip():
        return None
    pending = application.followup_drafts.filter(
        status__in=[FollowUpDraft.STATUS_QUEUED, FollowUpDraft.STATUS_GENERATING],
    ).first()
    if pending is not None:
        return pending

    draft = FollowUpDraft.objects.create(
        owner=application.owner,
        application=application,
        status=FollowUpDraft.STATUS_QUEUED,
        send_after=default_send_after(),
        queued_at=timezone.now(),
    )
    if wake_worker:
        launch_analysis_queue_worker()
    return draft
