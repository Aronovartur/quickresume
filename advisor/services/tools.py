"""
Tools exposed to the advisor chat agent. Each search/detail tool returns only
compact, purpose-built dicts — never the raw `Job.content` field except from
get_job_details, which the agent calls deliberately for one job at a time.
This keeps a 20-row search result cheap in tokens regardless of how large the
underlying jobs table or individual postings grow.
"""
from datetime import timedelta

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import Count, Q
from django.utils import timezone

from analysis.services.queue import (
    queue_analysis_for_application, queue_post_mortem_for_application,
)
from advisor.models import JobRecommendation
from analysis.models import FollowUpDraft, PostMortem, Suggestion
from govjobs.models import GovJobPosting
from govjobs.services import fit as gov_fit
from resume.models import Application, ApplicationEvent, ApplicationLogEntry
from surveillance.models import Job
from surveillance.services.job_ranking import pick_master_resume, rank

DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 50
RANK_POOL_SIZE = 200

SEARCH_JOBS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'search_jobs',
        'description': (
            'Search the job postings database. Returns compact summary rows '
            '(id, title, company, location, work_mode, pay_range, posted_ago) — '
            'NOT full descriptions. Call get_job_details for full text on '
            'specific candidates you want to examine closely.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'keywords': {
                    'type': 'string',
                    'description': 'Free-text search over title and description (skills, role type, tech stack, seniority).',
                },
                'location': {
                    'type': 'string',
                    'description': 'Substring match against posting location, e.g. "Toronto" or "Remote".',
                },
                'work_mode': {
                    'type': 'string',
                    'enum': ['remote', 'hybrid', 'onsite'],
                },
                'company_name': {
                    'type': 'string',
                    'description': 'Substring match against company name.',
                },
                'pay_min': {
                    'type': 'number',
                    'description': 'Minimum acceptable pay. Matches jobs whose posted pay range reaches at least this value.',
                },
                'posted_within_days': {
                    'type': 'integer',
                    'description': 'Only include jobs last seen within this many days.',
                },
                'rank_by_resume': {
                    'type': 'boolean',
                    'description': (
                        'Sort the matches by keyword coverage against the candidate\'s default '
                        'master resume instead of relevance/recency, and include match_percent. '
                        'Use for "best", "top" or "closest fit" requests. It is a vocabulary-overlap '
                        'score, not a judgement of seniority or real fit.'
                    ),
                },
                'limit': {
                    'type': 'integer',
                    'description': f'Max rows to return. Default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT}.',
                },
            },
        },
    },
}

GET_JOB_DETAILS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_job_details',
        'description': 'Fetch the full posting text and pay details for one job by id. Use this before recommending or shortlisting a specific job.',
        'parameters': {
            'type': 'object',
            'properties': {
                'job_id': {'type': 'integer', 'description': 'The job id, from a prior search_jobs result.'},
            },
            'required': ['job_id'],
        },
    },
}

SHORTLIST_JOB_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'shortlist_job',
        'description': (
            'Save a job as a recommendation for the user, with a short rationale. '
            'Only call this after the user has shown genuine interest in a specific '
            'job — not preemptively for every search result.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'job_id': {'type': 'integer'},
                'rationale': {'type': 'string', 'description': 'One or two sentences on why this job fits the candidate.'},
            },
            'required': ['job_id', 'rationale'],
        },
    },
}

LIST_MY_APPLICATIONS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'list_my_applications',
        'description': (
            'List the candidate\'s own job applications tracked in QuickResume (id, company, '
            'title, stage, whether a tailored resume exists). Use this to find the '
            'application_id for get_resume_jd_context when the user refers to a company or role '
            'by name rather than by id.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'keywords': {
                    'type': 'string',
                    'description': 'Optional filter — substring match against company name or job title.',
                },
            },
        },
    },
}

GET_RESUME_JD_CONTEXT_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_resume_jd_context',
        'description': (
            'Fetch the full job description text and the candidate\'s most recent tailored '
            'resume text for one of their own applications, by id (from list_my_applications). '
            'Call this before answering ANY question grounded in "my resume" or "this job" — '
            'interview-question answers, whether an experience is worth highlighting, resume/JD '
            'fit, cover letter angles, etc. Never answer those from memory or guesswork.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'application_id': {'type': 'integer', 'description': 'From a prior list_my_applications result.'},
            },
            'required': ['application_id'],
        },
    },
}

