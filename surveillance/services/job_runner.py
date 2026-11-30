"""Launchers for the scraping, batch, government-jobs and export pipelines.

Shared scraping pipelines serialize with each other. The subprocess, lease and
queue machinery they build on lives in workers/services/runner.py.
"""

from django.db import connection, transaction

from ..models import CronJobRun
from workers.services.lifecycle import recover_expired_workers
from workers.services.runner import JobAlreadyRunningError, _create_job_run, _spawn_subprocess

# (command_name, display label, help text). The only commands the Cron Jobs
# page is allowed to trigger — this whitelist is what makes it safe to let
# a URL-supplied command name reach call_command() at all. Deliberately
# excludes import_companies_csv and enrich_description: both take required
# arguments this page doesn't collect, and already have their own UI/CLI.
AVAILABLE_COMMANDS = [
    ('sync_greenhouse_jobs', 'Sync Greenhouse Jobs', 'Scrape jobs for every enriched Greenhouse company.'),
    ('sync_lever_jobs', 'Sync Lever Jobs', 'Scrape jobs for every enriched Lever company.'),
    ('sync_ashby_jobs', 'Sync Ashby Jobs', 'Scrape jobs for every enriched Ashby company.'),
    ('sync_bamboohr_jobs', 'Sync BambooHR Jobs', 'Scrape jobs for every enriched BambooHR company.'),
    ('sync_smartrecruiters_jobs', 'Sync SmartRecruiters Jobs', 'Scrape jobs for every enriched SmartRecruiters company.'),
    ('sync_rippling_jobs', 'Sync Rippling Jobs', 'Scrape jobs for every enriched Rippling company.'),
    ('sync_workday_jobs', 'Sync Workday Jobs', 'Scrape jobs for every enriched Workday company.'),
    ('enrich_companies_via_brave', 'Enrich Companies via Brave', 'Brave-search each pending/flagged company for careers URL, ATS, and description.'),
    ('scrape_custom_careers', 'Custom AI Scraper', 'Run the AI-driven scraper for companies with scrape_instructions.'),
    ('discover_companies', 'Discover Companies', 'Sweep Brave Search and auto-create pending Company rows (GTA_CITIES x SAAS_KEYWORDS).'),
    ('watch_companies_from_jds', 'Watch Companies from JDs', 'Add every company named by a saved job description to the watch list.'),
]
_AVAILABLE_COMMAND_NAMES = {name for name, _label, _help in AVAILABLE_COMMANDS}

# Commands that must never overlap with each other: heavy, rate-limit-
# sensitive scraping/enrichment pipelines that historically caused real
# "database is locked" errors when two ran at once (see module docstring).
# batch_generate_resumes is deliberately NOT in this set - it's a lightweight
# per-user sequence of LLM API calls with no shared external rate limit or
# scraping target, so serializing it against unrelated pipeline runs (or
# against other resume-generation jobs) would only add pointless waiting.
EXCLUSIVE_COMMAND_NAMES = _AVAILABLE_COMMAND_NAMES | {'discover_companies_from_prompt'}


class UnknownCommandError(Exception):
    """Raised when a command name outside AVAILABLE_COMMANDS is requested."""


def launch_job(command_name, user=None):
    """
    Validates command_name against AVAILABLE_COMMANDS, refuses if another
    exclusive pipeline job is currently running, then spawns it as a
    detached subprocess and returns the new CronJobRun row.
    """
    if command_name not in _AVAILABLE_COMMAND_NAMES:
        raise UnknownCommandError(command_name)

    running_job = CronJobRun.objects.filter(
        status=CronJobRun.STATUS_RUNNING, command_name__in=EXCLUSIVE_COMMAND_NAMES,
    ).first()
    if running_job is not None:
        raise JobAlreadyRunningError(running_job)

    job_run = _create_job_run(command_name, user)
    _spawn_subprocess(job_run, user)
    return job_run


