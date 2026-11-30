import requests

from .keys import get_perplexity_api_key
from .retry import retry_with_backoff, TransientAPIError

# https://docs.perplexity.ai/api-reference/chat-completions-post — OpenAI-compatible
# chat completions endpoint. 'citations' on the response is a flat list of source
# URLs used to ground the answer; 'sonar' is the base web-search-grounded model.
PERPLEXITY_URL = 'https://api.perplexity.ai/chat/completions'
_TIMEOUT = 30


def _chat_completion(messages, temperature=0.2, user=None, api_key=None):
    """
    Shared request/response handling for the Perplexity chat-completions
    endpoint. Returns (content, citations). Raises TransientAPIError on
    network failures, timeouts, rate limiting, or server errors (retried by
    the caller's @retry_with_backoff), RuntimeError if no key is configured.

    user: whose Settings-page key to resolve — must be threaded through from
    the real calling user, since get_perplexity_api_key never falls back to
    a shared key on its own.
    api_key: use this exact key instead of resolving one from `user` — for a
    caller with no per-user context at all that deliberately wants the
    operator's own env-configured key (see get_brave_search_api_key's
    docstring for the reasoning).
    """
    api_key = api_key or get_perplexity_api_key(user)
    if not api_key:
        raise RuntimeError('No Perplexity API key configured (Settings page or PERPLEXITY_API_KEY env var).')

    try:
        response = requests.post(
            PERPLEXITY_URL,
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
            },
            json={'model': 'sonar', 'messages': messages, 'temperature': temperature},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise TransientAPIError(f'Perplexity request failed: {exc}') from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientAPIError(f'Perplexity returned HTTP {response.status_code}')
    response.raise_for_status()

    data = response.json()
    content = data['choices'][0]['message']['content'].strip()
    citations = data.get('citations') or []
    return content, citations


@retry_with_backoff()
def fetch_company_description(company_name, website_url, user=None, api_key=None):
    """
    Ask Perplexity for a short, factual description of a company.
    Returns (description_text, citations) where citations is a list of
    source URLs pulled from the response's 'citations' field.

    user / api_key: see _chat_completion.

    Raises TransientAPIError on network failures, timeouts, rate limiting,
    or server errors, which the decorator retries with backoff.
    """
    prompt = f'Write a short, factual 2-3 sentence description of the company "{company_name}"'
    if website_url:
        prompt += f' (website: {website_url})'
    prompt += '. Stick to verifiable facts — what it does, its industry, and any notable details.'

    return _chat_completion([
        {
            'role': 'system',
            'content': 'You write concise, factual company descriptions and cite your sources.',
        },
        {'role': 'user', 'content': prompt},
    ], user=user, api_key=api_key)


@retry_with_backoff()
def perplexity_search(query, count=10, user=None, api_key=None):
    """
    A brave_search()-compatible "search" built on Perplexity's grounded chat
    completions (there's no separate raw web-search endpoint here) — returns
    a list of up to `count` {'title', 'url', 'description'} dicts, same shape
    as brave_search's results, so callers can treat the two sources
    interchangeably. 'title' is always '' (Perplexity gives sources as bare
    citation URLs, not titled results) — downstream company-name derivation
    already falls back to the URL's domain when title is blank.

    user / api_key: see _chat_completion.

    Raises TransientAPIError on network failures, timeouts, rate limiting,
    or server errors, which the decorator retries with backoff.
    """
    content, citations = _chat_completion([
        {
            'role': 'system',
            'content': (
                'You are a web search engine. Answer the query with a factual summary '
                'grounded in real sources, so the citations you return are a good list '
                'of relevant, real web pages for this query.'
            ),
        },
        {'role': 'user', 'content': query},
    ], user=user, api_key=api_key)

    return [
        {'title': '', 'url': url, 'description': content[:200]}
        for url in citations[:count]
    ]
