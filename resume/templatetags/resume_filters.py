from django import template
from django.utils.safestring import mark_safe
from decimal import Decimal, InvalidOperation

from resume.services.jd_html import render_job_description
from resume.services.resume_render import render_resume_html

register = template.Library()


@register.filter
def render_jd(content):
    """Job description text or HTML as sanitized, formatted HTML (headings, lists, paragraphs)."""
    return render_job_description(content)


@register.filter
def render_resume(content):
    """Renders tailored-resume markdown content into readable HTML (no LLM involved)."""
    return mark_safe(render_resume_html(content))


@register.filter
def format_cost(value):
    """
    Formats a cost value as a dollar amount with sufficient precision.
    e.g. 0.000123 -> "$0.000123"
         0.0 -> "$0.00"
         1.23 -> "$1.23"
    """
    try:
        val = float(value)
    except (TypeError, ValueError):
        return '$0.00'

    if val == 0:
        return '$0.00'
    elif val < 0.0001:
        return f'${val:.8f}'.rstrip('0').rstrip('.')
    elif val < 0.01:
        return f'${val:.6f}'.rstrip('0').rstrip('.')
    elif val < 1:
        return f'${val:.4f}'.rstrip('0').rstrip('.')
    else:
        return f'${val:.2f}'


@register.filter
def truncate_chars(value, max_length):
    """
    Truncates a string to max_length characters, appending '...' if truncated.
    """
    try:
        max_length = int(max_length)
    except (TypeError, ValueError):
        return value

    if not isinstance(value, str):
        value = str(value)

    if len(value) <= max_length:
        return value
    return value[:max_length - 3] + '...'


@register.filter
def mul(value, arg):
    """Multiply value by arg."""
    try:
        return float(value) * float(arg)
    except (TypeError, ValueError):
        return 0


@register.filter
def intcomma(value):
    """Format integer with comma separators."""
    try:
        return f'{int(value):,}'
    except (TypeError, ValueError):
        return value


@register.filter
def hybrid_fit(job_description):
    """Blended deterministic-coverage + model fit verdict for a JobDescription (see hybrid_fit.py)."""
    from resume.services.hybrid_fit import hybrid_fit_for
    return hybrid_fit_for(job_description)
