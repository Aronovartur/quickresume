"""
Views for the QuickResume application.
"""
import json
import os
import datetime

from django.conf import settings
from django.contrib import messages
from django.db.models import Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import (
    GenerateResumeForm, JobDescriptionForm,
    MasterResumeForm, ResumeLinkForm, SettingsForm, TailoredResumeEditForm,
    UserStoryForm,
)
from .models import (
    APIUsage, AppSettings, CoverLetter, JobDescription,
    MasterResume, ResumeLink, TailoredResume,
)
from .services.openrouter import OpenRouterService
from .services.pdf_generator import generate_ats_resume_pdf, generate_cover_letter_pdf

# Model used as QA fallback when no utility model is configured
_QA_FALLBACK_MODEL = 'meta-llama/llama-3.2-3b-instruct:free'


def _run_pdf_qa(tailored, resume_content, service, qa_model):
    """
    Send resume text to a cheap model for a quick presentability check.
    Saves qa_passed / qa_model on the TailoredResume and logs APIUsage.
    Non-fatal — silently skips on any error.
    """
    try:
        qa_result = service.qa_check_resume(resume_content, qa_model)
        tailored.qa_passed = qa_result['passed']
        tailored.qa_model = qa_model
        tailored.save(update_fields=['qa_passed', 'qa_model'])
        APIUsage.objects.create(
            model=qa_model,
            prompt_tokens=qa_result['prompt_tokens'],
            completion_tokens=qa_result['completion_tokens'],
            cost_usd=qa_result['cost_usd'],
            purpose='pdf_qa',
        )
    except Exception:
        pass
from .services.docx_parser import parse_docx, guess_resume_name
from .services.pdf_parser import parse_pdf, guess_resume_name_from_pdf
from .services.token_utils import compress_resume, compress_text, token_estimate


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

def dashboard(request):
    master_count = MasterResume.objects.count()
    jd_count = JobDescription.objects.count()
    tailored_count = TailoredResume.objects.count()
    recent_resumes = TailoredResume.objects.select_related(
        'job_description', 'master_resume'
    ).order_by('-created_at')[:10]

    total_spend_result = APIUsage.objects.aggregate(total=Sum('cost_usd'))
    total_spend = total_spend_result['total'] or 0

    context = {
        'master_count': master_count,
        'jd_count': jd_count,
        'tailored_count': tailored_count,
        'recent_resumes': recent_resumes,
        'total_spend': total_spend,
    }
    return render(request, 'resume/dashboard.html', context)


# ---------------------------------------------------------------------------
# Master Resume
# ---------------------------------------------------------------------------

def master_resume_list(request):
    role_filter = request.GET.get('role', '')
    resumes = MasterResume.objects.all()
    if role_filter:
        resumes = resumes.filter(target_role=role_filter)
    role_choices = MasterResume.ROLE_CHOICES
    return render(request, 'resume/master_resume_list.html', {
        'resumes': resumes,
        'role_choices': role_choices,
        'role_filter': role_filter,
    })


def master_resume_create(request):
    if request.method == 'POST':
        form = MasterResumeForm(request.POST)
        if form.is_valid():
            resume = form.save()
            messages.success(request, f'Master resume "{resume.name}" created successfully.')
            return redirect('master_resume_list')
    else:
        form = MasterResumeForm()
    return render(request, 'resume/master_resume_form.html', {
        'form': form,
        'action': 'Create',
        'title': 'Create Master Resume',
    })


def import_master_resume_docx(request):
    """
    POST: accept a .docx or .pdf upload, parse it, create a MasterResume in a
    draft state, then redirect to the edit form so the user can review
    and save.
    GET: renders a small upload form.
    """
    if request.method == 'POST':
        uploaded = request.FILES.get('resume_file')
        if not uploaded:
            messages.error(request, 'No file selected.')
            return redirect('master_resume_list')

        file_name = uploaded.name.lower()

        if file_name.endswith('.docx'):
            try:
                from docx import Document as DocxDocument
                doc = DocxDocument(uploaded)
                content = parse_docx(doc)
                suggested_name = guess_resume_name(uploaded.name, doc)
            except Exception as exc:
                messages.error(request, f'Could not parse the .docx file: {exc}')
                return redirect('master_resume_list')

        elif file_name.endswith('.pdf'):
            try:
                content = parse_pdf(uploaded)
                suggested_name = guess_resume_name_from_pdf(uploaded.name, content)
            except Exception as exc:
                messages.error(request, f'Could not parse the PDF: {exc}')
                return redirect('master_resume_list')

        else:
            messages.error(request, 'Only .docx and .pdf files are supported.')
            return redirect('master_resume_list')

        if not content.strip():
            messages.error(request, 'The file appears to be empty or unreadable.')
            return redirect('master_resume_list')

        resume = MasterResume.objects.create(
            name=f"{suggested_name} (imported)",
            content=content,
            is_active=False,  # inactive until the user reviews and saves
        )
        messages.success(
            request,
            'Resume imported. Review the content below, set a name and role, then save.'
        )
        return redirect('master_resume_edit', pk=resume.pk)

    # GET — simple upload form
    return render(request, 'resume/import_docx.html', {})


