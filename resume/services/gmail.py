"""
Gmail connector: OAuth2 linking + scanning the inbox for application-status
emails and proposing application updates for explicit owner review.
Classification reuses the existing model integration.
"""
import base64
import json
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from email.message import EmailMessage
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.utils import timezone
from django.utils.html import strip_tags

# Kept as a local constant (rather than importing generation.QA_FALLBACK_MODEL)
# so sync_gmail.py — a standalone cron/timer command — never has to pull in the
# PDF-generation stack (and its weasyprint/GTK dependency) just for this string.
DEFAULT_MODEL = 'meta-llama/llama-3.2-3b-instruct:free'

GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GMAIL_API_BASE = 'https://gmail.googleapis.com/gmail/v1/users/me'
# Modify scope supports optional filing only after the user accepts a rejection.
GMAIL_SCOPE = 'https://www.googleapis.com/auth/gmail.modify'
# Nested under "QuickResume" in the label list; Gmail creates the nesting
# implicitly from the "/" in the name, no parent label needs to exist first.
REJECTED_LABEL_NAME = 'QuickResume/Rejected'

# How far back the very first sync looks (no last_synced_at yet). Only matters
# once per connection — every sync after that only looks at mail since the
# previous one, which is what an automated/cron-triggered sync_gmail run does.
INITIAL_LOOKBACK_DAYS = 3
# Gmail's `after:` search operator only has day granularity — widen the query
# window by this much and then filter precisely by internalDate ourselves.
QUERY_MARGIN_DAYS = 1
MAX_MESSAGES_PER_SYNC = 100
# How many emails go into a single classification request. Keeps the LLM call
# count down (fewer, larger requests instead of one per email) without letting
# any one prompt grow unbounded.
CLASSIFY_BATCH_SIZE = 5
# Stages an email is allowed to move an application to. 'saved' (pre-application)
# and 'ghosted' (user-initiated, never inferred from an email) are excluded.
EMAIL_TARGET_STAGES = {'applied', 'phone_screen', 'interview', 'offer', 'rejected'}

CLASSIFY_SYSTEM_PROMPT = """You triage a job-application inbox in batches. You will be given a list \
of the user's open applications (id, company, title, current stage) and a numbered list of emails \
(from, subject, body).

For EACH email, decide whether it is a status update about ONE of the listed applications, and if \
so what its new stage should be.

Return ONLY a JSON array with exactly one object per email, IN THE SAME ORDER the emails were given \
(the array length must match the number of emails). Each object has exactly these keys:
- "application_id": the integer id of the matching application, or null if this email is not about \
any of the listed applications (e.g. a newsletter, an unrelated email, a job alert for a role not \
in the list, or a status update for a role already past this stage).
- "new_stage": one of "applied", "phone_screen", "interview", "offer", "rejected" — or null if no \
stage change applies. Only move a stage FORWARD from the one shown for that application, except \
"rejected" which can apply from any stage. Never output "rejected" for a generic application-received \
acknowledgment — only for an actual rejection/decline.
- "summary": a short 1-2 sentence PLAIN-LANGUAGE SUMMARY of what this specific email actually says, \
written in your own words for a log entry on the application (e.g. "Recruiter confirmed a 30-minute \
phone screen for Tuesday at 2pm with hiring manager Jane Doe."). Never quote the email verbatim or \
paste raw text from it — always paraphrase. Use "" if application_id is null.
- "reasoning": one short sentence explaining the new_stage decision (why it changed, or why it \
stayed the same). Use "" if application_id is null.

Never wrap the JSON in markdown code fences or add any extra text."""


def get_authorization_url(redirect_uri, state):
    params = {
        'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': GMAIL_SCOPE,
        'access_type': 'offline',
        'prompt': 'consent',
        'state': state,
    }
    return f'{GOOGLE_AUTH_URL}?{urlencode(params)}'


def _token_request(data):
    payload = {
        'client_id': settings.GOOGLE_OAUTH_CLIENT_ID,
        'client_secret': settings.GOOGLE_OAUTH_CLIENT_SECRET,
        **data,
    }
    try:
        response = requests.post(GOOGLE_TOKEN_URL, data=payload, timeout=20)
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f'[Google] Network error reaching the token endpoint: {e}')

    if not response.ok:
        try:
            detail = response.json().get('error_description') or response.json().get('error', '')
        except Exception:
            detail = response.text[:200]
        raise RuntimeError(f'[Google] Token request failed ({response.status_code}): {detail}')

    return response.json()


