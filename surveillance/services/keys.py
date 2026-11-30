def get_brave_search_api_key(user=None):
    """
    The given user's own DB-backed key (Settings page) — nothing else.
    There is no fallback to the BRAVE_SEARCH_API_KEY env var and no pooling of other
    users' keys, for any user value including None: every caller is billed to a
    specific account's own key or gets nothing back (and should raise the "no key
    configured" error). Background runs started by a user pass that user in through
    job_runner.require_triggering_user.
    """
    from resume.models import AppSettings
    return AppSettings.get('brave_search_api_key', '', user=user)


def get_perplexity_api_key(user=None):
    """Same rule as get_brave_search_api_key above — no env fallback."""
    from resume.models import AppSettings
    return AppSettings.get('perplexity_api_key', '', user=user)
