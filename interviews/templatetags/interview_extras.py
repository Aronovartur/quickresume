from django import template

register = template.Library()

SPEAKER_NAMES = {'you': 'You', 'them': 'Them', 'speaker': 'Speaker', 'mixed': 'Recording'}


@register.filter
def clock(seconds):
    """Seconds -> m:ss, or h:mm:ss from one hour up."""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ''
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f'{hours}:{minutes:02d}:{secs:02d}' if hours else f'{minutes}:{secs:02d}'


@register.filter
def speaker_name(value):
    return SPEAKER_NAMES.get(value, str(value).title())


@register.filter
def percent(value):
    try:
        return round(float(value) * 100)
    except (TypeError, ValueError):
        return ''