def launch_company_scrape(company, user=None):
    """
    Spawn scrape_company for one company, so changing its careers URL pulls
    its jobs in the background instead of waiting for the next scheduled
    sweep. Not in AVAILABLE_COMMANDS (it needs a target company) and not
    exclusive: it touches one company's board, so it needn't queue behind
    the bulk pipelines. A scrape already running for that company is
    returned as-is rather than doubled up.
    """
    running = CronJobRun.objects.filter(
        status=CronJobRun.STATUS_RUNNING, command_name='scrape_company', target_company=company,
    ).first()
    if running is not None:
        return running

    job_run = _create_job_run('scrape_company', user)
    job_run.target_company = company
    job_run.save(update_fields=['target_company'])
    _spawn_subprocess(job_run, user)
    return job_run


def launch_company_discovery(discovery_request, user=None):
    """
    Like launch_job, but for discover_companies_from_prompt — a command that
    needs a CompanyDiscoveryRequest already in the database rather than a
    bare command name, so it's deliberately not in AVAILABLE_COMMANDS (same
    reasoning as import_companies_csv/enrich_description: it takes required
    context the generic Cron Jobs page doesn't collect, and has its own UI).
    Still honors the same exclusive-pipeline-jobs constraint as launch_job.
    """
    running_job = CronJobRun.objects.filter(
        status=CronJobRun.STATUS_RUNNING, command_name__in=EXCLUSIVE_COMMAND_NAMES,
    ).first()
    if running_job is not None:
        raise JobAlreadyRunningError(running_job)

    job_run = _create_job_run('discover_companies_from_prompt', user)
    discovery_request.cron_job_run = job_run
    discovery_request.save(update_fields=['cron_job_run'])
    _spawn_subprocess(job_run, user)
    return job_run


def launch_batch_resume_generation(batch_request, user=None):
    """
    Like launch_company_discovery, but for batch_generate_resumes — spawns
    the resume app's command that reads the BatchResumeGenerationRequest
    attached to the new CronJobRun and generates each tailored resume in
    turn, so a resume-generation page's request/response doesn't block on
    LLM calls (see resume/views.py:generate_resume and
    :batch_generate_resume, both of which use this). Not in
    AVAILABLE_COMMANDS for the same reason discover_companies_from_prompt
    isn't: it needs a request object already in the database, not just a
    bare command name.

    Never overlaps with unrelated pipeline jobs, but generation jobs queue
    behind each other per user: if this user already has one running, the
    request is marked `queued` and None is returned — the running job
    starts the next queued one when it finishes (see
    start_next_queued_batch, called from run_cron_job). That way clicking
    Generate while something is mid-run waits its turn instead of
    competing with it for the same rate limit and API key.
    """
    recover_expired_workers()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(739103)')
        busy = CronJobRun.objects.filter(
            status=CronJobRun.STATUS_RUNNING, command_name='batch_generate_resumes',
            triggered_by=user if user and user.is_authenticated else None,
        ).exists()
        if busy:
            if not batch_request.queued:
                batch_request.queued = True
                batch_request.save(update_fields=['queued'])
            return None
        job_run = _create_job_run('batch_generate_resumes', user)
        batch_request.cron_job_run = job_run
        batch_request.queued = False
        batch_request.save(update_fields=['cron_job_run', 'queued'])
    _spawn_subprocess(job_run, user)
    return job_run


def start_next_queued_batch(user):
    """Launch this user's oldest queued generation request, if any and none is running."""
    from resume.models import BatchResumeGenerationRequest

    nxt = (
        BatchResumeGenerationRequest.objects
        .filter(owner=user, queued=True, cron_job_run__isnull=True)
        .order_by('created_at', 'pk').first()
    )
    if nxt is None:
        return None
    return launch_batch_resume_generation(nxt, user=user)


