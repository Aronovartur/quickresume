"""
Two groups of stopwords.

Ordinary English function words, and — the part that actually matters — the
boilerplate every posting shares. A resume gains nothing by matching the parts
of a posting that are identical across every posting, and reporting
"competitive salary" as a missing term is advice nobody can act on.
"""
import re as _re

STOPWORDS = frozenset("""
a about above across after again against all almost along already also although always am among
anybody anybody everybody
an and another any anyone anything are around as at
be because been before being below best better between both but by
can cannot could
d did do does doing done down during
each either else enough etc even every everything
few for from further
had has have having he her here hers herself him himself his how however
i if in into is it its itself
just
least less like ll
m ma many may me might more most much must my myself
near need neither never new next no nor not now
of off often on once one only or other others otherwise ought our ours ourselves out over own
per
re
s same shall she should so some somebody someone something such
t than that the their theirs them themselves then there these they this those though through
to too toward towards
under until up upon us use used using
ve very
was we well were what when where whether which while who whom whose why will with within without
would
yet you your yours yourself yourselves
""".split())

# Posting boilerplate. Phrases are matched as phrases, so an n-gram equal to any
# of these is dropped whole.
BOILERPLATE_PHRASES = frozenset({
    'equal opportunity employer',
    'equal opportunity',
    'competitive salary',
    'competitive compensation',
    'competitive pay',
    'fast-paced environment',
    'fast paced environment',
    'fast-paced',
    'dynamic environment',
    'work environment',
    'job description',
    'job type',
    'full time',
    'full-time',
    'part time',
    'part-time',
    'salary range',
    'base salary',
    'total compensation',
    'compensation package',
    'benefits package',
    'health insurance',
    'dental vision',
    'paid time',
    'paid time off',
    'time off',
    'remote work',
    'hybrid work',
    'work life',
    'work-life balance',
    'life balance',
    'reasonable accommodation',
    'background check',
    'drug screen',
    'without regard',
    'race color',
    'gender identity',
    'sexual orientation',
    'protected veteran',
    'applicants will',
    'we offer',
    'you will',
    'we are',
    'the role',
    'this role',
    'the team',
    'our team',
    'the company',
    'our company',
    'the ideal',
    'ideal candidate',
    'the successful',
    'successful candidate',
    'apply now',
    'join us',
    'about us',
    'who we',
    'what we',
    'day to',
    'day-to-day',
    'years experience',
    'plus years',
    'or equivalent',
    'and more',
    'other duties',
    'as assigned',
    'strong communication',
    'communication skills',
    'interpersonal skills',
    'attention detail',
    'team player',
    'self starter',
    'self-starter',
    # --- Canadian public-sector template vocabulary. Every GC posting carries
    # these, so they rank high on frequency while telling a reader nothing.
    # The meaningful version of each already lives in a structured column
    # (language_requirement, category, apply_by).
    'public service',
    'federal public',
    'selection process',
    'essential qualifications',
    'asset qualifications',
    'language requirements',
    'official languages',
    'employment equity',
    'priority entitlement',
    'reference number',
    'process number',
    'hiring organization',
    'organizational needs',
    'staffing process',
    'work experience',
    'recent experience',
    'later date',
    'and/or',
    'applied/assessed',
})

# Runs that are pure posting boilerplate: legal notices, benefits blurbs,
# company puffery. Nothing in a matching run becomes a term, which is far more
# effective than trying to list every 2-word fragment such a run produces.
BOILERPLATE_RUN = _re.compile(
    r"\b("
    r"equal opportunity|equal employment|without regard to|"
    r"race|color|religion|national origin|gender identity|sexual orientation|"
    r"protected veteran|disability status|affirmative action|"
    r"reasonable accommodation|background check|drug screen|e-verify|"
    r"competitive (salary|pay|compensation|benefits)|salary range|base salary|"
    r"total compensation|compensation package|benefits package|"
    r"health (insurance|dental)|dental|vision insurance|401\(?k\)?|"
    r"paid time off|unlimited pto|parental leave|"
    r"we are an|we're an|applicants? will|apply (now|today)|"
    r"other duties as assigned|discriminat(e|ion)|diverse (and|&) inclusive|"
    r"diversity (and|&) inclusion|"
    # --- Canadian federal template prose. Verified against live GC postings:
    # the staffing-process, preference and equity language below is identical
    # across the corpus, so nothing in a run that carries it distinguishes one
    # posting from another. "Preference" and "Organizational needs" content is
    # caught here rather than by section heading, since both heading words are
    # ordinary section names in private-sector postings.
    r"we thank all|we wish to thank all|we'd like to thank all|"
    r"only those( who are)? selected|"
    r"barrier-free|employment equity|visible minorit(y|ies)|"
    r"indigenous (peoples|persons)|persons with disabilit(y|ies)|"
    r"self-declare|self-identify|"
    r"preference will be given|priority entitlement|"
    r"canadian citizens and permanent residents|"
    r"not applying for a specific job|pool of qualified candidates|"
    r"current and future vacancies|top-down selection|random selection|"
    r"applications received by email|public service commission|"
    r"official languages act|relocation assistance|"
    r"employer of choice|mission and values|career like no other|"
    r"national organization of approximately|"
    # Template scaffolding around the qualifications. Each of these repeats
    # once per bullet, so left in they outrank the named skills the bullets
    # are actually about — "recent experience" beat CISSP, SAP and Python on
    # a posting that lists all three.
    r"learn more about|"
    r"(may be )?applied ?/? ?assessed at a later date|"
    r"your application must clearly explain|"
    r"degree equivalency|"
    r"security screening process"
    r")\b"
)

