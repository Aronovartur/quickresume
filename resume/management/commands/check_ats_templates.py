"""
Render each PDF template with fixture content and assert a floor score.

This is the regression harness the parse checker earns its keep as. It catches
the day a CSS change introduces a gutter, shrinks body text below 9pt, or breaks
font embedding — problems that are silent everywhere else, because nothing else
in the pipeline looks at the geometry of the page it produces.

    python manage.py check_ats_templates
    python manage.py check_ats_templates --min-score 95 --verbose
"""
import datetime
import os
import tempfile

from django.core.management.base import BaseCommand, CommandError

from resume.services.ats import analyze_pdf_resume
from resume.services.pdf_generator import generate_ats_resume_pdf
from resume.services.resume_templates import CLASSIC, TEMPLATE_IDS

# The clock is pinned so the fixture's dates mean the same thing on every run.
# Without it FUTURE_DATED_ENTRY turns this command into a calendar-dependent
# test, which is the one thing a regression harness must never be.
FIXTURE_NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)

DEFAULT_MIN_SCORE = 90

FIXTURE_RESUME = """Jordan Avery
jordan.avery@example.com | +1 555 987 6543 | https://linkedin.com/in/jordanavery

SUMMARY
Platform engineer with nine years building and operating services for payments,
identity and internal developer tooling teams.

EXPERIENCE
Staff Engineer, Meridian Systems
Feb 2022 - Present
- Rebuilt the deployment pipeline, cutting median release time from 40 to 6 minutes.
- Led the migration of 60 services onto Kubernetes with no customer-visible downtime.
- Introduced structured logging and tracing across the platform, halving triage time.
- Mentored six engineers through the internal staff-engineer readiness programme.

Senior Engineer, Halcyon Data
Aug 2018 - Jan 2022
- Designed the ingestion service that now handles 4 billion events a day.
- Reduced storage cost by 38 percent by rewriting the partitioning strategy.
- Built the on-call rotation's runbook tooling, adopted by four other teams.
- Ran the incident review process for the data organisation for two years.

Engineer, Kestrel Interactive
Jul 2015 - Jul 2018
- Shipped the customer-facing reporting API used by 200 enterprise accounts.
- Automated the release checklist, removing three hours of manual work per week.

EDUCATION
BSc Computer Science, Northgate University, 2011 - 2015

SKILLS
Python, Go, Kubernetes, Terraform, PostgreSQL, Kafka, Prometheus, Grafana,
GitHub Actions, Linux, SQL, Docker
"""

# The marker convention the selectable templates style (roles with company,
# title, location, dates and tools), which the plain fixture above never uses.
MARKER_RESUME = FIXTURE_RESUME.replace(
    'EXPERIENCE\nStaff Engineer, Meridian Systems\nFeb 2022 - Present',
    'EXPERIENCE\n### Meridian Systems | Staff Engineer\n@@ Toronto, ON | Feb 2022 - Present\n%% Python, Kubernetes, Terraform',
).replace(
    'Senior Engineer, Halcyon Data\nAug 2018 - Jan 2022',
    '### Halcyon Data | Senior Engineer\n@@ Remote | Aug 2018 - Jan 2022',
).replace(
    'Engineer, Kestrel Interactive\nJul 2015 - Jul 2018',
    '### Kestrel Interactive | Engineer\n@@ Toronto, ON | Jul 2015 - Jul 2018',
).replace('\nSUMMARY\n', '\n## SUMMARY\n').replace('\nEXPERIENCE\n', '\n## EXPERIENCE\n').replace(
    '\nEDUCATION\n', '\n## EDUCATION\n').replace('\nSKILLS\n', '\n## SKILLS\n')


def _template_row(template_id):
    return (f'template:{template_id}',
            lambda content, path: generate_ats_resume_pdf(content, path, {'template': template_id}),
            MARKER_RESUME)


# Every template this command renders through. Add a row when a template lands.
TEMPLATES = (
    ('resume.css', generate_ats_resume_pdf, FIXTURE_RESUME),
) + tuple(_template_row(t) for t in TEMPLATE_IDS if t != CLASSIC)


class Command(BaseCommand):
    help = 'Render each PDF template with fixture content and assert a floor ATS score.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--min-score', type=int, default=DEFAULT_MIN_SCORE,
            help=f'Floor each template must clear (default {DEFAULT_MIN_SCORE}).',
        )
        parser.add_argument(
            '--verbose', action='store_true',
            help='List every finding, not just the failures.',
        )

    def handle(self, *args, **options):
        floor = options['min_score']
        failures = []

        with tempfile.TemporaryDirectory(prefix='ats-templates-') as directory:
            for name, render, fixture in TEMPLATES:
                path = os.path.join(directory, f'{name}.pdf')
                render(fixture, path)
                report = analyze_pdf_resume(path, now=FIXTURE_NOW, file_name=f'{name}.pdf')

                blockers = [f for f in report.findings if f['severity'] == 'blocker']
                warnings = [f for f in report.findings if f['severity'] == 'warning']
                # A degraded read is a tip, so it never moves the score — but in
                # CI it is a hard failure. It means this platform's fonts make
                # our own PDFs unreadable to a standard parser, which is exactly
                # the regression that shipped to production unnoticed: locally
                # the system font encoded cleanly, in the container it did not.
                degraded = [t for t in report.tips if t['code'] == 'DEGRADED_TEXT_EXTRACTION']
                ok = report.score >= floor and not blockers and not degraded

                self.stdout.write(
                    self.style.SUCCESS(f'PASS {name}') if ok
                    else self.style.ERROR(f'FAIL {name}')
                )
                self.stdout.write(
                    f'     score {report.score}/100 · {report.passed_checks} of '
                    f'{report.applicable_checks} applicable checks passed · '
                    f'{report.skipped_checks} skipped'
                )

                for finding in (report.findings if options['verbose']
                                else blockers + warnings + degraded):
                    self.stdout.write(
                        f'     [{finding["severity"]}] {finding["code"]}: '
                        f'{"; ".join(finding["findings"]) or finding["meaning"]}'
                    )

                if not ok:
                    if degraded:
                        reason = ('text extraction degraded — this platform renders our own '
                                  'PDFs into a font encoding a standard parser cannot read')
                    elif blockers:
                        reason = f'{len(blockers)} blocking issue(s)'
                    else:
                        reason = f'score {report.score} is below the floor of {floor}'
                    failures.append(f'{name}: {reason}')

        if failures:
            raise CommandError(
                'ATS template check failed:\n  ' + '\n  '.join(failures)
            )

        self.stdout.write(self.style.SUCCESS(
            f'All {len(TEMPLATES)} template(s) clear the floor of {floor}.'
        ))
