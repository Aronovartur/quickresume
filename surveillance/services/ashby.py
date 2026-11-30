import requests

from .retry import retry_with_backoff, TransientAPIError

_TIMEOUT = 10
_GRAPHQL_URL = 'https://jobs.ashbyhq.com/api/non-user-graphql'

_JOB_BOARD_QUERY = """
query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {
  jobBoard: jobBoardWithTeams(organizationHostedJobsPageName: $organizationHostedJobsPageName) {
    jobPostings {
      id
      title
      locationName
      workplaceType
      employmentType
    }
  }
}
"""

_JOB_POSTING_QUERY = """
query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
  jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) {
    id
    locationName
    descriptionHtml
  }
}
"""


class AshbyOrgInvalid(Exception):
    """Raised when Ashby's GraphQL API returns jobBoard: null for an org slug.

    Ashby's API always answers HTTP 200 (GraphQL convention) — a missing
    board shows up as a null payload field, not an HTTP error, so this has
    to be detected from the body. Same non-retryable role as
    GreenhouseTokenInvalid / LeverOrgInvalid.
    """


def _post_graphql(operation_name, query, variables):
    try:
        response = requests.post(
            _GRAPHQL_URL,
            params={'op': operation_name},
            json={'operationName': operation_name, 'variables': variables, 'query': query},
            headers={'Accept': 'application/json', 'Content-Type': 'application/json'},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Ashby request failed: {exc}') from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Ashby returned HTTP {response.status_code}')
    response.raise_for_status()

    data = response.json()
    if data.get('errors'):
        first_error = data['errors'][0].get('message', 'Unknown Ashby GraphQL error')
        raise TransientAPIError(f'Ashby GraphQL error: {first_error}')
    return data.get('data') or {}


@retry_with_backoff()
def fetch_ashby_jobs(org):
    """
    Call Ashby's public GraphQL API for the given organization's hosted-jobs
    slug (the path segment in e.g. https://jobs.ashbyhq.com/{org}). Returns
    the list of job posting briefs on success.

    Raises AshbyOrgInvalid when the org has no job board. Raises
    TransientAPIError on network failures, timeouts, rate limiting, server
    errors, or a GraphQL-level error, which the decorator retries with
    backoff.
    """
    data = _post_graphql('ApiJobBoardWithTeams', _JOB_BOARD_QUERY, {
        'organizationHostedJobsPageName': org,
    })
    job_board = data.get('jobBoard')
    if job_board is None:
        raise AshbyOrgInvalid(org)
    postings = job_board.get('jobPostings')
    return postings if isinstance(postings, list) else []


def fetch_ashby_published_dates(org):
    """
    {job id: publishedAt string} from Ashby's public posting API. The GraphQL
    board query used for the job list doesn't return a date, but this
    endpoint lists the same postings under the same ids and does. Dates are a
    nice-to-have, so any failure just yields {} rather than failing the sync.
    """
    try:
        response = requests.get(
            f'https://api.ashbyhq.com/posting-api/job-board/{org}', timeout=_TIMEOUT,
        )
        response.raise_for_status()
        jobs = response.json().get('jobs') or []
    except (requests.RequestException, ValueError):
        return {}
    return {
        str(job['id']): job['publishedAt']
        for job in jobs if isinstance(job, dict) and job.get('id') and job.get('publishedAt')
    }


@retry_with_backoff()
def fetch_ashby_job_description(org, job_posting_id):
    """
    Fetch one job posting's descriptionHtml. Returns '' if the posting
    can't be found (rather than raising) — a single missing description
    shouldn't fail the whole company sync.
    """
    data = _post_graphql('ApiJobPosting', _JOB_POSTING_QUERY, {
        'organizationHostedJobsPageName': org,
        'jobPostingId': job_posting_id,
    })
    posting = data.get('jobPosting') or {}
    return posting.get('descriptionHtml') or ''