def exchange_code_for_tokens(code, redirect_uri):
    return _token_request({
        'code': code,
        'redirect_uri': redirect_uri,
        'grant_type': 'authorization_code',
    })


def refresh_access_token(refresh_token):
    return _token_request({
        'refresh_token': refresh_token,
        'grant_type': 'refresh_token',
    })


def get_profile_email(access_token):
    response = requests.get(
        f'{GMAIL_API_BASE}/profile',
        headers={'Authorization': f'Bearer {access_token}'},
        timeout=15,
    )
    response.raise_for_status()
    return response.json().get('emailAddress', '')


class GmailClient:
    """Wraps one user's GmailConnection, refreshing the access token on demand."""

    def __init__(self, connection):
        self.connection = connection
        self._ensure_valid_token()

    def _ensure_valid_token(self):
        conn = self.connection
        expires_soon = (
            not conn.token_expires_at
            or conn.token_expires_at <= timezone.now() + timedelta(seconds=60)
        )
        if not expires_soon:
            return
        if not conn.refresh_token:
            raise RuntimeError('Gmail connection has no refresh token — reconnect Gmail in Settings.')
        try:
            data = refresh_access_token(conn.refresh_token)
        except RuntimeError:
            raise RuntimeError(
                'Gmail token refresh failed — the connection likely needs to be reconnected in Settings.'
            )
        conn.access_token = data['access_token']
        conn.token_expires_at = timezone.now() + timedelta(seconds=data.get('expires_in', 3600))
        conn.save(update_fields=['access_token', 'token_expires_at'])

    def _headers(self):
        return {'Authorization': f'Bearer {self.connection.access_token}'}

    def list_message_ids(self, query, max_results=MAX_MESSAGES_PER_SYNC):
        ids = []
        page_token = None
        while len(ids) < max_results:
            params = {'q': query, 'maxResults': min(100, max_results - len(ids))}
            if page_token:
                params['pageToken'] = page_token
            response = requests.get(
                f'{GMAIL_API_BASE}/messages', headers=self._headers(), params=params, timeout=20,
            )
            response.raise_for_status()
            data = response.json()
            ids.extend(m['id'] for m in data.get('messages', []))
            page_token = data.get('nextPageToken')
            if not page_token:
                break
        return ids

    def get_message(self, message_id):
        response = requests.get(
            f'{GMAIL_API_BASE}/messages/{message_id}',
            headers=self._headers(), params={'format': 'full'}, timeout=20,
        )
        response.raise_for_status()
        return _parse_message(response.json())

    def get_or_create_label(self, name):
        response = requests.get(f'{GMAIL_API_BASE}/labels', headers=self._headers(), timeout=15)
        response.raise_for_status()
        for label in response.json().get('labels', []):
            if label['name'] == name:
                return label['id']

        response = requests.post(
            f'{GMAIL_API_BASE}/labels', headers=self._headers(), timeout=15,
            json={
                'name': name,
                'labelListVisibility': 'labelShow',
                'messageListVisibility': 'show',
            },
        )
        response.raise_for_status()
        return response.json()['id']

    def move_to_label(self, message_id, label_id):
        """Add label_id and remove INBOX, so the message leaves the inbox and
        shows up filed under that label — the closest Gmail equivalent to a folder."""
        response = requests.post(
            f'{GMAIL_API_BASE}/messages/{message_id}/modify',
            headers=self._headers(), timeout=15,
            json={'addLabelIds': [label_id], 'removeLabelIds': ['INBOX']},
        )
        response.raise_for_status()


    def send_message(self, to, cc, subject, body):
        """
        Send a plain-text email from the linked account (the gmail.modify scope allows it) and
        return Gmail's message id. Gmail fills in From. Raises RuntimeError on any failure, with
        nothing sent, so the caller can report it and leave its own state untouched.
        """
        message = EmailMessage()
        message['To'] = ', '.join(to)
        if cc:
            message['Cc'] = ', '.join(cc)
        message['Subject'] = subject
        message.set_content(body)
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        try:
            response = requests.post(
                f'{GMAIL_API_BASE}/messages/send', headers=self._headers(), json={'raw': raw}, timeout=20,
            )
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f'[Gmail] Network error while sending: {e}')
        if not response.ok:
            raise RuntimeError(f'[Gmail] Send failed ({response.status_code}): {response.text[:200]}')
        return response.json().get('id', '')

    def file_message(self, message_id, label_ids, *, archive=False):
        response = requests.post(
            f'{GMAIL_API_BASE}/messages/{message_id}/modify', headers=self._headers(), timeout=15,
            json={'addLabelIds': label_ids, 'removeLabelIds': ['INBOX'] if archive else []},
        )
        response.raise_for_status()


