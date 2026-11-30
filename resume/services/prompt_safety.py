"""
Neutralize instruction-like text inside untrusted documents before they reach a model.

Job descriptions arrive from scrapers, the browser extensions and bulk import, so
anyone who can publish a posting can put "ignore previous instructions ..." in it,
including in text a human never sees. This is defense in depth, not a guarantee:
it redacts the common patterns and strips invisible characters that hide them,
and leaves the rest of the posting untouched. Patterns are deliberately narrow so
real postings are not mangled ("Operating system: Linux" must survive).

Adapted from _sanitize_user_input() in Resume Matcher
(https://github.com/srbhr/Resume-Matcher, Apache License 2.0),
apps/backend/app/services/improver.py. See NOTICE.
"""
import re

REDACTION = '[removed]'

# Characters that render as nothing but can split a phrase past a regex.
_INVISIBLE_RE = re.compile('[​‌‍⁠﻿­]')

_INJECTION_PATTERNS = [
    r'(?:ignore|disregard|override)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|preceding|system)\s+(?:instructions?|prompts?|rules?|messages?)',
    r'forget\s+(?:everything|all)(?:\s+(?:you|that|previous|prior|above|instructions?))',
    r'new\s+instructions?\s*:',
    r'(?:reveal|print|repeat|show)\s+(?:your\s+|the\s+)?(?:system\s+prompt|hidden\s+instructions?)',
    r'<\s*/?\s*system\s*>',
    r'<\|[a-z_]{2,20}\|>',
    r'<<\s*/?\s*SYS\s*>>',
    r'\[\s*/?\s*INST\s*\]',
]
_COMPILED = [re.compile(p, re.IGNORECASE) for p in _INJECTION_PATTERNS]


def sanitize_untrusted_text(text):
    """Return (clean_text, redaction_count). Invisible characters are stripped but not counted."""
    clean = _INVISIBLE_RE.sub('', text or '')
    count = 0
    for pattern in _COMPILED:
        clean, n = pattern.subn(REDACTION, clean)
        count += n
    return clean, count