UPDATE_APPLICATION_STAGE_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'update_application_stage',
        'description': (
            'Move one of the candidate\'s own applications to a new pipeline stage '
            '(id from list_my_applications). Only call this when the user explicitly '
            'says the status changed, e.g. "I applied to that", "got a phone screen '
            'with them", "they rejected me" — never guess or infer a stage change on '
            'your own.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'application_id': {'type': 'integer', 'description': 'From a prior list_my_applications result.'},
                'stage': {
                    'type': 'string',
                    'enum': [value for value, _ in Application.STAGE_CHOICES],
                    'description': 'The new stage: saved, resume_ready, applied, phone_screen, interview, offer, rejected, or ghosted.',
                },
            },
            'required': ['application_id', 'stage'],
        },
    },
}

ADD_APPLICATION_LOG_ENTRY_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'add_application_log_entry',
        'description': (
            'Add a timestamped note to one of the candidate\'s own applications (id from '
            'list_my_applications) — e.g. "called the recruiter", "interview scheduled for '
            'Tuesday". Only call this when the user asks you to log or note something, not '
            'as a side effect of ordinary conversation.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'application_id': {'type': 'integer', 'description': 'From a prior list_my_applications result.'},
                'content': {'type': 'string', 'description': 'The note text.'},
            },
            'required': ['application_id', 'content'],
        },
    },
}

GET_APPLICATION_STATS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_application_stats',
        'description': (
            'Aggregate picture of the candidate\'s whole job search: counts per pipeline stage, '
            'how many reached each stage, response rate, time to first response, applications '
            'gone quiet, and the most recent stage changes. Call this for "how am I doing", '
            '"what is my progress", "what should I follow up on" and similar overview questions '
            'instead of paging through list_my_applications.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'since_days': {
                    'type': 'integer',
                    'description': 'Only count applications created within this many days. Default: all time.',
                },
            },
        },
    },
}

GET_MY_ANALYSIS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_my_analysis',
        'description': (
            'Fetch the candidate\'s generated post-mortems on rejected applications (summary, '
            'lessons learned, action items) and the count of pending resume suggestions. Use '
            'for "why am I getting rejected", "what patterns do you see" and "what should I '
            'change". Ground pattern claims in these, not in guesswork.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'description': 'Max post-mortems, newest first. Default 10.'},
            },
        },
    },
}

SEARCH_GOV_JOBS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'search_gov_jobs',
        'description': (
            'Search the government postings table (Ontario Public Service and Government of '
            'Canada), which is separate from search_jobs. Returns compact rows (id, title, '
            'organization, location, salary, closing date, fit_percent). Use this for any '
            'government, public sector or civil service request. Open postings only unless '
            'include_closed is set. Call get_gov_job_details for the full text.'
        ),
        'parameters': {
            'type': 'object',
            'properties': {
                'keywords': {'type': 'string', 'description': 'Substring matched against title, department/ministry, division and city.'},
                'source': {'type': 'string', 'enum': [value for value, _ in GovJobPosting.SOURCE_CHOICES]},
                'city': {'type': 'string', 'description': 'Substring match against city or region.'},
                'rank_by_resume': {
                    'type': 'boolean',
                    'description': (
                        'Sort by keyword coverage against the candidate\'s default master resume '
                        '(fit_percent). Use for "top", "best" or "closest fit" requests. A vocabulary-'
                        'overlap score, not a verdict on real fit.'
                    ),
                },
                'include_closed': {'type': 'boolean', 'description': 'Include postings no longer on the board. Default false.'},
                'limit': {'type': 'integer', 'description': f'Max rows. Default {DEFAULT_SEARCH_LIMIT}, max {MAX_SEARCH_LIMIT}.'},
            },
        },
    },
}

GET_GOV_JOB_DETAILS_SCHEMA = {
    'type': 'function',
    'function': {
        'name': 'get_gov_job_details',
        'description': 'Fetch the full text and metadata of one government posting by id from search_gov_jobs.',
        'parameters': {
            'type': 'object',
            'properties': {'posting_id': {'type': 'integer'}},
            'required': ['posting_id'],
        },
    },
}