def launch_govjobs_run(run_request, user=None):
    """
    Start a Government JDs refresh (govjobs.GovJobsRunRequest), or park it.

    Like launch_batch_resume_generation, but one run at a time across everyone, not per user:
    the steps talk to shared government sites and write shared rows, so two runs overlapping
    would double the traffic to the same hosts. A request made while another run is going is
    marked `queued` and None is returned; the running job starts the next one when it ends
    (see start_next_queued_govjobs, called from run_cron_job and stop_job).
    """
    # The run is always billed to, and spawned with the credentials of, the user who queued it,
    # whoever happens to be signed in or whichever run just finished when it gets its turn.
    if user is not None and user.pk != run_request.owner_id:
        raise ValueError('A Government JDs run can only be started as the user who queued it.')
    user = run_request.owner
    recover_expired_workers()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(739105)')
        if CronJobRun.objects.filter(status=CronJobRun.STATUS_RUNNING, command_name='run_govjobs_steps').exists():
            if not run_request.queued:
                run_request.queued = True
                run_request.save(update_fields=['queued'])
            return None
        job_run = _create_job_run('run_govjobs_steps', user)
        run_request.cron_job_run = job_run
        run_request.queued = False
        run_request.save(update_fields=['cron_job_run', 'queued'])
        # The child reads its request through the job run, so spawn only once the link is committed.
        transaction.on_commit(lambda: _spawn_subprocess(job_run, user), robust=True)
    return job_run


def start_next_queued_govjobs():
    """Launch the oldest waiting Government JDs run, if any and none is running."""
    from govjobs.models import GovJobsRunRequest

    nxt = (
        GovJobsRunRequest.objects.select_related('owner')
        .filter(queued=True, cron_job_run__isnull=True).order_by('created_at', 'pk').first()
    )
    if nxt is None:
        return None
    return launch_govjobs_run(nxt, user=nxt.owner)


def launch_remotejobs_run(run_request, user=None):
    """
    Start a Remote Jobs refresh (remotejobs.RemoteJobsRunRequest), or park it.

    Same contract as launch_govjobs_run, with its own lock and its own "one at a time"
    check: the steps share one external API and write shared rows, so two overlapping runs
    would only double the traffic to Remotive, which rate-limits. A request made while another
    run is going is marked `queued` and None is returned; the running job starts the next one
    when it ends (see start_next_queued_remotejobs, called from run_cron_job and stop_job).
    """
    if user is not None and user.pk != run_request.owner_id:
        raise ValueError('A Remote Jobs run can only be started as the user who queued it.')
    user = run_request.owner
    recover_expired_workers()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(739106)')
        if CronJobRun.objects.filter(status=CronJobRun.STATUS_RUNNING, command_name='run_remotejobs_steps').exists():
            if not run_request.queued:
                run_request.queued = True
                run_request.save(update_fields=['queued'])
            return None
        job_run = _create_job_run('run_remotejobs_steps', user)
        run_request.cron_job_run = job_run
        run_request.queued = False
        run_request.save(update_fields=['cron_job_run', 'queued'])
        transaction.on_commit(lambda: _spawn_subprocess(job_run, user), robust=True)
    return job_run


def start_next_queued_remotejobs():
    """Launch the oldest waiting Remote Jobs run, if any and none is running."""
    from remotejobs.models import RemoteJobsRunRequest

    nxt = (
        RemoteJobsRunRequest.objects.select_related('owner')
        .filter(queued=True, cron_job_run__isnull=True).order_by('created_at', 'pk').first()
    )
    if nxt is None:
        return None
    return launch_remotejobs_run(nxt, user=nxt.owner)


def launch_data_export(export_request, user=None):
    """
    Like launch_batch_resume_generation, but for export_user_data — spawns
    the resume app's command that reads the DataExportRequest attached to
    the new CronJobRun and builds that user's full data-backup zip, so the
    Settings page's "Export My Data" button doesn't block the request on
    zipping a lot of PDFs (see resume/views.py:data_export_start). Not in
    AVAILABLE_COMMANDS for the same reason launch_batch_resume_generation
    isn't: it needs a request object already in the database.

    Deliberately does NOT check for another running job first, same
    reasoning as launch_batch_resume_generation: a per-user export has no
    shared external resource to contend over.
    """
    job_run = _create_job_run('export_user_data', user)
    export_request.cron_job_run = job_run
    export_request.save(update_fields=['cron_job_run'])
    _spawn_subprocess(job_run, user)
    return job_run
