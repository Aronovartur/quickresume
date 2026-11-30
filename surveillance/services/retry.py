import logging
import time
from functools import wraps

logger = logging.getLogger('surveillance')


class TransientAPIError(Exception):
    """A retryable failure: network error, timeout, rate limit, or 5xx.

    Deliberately distinct from a genuine "not found" outcome (e.g. a 404
    from Greenhouse, or an empty Brave Search result set) so callers can
    tell infrastructure hiccups apart from real signals when deciding
    whether to spend a company's enrichment_attempts budget.
    """


def retry_with_backoff(max_attempts=4, base_delay=1.0, max_delay=20.0):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            delay = base_delay
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except TransientAPIError as exc:
                    if attempt >= max_attempts:
                        logger.error(
                            '%s: giving up after %d attempts (%s)', func.__name__, attempt, exc,
                        )
                        raise
                    logger.warning(
                        '%s: transient failure (%s), retrying in %.1fs (attempt %d/%d)',
                        func.__name__, exc, delay, attempt, max_attempts,
                    )
                    time.sleep(delay)
                    delay = min(delay * 2, max_delay)
        return wrapper
    return decorator