TOOL_SCHEMAS = [
    SEARCH_JOBS_SCHEMA, GET_JOB_DETAILS_SCHEMA, SHORTLIST_JOB_SCHEMA,
    LIST_MY_APPLICATIONS_SCHEMA, GET_RESUME_JD_CONTEXT_SCHEMA,
    UPDATE_APPLICATION_STAGE_SCHEMA, ADD_APPLICATION_LOG_ENTRY_SCHEMA,
    GET_APPLICATION_STATS_SCHEMA, GET_MY_ANALYSIS_SCHEMA,
    SEARCH_GOV_JOBS_SCHEMA, GET_GOV_JOB_DETAILS_SCHEMA,
]


def _format_pay(job):
    if job.pay_min or job.pay_max:
        currency = job.pay_currency or 'USD'
        period = job.get_pay_period_display() if job.pay_period else ''
        if job.pay_min and job.pay_max and job.pay_min != job.pay_max:
            amount = f'{job.pay_min:,.0f}–{job.pay_max:,.0f}'
        else:
            amount = f'{(job.pay_max or job.pay_min):,.0f}'
        suffix = f' / {period}' if period else ''
        return f'{currency} {amount}{suffix}'
    return job.pay_raw or ''


def _humanize_ago(dt):
    if not dt:
        return ''
    delta = timezone.now() - dt
    days = delta.days
    if days <= 0:
        return 'today'
    if days == 1:
        return '1 day ago'
    if days < 30:
        return f'{days} days ago'
    months = days // 30
    if months < 12:
        return f'{months} month{"s" if months != 1 else ""} ago'
    years = days // 365
    return f'{years} year{"s" if years != 1 else ""} ago'


def search_jobs(*, keywords=None, location=None, work_mode=None, company_name=None,
                 pay_min=None, posted_within_days=None, limit=None,
                 rank_by_resume=False, session=None, **_ignored):
    qs = Job.objects.select_related('company')

    if location:
        qs = qs.filter(location__icontains=location)
    if work_mode in dict(Job.WORK_MODE_CHOICES):
        qs = qs.filter(work_mode=work_mode)
    if company_name:
        qs = qs.filter(company__name__icontains=company_name)
    if pay_min:
        qs = qs.filter(Q(pay_max__gte=pay_min) | Q(pay_min__gte=pay_min))
    if posted_within_days:
        qs = qs.filter(last_seen_at__gte=timezone.now() - timedelta(days=int(posted_within_days)))

    try:
        limit = int(limit) if limit else DEFAULT_SEARCH_LIMIT
    except (TypeError, ValueError):
        limit = DEFAULT_SEARCH_LIMIT
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))

    if keywords:
        query = SearchQuery(keywords, search_type='websearch')
        qs = qs.filter(search_vector=query).annotate(rank=SearchRank('search_vector', query)).order_by('-rank', '-last_seen_at')
    else:
        qs = qs.order_by('-last_seen_at')

    if rank_by_resume:
        master = pick_master_resume(session.owner) if session else None
        if master is None:
            return {'error': 'No active master resume to rank against. Ask the user to add one.'}
        ordered, unscored = rank(list(qs[:RANK_POOL_SIZE]), master)
        rows = [
            {**_job_row(job), 'match_percent': job.match.percent if job.match else None}
            for job in ordered[:limit]
        ]
        result = {'count': len(rows), 'jobs': rows, 'ranked_against': master.name}
        if unscored:
            result['unscored_in_pool'] = unscored
        return result

    rows = [_job_row(job) for job in qs[:limit]]
    return {'count': len(rows), 'jobs': rows}


def _job_row(job):
    return {
        'id': job.id,
        'title': job.title,
        'company': job.company.name,
        'location': job.location,
        'work_mode': job.work_mode,
        'pay_range': _format_pay(job),
        'posted_ago': _humanize_ago(job.last_seen_at),
    }


def get_job_details(*, job_id=None, **_ignored):
    if not job_id:
        return {'error': 'job_id is required'}
    try:
        job = Job.objects.select_related('company').get(pk=job_id)
    except (Job.DoesNotExist, ValueError, TypeError):
        return {'error': f'No job found with id {job_id}'}

    return {
        'id': job.id,
        'title': job.title,
        'company': job.company.name,
        'location': job.location,
        'work_mode': job.work_mode,
        'pay_range': _format_pay(job),
        'pay_raw': job.pay_raw,
        'url': job.url,
        'content': job.content,
        'posted_ago': _humanize_ago(job.last_seen_at),
    }


