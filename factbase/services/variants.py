"""
Variant rules enforced in code: a phrasing may reword an accomplishment but not
change its facts. Every metric stays, no number or credential appears that the
accomplishment does not have, and it stays one bullet.
"""
import re

from django.db import transaction
from django.utils import timezone

from factbase.models import FAMILIES, AccomplishmentVariant
from .facts import bare_numbers, metric_items, number_tokens

MAX_VARIANT_CHARS = 400
_CREDENTIAL_RE = re.compile(
    r'\b(certified|certification|certificate|licensed|accredited|pmp|csm®|cpa|cissp|ccna|aws certified|'
    r'scrum master|six sigma|itil|phd|mba)\b', re.I,
)


def check_variant_text(accomplishment, text):
    """-> list of problems (empty when the phrasing keeps the accomplishment's facts)."""
    problems = []
    text = (text or '').strip()
    if not text:
        return ['The phrasing is empty.']
    if '\n' in text:
        problems.append('A phrasing must be a single bullet (one line).')
    if len(text) > MAX_VARIANT_CHARS:
        problems.append(f'Longer than {MAX_VARIANT_CHARS} characters.')
    have = bare_numbers(text)
    for item in metric_items(accomplishment.metric):
        needed = bare_numbers(item)
        if needed and not needed <= have:
            problems.append(f'Missing the metric "{item}".')
    allowed = bare_numbers(accomplishment.fact) | bare_numbers(accomplishment.metric) | bare_numbers(accomplishment.scope)
    extra = sorted(n for n in bare_numbers(text) - allowed)
    if extra:
        problems.append('Adds numbers the accomplishment does not have: ' + ', '.join(extra) + '.')
    source = f'{accomplishment.fact} {accomplishment.tools}'.lower()
    new_creds = sorted({m.group(0).lower() for m in _CREDENTIAL_RE.finditer(text)} - {
        m.group(0).lower() for m in _CREDENTIAL_RE.finditer(source)})
    if new_creds:
        problems.append('Mentions credentials the accomplishment does not have: ' + ', '.join(new_creds) + '.')
    return problems


@transaction.atomic
def save_variant(accomplishment, family, text, *, provenance, source_application=None, source_import=None):
    """Store `text` as the active variant for `family`, keeping any previous one as history."""
    if family not in FAMILIES:
        raise ValueError(f'Unknown family {family!r}.')
    text = ' '.join((text or '').split())
    now = timezone.now()
    previous = AccomplishmentVariant.objects.select_for_update().filter(
        accomplishment=accomplishment, family=family, is_active=True).first()
    if previous is not None:
        if previous.text == text:
            return previous
        previous.is_active = False
        previous.replaced_at = now
        previous.save(update_fields=['is_active', 'replaced_at'])
    return AccomplishmentVariant.objects.create(
        accomplishment=accomplishment, family=family, text=text, provenance=provenance,
        source_application=source_application, source_import=source_import, created_at=now,
    )


__all__ = ['check_variant_text', 'save_variant', 'number_tokens']
