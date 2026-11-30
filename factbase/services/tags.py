"""
Fixed tag vocabulary for accomplishments, items and job descriptions.

Each tag has synonyms (matched as whole words, case-insensitive) and a family
affinity used by the JD analysis to weigh the role-family mix. Tags are
assigned deterministically; a user can edit an accomplishment's tags.
"""
import re

from resume.services.text_normalize import normalize_punctuation

# tag: (synonyms, families it signals)
VOCABULARY = {
    'onboarding': (['onboarding', 'onboard', 'onboarded', 'go-live', 'go live', 'kickoff', 'kick-off'],
                   ['implementation', 'csm']),
    'implementation': (['implementation', 'implementations', 'implemented', 'deployment', 'deployments',
                        'rollout', 'roll-out', 'rolled out', 'launch', 'launched'], ['implementation']),
    'integrations': (['integration', 'integrations', 'integrated', 'connector', 'connectors', 'webhook',
                      'webhooks', 'middleware'], ['implementation', 'developer']),
    'api': (['api', 'apis', 'rest', 'graphql', 'endpoint', 'endpoints', 'sdk'], ['developer', 'implementation']),
    'data-migration': (['data migration', 'migration', 'migrations', 'migrated', 'etl', 'data mapping',
                        'data import', 'data conversion'], ['implementation']),
    'configuration': (['configuration', 'configured', 'configure', 'set up', 'setup', 'workflow configuration',
                       'provisioning', 'provisioned'], ['implementation']),
    'requirements': (['requirements', 'requirements gathering', 'discovery', 'scoping', 'scoped',
                      'business requirements', 'solution design', 'workshops', 'workshop'],
                     ['implementation', 'consulting']),
    'project-management': (['project management', 'project manager', 'managed projects', 'timeline', 'timelines',
                            'milestones', 'project plan', 'project plans', 'delivery', 'delivered', 'pmo',
                            'agile', 'scrum', 'jira'], ['implementation', 'consulting']),
    'training': (['training', 'trained', 'train', 'enablement', 'workshops', 'webinars', 'documentation',
                  'knowledge base', 'playbook', 'playbooks'], ['implementation', 'csm']),
    'retention': (['retention', 'churn', 'renewal', 'renewals', 'renewed', 'grr', 'nrr', 'net retention',
                   'gross retention', 'at-risk', 'save', 'saved accounts'], ['csm']),
    'expansion': (['upsell', 'upsells', 'upsold', 'cross-sell', 'expansion', 'expanded', 'growth revenue',
                   'arr', 'mrr', 'revenue'], ['csm']),
    'account-management': (['account management', 'account manager', 'book of business', 'portfolio of accounts',
                            'accounts', 'customer success', 'csm', 'client relationships', 'relationship management',
                            'qbr', 'qbrs', 'business reviews', 'executive business review', 'ebr', 'health score',
                            'health scores', 'adoption'], ['csm']),
    'customer-support': (['support', 'tickets', 'ticket', 'escalation', 'escalations', 'troubleshooting',
                          'troubleshot', 'resolved', 'help desk', 'helpdesk', 'zendesk', 'sla', 'slas', 'csat',
                          'nps'], ['csm', 'implementation']),
    'stakeholder-management': (['stakeholder', 'stakeholders', 'executive', 'executives', 'c-level', 'c-suite',
                                'cross-functional', 'cross functional', 'alignment', 'sponsor', 'sponsors'],
                               ['consulting', 'implementation', 'csm']),
    'consulting': (['consulting', 'consultant', 'advisory', 'advised', 'recommendations', 'assessment',
                    'assessments', 'strategy', 'strategic', 'transformation', 'change management', 'roadmap',
                    'roadmaps', 'best practices'], ['consulting']),
    'process-improvement': (['process improvement', 'streamlined', 'optimized', 'optimised', 'efficiency',
                             'automation', 'automated', 'reduced', 'improved', 'lean', 'standardized',
                             'standardised'], ['consulting', 'implementation']),
    'analytics': (['analytics', 'analysis', 'analyzed', 'analysed', 'dashboard', 'dashboards', 'reporting',
                   'reports', 'kpi', 'kpis', 'metrics', 'insights', 'tableau', 'power bi', 'looker'],
                  ['consulting', 'csm']),
    'sql': (['sql', 'postgres', 'postgresql', 'mysql', 'database', 'databases', 'queries', 'query', 'bigquery',
             'snowflake'], ['developer', 'implementation']),
    'python': (['python', 'django', 'flask', 'pandas', 'fastapi'], ['developer']),
    'javascript': (['javascript', 'typescript', 'react', 'node', 'node.js', 'vue', 'angular', 'next.js',
                    'frontend', 'front-end'], ['developer']),
    'backend': (['backend', 'back-end', 'microservices', 'services', 'server', 'java', 'go', 'golang', 'ruby',
                 'rails', 'c#', '.net', 'php'], ['developer']),
    'cloud': (['aws', 'azure', 'gcp', 'cloud', 'kubernetes', 'docker', 'terraform', 'serverless', 'lambda'],
              ['developer']),
    'devops': (['ci/cd', 'ci', 'pipeline', 'pipelines', 'devops', 'github actions', 'jenkins', 'monitoring',
                'observability', 'deploys'], ['developer']),
    'software-development': (['software', 'developed', 'built', 'engineered', 'coded', 'programming',
                              'application', 'applications', 'feature', 'features', 'code', 'refactored',
                              'architecture', 'architected', 'testing', 'unit tests', 'open source'], ['developer']),
    'crm': (['crm', 'salesforce', 'hubspot', 'gainsight', 'totango', 'churnzero', 'dynamics'], ['csm']),
    'saas': (['saas', 'b2b', 'platform', 'subscription'], ['csm', 'implementation']),
    'leadership': (['led', 'lead', 'leading', 'managed a team', 'team lead', 'mentored', 'mentoring', 'coached',
                    'hired', 'supervised'], []),
    'people-management': (['direct reports', 'managed a team of', 'team of', 'people manager', 'headcount',
                           'performance reviews', 'hiring'], []),
    'communication': (['presented', 'presentation', 'presentations', 'communication', 'communicated', 'wrote',
                       'writing'], []),
    'sales': (['quota', 'pipeline generation', 'prospecting', 'cold calling', 'cold-calling', 'closed deals',
               'new business', 'sales'], []),
    'healthcare': (['healthcare', 'health care', 'hospital', 'hospitals', 'clinical', 'ehr', 'emr', 'hipaa'], []),
    'finance-domain': (['fintech', 'banking', 'payments', 'payroll', 'accounting', 'erp', 'netsuite', 'sap'], []),
    'government': (['government', 'public sector', 'federal', 'provincial', 'municipal'], []),
    'security': (['security', 'compliance', 'soc 2', 'soc2', 'gdpr', 'iso 27001', 'sso', 'saml'], []),
    'ai-ml': (['machine learning', 'ml', 'ai', 'llm', 'llms', 'nlp', 'model', 'models'], ['developer']),
}