@require_POST
def duplicate_master_resume(request, pk):
    original = get_object_or_404(MasterResume, pk=pk)
    copy = MasterResume.objects.create(
        name=f"{original.name} (copy)",
        target_role=original.target_role,
        content=original.content,
        is_active=original.is_active,
    )
    messages.success(request, f'Duplicated as "{copy.name}". Edit it to tailor for a new role.')
    return redirect('master_resume_edit', pk=copy.pk)


def master_resume_edit(request, pk):
    resume = get_object_or_404(MasterResume, pk=pk)
    if request.method == 'POST':
        form = MasterResumeForm(request.POST, instance=resume)
        if form.is_valid():
            form.save()
            messages.success(request, f'Master resume "{resume.name}" updated successfully.')
            return redirect('master_resume_list')
    else:
        form = MasterResumeForm(instance=resume)
    return render(request, 'resume/master_resume_form.html', {
        'form': form,
        'action': 'Update',
        'title': f'Edit: {resume.name}',
        'resume': resume,
    })


@require_POST
def master_resume_delete(request, pk):
    resume = get_object_or_404(MasterResume, pk=pk)
    name = resume.name
    resume.delete()
    messages.success(request, f'Master resume "{name}" deleted.')
    return redirect('master_resume_list')


# ---------------------------------------------------------------------------
# Job Descriptions
# ---------------------------------------------------------------------------

def job_description_list(request):
    job_descriptions = JobDescription.objects.all()
    return render(request, 'resume/job_description_list.html', {
        'job_descriptions': job_descriptions,
    })


def job_description_create(request):
    if request.method == 'POST':
        form = JobDescriptionForm(request.POST)
        if form.is_valid():
            jd = form.save()
            messages.success(request, f'Job description "{jd.title}" saved.')
            # Allow redirect to generate page from here
            if request.POST.get('generate_after'):
                return redirect(f'/generate/?jd={jd.pk}')
            return redirect('job_description_list')
    else:
        form = JobDescriptionForm()
    return render(request, 'resume/job_description_form.html', {
        'form': form,
        'action': 'Create',
        'title': 'Add Job Description',
    })


def job_description_edit(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk)
    if request.method == 'POST':
        form = JobDescriptionForm(request.POST, instance=jd)
        if form.is_valid():
            form.save()
            messages.success(request, f'Job description "{jd.title}" updated.')
            if request.POST.get('generate_after'):
                return redirect(f'/generate/?jd={jd.pk}')
            return redirect('job_description_list')
    else:
        form = JobDescriptionForm(instance=jd)
    return render(request, 'resume/job_description_form.html', {
        'form': form,
        'action': 'Update',
        'title': f'Edit: {jd.title}',
        'jd': jd,
    })


@require_POST
def job_description_delete(request, pk):
    jd = get_object_or_404(JobDescription, pk=pk)
    title = str(jd)
    jd.delete()
    messages.success(request, f'Job description "{title}" deleted.')
    return redirect('job_description_list')


# ---------------------------------------------------------------------------
# Generate Resume
# ---------------------------------------------------------------------------

