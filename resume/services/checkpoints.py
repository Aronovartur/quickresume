"""Durable primary responses. Recording a response never publishes a document."""
from django.db import transaction
from django.utils import timezone

from resume.models import GenerationCheckpoint, APIUsage
from workers.services.lifecycle import current_worker_id


def start_checkpoint(job, key=None):
    owner_id = job['user'].pk
    if (job['job_description'].owner_id != owner_id
            or job['job_description'].application.owner_id != owner_id
            or (job['master_resume'] is not None and job['master_resume'].owner_id != owner_id)):
        raise ValueError('Generation inputs must belong to the same owner.')
    values = dict(owner=job['user'], application=job['job_description'].application,
                  master_resume=job['master_resume'], worker_id=current_worker_id(),
                  model_id=job['model_id'], inputs=job.get('generation_inputs', {}),
                  system_prompt=job['system_prompt'], notes=job['notes'])
    if key:
        checkpoint, created = GenerationCheckpoint.objects.get_or_create(dedupe_key=key, defaults=values)
        if checkpoint.owner_id != job['user'].pk or checkpoint.application_id != values['application'].pk:
            raise ValueError('Attempt identity belongs to another generation.')
        return checkpoint, created
    return GenerationCheckpoint.objects.create(**values), True


@transaction.atomic
def save_response(checkpoint, result):
    # Preserve even a late response after cancellation, without publishing it.
    # Resuming it requires an explicit owner action once the worker stops.
    current = GenerationCheckpoint.objects.select_for_update().get(pk=checkpoint.pk)
    response = {name: result[name] for name in ('content', 'prompt_tokens', 'completion_tokens')}
    response['cost_usd'] = str(result['cost_usd'])
    if current.response_saved_at:
        if current.response != response:
            raise ValueError('This attempt already has a different saved response.')
    else:
        APIUsage.objects.create(owner=current.owner, model=current.model_id,
                                prompt_tokens=response['prompt_tokens'], completion_tokens=response['completion_tokens'],
                                cost_usd=response['cost_usd'], purpose='resume_generation')
        current.response = response
        current.response_saved_at = timezone.now()
        current.save(update_fields=['response', 'response_saved_at'])
    return current


def job_from_checkpoint(checkpoint, service):
    return {'user': checkpoint.owner, 'master_resume': checkpoint.master_resume,
            'job_description': checkpoint.application.job_description,
            'model_id': checkpoint.model_id, 'generation_inputs': checkpoint.inputs,
            'system_prompt': checkpoint.system_prompt, 'notes': checkpoint.notes,
            'service': service, 'checkpoint': checkpoint}
