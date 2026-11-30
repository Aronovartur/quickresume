"""
Application funnel insights — pure functions over plain data, no database access.

Everything here is deterministic and cheap: the caller hands over rows from a
``values().annotate()`` (or a list of dates) and gets back a dict a template can
render directly. No LLM, no token cost.
"""
import datetime

from django.utils import timezone

from ..models import Application

# The forward pipeline, in order. Terminal outcomes are deliberately excluded:
# an application that ended is no longer moving through the funnel.
FORWARD = ['saved', 'resume_ready', 'applied', 'phone_screen', 'interview', 'offer']
TERMINAL = ['rejected', 'ghosted']

# Stages the headline tiles are computed from, addressed by NAME. Inserting a
# stage into FORWARD shifts every index, so nothing here may index by number —
# that is how "response rate" silently starts measuring the wrong stage.
APPLIED_FROM = 'applied'
RESPONSE_FROM = 'phone_screen'

_STAGE_LABELS = dict(Application.STAGE_CHOICES)


def compute_insights(by_stage):
    """Build funnel + headline tiles from per-stage counts.

    `by_stage`: [{'stage': str, 'count': int}] — one row per stage, from a
    values().annotate().

    The pipeline is assumed monotonic for *currently active* applications: an
    app sitting at Interview must have passed through Phone Screen, so it counts
    toward every earlier stage's `reached`. That assumption is load-bearing and
    only true of active applications — a rejected application that once reached
    Interview is counted in `rejected`, not in `reached` for Interview. The
    funnel therefore describes the live pipeline, not lifetime history, and the
    page says so.
    """
    counts = {row['stage']: row['count'] for row in by_stage}
    at = lambda stage: counts.get(stage, 0)
    total = sum(counts.values())
    rejected = at('rejected')
    ghosted = at('ghosted')

    # reached[i] = active applications that got at least as far as FORWARD[i].
    reached = [sum(at(s) for s in FORWARD[i:]) for i in range(len(FORWARD))]

    def reached_at(stage):
        """Active applications at or past `stage`, addressed by name."""
        return reached[FORWARD.index(stage)]

    applied_on = reached_at(APPLIED_FROM)

    funnel = []
    for i, stage in enumerate(FORWARD):
        prev = reached[i] if i == 0 else reached[i - 1]
        funnel.append({
            'stage': stage,
            'label': _STAGE_LABELS[stage],
            'color': Application.STAGE_COLORS[stage],
            'count': at(stage),
            'reached': reached[i],
            'pct': round(reached[i] / total * 100) if total else 0,
            'conv': f'{round(reached[i] / prev * 100)}%' if prev else '—',
        })

    interviews = at('interview') + at('offer')
    responses = reached_at(RESPONSE_FROM)
    response_rate = round(responses / applied_on * 100) if applied_on else 0

    tiles = [
        {'label': 'Total applications', 'value': total,     'sub': 'in this view'},
        {'label': 'Applied',            'value': applied_on, 'sub': 'actually submitted'},
        {'label': 'Response rate',      'value': f'{response_rate}%',
                                                             'sub': 'reached phone screen'},
        {'label': 'Interviews',         'value': interviews, 'sub': 'interview or beyond'},
        {'label': 'Offers',             'value': at('offer'),
         'sub': f'{rejected} rejected' if rejected else 'so far'},
    ]

    return {'total': total, 'tiles': tiles, 'funnel': funnel,
            'rejected': rejected, 'ghosted': ghosted}


def _as_date(value):
    """Normalise a date/datetime (aware or naive) to a plain date.

    Django hands back timezone-aware datetimes under USE_TZ; comparing those to
    naive ones raises. Bucketing only ever needs the calendar date, so drop the
    time part in the current timezone and the ambiguity goes with it.
    """
    if isinstance(value, datetime.datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.date()
    return value


def _week_start(day):
    """The Sunday on or before `day`."""
    # date.weekday(): Monday=0 … Sunday=6. Sunday-started weeks want Sunday=0.
    return day - datetime.timedelta(days=(day.weekday() + 1) % 7)


def compute_timeline(dates, weeks=8, today=None):
    """Bucket application dates into the last `weeks` Sunday-started calendar weeks.

    Returns {'labels': [...], 'counts': [...]}, oldest week first. `today` is
    injected so the same input always produces the same buckets in a test.
    """
    if today is None:
        today = timezone.localdate()
    today = _as_date(today)

    this_week = _week_start(today)
    starts = [this_week - datetime.timedelta(weeks=offset)
              for offset in range(weeks - 1, -1, -1)]
    index = {start: i for i, start in enumerate(starts)}

    counts = [0] * weeks
    for value in dates:
        if value is None:
            continue
        bucket = index.get(_week_start(_as_date(value)))
        if bucket is not None:
            counts[bucket] += 1

    return {
        'labels': [f'{start:%b} {start.day}' for start in starts],
        'counts': counts,
        'starts': starts,
    }


def compute_delta(series, window):
    """Percent change of the last `window` points vs the `window` before.

    Returns None when the prior period had no activity — no baseline, no fake
    growth.
    """
    recent = sum(series[-window:])
    previous = sum(series[-window * 2:-window])
    if previous == 0:
        return None
    return round((recent - previous) / previous * 100)


def sparkline_points(values, width, height):
    """Polyline points, or None for degenerate input (<2 points, or all zero).

    A flat line drawn through an all-zero series says less than no line at all.
    """
    if len(values) < 2 or not any(values):
        return None
    top = max(max(values), 1)
    step = width / (len(values) - 1)
    return ' '.join(
        f'{i * step:.1f},{height - (v / top) * height:.1f}'
        for i, v in enumerate(values)
    )