def generate_resume(request):
    # Pre-fetch models for the dropdown
    model_choices = []
    models_list = []
    fetch_error = None

    try:
        service = OpenRouterService()
        raw_models = service.get_models()
        ranked = service.rank_models_for_resume(raw_models)
        models_list = ranked
        default_model = AppSettings.get('default_model', '')
        for m in ranked:
            label = f"{m['name']} | ctx:{m['context_length']:,} | {m['cost_tier']} cost"
            model_choices.append((m['id'], label))
    except Exception as e:
        fetch_error = str(e)

    initial_jd = request.GET.get('jd')
    initial_mr = request.GET.get('mr')
    default_model = AppSettings.get('default_model', '')

    if request.method == 'POST':
        form = GenerateResumeForm(
            request.POST,
            model_choices=model_choices if model_choices else None,
            initial_jd=initial_jd,
            initial_mr=initial_mr,
        )
        if form.is_valid():
            master_resume = form.cleaned_data['master_resume']
            job_description = form.cleaned_data['job_description']
            model_id = form.cleaned_data['model_id']
            notes = form.cleaned_data.get('notes', '')
            is_government_job = form.cleaned_data.get('is_government_job', False)

            utility_model = AppSettings.get('utility_model', '').strip()
            service = OpenRouterService()

            # --- Step 1: compress inputs (no LLM) ---
            compressed_resume = compress_resume(master_resume.content)
            compressed_jd    = compress_text(job_description.content)

            preprocessing_log = []  # collects utility call summaries for the notes field

            # --- Step 2: utility-model preprocessing (if configured) ---
            clean_jd = compressed_jd
            keywords = None

            if utility_model:
                # Strip JD boilerplate
                try:
                    strip_result = service.strip_jd_boilerplate(compressed_jd, utility_model)
                    clean_jd = strip_result['content']
                    APIUsage.objects.create(
                        model=utility_model,
                        prompt_tokens=strip_result['prompt_tokens'],
                        completion_tokens=strip_result['completion_tokens'],
                        cost_usd=strip_result['cost_usd'],
                        purpose='jd_preprocessing',
                    )
                    saved = token_estimate(compressed_jd) - token_estimate(clean_jd)
                    preprocessing_log.append(
                        f"JD stripped by {utility_model} "
                        f"(~{max(0, saved)} tokens saved)"
                    )
                except Exception as e:
                    # Non-fatal — fall back to compressed JD
                    clean_jd = compressed_jd
                    preprocessing_log.append(f"JD strip skipped ({e})")

                # Extract keywords
                try:
                    kw_result = service.extract_keywords(clean_jd, utility_model)
                    keywords = kw_result['content']
                    APIUsage.objects.create(
                        model=utility_model,
                        prompt_tokens=kw_result['prompt_tokens'],
                        completion_tokens=kw_result['completion_tokens'],
                        cost_usd=kw_result['cost_usd'],
                        purpose='keyword_extraction',
                    )
                    preprocessing_log.append(
                        f"Keywords extracted: {keywords[:80]}{'…' if len(keywords) > 80 else ''}"
                    )
                except Exception as e:
                    keywords = None
                    preprocessing_log.append(f"Keyword extraction skipped ({e})")

            # --- Step 3: primary model generates the resume ---
            try:
                result = service.generate_tailored_resume(
                    master_resume_content=compressed_resume,
                    job_description_content=clean_jd,
                    model_id=model_id,
                    keywords=keywords,
                    is_government_job=is_government_job,
                )
            except Exception as e:
                messages.error(request, f'Error generating resume: {e}')
                return render(request, 'resume/generate_resume.html', {
                    'form': form,
                    'models_list': models_list,
                    'fetch_error': fetch_error,
                    'default_model': default_model,
                    'utility_model': utility_model,
                })

            # Save primary APIUsage record
            APIUsage.objects.create(
                model=model_id,
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
                purpose='resume_generation',
            )

            # Append preprocessing log to notes
            if preprocessing_log:
                separator = '\n\n[Preprocessing]\n'
                notes = (notes + separator + '\n'.join(preprocessing_log)).strip()

            # Save TailoredResume
            tailored = TailoredResume.objects.create(
                master_resume=master_resume,
                job_description=job_description,
                content=result['content'],
                assessment=result.get('assessment', ''),
                model_used=model_id,
                prompt_tokens=result['prompt_tokens'],
                completion_tokens=result['completion_tokens'],
                cost_usd=result['cost_usd'],
                notes=notes,
            )

            # Generate PDF
            try:
                timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
                pdf_filename = f'resume_{tailored.pk}_{timestamp}.pdf'
                pdf_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
                os.makedirs(pdf_dir, exist_ok=True)
                pdf_path = os.path.join(pdf_dir, pdf_filename)

                generate_ats_resume_pdf(result['content'], pdf_path)

                # Store relative path for FileField
                tailored.pdf_file = f'resumes/{pdf_filename}'
                tailored.save()

                # QA check — use utility model or fallback to a cheap llama model
                qa_model = utility_model or _QA_FALLBACK_MODEL
                _run_pdf_qa(tailored, result['content'], service, qa_model)

                messages.success(request, 'Resume generated and PDF created successfully!')
            except Exception as e:
                messages.warning(request, f'Resume saved but PDF generation failed: {e}')

            return redirect('tailored_resume_detail', pk=tailored.pk)
    else:
        form = GenerateResumeForm(
            model_choices=model_choices if model_choices else None,
            initial_jd=initial_jd,
            initial_mr=initial_mr,
        )
        if default_model and model_choices:
            # Pre-select default model if available
            form.fields['model_id'].initial = default_model

    utility_model = AppSettings.get('utility_model', '').strip()
    return render(request, 'resume/generate_resume.html', {
        'form': form,
        'models_list': models_list,
        'fetch_error': fetch_error,
        'default_model': default_model,
        'utility_model': utility_model,
    })


