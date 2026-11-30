"""
Research for, and drafting of, a follow-up email to a recruiter for one application.

Cheap by design: at most four Brave Web Search calls plus one utility-model call per draft.
Nothing here sends mail. The recipient is a best guess from public search snippets and the
address is built from a guessed company email pattern, so it is only ever shown for the
candidate to review, copy or open in their own mail client.

Anything checkable is done in code, not by the model:
  - the recipient must be named in a search snippet the model cites, and that snippet must
    mention the company, or the recipient is dropped (no invented people);
  - the email pattern comes from real addresses found on the company's domain when there are
    any, and only otherwise falls back to first.last, labelled as low confidence;
  - the address itself is assembled from the validated name, the pattern and the domain.
"""
import logging
import re
import unicodedata
from collections import Counter
from datetime import timedelta

from django.utils import timezone

from resume.models import AppSettings
from resume.services.openrouter import OPENROUTER_UTILITY_TIMEOUT, OpenRouterService
from surveillance.models import Company
from surveillance.services.brave_search import brave_search
from surveillance.services.company_discovery import EXCLUDED_DOMAINS, extract_domain
from surveillance.services.keys import get_brave_search_api_key

logger = logging.getLogger(__name__)

FOLLOWUP_DELAY_DAYS = 7
MAX_SNIPPETS = 24
RESUME_EXCERPT_CHARS = 2000

# Hosts that are never the company's own mail domain.
_NOT_COMPANY_DOMAINS = set(EXCLUDED_DOMAINS) | {
    'greenhouse.io', 'lever.co', 'ashbyhq.com', 'workable.com', 'myworkdayjobs.com',
    'smartrecruiters.com', 'bamboohr.com', 'rippling.com', 'facebook.com', 'twitter.com',
    'x.com', 'instagram.com', 'youtube.com', 'wikipedia.org', 'github.com', 'medium.com',
}

# Mailboxes that are not a person, so they say nothing about the personal-address pattern.
_GENERIC_LOCALS = {
    'info', 'hello', 'careers', 'career', 'jobs', 'job', 'hr', 'recruiting', 'recruitment',
    'talent', 'press', 'media', 'support', 'sales', 'contact', 'admin', 'office', 'team',
    'privacy', 'legal', 'billing', 'help', 'noreply', 'no-reply', 'webmaster', 'marketing',
}

PATTERNS = ('first.last', 'first_last', 'firstlast', 'flast', 'first')
_EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+')

FOLLOWUP_SYSTEM_PROMPT = (
    "You write a short follow-up email from a job candidate to a recruiter about an application "
    "they already submitted, and pick the most likely recipient from numbered web search results.\n\n"
    "INPUTS: [APPLICATION], [CANDIDATE], optional [RESUME EXCERPT] and [CANDIDATE LOG], and "
    "[SEARCH RESULTS] (numbered). Search results may be empty.\n\n"
    "RECIPIENT RULES:\n"
    "- Choose the person most likely to handle hiring for this role: a recruiter or talent "
    "acquisition person at this company first, otherwise the likely hiring manager for the "
    "role's team. Use ONLY a person whose name and title appear in a search result, and give "
    "the number of that result. If no result clearly shows a current person at this company, "
    "leave the recipient fields empty. Never guess a name.\n\n"
    "EMAIL RULES:\n"
    "- 80 to 130 words. Plain and direct, like a person wrote it. State the role and that they "
    "applied on the given date, add ONE specific, truthful reason from the resume excerpt that "
    "fits the role, and make one clear low-pressure ask (a quick update on timing or next steps).\n"
    "- Use only facts present in the inputs. Never invent a project, metric, referral, or prior "
    "conversation. If the log shows prior contact, reference it plainly.\n"
    "- No flattery, no filler ('I hope this finds you well', 'I am very excited'), no em dashes "
    "or en dashes.\n"
    "- Start the body with the literal token {{GREETING}} on its own line and end it with the "
    "literal token {{SIGNATURE}} on its own line. Do not write a greeting or name yourself.\n\n"
    "OUTPUT FORMAT (mandatory, nothing else):\n"
    "===RECIPIENT_NAME===\n<full name or empty>\n"
    "===RECIPIENT_TITLE===\n<their title or empty>\n"
    "===RECIPIENT_SOURCE===\n<search result number or empty>\n"
    "===SUBJECT===\n<subject line>\n"
    "===BODY===\n<email body>"
)

_SECTION_LABELS = {
    'RECIPIENT_NAME': 'recipient_name',
    'RECIPIENT_TITLE': 'recipient_title',
    'RECIPIENT_SOURCE': 'recipient_source',
    'SUBJECT': 'subject',
    'BODY': 'body',
}