# Tags that signal a field the given family rarely values; an item tagged only
# with these reads as off-target for that family (scoring treats it as harmful).
FAMILY_CONFLICTS = {
    'developer': {'sales'},
    'implementation': {'sales'},
    'csm': set(),
    'consulting': set(),
}

TAGS = sorted(VOCABULARY)


def _pattern(synonym):
    escaped = re.escape(synonym).replace(r'\ ', r'[\s-]+')
    return rf'(?<![\w.+#/-]){escaped}(?![\w+#-])'


_COMPILED = {tag: re.compile('|'.join(_pattern(s) for s in synonyms), re.I)
             for tag, (synonyms, _families) in VOCABULARY.items()}


def tag_counts(text):
    """{tag: number of synonym hits} for `text`."""
    text = normalize_punctuation(text or '')
    counts = {}
    for tag, pattern in _COMPILED.items():
        hits = len(pattern.findall(text))
        if hits:
            counts[tag] = hits
    return counts


def tag_text(text):
    return sorted(tag_counts(text))


def tag_families(tag):
    return VOCABULARY.get(tag, ((), ()))[1]


def clean_tags(values):
    """User-entered tags, kept to the vocabulary."""
    out = []
    for value in values:
        tag = value.strip().lower()
        if tag in VOCABULARY and tag not in out:
            out.append(tag)
    return out
