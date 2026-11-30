"""Human review of immutable draft lines. These hints do not establish factual truth."""
import hashlib
import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from resume.models import CandidateEvidence, MasterResume, ResumeClaimApproval, ResumeClaimReview, TailoredResume
from resume.services.revisions import _ensure_revision


def claims(content):
    rows = []
    for number, line in enumerate(content.splitlines(), 1):
        text = line.strip()
        if not text or text.startswith('## ') or text in ('---', '***'):
            continue
        hints = []
        if re.search(r'\d', text):
            hints.append('Check every number and date against its source and context.')
        if re.search(r'\b(certifi\w*|degree|bachelor\w*|master\w*|ph\.?d|diploma|clearance|licensed)\b', text, re.I):
            hints.append('Check credential, issuer and completion/status details.')
        if text.startswith(('-', '*', '•')) and not re.search(r'\d', text):
            hints.append('Is there a documented outcome or metric? If unknown, keep this qualitative.')
        rows.append({'number': number, 'text': text, 'hints': hints})
    return rows


@transaction.atomic
def add_evidence(owner, *, title, statement, master_id=None, quote='', supersedes_id=None):
    title, statement = title.strip(), statement.strip()
    if not title or not statement or len(title) > 200:
        raise ValidationError('Provide a title (up to 200 characters) and a factual statement.')
    previous = None
    if supersedes_id:
        previous = CandidateEvidence.objects.select_for_update().filter(pk=supersedes_id, owner=owner).first()
        if not previous or previous.corrections.exists():
            raise ValidationError('This evidence was already corrected or is unavailable. Reload the library.')
    source = {'kind': 'self_attested'}
    if master_id:
        master = MasterResume.objects.filter(pk=master_id, owner=owner).first()
        if not master or not quote.strip() or quote not in master.content:
            raise ValidationError('The excerpt must exactly match text in your selected source resume.')
        start = master.content.index(quote)
        source = {'kind': 'source_excerpt', 'master_id': master.pk, 'name': master.name,
                  'content': master.content, 'hash': hashlib.sha256(master.content.encode('utf-8')).hexdigest(),
                  'quote': quote, 'start': start, 'end': start + len(quote)}
    elif quote:
        raise ValidationError('Select the source resume for this excerpt.')
    return CandidateEvidence.objects.create(owner=owner, title=title, statement=statement, source=source, supersedes=previous)


def _locked_revision(owner, resume_id, version):
    current = TailoredResume.objects.select_for_update().get(pk=resume_id, owner=owner)
    if current.revision_number != version:
        raise ValidationError('The draft changed. Reload and review the current revision.')
    return _ensure_revision(current)


@transaction.atomic
def review_claim(owner, resume_id, *, version, line_number, rationale, evidence_id=None):
    revision = _locked_revision(owner, resume_id, version)
    if ResumeClaimApproval.objects.filter(revision=revision).exists():
        raise ValidationError('This review is approved and frozen. Edit the draft to start a new revision.')
    claim = next((row for row in claims(revision.content) if row['number'] == line_number), None)
    if not claim or not rationale.strip():
        raise ValidationError('Select a draft claim and explain why it is accurate, including any flagged details.')
    snapshot = {'kind': 'self_attested'}
    if evidence_id:
        evidence = CandidateEvidence.objects.select_for_update().filter(pk=evidence_id, owner=owner).first()
        if not evidence or evidence.corrections.exists():
            raise ValidationError('Choose current evidence from your library.')
        snapshot = {'kind': 'library', 'id': evidence.pk, 'title': evidence.title,
                    'statement': evidence.statement, 'source': evidence.source}
    ResumeClaimReview.objects.update_or_create(revision=revision, line_number=line_number,
        defaults={'claim': claim['text'], 'evidence_snapshot': snapshot, 'rationale': rationale.strip(),
                  'reviewed_at': timezone.now()})


@transaction.atomic
def approve_claims(owner, resume_id, *, version):
    revision = _locked_revision(owner, resume_id, version)
    rows = claims(revision.content)
    reviews = {r.line_number: r for r in revision.claim_reviews.all()}
    if not rows or any(row['number'] not in reviews or reviews[row['number']].claim != row['text'] for row in rows):
        raise ValidationError('Review every claim before approving this revision.')
    existing = ResumeClaimApproval.objects.filter(revision=revision).first()
    if existing:
        return existing
    evidence_ids = sorted({r.evidence_snapshot['id'] for r in reviews.values() if r.evidence_snapshot.get('kind') == 'library'})
    evidence = list(CandidateEvidence.objects.select_for_update().filter(pk__in=evidence_ids, owner=owner).order_by('pk'))
    if len(evidence) != len(evidence_ids) or any(item.corrections.exists() for item in evidence):
        raise ValidationError('Linked evidence was corrected. Review affected claims with current evidence before approval.')
    return ResumeClaimApproval.objects.create(revision=revision)


MAX_GENERATION_EVIDENCE = 20
MAX_EVIDENCE_PROMPT_CHARS = 32000


def evidence_prompt_records(snapshots):
    """Send only selected statements and excerpts, never whole archived resumes."""
    return [{'id': item['id'], 'title': item['title'], 'statement': item['statement'],
             'source_kind': item['source'].get('kind', 'self_attested'),
             'source_excerpt': item['source'].get('quote', '')} for item in snapshots]


def generation_evidence(owner, evidence_ids=None):
    """Resolve explicit selections before provider work; snapshot immutable versions."""
    import json
    ids = list(evidence_ids or [])
    if len(ids) > MAX_GENERATION_EVIDENCE or any(type(pk) is not int or pk < 1 for pk in ids):
        raise ValidationError(f'Select up to {MAX_GENERATION_EVIDENCE} current evidence entries.')
    ids = list(dict.fromkeys(ids))
    items = {item.pk: item for item in CandidateEvidence.objects.filter(owner=owner, pk__in=ids, corrections__isnull=True)}
    if len(items) != len(ids):
        raise ValidationError('Selected evidence is unavailable or was corrected. Select current evidence and generate again.')
    snapshots = [{'id': pk, 'title': items[pk].title, 'statement': items[pk].statement,
                  'source': items[pk].source, 'created_at': items[pk].created_at.isoformat()} for pk in ids]
    if len(json.dumps(evidence_prompt_records(snapshots), ensure_ascii=False)) > MAX_EVIDENCE_PROMPT_CHARS:
        raise ValidationError('Selected evidence is too large. Choose fewer or shorter evidence entries (32,000 characters maximum).')
    return snapshots
