"""
Draft of a polite "please delete my application data" email for a rejected application.

Deterministic on purpose: no model call, no web search, no cost. The text is a fixed template
filled with facts already on the application (company, role, applied date, the user's name),
so it cannot invent anything and is the same every time. Nothing here sends mail; the
candidate reviews it and sends it from their own mail client.

The recipient is left for the candidate to fill in. The only address ever offered is
privacy@<domain>, and only when the company's own domain is already stored in Companies;
it is a guess, labelled as such, not a verified mailbox.
"""
import re
from datetime import timedelta
from email.utils import parseaddr

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q

from resume.models import GmailUpdateProposal
from surveillance.services.company_discovery import extract_domain

from .followup import _applied_on, _ascii_letters, _is_company_domain, known_company_domain

SUBJECT_TEMPLATE = 'Request to delete my application data: {title}'

BODY_TEMPLATE = (
    'Hello {company} team,\n'
    '\n'
    'Thank you for considering me for the {title} position, which I applied for on {applied_on}. '
    'I understand it did not work out this time, and I appreciate the time your team spent on '
    'my application.\n'
    '\n'
    'For privacy reasons, I am writing to ask that you delete the personal information from my '
    'application, including my resume, contact details and any notes about me, from your '
    'applicant tracking system, talent pool and any service providers that hold it for you. '
    'I am in Ontario, so I am making this request under PIPEDA, and I withdraw my consent for '
    '{company} to keep my information. If there is a form or a different contact you would '
    'like me to use, please point me to it and I will resubmit right away.\n'
    '\n'
    'If any records must be kept for legal reasons, please let me know which ones and for how '
    'long. I remain interested in {company}, and if a role comes up later I will apply fresh.\n'
    '\n'
    'Please confirm by reply once the deletion is complete. Thank you for your help, and I wish '
    'the team all the best.\n'
    '\n'
    'Thank you,\n'
    '{name}'
)


REMINDER_DELAY_DAYS = 30

REMINDER_SUBJECT_TEMPLATE = 'Follow-up: request to delete my application data: {title}'

REMINDER_BODY_TEMPLATE = (
    'Hello {company} team,\n'
    '\n'
    'On {sent_on} I wrote to ask that you delete the personal information from my application '
    'for the {title} position, and I have not yet received a reply. I know requests like this can '
    'get lost, so I am following up in case it was missed.\n'
    '\n'
    'Under PIPEDA I withdrew my consent for {company} to keep my information, and I would '
    'appreciate a reply confirming deletion within the next two weeks. If you cannot delete '
    'everything, please tell me what is retained and why. If this should go to someone else, '
    'please forward it or let me know who.\n'
    '\n'
    'If I do not hear back, I may raise the matter with the Office of the Privacy Commissioner '
    'of Canada, but I would much prefer to resolve it with you directly.\n'
    '\n'
    'Thank you for your help.\n'
    '\n'
    '{name}'
)


def reminder_due_on(sent_on):
    """The first day the reminder is worth sending, given the date the request went out."""
    return sent_on + timedelta(days=REMINDER_DELAY_DAYS)


def draft_deletion_reminder(application, user, sent_on):
    """Dict with subject and body for the firmer follow-up to an unanswered request."""
    jd = application.job_description
    title = jd.title.strip() or 'open'
    return {
        'subject': REMINDER_SUBJECT_TEMPLATE.format(title=title),
        'body': REMINDER_BODY_TEMPLATE.format(
            company=jd.company.strip() or 'your company',
            title=title,
            sent_on=f'{sent_on:%B %-d, %Y}',
            name=user.get_full_name() or '[Your name]',
        ),
    }


# Guessed mailboxes, none verified. The first is the addressee; the rest are CC'd so that
# whichever one exists reaches someone. Kept short because each wrong guess bounces.
TO_LOCAL = 'privacy'
CC_LOCALS = ('careers',)
MAX_RECIPIENTS = 6


