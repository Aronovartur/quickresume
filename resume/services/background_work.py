"""One paginated, owner-scoped list; shared worker labels never enter it."""
from django.db.models import Case, CharField, F, IntegerField, Q, Value, When
from django.db.models.functions import Cast, Coalesce

from analysis.models import AnalysisRun, PostMortem
from resume.models import Application
from surveillance.models import CronJobRun
from workers.services.queue_policy import QUEUE_COMMANDS

FIELDS = ('pk', 'kind', 'title', 'work_status', 'work_time', 'work_error',
          'heartbeat', 'lease_end', 'target_id', 'progress_current', 'progress_total', 'priority')


def _rows(queryset, *, kind, title, status, time, error, worker, target, progress=False):
    return queryset.annotate(
        kind=Value(kind, output_field=CharField()), title=F(title),
        work_status=status, work_time=time, work_error=F(error),
        heartbeat=F(f'{worker}heartbeat_at'), lease_end=F(f'{worker}lease_expires_at'),
        target_id=F(target),
        progress_current=F('current') if progress else Cast(Value(None), IntegerField()),
        progress_total=F('total') if progress else Cast(Value(None), IntegerField()),
    ).annotate(priority=Case(
        When(work_status__in=('queued', 'generating', 'running'), then=Value(0)),
        default=Value(1), output_field=IntegerField(),
    )).order_by().values(*FIELDS)


def background_work_for(user):
    apps = _rows(Application.objects.filter(owner=user).filter(
        ~Q(generation_status='') | Q(generation_attempts__gt=0) | Q(generation_worker__isnull=False)),
        kind='resume', title='job_description__title',
        status=Case(When(generation_status='', then=Value('not queued')),
                    default=F('generation_status'), output_field=CharField()),
        time=Coalesce('queued_at', 'created_at'), error='generation_error',
        worker='generation_worker__', target='pk')
    analyses = _rows(AnalysisRun.objects.filter(owner=user).filter(
        Q(queued_at__isnull=False) | Q(worker__isnull=False)),
        kind='analysis', title='job_description__title', status=F('status'),
        time=Coalesce('queued_at', 'created_at'), error='error', worker='worker__', target='pk')
    retrospectives = _rows(PostMortem.objects.filter(owner=user),
        kind='retrospective', title='application__job_description__title', status=F('status'),
        time=Coalesce('queued_at', 'created_at'), error='error', worker='worker__', target='application_id')
    jobs = _rows(CronJobRun.objects.filter(triggered_by=user).exclude(command_name__in=QUEUE_COMMANDS),
        kind='worker', title='command_name', status=F('status'), time=F('started_at'),
        error='error_message', worker='', target='batch_resume_request__pk', progress=True)
    return apps.union(analyses, retrospectives, jobs, all=True).order_by('priority', '-work_time', 'kind', 'pk')
