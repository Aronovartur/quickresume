"""
The Remote Jobs refresh, as steps the Background Work page can switch on and queue.

Each step is a management command; this module names them, orders them and decides what
each needs. The order is fixed whatever order the switches are flipped in, because each step
feeds the next: a posting has to exist before it can be scored or read.

    fetch      fetch_remote_jobs        the Remotive listing (one API call; skipped if fetched < 6h ago)
    companies  sync_remote_companies    add new companies to Companies; read ATS from posting links (free)
    enrich     enrich_remote_companies  Brave lookup of website/careers/ATS for those companies (paid)
    score      score_remote_jobs        free keyword fit against the default resume
    assess     assess_remote_jobs       the fit scoring model's read of the best fits (paid)

`enrich` and `assess` cost money, so they are off by default, cannot be switched on without the
setting they bill (a Brave key / a fit scoring model), and are capped per run (ENRICH_LIMIT
companies, the best ASSESS_TOP keyword fits).
"""
import json
from dataclasses import dataclass

from . import assessment

ASSESS_TOP = 25
ENRICH_LIMIT = 25
SETTING_KEY = 'remotejobs_run_steps'
MAX_WAITING = 5


@dataclass(frozen=True)
class Step:
    key: str
    label: str
    help: str
    command: str
    default_on: bool = True
    # What a paid step bills: 'model' (the fit scoring model) or 'brave' (a Brave Search key).
    needs: str = ''

    def arguments(self, user):
        if self.key == 'score':
            return ['--username', user.get_username()]
        if self.key == 'enrich':
            return ['--username', user.get_username(), '--limit', str(ENRICH_LIMIT)]
        if self.key == 'assess':
            return ['--username', user.get_username(), '--top', str(ASSESS_TOP)]
        return []


STEPS = (
    Step('fetch', 'Pull new postings',
         'One call to the Remotive API. Skipped if it was already fetched in the last 6 hours '
         '(Remotive asks for no more than 4 fetches a day).', 'fetch_remote_jobs'),
    Step('companies', 'Add new companies',
         'Free. Adds companies found on Remotive to Companies, and reads their ATS from the apply links '
         'in their postings when there is one.', 'sync_remote_companies'),
    Step('enrich', 'Look up new companies',
         f'Paid. Brave lookup of website, careers page and ATS for up to {ENRICH_LIMIT} companies from '
         'Remotive that are still pending (uses your own Brave key).', 'enrich_remote_companies',
         default_on=False, needs='brave'),
    Step('score', 'Score keyword fit',
         'Free. Fills in the Fit column against your default resume.', 'score_remote_jobs'),
    Step('assess', 'Read best fits with your model',
         f'Paid. Asks your Govt Fit Scoring Model about the {ASSESS_TOP} best keyword fits not read before '
         '(each posting is read once, and imported ones are skipped).', 'assess_remote_jobs',
         default_on=False, needs='model'),
)
STEP_KEYS = tuple(step.key for step in STEPS)
BY_KEY = {step.key: step for step in STEPS}


def ordered(keys):
    """The chosen steps in pipeline order, unknown names dropped, duplicates removed."""
    wanted = set(keys)
    return [key for key in STEP_KEYS if key in wanted]


def unavailable_reason(step, user):
    """Why a paid step cannot run for this user, or '' when it can."""
    if step.needs == 'model' and not assessment.get_model(user):
        return 'Set a Govt Fit Scoring Model in Settings to turn this on.'
    if step.needs == 'brave':
        from surveillance.services.keys import get_brave_search_api_key
        if not get_brave_search_api_key(user):
            return 'Add a Brave Search API key in Settings to turn this on.'
    return ''


def remembered_steps(user):
    from resume.models import AppSettings
    try:
        saved = json.loads(AppSettings.get(SETTING_KEY, '', user=user) or '')
    except ValueError:
        saved = None
    if not isinstance(saved, list):
        return [step.key for step in STEPS if step.default_on]
    return ordered(saved)


def remember_steps(user, keys):
    from resume.models import AppSettings
    AppSettings.set(SETTING_KEY, json.dumps(ordered(keys)), user=user)


def card_context(user):
    """What the Background Work card needs: the switches, and this user's recent runs."""
    from ..models import RemoteJobsRunRequest

    model = assessment.get_model(user)
    chosen = set(remembered_steps(user))
    switches = []
    for step in STEPS:
        off_reason = unavailable_reason(step, user)
        switches.append({
            'key': step.key, 'label': step.label, 'help': step.help,
            'checked': step.key in chosen and not off_reason, 'disabled': bool(off_reason),
            'off_reason': off_reason, 'model': model if step.key == 'assess' else '',
        })
    runs = list(RemoteJobsRunRequest.objects.filter(owner=user).select_related('cron_job_run')[:5])
    for run in runs:
        run.step_labels = [BY_KEY[key].label for key in run.steps if key in BY_KEY]
        job = run.cron_job_run
        run.progress_label = job.current_label if job and job.status == 'running' else ''
    return {
        'switches': switches,
        'runs': runs,
        'model': model,
        'waiting': RemoteJobsRunRequest.objects.filter(owner=user, queued=True).count(),
        'max_waiting': MAX_WAITING,
    }