def parse_followup(raw_content):
    """Parse '===SECTION===' output into the five fields; missing sections come back ''."""
    fields = {key: '' for key in _SECTION_LABELS.values()}
    buffers, current = {}, None
    for line in (raw_content or '').splitlines():
        stripped = line.strip()
        if stripped.startswith('===') and stripped.endswith('===') and len(stripped) > 6:
            current = _SECTION_LABELS.get(stripped.strip('=').strip().upper())
            if current is not None:
                buffers.setdefault(current, [])
            continue
        if current is not None:
            buffers[current].append(line)
    for key, lines in buffers.items():
        fields[key] = '\n'.join(lines).strip()
    return fields


def _ascii_letters(text):
    folded = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z]', '', folded.lower())


def build_email(name, pattern, domain):
    """first.last@domain etc. from a full name, or '' when the name or domain cannot support it."""
    parts = [_ascii_letters(p) for p in re.split(r'\s+', name.strip()) if _ascii_letters(p)]
    if len(parts) < 2 or not domain:
        return ''
    first, last = parts[0], parts[-1]
    local = {
        'first.last': f'{first}.{last}',
        'first_last': f'{first}_{last}',
        'firstlast': f'{first}{last}',
        'flast': f'{first[0]}{last}',
        'first': first,
    }.get(pattern)
    return f'{local}@{domain}' if local else ''


def infer_pattern(snippets, domain):
    """
    The personal-address shape seen on real `@domain` addresses in the snippets, or ''.
    Only the unambiguous shapes count: a bare token such as "jsmith" could be flast or
    something else, so it is ignored rather than guessed.
    """
    shapes = Counter()
    for snippet in snippets:
        text = f"{snippet['title']} {snippet['description']}"
        for match in _EMAIL_RE.findall(text):
            local, _, host = match.lower().rpartition('@')
            if host != domain or local in _GENERIC_LOCALS:
                continue
            if re.fullmatch(r'[a-z]{2,}\.[a-z]{2,}', local):
                shapes['first.last'] += 1
            elif re.fullmatch(r'[a-z]{2,}_[a-z]{2,}', local):
                shapes['first_last'] += 1
    return shapes.most_common(1)[0][0] if shapes else ''


def _is_company_domain(domain):
    return bool(domain) and not any(
        domain == d or domain.endswith(f'.{d}') for d in _NOT_COMPANY_DOMAINS
    )


def _search(query, count, user):
    """Brave results, or [] on any failure: missing research must not kill the draft."""
    try:
        return brave_search(query, count=count, user=user)
    except Exception as exc:
        logger.warning('Follow-up research search failed (%s): %s', query[:60], exc)
        return []


def _snippet(result):
    return {
        'title': (result.get('title') or '').strip(),
        'url': (result.get('url') or '').strip(),
        'description': re.sub(r'<[^>]+>', '', result.get('description') or '').strip(),
    }


def known_company_domain(company_name):
    row = Company.objects.filter(name__iexact=company_name).exclude(website_url='').first()
    domain = extract_domain(row.website_url) if row else ''
    return domain if _is_company_domain(domain) else ''


def gather_research(company, title, user):
    """(domain, numbered snippets). Empty when the user has no Brave key or no company name."""
    if not company or not get_brave_search_api_key(user):
        return '', []

    domain = known_company_domain(company)
    results = []
    if not domain:
        for result in _search(f'{company} official website', 5, user):
            candidate = extract_domain(result.get('url', ''))
            if _is_company_domain(candidate):
                domain = candidate
                break

    results += _search(
        f'"{company}" recruiter OR "talent acquisition" OR "technical recruiter" site:linkedin.com/in', 10, user,
    )
    results += _search(
        f'"{company}" {title} "hiring manager" OR "head of" OR "director" site:linkedin.com/in', 6, user,
    )
    if domain:
        results += _search(f'"@{domain}" email', 8, user)

    seen, snippets = set(), []
    for result in results:
        snippet = _snippet(result)
        if not snippet['url'] or snippet['url'] in seen:
            continue
        seen.add(snippet['url'])
        snippet['n'] = len(snippets) + 1
        snippets.append(snippet)
        if len(snippets) >= MAX_SNIPPETS:
            break
    return domain, snippets


def validate_recipient(name, source_number, snippets, company):
    """
    The cited snippet, if it really supports the named person at this company; else None.
    The name's every word must appear in the snippet, and so must a word of the company name.
    """
    if not name or not str(source_number).strip().isdigit():
        return None
    by_number = {s['n']: s for s in snippets}
    snippet = by_number.get(int(str(source_number).strip()))
    if snippet is None:
        return None
    haystack = _words(f"{snippet['title']} {snippet['description']}")
    name_words = _words(name)
    if len(name_words) < 2 or not name_words <= haystack:
        return None
    company_words = [w for w in _words(company) if len(w) > 2]
    if company_words and not any(w in haystack for w in company_words):
        return None
    return snippet


