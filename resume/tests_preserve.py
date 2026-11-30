"""Tests for restoring the master's tools lines and projects section after generation."""
from django.test import SimpleTestCase

from resume.services.preserve import master_projects, master_tools_lines, preserve_master_content
from resume.services.resume_structure import parse_resume

MASTER = """# Jane Doe
jane@example.com | 555-123-4567

## Work Experience

**Acme Corp** | Senior Data Analyst
Toronto, ON | Jan 2019 - Mar 2022
- Built dashboards in Tableau that cut reporting time by 40%
- Managed a team of 5 analysts
*Tools used: Python, Tableau, Salesforce, LevelAccess

### Acme Corp | Data Analyst
*Tools used: Excel, SQL*
- Wrote weekly reports

### Initech | Support Specialist
- Answered tickets
- *Tools used: Zendesk, Jira*

## AI Projects

**Ledgerline** – ledgerline.io
Invoice reconciliation tool for small accounting teams. Built on Flask and SQLite
with a background worker for statement imports. In use by two bookkeeping firms.

**Portfolio Site** - A personal site built with Astro that hosts case studies and writing samples for prospective clients.

## Education
University of Toronto, B.Sc. Statistics
"""

TAILORED = """Jane Doe
jane@example.com | 555-123-4567

## PROFESSIONAL SUMMARY
Analyst.

## WORK EXPERIENCE

### Acme Corp | Senior Data Analyst
@@ Toronto, ON | Jan 2019 - Mar 2022
%% Python, Tableau
- **Dashboards:** Built dashboards in Tableau that cut reporting time by 40%

### Acme Corp | Data Analyst
- **Reporting:** Wrote weekly reports

### Initech | Support Specialist
%% Zendesk, Jira
- **Support:** Answered tickets

## EDUCATION
University of Toronto, B.Sc. Statistics
"""


class MasterParsingTests(SimpleTestCase):
    def test_tools_lines_are_found_in_every_layout(self):
        found = master_tools_lines(MASTER)
        self.assertEqual([line.tools for line in found], [
            ['Python', 'Tableau', 'Salesforce', 'LevelAccess'],
            ['Excel', 'SQL'],
            ['Zendesk', 'Jira'],
        ])
        self.assertIn('senior data analyst', found[0].context)
        self.assertIn('initech', found[2].context)

    def test_projects_section_is_parsed(self):
        projects = master_projects(MASTER)
        self.assertEqual(projects.heading, 'AI Projects')
        self.assertEqual([p.name for p in projects.entries], ['Ledgerline', 'Portfolio Site'])
        self.assertEqual(projects.entries[0].header, 'Ledgerline | ledgerline.io')
        self.assertTrue(projects.entries[0].paragraph.startswith('Invoice reconciliation tool'))
        self.assertTrue(projects.entries[0].paragraph.endswith('two bookkeeping firms.'))
        # Long prose on the header line is the paragraph, not a descriptor.
        self.assertEqual(projects.entries[1].header, 'Portfolio Site')
        self.assertIn('built with Astro', projects.entries[1].paragraph)

    def test_no_projects_section(self):
        self.assertIsNone(master_projects('## Experience\n### A | B\n- did things\n'))

    def test_unbolded_projects_split_on_blank_lines(self):
        master = ('## Projects\nLedgerline - ledgerline.io\nInvoice tool.\n\n'
                  'Gardenbot\nWaters plants.\n\n## Skills\nPython\n')
        projects = master_projects(master)
        self.assertEqual([p.header for p in projects.entries], ['Ledgerline | ledgerline.io', 'Gardenbot'])
        self.assertEqual(projects.entries[1].paragraph, 'Waters plants.')

    def test_bold_bullets_inside_a_project_stay_in_it(self):
        master = '## Projects\n**Ledgerline** - ledgerline.io\n- Built it\n- **Impact:** two firms\n'
        projects = master_projects(master)
        self.assertEqual(len(projects.entries), 1)
        self.assertEqual(projects.entries[0].paragraph, 'Built it Impact: two firms')


class PreserveTests(SimpleTestCase):
    def test_restores_tools_and_projects(self):
        content, repairs = preserve_master_content(MASTER, TAILORED)
        structure = parse_resume(content)
        work = structure['sections'][1]
        self.assertEqual(work['title'], 'WORK EXPERIENCE')
        self.assertEqual([r['tools'] for r in work['entries']], [
            'Python, Tableau, Salesforce, LevelAccess', 'Excel, SQL', 'Zendesk, Jira',
        ])
        projects = structure['sections'][2]
        self.assertEqual(projects['title'], 'AI PROJECTS')
        self.assertEqual([e['title'] for e in projects['entries']], ['Ledgerline | ledgerline.io', 'Portfolio Site'])
        self.assertEqual(structure['sections'][3]['title'], 'EDUCATION')
        self.assertEqual(len(repairs), 3)  # two tools lines and the projects section; Initech was intact
        # Bullets and everything else come through unchanged.
        self.assertIn('- **Dashboards:** Built dashboards in Tableau that cut reporting time by 40%', content)
        self.assertIn('%% Zendesk, Jira', content)

    def test_intact_output_is_returned_untouched(self):
        content, _ = preserve_master_content(MASTER, TAILORED)
        again, repairs = preserve_master_content(MASTER, content)
        self.assertEqual(repairs, [])
        self.assertEqual(again, content)

    def test_rewritten_project_is_restored_and_order_kept(self):
        tailored = TAILORED.replace('## EDUCATION', (
            '## PROJECTS\n\n### Portfolio Site\nA site.\n\n'
            '### Ledgerline | ledgerline.io\n- Built a tool\n\n## EDUCATION'))
        content, repairs = preserve_master_content(MASTER, tailored)
        projects = parse_resume(content)['sections'][2]
        self.assertEqual(projects['title'], 'AI PROJECTS')
        self.assertEqual([e['title'] for e in projects['entries']], ['Portfolio Site', 'Ledgerline | ledgerline.io'])
        self.assertTrue(projects['entries'][1]['items'][0]['text'].startswith('Invoice reconciliation'))
        self.assertTrue(any('Renamed section' in r for r in repairs))

    def test_unmatched_roles_and_projects_are_left_alone(self):
        tailored = TAILORED.replace('### Initech | Support Specialist\n%% Zendesk, Jira',
                                    '### Globex | Analyst\n%% Excel')
        content, _ = preserve_master_content(MASTER, tailored)
        self.assertIn('### Globex | Analyst\n%% Excel', content)

    def test_keeps_the_models_pick_when_master_has_more_than_four_projects(self):
        names = ['Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon']
        master = '## Experience\n### A | B\n- x\n\n## Projects\n' + ''.join(
            f'**{n}** - {n.lower()}.dev\n{n} paragraph.\n\n' for n in names)
        tailored = ('Jane\n\n## WORK EXPERIENCE\n\n### A | B\n- x\n\n## PROJECTS\n\n'
                    + '\n\n'.join(f'### {n} | {n.lower()}.dev\n{n} paragraph.' for n in names[1:]) + '\n')
        content, repairs = preserve_master_content(master, tailored)
        self.assertEqual(repairs, [])
        self.assertNotIn('Alpha', content)

    def test_empty_inputs(self):
        self.assertEqual(preserve_master_content('', TAILORED), (TAILORED, []))
        self.assertEqual(preserve_master_content(MASTER, ''), ('', []))
