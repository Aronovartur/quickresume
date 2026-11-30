"""
Builds the prompt for, and parses the response from, the candidate-profile
LLM call — reads the owner's whole JobDescription corpus at once and looks
for patterns ACROSS postings (recurring skills, tools, qualifications,
phrasing, seniority signals) rather than comparing one JD against one
MasterResume like analysis/services/suggestions.py does.
"""
from resume.services.openrouter import OpenRouterService, OPENROUTER_UTILITY_TIMEOUT

# Hard caps so a corpus of hundreds of JDs can't blow up the prompt: most
# recent JDs first (JobDescription.Meta.ordering is already '-created_at'),
# and each JD's content clipped — a posting's substance is front-loaded, so
# clipping loses padding/boilerplate at the tail far more often than
# anything distinguishing.
MAX_JOB_DESCRIPTIONS = 300
MAX_CONTENT_CHARS_PER_JD = 4000

CANDIDATE_PROFILE_SYSTEM_PROMPT = (
    "You are a hiring-pattern analyst. You will receive a batch of job descriptions (JDs) a "
    "single candidate has been considering or applying to. Your job is to find what RECURS across "
    "them — the shared profile of skills, tools, qualifications, and language these postings "
    "converge on — so the candidate can see what an 'ideal candidate' for this batch of JDs looks "
    "like, and use that to decide what to add or emphasize on their master resume(s).\n\n"
    "RULES:\n"
    "- Only report patterns you can actually see recurring across multiple JDs in the batch. Do "
    "not invent a trend from a single posting, and do not pad sections with generic career advice "
    "that isn't grounded in this specific batch.\n"
    "- Prefer frequency-backed claims: 'appears in most postings' vs. 'appears in a few' vs. "
    "'rare but notable'. Where useful, name roughly how many/what fraction of JDs mentioned "
    "something (e.g. 'in ~8 of the postings').\n"
    "- Distinguish TABLE STAKES (nearly universal in this batch) from DIFFERENTIATORS (present in "
    "some, would make a candidate stand out).\n"
    "- If the batch is a mix of clearly different roles/tracks (e.g. some data-analyst JDs and "
    "some product-manager JDs mixed together), say so plainly in SUMMARY and OUTLIERS instead of "
    "forcing one blended profile that fits neither.\n"
    "- Be concrete. Name actual tools, titles, certifications, and phrases seen in the JDs rather "
    "than vague categories.\n"
    "- At most 12 bullets per section. Fewer, well-grounded bullets beat padded lists. Leave a "
    "section empty (no bullets) if the batch gives no real signal for it.\n\n"
    "OUTPUT FORMAT (mandatory — output nothing else, no intro/outro commentary):\n"
    "===SUMMARY===\n"
    "<2-4 sentences: what this batch of JDs is collectively hiring for, and the headline shape of "
    "the ideal candidate they describe>\n"
    "===CORE_SKILLS===\n"
    "- <one recurring skill/competency per line, each starting with '- ', noting table-stakes vs. "
    "differentiator>\n"
    "===TOOLS_TECH===\n"
    "- <one recurring tool/technology/platform per line>\n"
    "===QUALIFICATIONS===\n"
    "- <one recurring qualification per line: years of experience, degree, certification, "
    "industry background>\n"
    "===KEYWORDS===\n"
    "- <one recurring keyword/phrase/verb worth echoing in resume language per line, as it "
    "actually appears in the JDs>\n"
    "===SENIORITY===\n"
    "- <one observation per line about seniority level, title patterns, or scope of "
    "responsibility across the batch>\n"
    "===OUTLIERS===\n"
    "- <one notable divergence per line: a JD or small cluster that doesn't fit the main pattern, "
    "or a rare-but-high-value requirement worth knowing about>"
)

_SECTION_LABELS = {
    'SUMMARY': 'summary',
    'CORE_SKILLS': 'core_skills',
    'TOOLS_TECH': 'tools_technologies',
    'QUALIFICATIONS': 'qualifications',
    'KEYWORDS': 'keywords_phrasing',
    'SENIORITY': 'seniority_notes',
    'OUTLIERS': 'outliers',
}


def select_job_descriptions(owner, categories=None):
    """Most recent MAX_JOB_DESCRIPTIONS JDs for this owner, in the order
    they'll be presented to the model (relies on JobDescription.Meta's
    '-created_at' default ordering).

    `categories`, when given, restricts to JDs whose category (see
    resume.services.generation.infer_job_category) is in that list - ''
    selects JDs with no category yet (unclassified). None (the default)
    means no filtering: every JD regardless of category. Filtering on
    category rather than the free-text inferred_role because exact job
    titles vary too much across postings to cluster cleanly into a
    checklist - category is a small, fixed taxonomy specifically for this.
    """
    from resume.models import JobDescription
    qs = JobDescription.objects.filter(owner=owner)
    if categories is not None:
        qs = qs.filter(category__in=categories)
    return list(qs[:MAX_JOB_DESCRIPTIONS])


def build_messages(job_descriptions):
    blocks = []
    for i, jd in enumerate(job_descriptions, start=1):
        content = jd.content[:MAX_CONTENT_CHARS_PER_JD]
        header = f'[JD {i}] {jd.title}' + (f' at {jd.company}' if jd.company else '')
        blocks.append(f'{header}\n{content}')
    return [
        {'role': 'system', 'content': CANDIDATE_PROFILE_SYSTEM_PROMPT},
        {
            'role': 'user',
            'content': f'BATCH OF {len(job_descriptions)} JOB DESCRIPTIONS:\n\n' + '\n\n'.join(blocks),
        },
    ]


def parse_candidate_profile(raw_content):
    """
    Parse '===SECTION==='-labelled output into a dict keyed by
    _SECTION_LABELS.values(). Tolerant of missing sections (fall back to
    '') and of the model reordering them, same approach as
    analysis/services/post_mortem.py:parse_post_mortem.
    """
    fields = {key: '' for key in _SECTION_LABELS.values()}
    current_key = None
    buffers = {}
    for line in raw_content.splitlines():
        stripped = line.strip()
        if stripped.startswith('===') and stripped.endswith('===') and len(stripped) > 6:
            label = stripped.strip('=').strip().upper()
            current_key = _SECTION_LABELS.get(label)
            if current_key is not None:
                buffers.setdefault(current_key, [])
            continue
        if current_key is not None:
            buffers[current_key].append(line)
    for key, lines in buffers.items():
        fields[key] = '\n'.join(lines).strip()
    return fields


def run_candidate_profile_analysis(job_descriptions, model_id, user=None):
    """
    Calls the LLM synchronously and returns a dict:
    {status, model_id, raw_response, sections, error} where sections is the
    parse_candidate_profile dict.

    Never raises for expected failure modes (missing API key, HTTP error,
    timeout, network error — the documented failure modes of
    OpenRouterService.ask) — callers persist the CandidateProfileRun either
    way.
    """
    service = OpenRouterService(user=user)
    messages = build_messages(job_descriptions)
    try:
        result = service.ask(messages, model_id, temperature=0.2, timeout=OPENROUTER_UTILITY_TIMEOUT)
    except (ValueError, RuntimeError) as e:
        return {
            'status': 'failed', 'model_id': model_id, 'raw_response': '',
            'sections': parse_candidate_profile(''), 'error': str(e),
        }

    raw = result['content']
    return {
        'status': 'completed', 'model_id': model_id, 'raw_response': raw,
        'sections': parse_candidate_profile(raw), 'error': '',
    }