# ---------------------------------------------------------------------------
# Tailored Resumes
# ---------------------------------------------------------------------------

def tailored_resume_list(request):
    resumes = TailoredResume.objects.select_related(
        'job_description', 'master_resume'
    ).all()
    return render(request, 'resume/tailored_resume_list.html', {'resumes': resumes})


def tailored_resume_detail(request, pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('job_description', 'master_resume'),
        pk=pk,
    )
    links = resume.links.all()
    link_form = ResumeLinkForm()
    cover_letter = getattr(resume, 'cover_letter', None)
    primary_model = AppSettings.get('default_model', '')
    utility_model = AppSettings.get('utility_model', '')

    return render(request, 'resume/tailored_resume_detail.html', {
        'resume': resume,
        'links': links,
        'link_form': link_form,
        'cover_letter': cover_letter,
        'primary_model': primary_model,
        'utility_model': utility_model,
    })


def tailored_resume_edit(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk)
    if request.method == 'POST':
        form = TailoredResumeEditForm(request.POST, instance=resume)
        if form.is_valid():
            form.save()
            messages.success(request, 'Resume updated.')
            return redirect('tailored_resume_detail', pk=pk)
    else:
        form = TailoredResumeEditForm(instance=resume)
    return render(request, 'resume/tailored_resume_edit.html', {
        'form': form,
        'resume': resume,
    })


@require_POST
def quick_save_resume_content(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk)
    content = request.POST.get('content')
    if content is not None:
        resume.content = content
        resume.save(update_fields=['content'])
        messages.success(request, 'Resume content saved.')
    return redirect('tailored_resume_detail', pk=pk)


@require_POST
def tailored_resume_delete(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk)
    resume.delete()
    messages.success(request, 'Resume deleted.')
    return redirect('tailored_resume_list')


def download_pdf(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk)
    if not resume.pdf_file:
        raise Http404("No PDF available for this resume.")
    pdf_path = os.path.join(settings.MEDIA_ROOT, str(resume.pdf_file))
    if not os.path.exists(pdf_path):
        raise Http404("PDF file not found on disk.")
    response = FileResponse(
        open(pdf_path, 'rb'),
        content_type='application/pdf',
    )
    safe_title = ''.join(
        c if c.isalnum() or c in '-_ ' else '_'
        for c in str(resume.job_description)
    ).strip()
    response['Content-Disposition'] = f'attachment; filename="resume_{safe_title}.pdf"'
    return response


@require_POST
def regenerate_pdf(request, pk):
    resume = get_object_or_404(TailoredResume, pk=pk)
    try:
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        pdf_filename = f'resume_{resume.pk}_{timestamp}.pdf'
        pdf_dir = os.path.join(settings.MEDIA_ROOT, 'resumes')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, pdf_filename)

        generate_ats_resume_pdf(resume.content, pdf_path)

        resume.pdf_file = f'resumes/{pdf_filename}'
        resume.save()

        # QA check after regeneration
        qa_model = AppSettings.get('utility_model', '').strip() or _QA_FALLBACK_MODEL
        _run_pdf_qa(resume, resume.content, OpenRouterService(), qa_model)

        messages.success(request, 'PDF regenerated successfully.')
    except Exception as e:
        messages.error(request, f'PDF regeneration failed: {e}')
    return redirect('tailored_resume_detail', pk=pk)


