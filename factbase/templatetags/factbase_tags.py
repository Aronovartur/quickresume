from django import template

from factbase.services.method import uses_new_method as _uses_new_method

register = template.Library()


@register.filter
def uses_new_method(user):
    return bool(getattr(user, 'is_authenticated', False)) and _uses_new_method(user)


@register.filter
def get_item(mapping, key):
    try:
        return mapping.get(key)
    except AttributeError:
        return None
