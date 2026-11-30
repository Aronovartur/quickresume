"""Form editor for a tailored resume: structured edits, template choice, live preview.

The resume stays the marker-based markdown it always was. The editor parses it
into sections/roles/bullets (services/resume_structure.py), the browser edits
that structure, and saving serializes it back through the normal revision path.
"""
import json

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_http_methods, require_POST

from resume.models import TailoredResume
from resume.services.pdf_generator import preview_resume
from resume.services.resume_structure import parse_resume, serialize_resume
from resume.services.resume_templates import (
    ACCENTS, DEFAULT_SETTINGS, FONT_STACKS, PAGE_SIZES, TEMPLATES, TEMPLATE_FONT_PRESETS,
    normalize_settings,
)
from resume.services.revisions import RevisionConflict, save_revision

MAX_BODY_BYTES = 512 * 1024


def _payload(request):
    if len(request.body) > MAX_BODY_BYTES:
        return None, JsonResponse({'error': 'The resume is too large to edit here.'}, status=413)
    try:
        data = json.loads(request.body)
        structure = data['structure']
        if not isinstance(structure, dict) or not isinstance(structure.get('sections', []), list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return None, JsonResponse({'error': 'Malformed request.'}, status=400)
    return data, None


@login_required
@require_http_methods(['GET'])
def resume_designer(request, pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('application__job_description'), pk=pk, owner=request.user,
    )
    return render(request, 'resume/resume_designer.html', {
        'resume': resume,
        'state': {
            'structure': parse_resume(resume.content),
            # A resume that never picked a template keeps the classic look.
            'settings': normalize_settings(resume.template_settings or {'template': 'classic'}),
            'has_saved_settings': bool(resume.template_settings),
            'version': resume.revision_number,
            'defaults': DEFAULT_SETTINGS,
            'templates': [{'id': i, 'name': n, 'description': d} for i, n, d in TEMPLATES],
            'font_presets': TEMPLATE_FONT_PRESETS,
            'fonts': list(FONT_STACKS),
            'accents': ACCENTS,
            'page_sizes': PAGE_SIZES,
        },
    })


@login_required
@require_POST
def resume_designer_preview(request, pk):
    get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    data, error = _payload(request)
    if error:
        return error
    html, pages = preview_resume(serialize_resume(data['structure']), _settings_or_classic(data))
    return JsonResponse({'html': html, 'pages': pages})


@login_required
@require_POST
def resume_designer_save(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk, owner=request.user)
    data, error = _payload(request)
    if error:
        return error
    try:
        expected_version = int(data['version'])
    except (KeyError, TypeError, ValueError):
        return JsonResponse({'error': 'Malformed request.'}, status=400)
    content = serialize_resume(data['structure'])
    # Serializing normalizes layout, so an untouched structure must not become a new revision.
    if content == serialize_resume(parse_resume(resume.content)):
        content = resume.content
    if not content.strip():
        return JsonResponse({'error': 'A resume cannot be saved empty.'}, status=400)
    try:
        save_revision(resume, content=content, notes=resume.notes, expected_version=expected_version,
                      origin='designer')
    except RevisionConflict as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=409)
    # Formatting is a property of how the resume prints, not a content revision.
    resume.refresh_from_db()
    resume.template_settings = _settings_or_classic(data) or {}
    resume.save(update_fields=['template_settings'])
    return JsonResponse({'version': resume.revision_number, 'settings': normalize_settings(resume.template_settings)})


def _settings_or_classic(data):
    raw = data.get('settings')
    if not isinstance(raw, dict) or raw.get('template') == 'classic':
        return {'template': 'classic'} if isinstance(raw, dict) else None
    return normalize_settings(raw)
