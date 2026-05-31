from django import template
from decimal import Decimal, InvalidOperation

register = template.Library()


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