# ---------------------------------------------------------------------------
# Cover Letter
# ---------------------------------------------------------------------------

def generate_cover_letter_view(request, resume_pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('job_description', 'master_resume'),
        pk=resume_pk,
    )

    if request.method != 'POST':
        return redirect('tailored_resume_detail', pk=resume_pk)

    utility_model = AppSettings.get('utility_model', '').strip()
    primary_model = AppSettings.get('default_model', '').strip()
    # Allow overriding model via form
    form_model = request.POST.get('model_id', '').strip()
    model_id = form_model or primary_model

    if not model_id:
        messages.error(request, 'No model configured. Set a primary model in Settings.')
        return redirect('tailored_resume_detail', pk=resume_pk)

    service = OpenRouterService()
    jd = resume.job_description
    compressed_resume = compress_resume(resume.content)
    compressed_jd = compress_text(jd.content)

    # --- Primary model: write cover letter ---
    try:
        result = service.generate_cover_letter(
            resume_content=compressed_resume,
            jd_content=compressed_jd,
            model_id=model_id,
            company_name=jd.company or None,
            job_title=jd.title or None,
        )
    except Exception as e:
        messages.error(request, f'Cover letter generation failed: {e}')
        return redirect('tailored_resume_detail', pk=resume_pk)

    APIUsage.objects.create(
        model=model_id,
        prompt_tokens=result['prompt_tokens'],
        completion_tokens=result['completion_tokens'],
        cost_usd=result['cost_usd'],
        purpose='cover_letter',
    )

    # Save or update cover letter
    cl, _ = CoverLetter.objects.update_or_create(
        tailored_resume=resume,
        defaults={
            'content': result['content'],
            'gaps_identified': '',
            'model_used': model_id,
            'prompt_tokens': result['prompt_tokens'],
            'completion_tokens': result['completion_tokens'],
            'cost_usd': result['cost_usd'],
            'pdf_file': '',
        },
    )

    # Generate PDF
    try:
        timestamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
        pdf_filename = f'cover_letter_{cl.pk}_{timestamp}.pdf'
        pdf_dir = os.path.join(settings.MEDIA_ROOT, 'cover_letters')
        os.makedirs(pdf_dir, exist_ok=True)
        pdf_path = os.path.join(pdf_dir, pdf_filename)
        generate_cover_letter_pdf(
            result['content'], pdf_path,
            job_title=jd.title, company=jd.company,
        )
        cl.pdf_file = f'cover_letters/{pdf_filename}'
        cl.save()
    except Exception as e:
        messages.warning(request, f'Cover letter saved but PDF failed: {e}')

    messages.success(request, 'Cover letter generated.')
    return redirect('tailored_resume_detail', pk=resume_pk)


def download_cover_letter_pdf(request, resume_pk):
    cl = get_object_or_404(CoverLetter, tailored_resume__pk=resume_pk)
    if not cl.pdf_file:
        raise Http404("No PDF available.")
    pdf_path = os.path.join(settings.MEDIA_ROOT, str(cl.pdf_file))
    if not os.path.exists(pdf_path):
        raise Http404("PDF file not found on disk.")
    response = FileResponse(open(pdf_path, 'rb'), content_type='application/pdf')
    safe_title = ''.join(
        c if c.isalnum() or c in '-_ ' else '_'
        for c in str(cl.tailored_resume.job_description)
    ).strip()
    response['Content-Disposition'] = f'attachment; filename="cover_letter_{safe_title}.pdf"'
    return response


# ---------------------------------------------------------------------------
# Resume Links
# ---------------------------------------------------------------------------

@require_POST
def add_resume_link(request, resume_pk):
    resume = get_object_or_404(TailoredResume, pk=resume_pk)
    form = ResumeLinkForm(request.POST)
    if form.is_valid():
        link = form.save(commit=False)
        link.tailored_resume = resume
        link.save()
        messages.success(request, f'Link "{link.label}" added.')
    else:
        messages.error(request, 'Invalid link data. Please check the fields.')
    return redirect('tailored_resume_detail', pk=resume_pk)


