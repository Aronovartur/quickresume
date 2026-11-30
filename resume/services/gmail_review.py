"""Explicit, audited application decisions. Sync never applies a proposal."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from resume.models import Application, AppSettings, ApplicationLogEntry, GmailConnection, GmailUpdateProposal
from .applications import transition_application
from .gmail import EMAIL_TARGET_STAGES, GmailClient, REJECTED_LABEL_NAME

STAGE_ORDER = ['saved', 'resume_ready', 'applied', 'phone_screen', 'interview', 'offer', 'rejected', 'ghosted']


@transaction.atomic
def accept_proposal(proposal_id, user, application_id, stage, expected_state, allow_regression=False):
    proposal = GmailUpdateProposal.objects.select_for_update().get(pk=proposal_id, owner=user)
    if proposal.status == 'accepted':
        return proposal
    if proposal.status != 'pending':
        raise ValidationError('This review is already closed.')
    app = Application.objects.select_for_update().get(pk=application_id, owner=user)
    if expected_state != [app.stage, app.stage_changed_at.isoformat()]:
        raise ValidationError('The application changed since you opened this review. Reload and review its current stage.')
    if stage not in EMAIL_TARGET_STAGES:
        raise ValidationError('Choose a supported email update stage.')
    if STAGE_ORDER.index(stage) < STAGE_ORDER.index(app.stage) and not allow_regression:
        raise ValidationError('This moves the application backwards. Confirm the regression explicitly.')
    event = transition_application(app, stage, source='gmail', actor=user,
        reason=f'{proposal.summary}\n{proposal.rationale}'.strip(), reference=f'gmail-review:{proposal.pk}')
    ApplicationLogEntry.objects.create(application=app, content=f'Gmail review accepted: {proposal.summary or proposal.rationale} ("{proposal.subject}")')
    proposal.application = app
    proposal.accepted_stage = stage
    proposal.accepted_event = event
    proposal.status = 'accepted'
    proposal.decided_at = timezone.now()
    if stage == 'rejected':
        proposal.label_rejection = AppSettings.get('gmail_label_rejections', '', user=user) == '1'
        proposal.archive_rejection = AppSettings.get('gmail_archive_rejections', '', user=user) == '1'
    if proposal.label_rejection or proposal.archive_rejection:
        proposal.filing_status = 'pending'
        transaction.on_commit(lambda: file_proposal(proposal.pk, user), robust=True)
    proposal.save()
    return proposal


@transaction.atomic
def dismiss_proposal(proposal_id, user):
    proposal = GmailUpdateProposal.objects.select_for_update().get(pk=proposal_id, owner=user)
    if proposal.status not in ('pending', 'dismissed'):
        raise ValidationError('Only a pending review can be dismissed.')
    if proposal.status == 'pending':
        proposal.status = 'dismissed'
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=['status', 'decided_at'])
    return proposal


@transaction.atomic
def undo_proposal(proposal_id, user):
    proposal = GmailUpdateProposal.objects.select_for_update().get(pk=proposal_id, owner=user)
    if proposal.status == 'undone':
        return proposal
    if proposal.status != 'accepted' or not proposal.application_id:
        raise ValidationError('Only an accepted update with an existing application can be undone.')
    app = Application.objects.select_for_update().get(pk=proposal.application_id, owner=user)
    event = proposal.accepted_event
    if event:
        if app.events.first().pk != event.pk or app.stage != event.to_stage:
            raise ValidationError('A newer stage event exists. Undo would overwrite later work; make a manual correction instead.')
        proposal.undo_event = transition_application(app, event.from_stage, source='gmail', actor=user,
            reason=f'Undo accepted Gmail review #{proposal.pk}.', reference=f'gmail-review-undo:{proposal.pk}', expected_stage=event.to_stage, queue_rejection_analysis=False)
    proposal.status = 'undone'
    if proposal.filing_status == 'pending':
        proposal.filing_status = 'skipped'
    proposal.save(update_fields=['status', 'undo_event', 'filing_status'])
    return proposal


def file_proposal(proposal_id, user):
    # A claim prevents duplicate decision submissions from starting two filing calls.
    claimed = GmailUpdateProposal.objects.filter(pk=proposal_id, owner=user, status='accepted', filing_status='pending').update(filing_status='running')
    if not claimed:
        return
    proposal = GmailUpdateProposal.objects.get(pk=proposal_id, owner=user)
    try:
        connection = GmailConnection.objects.get(user=user, email_address=proposal.email_address)
        client = GmailClient(connection)
        labels = [client.get_or_create_label(REJECTED_LABEL_NAME)] if proposal.label_rejection else []
        client.file_message(proposal.gmail_message_id, labels, archive=proposal.archive_rejection)
    except Exception as exc:
        GmailUpdateProposal.objects.filter(pk=proposal.pk).update(filing_status='failed', filing_error=str(exc)[:2000])
    else:
        GmailUpdateProposal.objects.filter(pk=proposal.pk).update(filing_status='completed', filing_error='')