# Hosts that send hiring mail on a company's behalf, or are free mail: a sender there says
# nothing about the company's own domain.
_MAIL_VENDOR_DOMAINS = {
    'greenhouse-mail.io', 'myworkday.com', 'workday.com', 'icims.com', 'jobvite.com', 'taleo.net',
    'successfactors.com', 'successfactors.eu', 'breezy.hr', 'jazzhr.com', 'applytojob.com',
    'recruitee.com', 'teamtailor.com', 'pinpointhq.com', 'eightfold.ai', 'phenompeople.com',
    'paylocity.com', 'ultipro.com', 'dayforce.com', 'gmail.com', 'googlemail.com', 'outlook.com',
    'hotmail.com', 'yahoo.com', 'icloud.com', 'proton.me', 'protonmail.com',
}
_SECOND_LEVEL_LABELS = {'co', 'com', 'org', 'net', 'gov', 'ac', 'edu'}


def registrable_domain(host):
    """
    mail.talent.acme.com -> acme.com, and mail.acme.co.uk -> acme.co.uk. A heuristic without a
    public-suffix list: the last two labels, or three when the second-last is co/com/org/etc.
    under a two-letter country code.
    """
    labels = [label for label in (host or '').lower().strip('.').split('.') if label]
    if len(labels) <= 2:
        return '.'.join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_LABELS:
        return '.'.join(labels[-3:])
    return '.'.join(labels[-2:])


def _usable_company_domain(domain):
    return bool(domain) and _is_company_domain(domain) and not any(
        domain == d or domain.endswith(f'.{d}') for d in _MAIL_VENDOR_DOMAINS
    )


def _looks_like_company(domain, company):
    """The domain's name shares its text with the company name (acme.com for Acme Corp)."""
    label, name = _ascii_letters(domain.split('.')[0]), _ascii_letters(company)
    return len(label) >= 3 and len(name) >= 3 and (label in name or name in label)


def sender_domain(application):
    """
    The company's domain as seen in mail the Gmail scan already matched to this application,
    newest first: the rejection or interview email's sender. Skipped when the sender is a hiring
    platform, free mail, or a domain unrelated to the company (e.g. a staffing agency), because
    privacy@ there would reach the wrong organisation.
    """
    company = application.job_description.company.strip()
    if not company:
        return ''
    proposals = GmailUpdateProposal.objects.filter(
        Q(application=application) | Q(suggested_application_id=application.pk),
        owner=application.owner,
    ).order_by('-received_at')
    for proposal in proposals:
        host = parseaddr(proposal.sender)[1].rpartition('@')[2]
        domain = registrable_domain(host)
        if _usable_company_domain(domain) and _looks_like_company(domain, company):
            return domain
    return ''


def company_domain(application):
    """
    The company's own mail domain, most trustworthy first: the sender of a scanned email about
    this application, then a stored Company, then the job posting's host.
    """
    jd = application.job_description
    domain = sender_domain(application)
    if not domain and jd.company.strip():
        domain = registrable_domain(known_company_domain(jd.company.strip()))
    if not domain and jd.url:
        candidate = registrable_domain(extract_domain(jd.url))
        domain = candidate if _is_company_domain(candidate) else ''
    return domain


def guess_recipients(application):
    """(to, [cc...]) guessed from the company domain, or ('', []) when there is none."""
    domain = company_domain(application)
    if not domain:
        return '', []
    return f'{TO_LOCAL}@{domain}', [f'{local}@{domain}' for local in CC_LOCALS]


def parse_addresses(text):
    """
    Split a comma/semicolon/space separated string into unique, valid, lowercased addresses.
    Raises ValueError naming the first bad one, so a typo never sends a partial email.
    """
    found = []
    for token in re.split(r'[,;\s]+', text or ''):
        token = token.strip().lower()
        if not token:
            continue
        try:
            validate_email(token)
        except ValidationError:
            raise ValueError(f'"{token}" is not a valid email address.')
        if token not in found:
            found.append(token)
    return found


def draft_deletion_request(application, user):
    """Dict with subject, body, recipient (maybe '') for this application."""
    jd = application.job_description
    company = jd.company.strip() or 'your company'
    title = jd.title.strip() or 'open'
    body = BODY_TEMPLATE.format(
        company=company,
        title=title,
        applied_on=f'{_applied_on(application):%B %-d, %Y}',
        name=user.get_full_name() or '[Your name]',
    )
    to, cc = guess_recipients(application)
    return {
        'subject': SUBJECT_TEMPLATE.format(title=title),
        'body': body,
        'recipient': to,
        'cc': cc,
        'cc_text': ', '.join(cc),
    }