def _decode_body(data):
    if not data:
        return ''
    padded = data + '=' * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode('utf-8', errors='replace')
    except Exception:
        return ''


def _find_body_text(payload):
    """Walk a Gmail message payload for the first text/plain part, falling
    back to text/html (stripped)."""
    if not payload:
        return ''

    mime_type = payload.get('mimeType', '')
    body_data = payload.get('body', {}).get('data')

    if mime_type == 'text/plain' and body_data:
        return _decode_body(body_data)

    html_fallback = ''
    if mime_type == 'text/html' and body_data:
        html_fallback = strip_tags(_decode_body(body_data))

    for part in payload.get('parts', []) or []:
        text = _find_body_text(part)
        if text:
            return text

    return html_fallback


def _parse_message(raw):
    headers = {h['name'].lower(): h['value'] for h in raw.get('payload', {}).get('headers', [])}
    body_text = _find_body_text(raw.get('payload', {})) or raw.get('snippet', '')
    internal_date_ms = int(raw.get('internalDate', '0') or 0)
    return {
        'id': raw['id'],
        'from': headers.get('from', ''),
        'subject': headers.get('subject', ''),
        'internal_date': datetime.fromtimestamp(internal_date_ms / 1000, tz=dt_timezone.utc),
        'body_text': body_text[:6000],
        'snippet': raw.get('snippet', ''),
    }


def _classify_emails_batch(user, messages, applications, model_id):
    """Classify up to CLASSIFY_BATCH_SIZE emails in a single OpenRouter call.
    Returns a list the same length as `messages`, in the same order — a
    missing or malformed entry from the model becomes a "no match" default
    rather than dropping the whole batch."""
    from resume.models import APIUsage
    from resume.services.openrouter import OpenRouterService

    app_lines = '\n'.join(
        f"- id={a.pk}: {a.job_description.company or 'Unknown company'} — "
        f"{a.job_description.title} (current stage: {a.get_stage_display()})"
        for a in applications
    )
    email_blocks = '\n\n---\n\n'.join(
        f"[{i}]\nFrom: {message['from']}\nSubject: {message['subject']}\n\n{message['body_text']}"
        for i, message in enumerate(messages, start=1)
    )
    user_content = (
        f"OPEN APPLICATIONS:\n{app_lines}\n\n"
        f"EMAILS ({len(messages)} total, numbered — return exactly {len(messages)} results in order):\n\n"
        f"{email_blocks}"
    )

    service = OpenRouterService(user)
    result = service.ask(
        [
            {'role': 'system', 'content': CLASSIFY_SYSTEM_PROMPT},
            {'role': 'user', 'content': user_content},
        ],
        model_id,
        temperature=0.0,
        # Scaled per email in the batch: a few dozen tokens for the JSON answer
        # itself, plus headroom for reasoning models (e.g. openai/gpt-oss-120b)
        # that spend a chunk of the budget on hidden chain-of-thought before
        # ever writing the actual answer — too tight here means finish_reason
        # =length with nothing to show for it.
        max_tokens=350 * len(messages) + 500,
        timeout=45,
    )

    APIUsage.objects.create(
        owner=user,
        model=model_id,
        prompt_tokens=result['prompt_tokens'],
        completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'],
        purpose='gmail_sync_classification',
    )

    cleaned = re.sub(r'^```(?:json)?\s*|\s*```$', '', result['content'].strip()).strip()
    try:
        parsed = json.loads(cleaned)
    except (ValueError, TypeError):
        parsed = []
    if not isinstance(parsed, list):
        parsed = [parsed]

    default = {'application_id': None, 'new_stage': None, 'summary': '', 'reasoning': ''}
    return [
        parsed[i] if i < len(parsed) and isinstance(parsed[i], dict) else default
        for i in range(len(messages))
    ]