# --- Canadian public-sector template sections -------------------------------
# GC Jobs postings are assembled from a fixed Treasury Board template, and
# several of its sections are word-for-word identical across every posting:
# staffing-process mechanics, veterans' preference, employment-equity policy,
# contact details. They are the bulk of a federal posting's text, so leaving
# them in makes every posting's vocabulary look alike — "selection process" and
# "public service" outrank whatever the job actually is.
#
# Anchored to a whole run, because the tokenizer already puts a heading on a
# run of its own and a loose match would fire on prose that merely mentions one.
#
# "Equity, diversity and inclusion" is listed as "diversity and inclusion":
# the run splitter breaks on the comma, and bare "equity" is a compensation
# heading in private-sector postings — suppressing from there to the end of the
# document would gut an ordinary startup JD.
#
# "Preference" is deliberately absent for the same reason. Its content is
# caught at run level below instead.
BOILERPLATE_SECTION_HEADING = _re.compile(
    r'^(?:#{1,6}\s*)?\**\s*(?:'
    r'equity,? diversity and inclusion|'
    r'diversity and inclusion|'
    r'our commitment|'
    r'additional links|'
    r'hiring organization contact|'
    r'organizational needs|'
    r'intent of the process|'
    r'important messages?'
    r')\s*\**\s*:?\s*$'
)

# Headings that end a boilerplate section — real per-posting content resumes
# here. Deliberately excludes "language requirements": the template's own prose
# says "...positions with various language requirements, and tenures...", and
# the comma-split makes that a run of its own, which would lift suppression in
# the middle of a boilerplate block. Also excludes bare "education",
# "experience" and "knowledge", which are too common in ordinary prose to be
# trusted as section boundaries.
CONTENT_SECTION_HEADING = _re.compile(
    r'^(?:#{1,6}\s*)?\**\s*(?:'
    r'who can apply|duties|work environment|positions to be filled|'
    r'conditions of employment|operational requirements|'
    r'essential qualifications|asset qualifications|'
    r'information you must provide|how to apply|'
    r'about the position|responsibilities|the work'
    r')\s*\**\s*:?\s*$'
)


# Words that carry no signal *anywhere* in a plain phrase — posting adjectives,
# hiring-process verbs, and company puffery. A phrase containing one is dropped.
FILLER = frozenset({
    'able', 'ability', 'applicant', 'applicants', 'apply', 'benefits', 'candidate',
    'candidates', 'competitive', 'desirable', 'duties', 'dynamic', 'employer',
    'employment', 'equal', 'etc', 'excellent', 'exciting', 'fantastic', 'good', 'great',
    'hands-on', 'hire', 'hiring', 'ideal', 'ideally', 'join', 'looking', 'must',
    'opportunity', 'package', 'passionate', 'perks', 'plus', 'preferably', 'preferred',
    'proven', 'qualification', 'qualifications', 'qualified', 'requirement',
    'requirements', 'required', 'responsibilities', 'responsibility', 'salary',
    'solid', 'strong', 'successful', 'thrive', 'various', 'welcome', 'willing',
})

# Words too generic to be a term on their own, and too generic to *lead* a
# phrase ("years experience", "experience designing", "team player"), but fine
# later in one ("customer experience", "project management").
WEAK_ALONE = frozenset({
    'career', 'colleague', 'colleagues', 'company', 'day', 'days', 'department',
    'employee', 'employees', 'environment', 'experience', 'experienced', 'group',
    'help', 'hour', 'hours', 'job', 'level', 'location', 'month', 'months',
    'organization', 'people', 'person', 'position', 'role', 'roles', 'skill', 'skills',
    'canada',
    'success', 'team', 'teams', 'time', 'week', 'weeks', 'work', 'working', 'year',
    'years',
})

# Kept as the union for the single-token check.
WEAK_TERMS = FILLER | WEAK_ALONE
