"""Account-scoped setup checks. GET requests never contact model providers."""
import requests
from django.urls import reverse

from resume.models import AppSettings, JobDescription, MasterResume, TailoredResume
from .ollama import is_ollama, get_base_url, get_models as ollama_models
from .openrouter import OpenRouterService, OPENROUTER_BASE_URL


def model_configuration(user, target='primary'):
    model = AppSettings.get('default_model', '', user=user).strip()
    if target == 'batch':
        model = AppSettings.get('batch_model', '', user=user).strip() or model
    provider = 'Ollama' if is_ollama(model) else 'OpenRouter'
    if not model:
        return {'model': '', 'provider': 'Not selected', 'configured': False, 'message': 'Select a Primary Model in Settings.'}
    if is_ollama(model):
        try:
            ready = bool(get_base_url(user))
        except ValueError:
            ready = False
        message = 'Ollama address configured; use Check connection to verify it.' if ready else 'Set a valid Ollama server address in Settings.'
    else:
        ready = bool(OpenRouterService(user).api_key)
        message = 'OpenRouter key configured; use Check connection to verify it.' if ready else 'Add your OpenRouter API key in Settings.'
    return {'model': model, 'provider': provider, 'configured': ready, 'message': message}


def check_provider(user, target='primary'):
    config = model_configuration(user, target)
    result = {**config, 'ok': False}
    if not config['configured']:
        return result
    try:
        if config['provider'] == 'Ollama':
            models = ollama_models(user)
        else:
            service = OpenRouterService(user)
            auth = requests.get(f'{OPENROUTER_BASE_URL}/auth/key', headers=service._headers(), timeout=(5, 10))
            if auth.status_code in (401, 403):
                return {**result, 'message': 'OpenRouter rejected this API key. Update it in Settings.'}
            auth.raise_for_status()
            if not isinstance(auth.json().get('data'), dict):
                raise ValueError('Invalid authentication response')
            response = requests.get(f'{OPENROUTER_BASE_URL}/models', headers=service._headers(), timeout=(5, 10))
            response.raise_for_status()
            models = response.json()['data']
        if not any(model.get('id') == config['model'] for model in models):
            message = ('This Ollama model is not installed or is not a local model. Pull the model on the Ollama host, then check again.'
                       if config['provider'] == 'Ollama' else 'This model ID is not in the OpenRouter catalog. Choose an available model in Settings.')
            return {**result, 'message': message}
    except (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return {**result, 'message': ('Cannot reach Ollama or list its models. Check the server address. In Docker Desktop, use http://host.docker.internal:11434 to reach your computer.'
                                     if config['provider'] == 'Ollama' else 'Could not verify OpenRouter. Check network access and provider availability, then try again.')}
    return {**result, 'ok': True, 'message': 'Connection verified and selected model found. This checks availability, not generation quality, capacity or credit balance. No content was generated.'}


def setup_steps(user):
    source = MasterResume.objects.filter(owner=user, is_active=True).exclude(content__regex=r'^\s*$').exists()
    jd = JobDescription.objects.filter(owner=user).exclude(content__regex=r'^\s*$').exists()
    configuration = model_configuration(user)
    resumes = TailoredResume.objects.filter(owner=user).order_by('-created_at')
    generated = resumes.exists()
    usable_pdf = None
    for resume in resumes.exclude(pdf_file=''):
        if not resume.pdf_is_stale and resume.pdf_revision_number == resume.revision_number:
            try:
                if resume.pdf_file.storage.exists(resume.pdf_file.name):
                    usable_pdf = resume
                    break
            except OSError:
                pass
    steps = [
        {'key': 'model', 'title': 'Choose a generation model', 'done': configuration['configured'], 'detail': configuration['message'],
         'why': 'Tailoring calls a language model, so nothing can be generated until one is selected. Use an OpenRouter key from openrouter.ai/keys, or point to a local Ollama server.',
         'url': reverse('settings'), 'action': 'Open Settings'},
        {'key': 'resume', 'title': 'Import and review your master resume', 'done': source, 'detail': 'Save an active resume with source content.',
         'why': 'Your master resume is the only source of facts. Tailored versions reword it for a job but should never invent experience.',
         'url': reverse('master_resume_import'), 'action': 'Import resume'},
        {'key': 'job', 'title': 'Add a job description', 'done': jd, 'detail': 'Paste or capture a posting with the role requirements.',
         'why': 'The posting tells QuickResume which skills and keywords to emphasize.',
         'url': reverse('job_description_create'), 'action': 'Add job description'},
        {'key': 'generate', 'title': 'Generate a tailored resume', 'done': generated, 'detail': 'Choose your source resume and target job. Follow progress in Background Work.',
         'why': 'This pairs your resume with the job and produces a draft you can edit.',
         'url': reverse('generate_resume'), 'action': 'Generate resume'},
        {'key': 'pdf', 'title': 'Review and download a current PDF', 'done': usable_pdf is not None,
         'detail': 'A PDF is ready only when the file exists and matches the current draft revision. Review it before submitting.',
         'why': 'Always read the final PDF yourself before sending it to an employer.',
         'url': reverse('tailored_resume_detail', args=[usable_pdf.pk]) if usable_pdf else reverse('tailored_resume_list'),
         'action': 'Review PDF' if usable_pdf else 'Review resumes'},
    ]
    next_step = next((step for step in steps if not step['done']), None)
    for step in steps:
        step['is_next'] = step is next_step
    return steps, configuration


DISMISSED_KEY = 'onboarding_dismissed'
WELCOMED_KEY = 'onboarding_welcomed'


def onboarding_summary(user):
    """Progress for the dashboard card: steps, counts, the next step, dismissal."""
    steps, configuration = setup_steps(user)
    completed = sum(step['done'] for step in steps)
    dismissed = AppSettings.get(DISMISSED_KEY, '', user=user) == '1'
    return {
        'steps': steps, 'configuration': configuration, 'completed': completed, 'total': len(steps),
        'percent': round(100 * completed / len(steps)),
        'next_step': next((step for step in steps if step['is_next']), None),
        'dismissed': dismissed,
        'show_card': not dismissed and completed < len(steps),
    }


def set_dismissed(user, dismissed):
    AppSettings.set(DISMISSED_KEY, '1' if dismissed else '', user=user)


def should_welcome(user):
    """True once for a brand-new account with no data; marks the account welcomed."""
    if AppSettings.get(WELCOMED_KEY, '', user=user) or AppSettings.get(DISMISSED_KEY, '', user=user):
        return False
    if (MasterResume.objects.filter(owner=user).exists() or JobDescription.objects.filter(owner=user).exists()
            or TailoredResume.objects.filter(owner=user).exists()):
        return False
    AppSettings.set(WELCOMED_KEY, '1', user=user)
    return True