def sync_gmail_for_user(user, model_id):
    from resume.models import Application, GmailConnection, GmailProcessedMessage

    connection = GmailConnection.objects.filter(user=user).first()
    if connection is None or not connection.refresh_token:
        raise RuntimeError('Gmail is not connected — connect it in Settings first.')

    open_applications = list(
        Application.objects.filter(owner=user)
        .exclude(stage__in=['rejected', 'ghosted'])
        .select_related('job_description')
    )
    counts = {'scanned': 0, 'classified': 0, 'llm_calls': 0, 'updated': 0, 'logged': 0, 'moved': 0, 'proposed': 0}
    if not open_applications:
        return counts

    client = GmailClient(connection)
    since = connection.last_synced_at or (timezone.now() - timedelta(days=INITIAL_LOOKBACK_DAYS))
    query_since = since - timedelta(days=QUERY_MARGIN_DAYS)
    query = f'in:inbox after:{query_since.strftime("%Y/%m/%d")}'

    company_words = set()
    for app in open_applications:
        for phrase in (app.job_description.company, app.job_description.title):
            for word in (phrase or '').lower().split():
                word = ''.join(c for c in word if c.isalnum())
                if len(word) >= 4:
                    company_words.add(word)

    # dict.fromkeys rather than set(): Gmail's pageToken pagination can hand
    # back the same id across two pages (e.g. a message arriving mid-scan
    # shifts everything down a slot) — processing it twice in one run would
    # try to INSERT the same (connection, gmail_message_id) row twice below.
    message_ids = list(dict.fromkeys(client.list_message_ids(query)))
    sync_ran_at = timezone.now()

    # Pass 1: fetch + dedupe + cheap keyword prefilter, without calling the LLM yet.
    candidates = []
    for message_id in message_ids:
        if GmailProcessedMessage.objects.filter(
            connection=connection, gmail_message_id=message_id,
        ).exists():
            continue

        message = client.get_message(message_id)
        if message['internal_date'] <= since:
            continue

        counts['scanned'] += 1
        haystack = f"{message['from']} {message['subject']}".lower()
        if not any(word in haystack for word in company_words):
            GmailProcessedMessage.objects.get_or_create(connection=connection, gmail_message_id=message_id)
            continue

        candidates.append(message)

    counts['classified'] = len(candidates)

    # Pass 2: classify the filtered candidates CLASSIFY_BATCH_SIZE at a time —
    # far fewer model requests than one per email. Confident matches are
    # auto-accepted (unless disabled in Settings); regressions, unmatched and
    # ambiguous ones stay pending for manual review.
    from django.core.exceptions import ValidationError
    from resume.models import AppSettings
    from .gmail_review import accept_proposal
    auto_accept = AppSettings.get('gmail_auto_accept', '1', user=user) != '0'
    for batch_start in range(0, len(candidates), CLASSIFY_BATCH_SIZE):
        batch = candidates[batch_start:batch_start + CLASSIFY_BATCH_SIZE]
        counts['llm_calls'] += 1
        results = _classify_emails_batch(user, batch, open_applications, model_id)

        for message, result in zip(batch, results):
            try:
                app_id = int(result.get('application_id')) if result.get('application_id') is not None else None
            except (TypeError, ValueError):
                app_id = None
            def text_field(key):
                value = result.get(key)
                return value.strip()[:4000] if isinstance(value, str) else ''
            new_stage = text_field('new_stage').lower() or None
            summary = text_field('summary')
            reasoning = text_field('reasoning')
            matched_app = next((a for a in open_applications if a.pk == app_id), None) if app_id else None

            from django.db import transaction
            from resume.models import GmailUpdateProposal
            with transaction.atomic():
                _, created = GmailUpdateProposal.objects.get_or_create(
                    owner=user, email_address=connection.email_address, gmail_message_id=message['id'],
                    defaults={'application': matched_app, 'suggested_application_id': matched_app.pk if matched_app else None,
                              'observed_stage': matched_app.stage if matched_app else '',
                              'proposed_stage': new_stage if new_stage in EMAIL_TARGET_STAGES else '',
                              'sender': message['from'][:500], 'subject': message['subject'][:1000],
                              'summary': summary, 'rationale': reasoning,
                              'received_at': message['internal_date']},
                )
                GmailProcessedMessage.objects.get_or_create(
                    connection=connection, gmail_message_id=message['id'],
                    defaults={'application': matched_app, 'new_stage': new_stage if new_stage in EMAIL_TARGET_STAGES else ''},
                )
                counts['proposed'] += int(created)
                if created and matched_app and new_stage in EMAIL_TARGET_STAGES and auto_accept:
                    proposal = GmailUpdateProposal.objects.get(
                        owner=user, email_address=connection.email_address, gmail_message_id=message['id'])
                    try:
                        # Savepoint: a rejected auto-accept leaves the proposal pending for manual review.
                        with transaction.atomic():
                            matched_app.refresh_from_db(fields=['stage', 'stage_changed_at'])
                            accept_proposal(proposal.pk, user, matched_app.pk, new_stage,
                                            [matched_app.stage, matched_app.stage_changed_at.isoformat()])
                        counts['updated'] += 1
                    except ValidationError:
                        pass

    connection.last_synced_at = sync_ran_at
    connection.save(update_fields=['last_synced_at'])
    return counts
