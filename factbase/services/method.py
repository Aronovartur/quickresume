"""Per-user choice of resume generation method (Settings > Resume generation method)."""
from resume.models import AppSettings

SETTING_KEY = 'generation_method'
CURRENT = 'current'
NEW = 'new'
METHOD_CHOICES = [
    (CURRENT, 'Current (default): one tailoring call, then restore, page fit and checks in code'),
    (NEW, 'New (beta): fact base with role-family variants, scoring and selection in code'),
]


def get_generation_method(user):
    value = AppSettings.get(SETTING_KEY, CURRENT, user=user)
    return NEW if value == NEW else CURRENT


def uses_new_method(user):
    return get_generation_method(user) == NEW


def set_generation_method(user, value):
    AppSettings.set(SETTING_KEY, NEW if value == NEW else CURRENT, user=user)
