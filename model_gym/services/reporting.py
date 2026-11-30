"""Deterministic evaluation summaries; missing observations never become zeros."""
import hashlib
import json
from decimal import Decimal

from .checks import regressions as check_regressions

DIMENSIONS = ('faithfulness', 'relevance_to_jd', 'bullet_quality', 'formatting_adherence')


def dataset_snapshot(cases):
    rows = [{'id': case.pk, 'name': case.name, 'job_description': case.job_description,
             'source_material': case.source_material} for case in cases]
    # Only recorded when set, so snapshots of non-government cases stay
    # identical to (and comparable with) runs made before the flag existed.
    for row, case in zip(rows, cases):
        if getattr(case, 'is_government_job', False):
            row['is_government_job'] = True
    encoded = json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
    from .judge import _SYSTEM_PROMPT
    return {'version': 1, 'sha256': hashlib.sha256(encoded).hexdigest(), 'cases': rows,
            'judge_rubric_sha256': hashlib.sha256(_SYSTEM_PROMPT.encode()).hexdigest()}


def summarize(run, outputs):
    rows = []
    expected_ids = [case['id'] for case in run.dataset_snapshot.get('cases', [])]
    for model in sorted(set(run.models_tested) | {item.model_name for item in outputs}):
        items = [item for item in outputs if item.model_name == model]
        successes = [item for item in items if not item.error and item.output_text.strip()]
        scored = [item for item in successes if hasattr(item, 'score')]
        valid = [item for item in scored if all(1 <= getattr(item.score, key) <= 5 for key in DIMENSIONS)]
        violations = sum(item.score.has_faithfulness_violation or item.score.faithfulness <= 2 for item in valid)
        failures = len(items) - len(successes)
        missing = len(successes) - len(valid)
        complete = bool(expected_ids) and sorted(item.test_case_id for item in items) == sorted(expected_ids)
        status = ('Blocked' if failures or violations or len(valid) != len(scored) else
                  'Incomplete' if missing or not complete else 'Ready for human review')
        latencies = [item.latency_seconds for item in successes if item.latency_seconds is not None]
        rows.append({'model': model, 'attempted': len(items), 'expected': len(expected_ids) or None,
            'failures': failures, 'unscored': missing, 'scored': len(valid), 'violations': violations,
            'status': status, 'means': [sum(getattr(item.score, key) for item in valid) / len(valid)
                                      if valid else None for key in DIMENSIONS],
            'latency': sum(latencies) / len(latencies) if latencies else None,
            'latency_count': len(latencies),
            'cost': sum((item.cost_usd for item in items), Decimal('0'))})
    return rows


def output_fingerprint(output):
    if not hasattr(output, 'score'):
        return ''
    score = output.score
    data = [output.output_text, output.error, output.eval_run.dataset_snapshot,
            *[getattr(score, key) for key in DIMENSIONS], score.has_faithfulness_violation,
            score.judge_model, score.overall_notes]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def current_review(output):
    fingerprint = output_fingerprint(output)
    return next((review for review in output.human_reviews.all() if review.fingerprint == fingerprint), None)


def compare_runs(baseline, candidate, baseline_outputs, candidate_outputs):
    """Conservative per-model gate on the same frozen cases and judge version."""
    if (not baseline.dataset_snapshot or not candidate.dataset_snapshot
            or baseline.dataset_snapshot != candidate.dataset_snapshot):
        return {'status': 'Incomparable', 'reasons': ['Runs need identical frozen datasets.']}
    if baseline.pk == candidate.pk:
        return {'status': 'Incomparable', 'reasons': ['Choose a different baseline run.']}
    old = {row['model']: row for row in summarize(baseline, baseline_outputs)}
    new = {row['model']: row for row in summarize(candidate, candidate_outputs)}
    if not old or old.keys() != new.keys():
        return {'status': 'Incomparable', 'reasons': ['Runs need the same candidate model set.']}
    reasons = []
    for model, row in new.items():
        prior = old[model]
        if row['status'] != 'Ready for human review' or prior['status'] != 'Ready for human review':
            reasons.append(f'{model}: both runs need complete, valid, failure-free and faithfulness-clear results.')
            continue
        before = [item for item in baseline_outputs if item.model_name == model]
        after = [item for item in candidate_outputs if item.model_name == model]
        if len({item.score.judge_model for item in before + after}) != 1:
            reasons.append(f'{model}: judge models differ; scores are not comparable.')
        paired = {item.test_case_id: item for item in before}
        for item in after:
            for key in DIMENSIONS:
                if getattr(item.score, key) < getattr(paired[item.test_case_id].score, key):
                    reasons.append(f'{model}: case {item.test_case_id} {key} decreased.')
        for item in after:
            reasons.extend(check_regressions(f'{model}: case {item.test_case_id}',
                                             paired[item.test_case_id].checks, item.checks))
        for label, items in [('baseline', before), ('candidate', after)]:
            reviews = [review for item in items if (review := current_review(item)) is not None]
            if not reviews or any(not review.agrees_with_judge for review in reviews):
                reasons.append(f'{model}: {label} needs a current agreeing human spot-check and no unresolved disagreements.')
    return {'status': 'Blocked' if reasons else 'Pass', 'reasons': reasons or [
        'No case-level scored dimension decreased; both runs are complete and faithfulness-clear with human spot-checks. '
        'This fixed-dataset gate does not establish real-world performance or causal improvement.']}
