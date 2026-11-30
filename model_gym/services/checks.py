"""
Deterministic checks of one eval output against its source material.

The judge scores what a reader would notice. These count what the prompt is
supposed to guarantee and a reader would not reliably notice, with no model
call: whether the master's tools lines and projects survived (measured as the
repairs resume.services.preserve had to make), whether numbers from the
master's bullets survived, and how many fidelity issues the output raises.

`apply_preservation` mirrors production: it returns the repaired text, which
is what the candidate would actually get and what the judge should score.
"""
from resume.services.fidelity import CRITICAL, WARNING, _numbers, check_fidelity
from resume.services.preserve import (
    MAX_PROJECTS, PROJECTS, TOOLS, master_projects, master_tools_lines, preserve_master_content,
)
from resume.services.resume_render import _is_bullet

CHECKS_VERSION = 1


def _bullet_numbers(text):
    return _numbers('\n'.join(line for line in (text or '').splitlines() if _is_bullet(line)))


def apply_preservation(source_material, output_text):
    """-> (repaired_text, checks dict)."""
    repaired, repairs = preserve_master_content(source_material, output_text)
    projects = master_projects(source_material)

    expected_numbers = _bullet_numbers(source_material)
    kept_numbers = expected_numbers & _numbers(repaired)
    issues = check_fidelity(source_material, repaired)

    checks = {
        'version': CHECKS_VERSION,
        'tools_lines_expected': len(master_tools_lines(source_material)),
        'tools_lines_repaired': sum(r.kind == TOOLS for r in repairs),
        'projects_expected': min(len(projects.entries), MAX_PROJECTS) if projects else 0,
        'projects_repaired': sum(r.kind == PROJECTS for r in repairs),
        'numbers_expected': len(expected_numbers),
        'numbers_kept': len(kept_numbers),
        'numbers_dropped': sorted(f'{d}{u}' for d, u in expected_numbers - kept_numbers),
        'fidelity_critical': sum(i.severity == CRITICAL for i in issues),
        'fidelity_warning': sum(i.severity == WARNING for i in issues),
        'repairs': list(repairs),
    }
    return repaired, checks


def summarize_checks(outputs):
    """Totals across outputs that carry checks, or None when none do (older runs)."""
    rows = [o.checks for o in outputs if 'version' in (getattr(o, 'checks', None) or {})]
    if not rows:
        return None
    total = {key: sum(row.get(key, 0) for row in rows) for key in (
        'tools_lines_expected', 'tools_lines_repaired', 'projects_expected', 'projects_repaired',
        'numbers_expected', 'numbers_kept', 'fidelity_critical', 'fidelity_warning')}
    total['outputs'] = len(rows)
    return total


def regressions(case_label, before, after):
    """Reasons `after`'s checks are worse than `before`'s for the same case; empty if not."""
    if 'version' not in (before or {}) or 'version' not in (after or {}):
        return []  # older runs, or a checks failure: nothing to compare
    reasons = []
    for key, label in (('tools_lines_repaired', 'tools lines the model dropped'),
                       ('projects_repaired', 'project repairs needed'),
                       ('fidelity_critical', 'critical fidelity issues')):
        if after.get(key, 0) > before.get(key, 0):
            reasons.append(f'{case_label}: {label} rose from {before.get(key, 0)} to {after.get(key, 0)}.')
    if after.get('numbers_kept', 0) < before.get('numbers_kept', 0):
        reasons.append(f"{case_label}: numbers kept from the master fell from "
                       f"{before.get('numbers_kept', 0)} to {after.get('numbers_kept', 0)}.")
    return reasons