def shortlist_job(*, job_id=None, rationale='', session=None, **_ignored):
    if not job_id:
        return {'error': 'job_id is required'}
    try:
        job = Job.objects.get(pk=job_id)
    except (Job.DoesNotExist, ValueError, TypeError):
        return {'error': f'No job found with id {job_id}'}

    JobRecommendation.objects.update_or_create(
        session=session, job=job, defaults={'rationale': rationale},
    )
    return {'status': 'shortlisted', 'job_id': job.id, 'title': job.title}


def list_my_applications(*, keywords=None, session=None, **_ignored):
    qs = Application.objects.filter(owner=session.owner).select_related('job_description')
    if keywords:
        qs = qs.filter(
            Q(job_description__company__icontains=keywords)
            | Q(job_description__title__icontains=keywords)
        )

    rows = [
        {
            'application_id': application.pk,
            'company': application.job_description.company,
            'title': application.job_description.title,
            'stage': application.get_stage_display(),
            'has_tailored_resume': application.tailored_resumes.exists(),
        }
        for application in qs.order_by('-stage_changed_at')[:30]
    ]
    return {'count': len(rows), 'applications': rows}


def get_resume_jd_context(*, application_id=None, session=None, **_ignored):
    if not application_id:
        return {'error': 'application_id is required'}
    try:
        application = Application.objects.select_related('job_description').get(
            pk=application_id, owner=session.owner,
        )
    except (Application.DoesNotExist, ValueError, TypeError):
        return {'error': f'No application found with id {application_id}'}

    submission = application.submissions.first()
    if submission:
        snapshot = submission.snapshot
        jd = snapshot.get('job_description', {})
        return {
            'application_id': application.pk, 'stage': application.get_stage_display(),
            'company': jd.get('company', ''), 'title': jd.get('title', ''),
            'job_description': jd.get('content', ''),
            'resume': snapshot.get('resume', {}).get('content'),
            'context_source': 'confirmed_submission', 'submission_id': submission.pk,
            'submitted_on': str(submission.submitted_on),
            'note': 'Preserved submitted material; later drafts may differ.' if snapshot.get('resume') else
                    'Submitted resume version is unknown; do not substitute a later draft.',
        }

    # Most recent tailored resume for this application — TailoredResume's
    # default ordering is '-created_at', so .first() is the latest version.
    tailored = application.tailored_resumes.first()
    job_description = application.job_description

    return {
        'application_id': application.pk,
        'stage': application.get_stage_display(),
        'company': job_description.company,
        'title': job_description.title,
        'job_description': job_description.content,
        'resume': tailored.content if tailored else None,
        'context_source': 'unconfirmed_draft',
        'note': 'Latest draft; no confirmed submitted version is recorded.' if tailored else 'No tailored resume has been generated for this application yet.',
    }


def update_application_stage(*, application_id=None, stage=None, session=None, **_ignored):
    if not application_id:
        return {'error': 'application_id is required'}
    valid_stages = {value for value, _ in Application.STAGE_CHOICES}
    if stage not in valid_stages:
        return {'error': f'Invalid stage "{stage}". Must be one of: {", ".join(sorted(valid_stages))}'}
    try:
        application = Application.objects.select_related('job_description').get(
            pk=application_id, owner=session.owner,
        )
    except (Application.DoesNotExist, ValueError, TypeError):
        return {'error': f'No application found with id {application_id}'}

    if stage != application.stage:
        application.stage = stage
        application.stage_changed_at = timezone.now()
        application.save(update_fields=['stage', 'stage_changed_at'])
        if stage == 'rejected':
            queue_analysis_for_application(application)
            queue_post_mortem_for_application(application)

    return {
        'application_id': application.pk,
        'company': application.job_description.company,
        'title': application.job_description.title,
        'stage': application.get_stage_display(),
    }


