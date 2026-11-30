"""The check registry.

`ALL_CHECKS` maps every rule code to its `run(context) -> Outcome` function. The
catalog-integrity test asserts this registry and the catalog agree in both
directions, so a rule can never ship with copy but no implementation, or an
implementation with no copy.
"""
from . import contact, content, dates, layout, parseability, sections

ALL_CHECKS = {}
for module in (parseability, layout, sections, contact, dates, content):
    for code, run in module.CHECKS.items():
        if code in ALL_CHECKS:
            raise RuntimeError(f'duplicate check registration: {code}')
        ALL_CHECKS[code] = run

# Categories that actually have checks implemented. The scorer renormalises over
# these rather than scoring an unimplemented category at 100.
IMPLEMENTED_CATEGORIES = frozenset({
    'parseability', 'layout', 'sections', 'contact', 'dates', 'content',
})

__all__ = ['ALL_CHECKS', 'IMPLEMENTED_CATEGORIES']
