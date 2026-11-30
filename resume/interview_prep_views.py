import logging

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from resume.models import AppSettings, InterviewPrep, TailoredResume
from resume.services.interview_prep import generate_interview_prep
from resume.services.openrouter import OpenRouterService

logger = logging.getLogger(__name__)


@login_required
@require_http_methods(['GET', 'POST'])
def interview_prep(request, pk):
    resume = get_object_or_404(
        TailoredResume.objects.select_related('application__job_description'), pk=pk, owner=request.user)
    if request.method == 'POST':
        # The cheap utility model is plenty for study notes; fall back to the primary model.
        model_id = (request.POST.get('model_id', '').strip()
                    or AppSettings.get('utility_model', '', user=request.user).strip()
                    or AppSettings.get('default_model', '', user=request.user).strip())
        if not model_id:
            messages.error(request, 'No model configured. Set a model in Settings.')
        else:
            try:
                generate_interview_prep(request.user, resume, model_id, OpenRouterService(request.user))
            except ValueError as exc:
                messages.error(request, f'Interview prep failed: {exc}')
            except Exception:
                logger.exception('Interview prep generation failed for resume %s', pk)
                messages.error(request, 'Interview prep failed. Try again, or pick another model.')
            else:
                messages.success(request, 'Interview preparation generated.')
        return redirect('interview_prep', pk=pk)
    prep = InterviewPrep.objects.filter(tailored_resume=resume).first()
    return render(request, 'resume/interview_prep.html', {
        'resume': resume,
        'prep': prep,
        'content': prep.content if prep else None,
        'stale': bool(prep and prep.resume_revision_number != resume.revision_number),
    })
