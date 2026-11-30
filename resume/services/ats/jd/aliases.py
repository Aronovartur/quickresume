"""
A curated skill list, with surface-form aliases.

Two jobs:

1. **Recognition.** A phrase the list knows is kept as a term at any length,
   even when it contains a stopword ("software as a service"), and is weighted
   up — it is a name, not a sentence fragment.
2. **Folding.** "k8s", "kubernetes" and "kube" are one skill. A resume that
   says "K8s" has not missed a posting that says "Kubernetes", and a report
   that claims otherwise is worse than no report.

Keys are canonical terms; values are the other surface forms. Everything is
stored normalised (lowercase, dashes folded) because that is the form the
tokenizer produces.
"""

SKILL_ALIASES = {
    # --- languages ---
    'javascript': ['js', 'ecmascript'],
    'typescript': ['ts'],
    'python': ['python3'],
    'c++': ['cpp', 'c plus plus'],
    'c#': ['csharp', 'c sharp'],
    'f#': ['fsharp'],
    'objective-c': ['objectivec', 'objc'],
    'golang': ['go lang'],
    'ruby': [],
    'rust': [],
    'java': [],
    'kotlin': [],
    'swift': [],
    'php': [],
    'scala': [],
    'perl': [],
    'r': [],
    'matlab': [],
    'sql': [],
    'nosql': [],
    'bash': ['shell scripting', 'shell'],
    'powershell': [],
    'html': ['html5'],
    'css': ['css3'],
    'sass': ['scss'],

    # --- frameworks / libraries ---
    'react': ['react.js', 'reactjs'],
    'react native': ['react-native'],
    'angular': ['angular.js', 'angularjs'],
    'vue': ['vue.js', 'vuejs'],
    'svelte': ['sveltekit'],
    'next.js': ['nextjs', 'next js'],
    'node.js': ['nodejs', 'node'],
    'express': ['express.js', 'expressjs'],
    'django': [],
    'flask': [],
    'fastapi': ['fast api'],
    'rails': ['ruby on rails', 'ror'],
    'spring': ['spring boot', 'springboot'],
    'dotnet': ['.net', 'asp.net', 'aspnet'],
    'laravel': [],
    'jquery': [],
    'tailwind': ['tailwindcss', 'tailwind css'],
    'bootstrap': [],
    'pandas': [],
    'numpy': [],
    'pytorch': ['torch'],
    'tensorflow': ['tensor flow'],
    'scikit-learn': ['sklearn', 'scikit learn'],
    'spark': ['apache spark', 'pyspark'],
    'kafka': ['apache kafka'],
    'airflow': ['apache airflow'],
    'dbt': [],
    'graphql': ['graph ql'],
    'grpc': [],
    # Bare "rest" is excluded on purpose: "the rest of the team" would match it.
    'rest api': ['rest apis', 'restful api', 'restful apis', 'restful'],

    # --- infrastructure ---
    'kubernetes': ['k8s', 'kube'],
    'docker': ['containerization', 'containerisation', 'containers'],
    'terraform': [],
    'ansible': [],
    'jenkins': [],
    'github actions': ['gh actions'],
    'gitlab ci': ['gitlab-ci'],
    'circleci': ['circle ci'],
    'ci/cd': ['cicd', 'ci cd', 'continuous integration', 'continuous delivery',
              'continuous deployment'],
    'aws': ['amazon web services'],
    'azure': ['microsoft azure'],
    'gcp': ['google cloud', 'google cloud platform'],
    'linux': ['unix'],
    'nginx': [],
    'redis': [],
    'postgresql': ['postgres'],
    'mysql': [],
    'mongodb': ['mongo'],
    'elasticsearch': ['elastic search'],
    'snowflake': [],
    'databricks': [],
    'bigquery': ['big query'],
    'microservices': ['microservice', 'micro services'],
    'serverless': ['lambda', 'aws lambda'],
    'observability': ['monitoring', 'telemetry'],
    'datadog': ['data dog'],
    'prometheus': [],
    'grafana': [],
    'git': ['version control'],

    # --- practices ---
    'agile': ['agile methodology', 'agile methodologies'],
    'scrum': [],
    'kanban': [],
    'devops': ['dev ops'],
    'sre': ['site reliability engineering', 'site reliability'],
    'tdd': ['test driven development', 'test-driven development'],
    'unit testing': ['unit tests'],
    'integration testing': ['integration tests'],
    'code review': ['code reviews'],
    'pair programming': [],
    'a/b testing': ['ab testing', 'a b testing', 'split testing'],
    'accessibility': ['a11y', 'wcag'],
    'localization': ['localisation', 'i18n', 'internationalization'],
    'machine learning': ['ml'],
    'deep learning': [],
    'nlp': ['natural language processing'],
    'computer vision': ['cv'],
    'data engineering': [],
    'data science': [],
    'data analysis': ['data analytics'],
    'etl': ['elt', 'extract transform load'],
    'data modeling': ['data modelling'],
    'business intelligence': ['bi'],
    'statistics': ['statistical analysis'],
    'experimentation': [],

    # --- tools / platforms ---
    'jira': [],
    'confluence': [],
    'figma': [],
    'tableau': [],
    'power bi': ['powerbi'],
    'looker': [],
    'excel': ['microsoft excel'],
    'salesforce': ['sfdc'],
    'hubspot': [],
    'zendesk': [],
    'servicenow': ['service now'],
    'workday': [],
    'sap': [],
    'netsuite': [],
    'quickbooks': [],
    'shopify': [],
    'stripe': [],
    'segment': [],
    'google analytics': ['ga4'],
    'sharepoint': ['share point'],

    # --- enterprise systems and audit/security certifications ---
    # Named in federal postings constantly and absent from the list until now,
    # so each was scoring as an ordinary once-mentioned word and losing its
    # slot to template prose. A certification is exactly the kind of term a
    # reader can act on, which is the bar for being here at all.
    'oracle': ['oracle database', 'oracle db'],
    'peoplesoft': [],
    'sap': ['sap erp'],
    'microsoft dynamics': ['ms dynamics', 'dynamics 365'],
    'workday': [],
    'cisa': ['certified information systems auditor'],
    'cissp': ['certified information systems security professional'],
    'crisc': ['certified in risk and information systems control'],
    'cism': ['certified information security manager'],
    'cpa': ['chartered professional accountant'],
    'cia': ['certified internal auditor'],
    'pmp': ['project management professional'],
    'itil': [],

    # --- business / non-engineering ---
    'saas': ['software as a service'],
    'b2b': ['business to business'],
    'b2c': ['business to consumer'],
    'crm': ['customer relationship management'],
    'erp': [],
    'kpi': ['kpis', 'key performance indicator', 'key performance indicators'],
    'okr': ['okrs'],
    'p&l': ['profit and loss', 'p and l'],
    'forecasting': ['forecast'],
    'budgeting': ['budget management'],
    'churn': ['churn reduction', 'retention'],
    'upsell': ['upselling', 'cross-sell', 'cross selling'],
    'onboarding': ['customer onboarding', 'client onboarding'],
    'account management': ['account manager'],
    'customer success': ['client success'],
    'stakeholder management': ['stakeholder engagement'],
    'project management': ['programme management', 'program management'],
    'change management': [],
    'vendor management': ['supplier management'],
    'procurement': ['sourcing'],
    'lead generation': ['lead gen', 'demand generation', 'demand gen'],
    'pipeline management': [],
    'quota': ['quota attainment'],
    'cold calling': ['cold outreach'],
    'negotiation': ['contract negotiation'],
    'roadmap': ['product roadmap', 'roadmapping'],
    'user research': ['ux research'],
    'product discovery': [],
    'go-to-market': ['gtm', 'go to market'],
    'seo': ['search engine optimization', 'search engine optimisation'],
    'sem': ['paid search'],
    'content marketing': [],
    'email marketing': [],
    'social media': ['social media marketing'],
    'brand strategy': ['branding'],
    'copywriting': [],
    'payroll': [],
    'recruiting': ['recruitment', 'talent acquisition'],
    'employee relations': [],
    'performance management': [],
    'compliance': ['regulatory compliance'],
    'gdpr': [],
    'hipaa': [],
    'soc 2': ['soc2'],
    'iso 27001': ['iso27001'],
    'risk management': ['risk assessment'],
    'internal audit': ['auditing', 'audit'],
    'financial modeling': ['financial modelling', 'financial models'],
    'gaap': ['us gaap'],
    'accounts payable': ['ap'],
    'accounts receivable': ['ar'],
    'reconciliation': ['account reconciliation'],
    'supply chain': ['supply chain management'],
    'inventory management': ['inventory control'],
    'lean': ['lean six sigma'],
    'six sigma': [],
    'process improvement': ['continuous improvement'],
    'quality assurance': ['qa'],
    'technical writing': ['documentation'],
    'public speaking': ['presentations'],
    'mentoring': ['coaching', 'mentorship'],
    'cross-functional': ['cross functional', 'crossfunctional'],
}


def _build():
    """canonical-form lookup + the set of every recognised surface form."""
    canonical = {}
    for term, aliases in SKILL_ALIASES.items():
        canonical[term] = term
        for alias in aliases:
            canonical[alias] = term
    return canonical


CANONICAL = _build()

# Every surface form the list knows, for the n-gram keeper in match.py.
KNOWN_SURFACE_FORMS = frozenset(CANONICAL)

# Longest known phrase, in words — the n-gram scanner needs a ceiling.
MAX_ALIAS_WORDS = max(len(form.split()) for form in KNOWN_SURFACE_FORMS)


def canonicalize(term):
    """The canonical name for a surface form, or the term unchanged."""
    return CANONICAL.get(term, term)


def surface_forms(canonical_term):
    """Every spelling of a canonical term, including itself."""
    if canonical_term not in SKILL_ALIASES:
        return (canonical_term,)
    return (canonical_term, *SKILL_ALIASES[canonical_term])


def is_known_skill(term):
    return term in CANONICAL
