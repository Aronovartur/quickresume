"""Contact checks — the fields a candidate record is keyed on."""
from ..results import skip
from ..semantics import PLAUSIBLE_PHONE_RE
from .helpers import guard, needs_geometry, needs_text, verdict


def no_email(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(not context.semantics.emails, 'no email address found')


def no_phone(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(not context.semantics.phones, 'no phone number found')


def no_name_line(context):
    outcome = guard(context, needs_text, needs_geometry)
    if outcome:
        return outcome
    return verdict(not context.semantics.name_line,
                   'the top of page one does not read as a name')


def no_location(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(not context.semantics.locations,
                   'no city and province/state found (e.g. "Toronto, ON")')


def contact_not_on_first_page(context):
    outcome = guard(context, needs_text, needs_geometry)
    if outcome:
        return outcome
    semantics = context.semantics
    if not (semantics.emails or semantics.phones):
        # NO_EMAIL / NO_PHONE own the absent case. Saying "not on the first
        # page" about something that is nowhere at all is not a true sentence.
        return skip('not-applicable')
    return verdict(not semantics.contact_on_first_page,
                   'contact details appear only after page one')


def email_split_across_items(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(context.semantics.has_split_email,
                   'an address extracts with a space inside it')


def link_text_url_mismatch(context):
    outcome = guard(context, needs_geometry)
    if outcome:
        return outcome
    links = [link for page in context.raw.pages for link in page.links]
    if not links:
        return skip('not-applicable')

    mismatched = []
    for link in links:
        visible = _text_under(context.document, link)
        if not visible or '.' not in visible:
            continue
        if _host(visible) and _host(visible) not in link.uri.lower():
            mismatched.append(f'"{visible[:40]}" points at {link.uri[:60]}')
    return verdict(mismatched, *mismatched[:5])


def _text_under(document, link):
    for page in document.pages:
        for line in page.lines:
            if line.top <= link.bottom and line.bottom >= link.top \
                    and line.x0 <= link.x1 and line.x1 >= link.x0:
                return line.text.strip()
    return ''


def _host(text):
    for token in text.lower().replace(',', ' ').split():
        if '.' in token and '@' not in token:
            return token.strip('()<>"\'').removeprefix('https://').removeprefix('http://') \
                        .removeprefix('www.').split('/')[0]
    return ''


def multiple_emails(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    emails = context.semantics.emails
    return verdict(len(emails) > 1, *emails)


def no_professional_link(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(not context.semantics.professional_links,
                   'no profile, portfolio or repository link found')


def bare_url_without_protocol(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bare = context.semantics.bare_urls
    return verdict(bare, *bare[:5])


def phone_format_unusual(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    phones = context.semantics.phones
    if not phones:
        return skip('not-applicable')
    odd = [phone for phone in phones if not PLAUSIBLE_PHONE_RE.match(phone)]
    return verdict(odd, *odd)


CHECKS = {
    'NO_EMAIL': no_email,
    'NO_PHONE': no_phone,
    'NO_NAME_LINE': no_name_line,
    'NO_LOCATION': no_location,
    'CONTACT_NOT_ON_FIRST_PAGE': contact_not_on_first_page,
    'EMAIL_SPLIT_ACROSS_ITEMS': email_split_across_items,
    'LINK_TEXT_URL_MISMATCH': link_text_url_mismatch,
    'MULTIPLE_EMAILS': multiple_emails,
    'NO_PROFESSIONAL_LINK': no_professional_link,
    'BARE_URL_WITHOUT_PROTOCOL': bare_url_without_protocol,
    'PHONE_FORMAT_UNUSUAL': phone_format_unusual,
}
