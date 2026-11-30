"""
Tri-state check outcomes.

Every check returns `pass`, `skip(reason)` or `fail(findings)`. The skip state
exists so the report can state a **truthful denominator**. "38 of 41 applicable
checks passed" is a real sentence; "38 of 52 checks passed" when 11 could not
run is a lie that makes every good resume look mediocre.

The section checks are the clearest case: heading recognition works off an
English alias list, so a German resume must skip('not-english'), never assert
"no work history found".
"""
from dataclasses import asdict, dataclass, field

from .catalog import rule_category, rule_severity

# Enumerated, so a skip reason is never free text a template has to guess at.
SKIP_REASONS = frozenset({
    'no-text',
    'no-operators',
    'not-english',
    'not-applicable',
    'encrypted',
    'insufficient-data',
})

SKIP_LABELS = {
    'no-text': 'the file has no extractable text',
    'no-operators': 'the PDF reader did not expose the content stream',
    'not-english': 'the document is not in English, and this check reads English headings',
    'not-applicable': 'this check does not apply to this document',
    'encrypted': 'the file is encrypted',
    'insufficient-data': 'there was not enough in the file to judge',
}


@dataclass(frozen=True)
class Outcome:
    """What a check returns. Build these with pass_/skip/fail below."""
    status: str                                 # 'pass' | 'skip' | 'fail'
    reason: str = ''                            # skip only
    findings: tuple = ()                        # fail only — evidence snippets


@dataclass(frozen=True)
class CheckResult:
    code: str
    severity: str
    category: str
    status: str
    reason: str = ''
    findings: list = field(default_factory=list)

    def as_dict(self):
        return asdict(self)


def pass_():
    return Outcome('pass')


def skip(reason):
    if reason not in SKIP_REASONS:
        raise ValueError(f'unknown skip reason: {reason!r}')
    return Outcome('skip', reason=reason)


def fail(*findings):
    return Outcome('fail', findings=tuple(str(f) for f in findings))


def to_result(code, outcome):
    return CheckResult(
        code=code,
        severity=rule_severity(code),
        category=rule_category(code),
        status=outcome.status,
        reason=outcome.reason,
        findings=list(outcome.findings),
    )