def edit_resume_link(request, pk):
    link = get_object_or_404(ResumeLink, pk=pk)
    resume_pk = link.tailored_resume.pk
    if request.method == 'POST':
        form = ResumeLinkForm(request.POST, instance=link)
        if form.is_valid():
            form.save()
            messages.success(request, f'Link "{link.label}" updated.')
            return redirect('tailored_resume_detail', pk=resume_pk)
    else:
        form = ResumeLinkForm(instance=link)
    return render(request, 'resume/resume_link_edit.html', {
        'form': form,
        'link': link,
        'resume_pk': resume_pk,
    })


@require_POST
def delete_resume_link(request, pk):
    link = get_object_or_404(ResumeLink, pk=pk)
    resume_pk = link.tailored_resume.pk
    link.delete()
    messages.success(request, 'Link deleted.')
    return redirect('tailored_resume_detail', pk=resume_pk)


@require_POST
def delete_cover_letter(request, resume_pk):
    cl = get_object_or_404(CoverLetter, tailored_resume__pk=resume_pk)
    cl.delete()
    messages.success(request, 'Cover letter deleted.')
    return redirect('tailored_resume_detail', pk=resume_pk)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def settings_view(request):
    models_list = []
    fetch_error = None
    account_info = None

    service = OpenRouterService()

    if request.method == 'POST':
        form = SettingsForm(request.POST)
        if form.is_valid():
            api_key = form.cleaned_data.get('openrouter_api_key', '').strip()
            default_model = form.cleaned_data.get('default_model', '').strip()

            if api_key:
                AppSettings.set('openrouter_api_key', api_key)
            if default_model is not None:
                AppSettings.set('default_model', default_model)
            utility_model_val = form.cleaned_data.get('utility_model', '').strip()
            AppSettings.set('utility_model', utility_model_val)
            resume_prompt_val = form.cleaned_data.get('resume_system_prompt', '').strip()
            AppSettings.set('resume_system_prompt', resume_prompt_val)

            messages.success(request, 'Settings saved.')
            return redirect('settings')
    else:
        current_key = AppSettings.get('openrouter_api_key', '')
        current_model = AppSettings.get('default_model', '')
        current_utility = AppSettings.get('utility_model', '')
        current_prompt = AppSettings.get('resume_system_prompt', '')
        form = SettingsForm(initial={
            'openrouter_api_key': current_key,
            'default_model': current_model,
            'utility_model': current_utility,
            'resume_system_prompt': current_prompt,
        })

    # Try to fetch models
    try:
        raw_models = service.get_models()
        models_list = service.rank_models_for_resume(raw_models)
    except Exception as e:
        fetch_error = str(e)

    # Try to fetch account info
    try:
        account_info = service.get_account_credits()
    except Exception as e:
        account_info = {'error': str(e)}

    # API usage from DB
    usage_records = APIUsage.objects.order_by('-created_at')[:50]
    total_spend_result = APIUsage.objects.aggregate(total=Sum('cost_usd'))
    total_spend = total_spend_result['total'] or 0

    return render(request, 'resume/settings.html', {
        'form': form,
        'models_list': models_list,
        'fetch_error': fetch_error,
        'account_info': account_info,
        'usage_records': usage_records,
        'total_spend': total_spend,
    })


# ---------------------------------------------------------------------------
# Extension API
# ---------------------------------------------------------------------------

@csrf_exempt
@require_POST
def job_description_push(request):
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    title = data.get('title', '').strip()
    company = data.get('company', '').strip()
    content = data.get('content', '').strip()
    url = data.get('url', '').strip()

    if not title and not content:
        return JsonResponse({'error': 'title or content is required'}, status=400)

    jd = JobDescription.objects.create(
        title=title or 'Untitled',
        company=company,
        content=content,
        url=url,
    )

    display_title = f"{jd.title} at {jd.company}" if jd.company else jd.title
    response = JsonResponse({'id': jd.id, 'title': display_title, 'created': True}, status=201)
    response['Access-Control-Allow-Origin'] = '*'
    return response


def user_story_view(request):
    if request.method == 'POST':
        form = UserStoryForm(request.POST)
        if form.is_valid():
            AppSettings.set('user_story', form.cleaned_data.get('content', '').strip())
            messages.success(request, 'User story saved.')
            return redirect('user_story')
    else:
        form = UserStoryForm(initial={'content': AppSettings.get('user_story', '')})

    return render(request, 'resume/user_story.html', {'form': form})
