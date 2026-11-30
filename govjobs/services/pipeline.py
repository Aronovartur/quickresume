"""
The Government JDs refresh, as steps the Background Work page can switch on and queue.

Each step is an existing management command; this module only names them, orders them and
decides what each needs. The order is fixed whatever order the switches are flipped in,
because each step feeds the next: a posting has to exist before its employer page can be
fetched, and has to have text before it can be scored or read.

    scrape    scrape_gc_jobs                       federal board listings and details
    backfill  backfill_external_descriptions       text of postings hosted on the employer's site
    score     score_postings                       free keyword fit against the default resume
    assess    assess_postings --top 25             the Govt Fit Scoring Model's read (paid)

Only `assess` costs money, so it is off by default, cannot be switched on without a model
set in Settings, and is limited to the best ASSESS_TOP keyword fits per run. Ontario is not a
step: that board is only ever read from the user's own browser.
"""
import json
from dataclasses import dataclass

from . import assessment

ASSESS_TOP = 25
SETTING_KEY = 'govjobs_run_steps'
MAX_WAITING = 5


@dataclass(frozen=True)
class Step:
    key: str
    label: str
    help: str
    command: str
    default_on: bool = True

    def arguments(self, user):
        if self.key == 'score':
            return ['--username', user.get_username()]
        if self.key == 'assess':
            return ['--username', user.get_username(), '--top', str(ASSESS_TOP)]
        return []


STEPS = (
    Step('scrape', 'Pull new postings',
         'Walks the federal GC Jobs board. A few minutes, with a pause between pages.', 'scrape_gc_jobs'),
    Step('backfill', "Fetch employer-hosted text",
         "Reads the posting text for jobs that only link to the employer's site: up to 40 pages, "
         'spaced out per employer, robots.txt honoured.', 'backfill_external_descriptions'),
    Step('score', 'Score keyword fit',
         'Free. Fills in the Fit column against your default resume.', 'score_postings'),
    Step('assess', 'Read best fits with your model',
         f'Paid. Asks your Govt Fit Scoring Model about the {ASSESS_TOP} best keyword fits not read before '
         '(each posting is read once, and imported ones are skipped).', 'assess_postings', default_on=False),
)
STEP_KEYS = tuple(step.key for step in STEPS)
BY_KEY = {step.key: step for step in STEPS}


def ordered(keys):
    """The chosen steps in pipeline order, unknown names dropped, duplicates removed."""
    wanted = set(keys)
    return [key for key in STEP_KEYS if key in wanted]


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
    from ..models import GovJobsRunRequest

    model = assessment.get_model(user)
    chosen = set(remembered_steps(user))
    switches = []
    for step in STEPS:
        off_reason = ''
        if step.key == 'assess' and not model:
            off_reason = 'Set a Govt Fit Scoring Model in Settings to turn this on.'
        switches.append({
            'key': step.key, 'label': step.label, 'help': step.help,
            'checked': step.key in chosen and not off_reason, 'disabled': bool(off_reason),
            'off_reason': off_reason, 'model': model if step.key == 'assess' else '',
        })
    runs = list(GovJobsRunRequest.objects.filter(owner=user).select_related('cron_job_run')[:5])
    for run in runs:
        run.step_labels = [BY_KEY[key].label for key in run.steps if key in BY_KEY]
        job = run.cron_job_run
        run.progress_label = job.current_label if job and job.status == 'running' else ''
    return {
        'switches': switches,
        'runs': runs,
        'model': model,
        'waiting': GovJobsRunRequest.objects.filter(owner=user, queued=True).count(),
        'max_waiting': MAX_WAITING,
    }
