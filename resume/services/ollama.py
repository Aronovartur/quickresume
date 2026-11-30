"""Native Ollama transport, sharing the app's model/result interface."""
from decimal import Decimal
from urllib.parse import urlsplit

import requests

PREFIX = 'ollama/'


def is_ollama(model_id):
    return isinstance(model_id, str) and model_id.startswith(PREFIX)


def validate_base_url(value):
    value = value.strip().rstrip('/')
    parts = urlsplit(value)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment or parts.path):
        raise ValueError('Use an HTTP(S) server address without credentials or a path, e.g. http://localhost:11434.')
    return value


def get_base_url(user):
    from resume.models import AppSettings
    value = AppSettings.get('ollama_base_url', '', user=user).strip()
    return validate_base_url(value) if value else ''


def get_models(user):
    base_url = get_base_url(user)
    if not base_url:
        return []
    try:
        response = requests.get(f'{base_url}/api/tags', timeout=(5, 15), allow_redirects=False)
        response.raise_for_status()
        data = response.json()
        return [{'id': PREFIX + m['name'], 'name': f"Ollama (local): {m['name']}",
                 'description': 'Installed on your Ollama server. No API charge.',
                 'context_length': 0, 'pricing': {'prompt': 0, 'completion': 0}}
                for m in data['models'] if m.get('name') and not m.get('remote_host')
                and not m['name'].endswith(':cloud') and '-cloud' not in m['name']]
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError('Cannot list Ollama models. Check the server address in Settings and that Ollama is running.') from exc


def call_model(user, messages, model_id, *, temperature=0.3, max_tokens=None,
               timeout=600, response_format=None, on_delta=None):
    from workers.services.lifecycle import assert_worker_active
    assert_worker_active()
    base_url = get_base_url(user)
    if not base_url:
        raise ValueError('Set your Ollama server address in Settings before using a local model.')
    name = model_id.removeprefix(PREFIX).strip()
    if not name or name.endswith(':cloud') or '-cloud' in name:
        raise ValueError('Choose an installed local Ollama model, not a cloud model.')
    payload = {'model': name, 'messages': messages, 'stream': False,
               'options': {'temperature': temperature, 'num_ctx': 32768}}
    if max_tokens:
        payload['options']['num_predict'] = max_tokens
    if response_format:
        payload['format'] = (response_format['json_schema']['schema']
                             if response_format.get('type') == 'json_schema' else 'json')
    try:
        with requests.post(f'{base_url}/api/chat', json=payload, timeout=(10, timeout),
                           allow_redirects=False) as response:
            response.raise_for_status()
            data = response.json()
        if data.get('error'):
            raise RuntimeError(f"Ollama: {data['error']}")
        content = data.get('message', {}).get('content')
        if not data.get('done') or data.get('done_reason') == 'length' or not isinstance(content, str) or not content.strip():
            raise RuntimeError('Ollama returned an empty or incomplete response. Try a model with sufficient context and memory.')
        assert_worker_active()
        if on_delta:
            on_delta(content, 'content')
        return {'content': content, 'prompt_tokens': data.get('prompt_eval_count', 0),
                'completion_tokens': data.get('eval_count', 0), 'cost_usd': Decimal('0')}
    except requests.Timeout as exc:
        raise RuntimeError(f'Ollama timed out after {timeout}s. Check available memory or use a smaller model.') from exc
    except requests.RequestException as exc:
        raise RuntimeError(f'Ollama request failed. Check the server is running and model "{name}" is installed (ollama pull {name}).') from exc
    except (ValueError, AttributeError, TypeError) as exc:
        raise RuntimeError('Ollama returned an invalid response.') from exc
