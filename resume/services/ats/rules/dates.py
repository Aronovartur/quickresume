"""Date checks — pure text. A parser cannot place a role in time without them."""
from ..results import skip
from ..thresholds import (
    FEW_DATES, MIXED_DATE_FORMAT_MIN_EACH, MIXED_DATE_FORMAT_MIN_SHAPES,
    VERY_SHORT_DOCUMENT_WORDS,
)
from .helpers import guard, needs_text, verdict


def no_dates_found(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    return verdict(not context.semantics.date_tokens, 'no date tokens found')


def few_dates(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    if context.document.word_count < VERY_SHORT_DOCUMENT_WORDS:
        # Too little document to conclude anything about how many roles it dates.
        return skip('insufficient-data')
    if not context.semantics.date_tokens:
        return skip('not-applicable')      # NO_DATES_FOUND owns the empty case
    count = len(context.semantics.date_ranges)
    return verdict(count < FEW_DATES, f'{count} date ranges parsed')


def unparseable_date_range(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bad = context.semantics.unparseable_ranges
    return verdict(bad, *bad[:5])


def reversed_date_range(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bad = context.semantics.reversed_ranges
    return verdict(bad, *bad[:5])


def future_dated_entry(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bad = context.semantics.future_ranges
    return verdict(bad, *bad[:5])


def mixed_date_formats(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    counts = context.semantics.date_shape_counts
    if not counts:
        return skip('not-applicable')
    # A bare year alongside "Mar 2021" is normal writing, not a mixed format:
    # only count shapes that recur.
    recurring = [shape for shape, count in counts.items()
                 if count >= MIXED_DATE_FORMAT_MIN_EACH and shape != 'year']
    return verdict(len(recurring) >= MIXED_DATE_FORMAT_MIN_SHAPES, *sorted(recurring))


def no_current_role_marker(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    if not context.semantics.date_ranges:
        return skip('not-applicable')
    return verdict(not context.semantics.has_present_marker,
                   'no range ends in "Present"')


def ambiguous_numeric_date(context):
    outcome = guard(context, needs_text)
    if outcome:
        return outcome
    bad = context.semantics.ambiguous_numeric_dates
    return verdict(bad, *bad[:5])


CHECKS = {
    'NO_DATES_FOUND': no_dates_found,
    'FEW_DATES': few_dates,
    'UNPARSEABLE_DATE_RANGE': unparseable_date_range,
    'REVERSED_DATE_RANGE': reversed_date_range,
    'FUTURE_DATED_ENTRY': future_dated_entry,
    'MIXED_DATE_FORMATS': mixed_date_formats,
    'NO_CURRENT_ROLE_MARKER': no_current_role_marker,
    'AMBIGUOUS_NUMERIC_DATE': ambiguous_numeric_date,
}
