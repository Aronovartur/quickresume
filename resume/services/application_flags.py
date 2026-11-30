"""
Per-application warning flags shown on the board cards.

Computed in bulk from one pass over the owner's applications so the board
doesn't issue queries per card. "Company" is matched on normalized text
(case/whitespace-insensitive) and blank companies never match.
"""
import datetime
from collections import defaultdict

from django.utils import timezone

from resume.models import ApplicationEvent, Submission

APPLIED_STAGES = {'applied', 'phone_screen', 'interview', 'offer'}
# (max age in days, label) — the first matching window is the one shown.
APPLIED_WINDOWS = [(30, '1 month'), (60, '2 months'), (90, '3 months')]
REJECTION_WINDOW_DAYS = 90


def _norm_company(value):
    return ' '.join((value or '').lower().split())


def _applied_dates(applications):
    """application pk -> date they applied (earliest known), where known."""
    pks = [a.pk for a in applications]
    dates = {}
    for app_id, day in Submission.objects.filter(application_id__in=pks).values_list(
            'application_id', 'submitted_on'):
        if app_id not in dates or day < dates[app_id]:
            dates[app_id] = day
    for app_id, created in ApplicationEvent.objects.filter(
            application_id__in=pks, to_stage='applied').values_list('application_id', 'created_at'):
        day = timezone.localtime(created).date()
        if app_id not in dates or day < dates[app_id]:
            dates[app_id] = day
    for app in applications:
        # Moved there before history recording began.
        if app.pk not in dates and app.stage in APPLIED_STAGES:
            dates[app.pk] = timezone.localtime(app.stage_changed_at).date()
    return dates


def _rejected_dates(applications):
    pks = [a.pk for a in applications]
    dates = {}
    for app_id, created in ApplicationEvent.objects.filter(
            application_id__in=pks, to_stage='rejected').values_list('application_id', 'created_at'):
        day = timezone.localtime(created).date()
        if app_id not in dates or day > dates[app_id]:
            dates[app_id] = day
    for app in applications:
        if app.stage == 'rejected':
            dates.setdefault(app.pk, timezone.localtime(app.stage_changed_at).date())
    return dates


def compute_application_flags(applications, today=None):
    """
    Returns {application pk: [flag, ...]} where a flag is
    {'key', 'label', 'title', 'color'}. `applications` must be every
    application of one owner, with job_description select_related.
    """
    applications = list(applications)
    today = today or timezone.localdate()
    applied = _applied_dates(applications)
    rejected = _rejected_dates(applications)

    by_company = defaultdict(list)
    for app in applications:
        company = _norm_company(app.job_description.company)
        if company:
            by_company[company].append(app)

    flags = {}
    for app in applications:
        jd = app.job_description
        app_flags = []

        if jd.possible_duplicate_of_id:
            app_flags.append({
                'key': 'duplicate', 'label': 'Duplicate JD', 'color': '#f6a623',
                'title': 'This job description looks like a duplicate of one already on record.',
            })

        others = [o for o in by_company.get(_norm_company(jd.company), []) if o.pk != app.pk]

        recent = [
            (today - applied[o.pk]).days for o in others
            if o.pk in applied and 0 <= (today - applied[o.pk]).days <= APPLIED_WINDOWS[-1][0]
        ]
        if recent:
            days = min(recent)
            label = next(text for limit, text in APPLIED_WINDOWS if days <= limit)
            app_flags.append({
                'key': 'applied_recently', 'label': f'Applied here ≤{label}', 'color': '#38bdf8',
                'title': f'You applied to another role at this company {days} day(s) ago.',
            })

        rejections = [
            (today - rejected[o.pk]).days for o in others
            if o.pk in rejected and 0 <= (today - rejected[o.pk]).days <= REJECTION_WINDOW_DAYS
        ]
        if rejections:
            days = min(rejections)
            app_flags.append({
                'key': 'rejected_recently', 'label': 'Recently rejected here', 'color': '#e05260',
                'title': f'Rejected from another role at this company {days} day(s) ago.',
            })

        flags[app.pk] = app_flags
    return flags