def add_application_log_entry(*, application_id=None, content=None, session=None, **_ignored):
    if not application_id:
        return {'error': 'application_id is required'}
    content = (content or '').strip()
    if not content:
        return {'error': 'content is required'}
    try:
        application = Application.objects.get(pk=application_id, owner=session.owner)
    except (Application.DoesNotExist, ValueError, TypeError):
        return {'error': f'No application found with id {application_id}'}

    entry = ApplicationLogEntry.objects.create(application=application, content=content)
    return {'status': 'logged', 'application_id': application.pk, 'entry_id': entry.pk, 'content': entry.content}


_SENT_STAGES = ('applied', 'phone_screen', 'interview', 'offer', 'rejected', 'ghosted')
_QUIET_AFTER_DAYS = 14


def get_application_stats(*, since_days=None, session=None, **_ignored):
    apps = Application.objects.filter(owner=session.owner)
    if since_days:
        apps = apps.filter(created_at__gte=timezone.now() - timedelta(days=int(since_days)))

    by_stage = {row['stage']: row['n'] for row in apps.values('stage').annotate(n=Count('pk'))}
    total = sum(by_stage.values())

    # "Reached" is judged from stage history so a rejection after an interview
    # still counts as having interviewed; the current stage alone would lose that.
    ids = list(apps.values_list('pk', flat=True))
    reached = {stage: set() for stage in ('applied', 'phone_screen', 'interview', 'offer')}
    first_applied, first_response = {}, {}
    events = ApplicationEvent.objects.filter(application_id__in=ids).order_by('created_at')
    for event in events:
        if event.to_stage in reached:
            reached[event.to_stage].add(event.application_id)
        if event.to_stage == 'applied':
            first_applied.setdefault(event.application_id, event.created_at)
        elif event.to_stage in ('phone_screen', 'interview', 'offer', 'rejected'):
            first_response.setdefault(event.application_id, event.created_at)
    for app in apps.filter(stage__in=reached.keys()):
        reached[app.stage].add(app.pk)

    sent = sum(by_stage.get(stage, 0) for stage in _SENT_STAGES)
    responded = len(reached['phone_screen'] | reached['interview'] | reached['offer'])
    days_to_response = sorted(
        (first_response[i] - first_applied[i]).days
        for i in first_response if i in first_applied and first_response[i] >= first_applied[i]
    )
    cutoff = timezone.now() - timedelta(days=_QUIET_AFTER_DAYS)
    quiet = apps.filter(stage='applied', stage_changed_at__lt=cutoff).select_related('job_description')
    recent = ApplicationEvent.objects.filter(application_id__in=ids).select_related(
        'application__job_description',
    )[:8]

    return {
        'total_applications': total,
        'by_current_stage': by_stage,
        'sent_applications': sent,
        'reached_phone_screen_or_later': responded,
        'reached_interview_or_later': len(reached['interview'] | reached['offer']),
        'offers': len(reached['offer']),
        'interview_rate_percent': round(100 * responded / sent) if sent else None,
        'median_days_applied_to_first_response': (
            days_to_response[len(days_to_response) // 2] if days_to_response else None
        ),
        'quiet_applied_over_14_days': [
            {'application_id': a.pk, 'company': a.job_description.company, 'title': a.job_description.title,
             'days_quiet': (timezone.now() - a.stage_changed_at).days}
            for a in quiet[:15]
        ],
        'followups_ready': [
            {'application_id': d.application_id, 'company': d.application.job_description.company,
             'title': d.application.job_description.title,
             'send_after': d.send_after.isoformat() if d.send_after else '',
             'recipient': d.recipient_name or 'unknown'}
            for d in FollowUpDraft.objects.filter(
                owner=session.owner, application_id__in=ids, status=FollowUpDraft.STATUS_COMPLETED,
                sent_at__isnull=True, dismissed=False, send_after__lte=timezone.localdate(),
            ).select_related('application__job_description')[:10]
        ],
        'recent_changes': [
            {'application_id': e.application_id, 'company': e.application.job_description.company,
             'title': e.application.job_description.title, 'to_stage': e.get_to_stage_display(),
             'when': _humanize_ago(e.created_at)}
            for e in recent
        ],
        'note': 'Stage history before event tracking began is a baseline, so early counts may be understated.',
    }


def get_my_analysis(*, limit=None, session=None, **_ignored):
    try:
        limit = max(1, min(int(limit), 25)) if limit else 10
    except (TypeError, ValueError):
        limit = 10
    postmortems = PostMortem.objects.filter(
        owner=session.owner, status=PostMortem.STATUS_COMPLETED,
    ).select_related('application__job_description').order_by('-created_at')[:limit]
    return {
        'post_mortems': [
            {'application_id': p.application_id,
             'company': p.application.job_description.company,
             'title': p.application.job_description.title,
             'summary': p.summary, 'lessons_learned': p.lessons_learned,
             'action_items': p.action_items}
            for p in postmortems
        ],
        'pending_resume_suggestions': Suggestion.objects.filter(
            run__owner=session.owner, status=Suggestion.STATUS_PENDING,
        ).count(),
    }


def _gov_row(posting):
    match = getattr(posting, 'match', None)
    return {
        'id': posting.pk,
        'title': posting.title,
        'organization': posting.department_or_ministry,
        'location': ', '.join(part for part in (posting.city, posting.region) if part),
        'salary': posting.salary_raw,
        'closes': posting.apply_by.date().isoformat() if posting.apply_by else '',
        'listing_type': posting.listing_type,
        'fit_percent': match.percent if match else None,
    }


def search_gov_jobs(*, keywords=None, source=None, city=None, rank_by_resume=False,
                    include_closed=False, limit=None, session=None, **_ignored):
    qs = GovJobPosting.objects.all()
    if not include_closed:
        qs = qs.filter(is_active=True)
    if source in dict(GovJobPosting.SOURCE_CHOICES):
        qs = qs.filter(source=source)
    if keywords:
        qs = qs.filter(
            Q(title__icontains=keywords) | Q(department_or_ministry__icontains=keywords)
            | Q(division__icontains=keywords) | Q(city__icontains=keywords)
        )
    if city:
        qs = qs.filter(Q(city__icontains=city) | Q(region__icontains=city))
    qs = qs.order_by('-scraped_at', '-id')

    try:
        limit = int(limit) if limit else DEFAULT_SEARCH_LIMIT
    except (TypeError, ValueError):
        limit = DEFAULT_SEARCH_LIMIT
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))

    if rank_by_resume:
        master = gov_fit.pick_master_resume(session.owner)
        if master is None:
            return {'error': 'No active master resume to rank against. Ask the user to add one.'}
        ordered, unscored = gov_fit.rank_by_fit(list(qs[:RANK_POOL_SIZE]), master)
        result = {'count': min(limit, len(ordered)), 'postings': [_gov_row(p) for p in ordered[:limit]],
                  'ranked_against': master.name}
        if unscored:
            result['unscored_in_pool'] = unscored
        return result

    rows = [_gov_row(p) for p in qs[:limit]]
    return {'count': len(rows), 'postings': rows}