def _words(text):
    folded = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode().lower()
    return set(re.findall(r'[a-z]+', folded))


def _resume_excerpt(application):
    submission = application.submissions.first()
    if submission and submission.snapshot.get('resume'):
        text = submission.snapshot['resume'].get('content', '')
    else:
        resume = application.tailored_resumes.order_by('-created_at').first()
        text = resume.content if resume else ''
    return text[:RESUME_EXCERPT_CHARS]


def _applied_on(application):
    event = application.events.filter(to_stage='applied').order_by('-created_at').first()
    return (event.created_at if event else application.stage_changed_at).date()


def build_messages(application, snippets, user):
    jd = application.job_description
    applied_on = _applied_on(application)
    days = (timezone.localdate() - applied_on).days
    background = AppSettings.get('user_story', '', user=user).strip()[:800]
    parts = [
        f'[APPLICATION]\nCompany: {jd.company}\nRole: {jd.title}\nApplied on: {applied_on:%Y-%m-%d}'
        f' ({days} days ago)\nCurrent stage: {application.get_stage_display()}',
        f'[CANDIDATE]\nName: {user.get_full_name() or "(unknown)"}\n{background}'.strip(),
    ]
    excerpt = _resume_excerpt(application)
    if excerpt:
        parts.append(f'[RESUME EXCERPT]\n{excerpt}')
    log = list(application.log_entries.order_by('-created_at')[:5])
    if log:
        parts.append('[CANDIDATE LOG]\n' + '\n'.join(f'{e.created_at:%Y-%m-%d}: {e.content}' for e in reversed(log)))
    if snippets:
        lines = [f"{s['n']}. {s['title']} ({s['url']})\n   {s['description']}" for s in snippets]
        parts.append('[SEARCH RESULTS]\n' + '\n'.join(lines))
    else:
        parts.append('[SEARCH RESULTS]\n(none)')
    return [
        {'role': 'system', 'content': FOLLOWUP_SYSTEM_PROMPT},
        {'role': 'user', 'content': '\n\n'.join(parts)},
    ]


def _model_id(user):
    return (AppSettings.get('utility_model', '', user=user).strip()
            or AppSettings.get('default_model', '', user=user).strip())


def followup_enabled(user):
    """Off unless the user opted in from Settings: every draft costs search and model calls."""
    return AppSettings.get('followup_drafts_enabled', '', user=user) == '1'


def run_followup(application, user):
    """
    Research and draft. Returns a dict of FollowUpDraft field values on success, or
    {'error': ...} for the expected failure modes (no model configured, API failure).
    """
    if not followup_enabled(user):
        return {'error': 'Follow-up drafts are turned off in Settings.'}
    model_id = _model_id(user)
    if not model_id:
        return {'error': 'No Utility or Primary Model configured in Settings.'}

    jd = application.job_description
    domain, snippets = gather_research(jd.company, jd.title, user)
    messages = build_messages(application, snippets, user)
    try:
        result = OpenRouterService(user=user).ask(
            messages, model_id, temperature=0.3, timeout=OPENROUTER_UTILITY_TIMEOUT,
        )
    except (ValueError, RuntimeError) as exc:
        return {'error': str(exc)}

    raw = result['content']
    fields = parse_followup(raw)
    if not fields['body']:
        return {'error': 'The model returned no email body.', 'raw_response': raw}

    source = validate_recipient(fields['recipient_name'], fields['recipient_source'], snippets, jd.company)
    name = fields['recipient_name'] if source else ''
    pattern = infer_pattern(snippets, domain) if domain else ''
    if source and domain:
        email = build_email(name, pattern or 'first.last', domain)
        confidence = 'medium' if pattern else 'low'
    else:
        email, confidence = '', 'none'

    greeting = f'Hi {name.split()[0]},' if source else 'Hello,'
    signature = user.get_full_name() or '[Your name]'
    body = fields['body'].replace('{{GREETING}}', greeting).replace('{{SIGNATURE}}', signature)
    cited = [source['url']] if source else []
    others = [s['url'] for s in snippets if s['url'] not in cited][:6]

    return {
        'model_id': model_id,
        'raw_response': raw,
        'recipient_name': name,
        'recipient_title': fields['recipient_title'] if source else '',
        'recipient_source_url': source['url'] if source else '',
        'recipient_email': email,
        'email_domain': domain,
        'email_pattern': (pattern or 'first.last') if email else '',
        'confidence': confidence,
        'sources': '\n'.join(cited + others),
        'subject': fields['subject'][:300] or f'Following up: {jd.title}',
        'body': body,
    }


def default_send_after():
    return timezone.localdate() + timedelta(days=FOLLOWUP_DELAY_DAYS)
