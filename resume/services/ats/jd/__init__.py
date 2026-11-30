"""Job-description keyword coverage — deterministic, no LLM, no token cost."""
from .match import JdMatchReport, match_job_description

__all__ = ['JdMatchReport', 'match_job_description']