def get_gov_job_details(*, posting_id=None, **_ignored):
    if not posting_id:
        return {'error': 'posting_id is required'}
    try:
        posting = GovJobPosting.objects.get(pk=posting_id)
    except (GovJobPosting.DoesNotExist, ValueError, TypeError):
        return {'error': f'No government posting found with id {posting_id}'}
    return {
        **_gov_row(posting),
        'division': posting.division,
        'category': posting.category,
        'job_term': posting.job_term,
        'language_requirement': posting.language_requirement,
        'is_open': posting.is_active,
        'url': posting.external_url or posting.source_url,
        'content': posting.external_description or posting.description,
    }


_HANDLERS = {
    'search_jobs': search_jobs,
    'get_job_details': get_job_details,
    'shortlist_job': shortlist_job,
    'list_my_applications': list_my_applications,
    'get_resume_jd_context': get_resume_jd_context,
    'update_application_stage': update_application_stage,
    'add_application_log_entry': add_application_log_entry,
    'get_application_stats': get_application_stats,
    'get_my_analysis': get_my_analysis,
    'search_gov_jobs': search_gov_jobs,
    'get_gov_job_details': get_gov_job_details,
}


from . import resume_edit_tools  # noqa: E402

TOOL_SCHEMAS.extend(resume_edit_tools.TOOL_SCHEMAS)
_HANDLERS.update(resume_edit_tools.HANDLERS)


def dispatch_tool(name, arguments, session):
    handler = _HANDLERS.get(name)
    if handler is None:
        return {'error': f'Unknown tool "{name}"'}
    try:
        return handler(session=session, **(arguments or {}))
    except Exception as e:
        return {'error': str(e)}
