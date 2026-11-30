"""Tests for JD keyword coverage (spec feature 2).

Pure functions over text — no database, no fixtures, no network.
"""
from django.test import TestCase

from resume.services.ats.jd.aliases import canonicalize, is_known_skill, surface_forms
from resume.services.ats.jd.match import extract_jd_terms, match_job_description
from resume.services.ats.jd.tokenize import normalize, stem, tokenize, tokenize_text


class TokenizeTests(TestCase):
    def test_keeps_the_terms_candidates_are_actually_searched_on(self):
        tokens = tokenize(normalize('Strong C++ and Node.js with CI/CD and back-end work'))
        self.assertIn('c++', tokens)
        self.assertIn('node.js', tokens)
        self.assertIn('ci/cd', tokens)
        self.assertIn('back-end', tokens)

    def test_a_sentence_ending_period_does_not_join_words(self):
        # "React. Node" is two runs, and a trailing '.' with no word after it
        # must not glue anything together.
        self.assertEqual(tokenize_text('React. Node'), [['react'], ['node']])

    def test_trailing_connectors_attach_but_do_not_swallow_the_next_word(self):
        self.assertEqual(tokenize(normalize('C# and F# developer')),
                         ['c#', 'and', 'f#', 'developer'])

    def test_phrases_do_not_cross_bullets_or_lines(self):
        self.assertEqual(tokenize_text('• Python\n• Django | Flask'),
                         [['python'], ['django'], ['flask']])

    def test_normalization_folds_cosmetic_differences(self):
        # A pasted posting and PDF-extracted text differ in exactly these ways.
        self.assertEqual(normalize('Back—end “Senior” Role'),
                         'back-end "senior" role')

    def test_runs_with_no_tokens_are_dropped(self):
        self.assertEqual(tokenize_text('   \n \n  '), [])

    def test_stem_folds_inflections_of_the_same_verb(self):
        self.assertEqual(
            {stem(w) for w in ('manage', 'managed', 'manages', 'managing')},
            {'manag'},
        )
        self.assertEqual({stem(w) for w in ('code', 'coding')}, {'cod'})

    def test_stem_leaves_short_and_non_alphabetic_tokens_alone(self):
        for token in ('c++', 'ci/cd', 'api', 'k8s', 'go'):
            self.assertEqual(stem(token), token)


class AliasTests(TestCase):
    def test_surface_forms_fold_to_one_canonical_skill(self):
        self.assertEqual(canonicalize('k8s'), 'kubernetes')
        self.assertEqual(canonicalize('nodejs'), 'node.js')
        self.assertEqual(canonicalize('not-a-known-skill'), 'not-a-known-skill')

    def test_surface_forms_includes_the_canonical_name(self):
        self.assertIn('kubernetes', surface_forms('kubernetes'))
        self.assertIn('k8s', surface_forms('kubernetes'))
        self.assertEqual(surface_forms('unknown'), ('unknown',))

    def test_bare_rest_is_not_an_alias(self):
        # "the rest of the team" must not count as REST API experience.
        self.assertFalse(is_known_skill('rest'))
        self.assertTrue(is_known_skill('restful api'))


JD = """
Senior Backend Engineer

About us
We are a fast-paced, dynamic company. Competitive salary and a great benefits package.

What you'll need
- 5+ years of experience with Python and Django
- Strong experience with Kubernetes and Docker in production
- Hands-on CI/CD, ideally GitHub Actions
- PostgreSQL and Redis
- Experience designing REST APIs

Nice to have
- Terraform
- Observability tooling with Datadog

Equal opportunity employer. We do not discriminate.
"""

RESUME = """
Jane Doe - Backend Engineer
jane@example.com

EXPERIENCE
Acme Corp - Senior Engineer
- Built Python services with Django, deployed on Kubernetes via Terraform.
- Managed PostgreSQL clusters and Redis caching layers.
- Designed REST APIs consumed by 40 internal teams.
"""


class ExtractJdTermsTests(TestCase):
    def setUp(self):
        self.terms = [entry['term'] for entry in extract_jd_terms(JD)]

    def test_real_skills_are_selected(self):
        for skill in ('python', 'django', 'kubernetes', 'docker', 'ci/cd',
                      'postgresql', 'redis', 'terraform', 'datadog'):
            self.assertIn(skill, self.terms)

    def test_boilerplate_never_becomes_a_term(self):
        # Every posting says these, so matching them distinguishes nothing.
        for noise in ('equal', 'opportunity employer', 'competitive', 'great benefits',
                      'package', 'discriminate', 'benefits'):
            self.assertNotIn(noise, self.terms)

    def test_posting_adjectives_and_quantities_never_become_terms(self):
        for noise in ('strong experience', 'ideally github', 'hands-on',
                      '5+ years', 'years experience', 'experience designing'):
            self.assertNotIn(noise, self.terms)

    def test_aliases_are_canonicalized_at_extraction(self):
        terms = [e['term'] for e in extract_jd_terms('We use K8s, NodeJS and continuous integration.')]
        self.assertIn('kubernetes', terms)
        self.assertIn('node.js', terms)
        self.assertIn('ci/cd', terms)

    def test_requirements_and_known_skills_outrank_incidental_words(self):
        entries = {e['term']: e for e in extract_jd_terms(JD)}
        self.assertTrue(entries['kubernetes']['in_requirements'])
        self.assertTrue(entries['kubernetes']['known_skill'])
        # A known skill under a requirements heading carries both boosts, so it
        # must outweigh a plain once-mentioned word.
        self.assertGreater(entries['kubernetes']['weight'], entries['production']['weight'])

    def test_a_requirements_heading_contributes_no_terms_of_its_own(self):
        terms = [e['term'] for e in extract_jd_terms(
            "What you'll need\n- Kubernetes\n- Docker"
        )]
        self.assertNotIn('need', terms)

    def test_subsumed_phrases_collapse_into_one_gap(self):
        posting = ('React React React. React hooks. React hooks. '
                   'React hooks experience is required.')
        terms = [e['term'] for e in extract_jd_terms(posting)]
        # One missing skill must not be reported as three separate gaps.
        self.assertIn('react', terms)
        self.assertNotIn('react hooks', terms)

    def test_selection_is_capped_and_deterministic(self):
        from resume.services.ats.jd.thresholds import MAX_SELECTED_TERMS
        big = ' '.join(f'skillname{i} tooling{i}.' for i in range(200))
        first = [e['term'] for e in extract_jd_terms(big)]
        second = [e['term'] for e in extract_jd_terms(big)]
        self.assertLessEqual(len(first), MAX_SELECTED_TERMS)
        self.assertEqual(first, second)

    def test_empty_posting_yields_nothing(self):
        self.assertEqual(extract_jd_terms(''), [])
        self.assertEqual(extract_jd_terms('   \n  '), [])


class MatchJobDescriptionTests(TestCase):
    def test_coverage_counts_terms_and_weight_separately(self):
        report = match_job_description(JD, RESUME)

        self.assertEqual(report.matched_count, len(report.matched_terms))
        self.assertEqual(report.total_terms, len(report.terms))
        self.assertEqual(report.total_terms,
                         len(report.matched_terms) + len(report.missing_terms))
        self.assertTrue(0 <= report.weighted_coverage <= 1)

    def test_terms_present_in_the_resume_are_matched(self):
        report = match_job_description(JD, RESUME)
        for skill in ('python', 'django', 'kubernetes', 'postgresql', 'redis', 'terraform'):
            self.assertIn(skill, report.matched_terms)

    def test_genuine_gaps_are_reported_and_are_actionable(self):
        report = match_job_description(JD, RESUME)
        for gap in ('docker', 'ci/cd', 'github actions', 'datadog'):
            self.assertIn(gap, report.missing_terms)

    def test_an_alias_in_the_resume_matches_the_postings_spelling(self):
        report = match_job_description(
            'We run Kubernetes in production.',
            'Ran K8s clusters for three years.',
        )
        self.assertIn('kubernetes', report.matched_terms)

    def test_inflections_match(self):
        report = match_job_description(
            'You will manage vendor relationships.',
            'Managed vendor relationships across three regions.',
        )
        self.assertEqual(report.missing_terms, [])

    def test_empty_posting_returns_an_empty_report_rather_than_raising(self):
        report = match_job_description('', RESUME)
        self.assertEqual(report.total_terms, 0)
        self.assertEqual(report.weighted_coverage, 0.0)

    def test_empty_resume_matches_nothing_but_still_lists_the_terms(self):
        report = match_job_description(JD, '')
        self.assertGreater(report.total_terms, 0)
        self.assertEqual(report.matched_count, 0)
        self.assertEqual(report.weighted_coverage, 0.0)

    def test_the_hidden_text_flag_is_document_level_only(self):
        report = match_job_description(JD, RESUME, has_hidden_text=True)
        self.assertTrue(report.document_has_hidden_text)
        # It is not knowable which term matched invisibly, and the report does
        # not pretend otherwise.
        self.assertNotIn('hidden', str(report.terms))

    def test_report_serializes_to_plain_json_types(self):
        import json
        payload = match_job_description(JD, RESUME).as_dict()
        self.assertEqual(json.loads(json.dumps(payload))['total_terms'], payload['total_terms'])


SPECIALIST_JD = """
Unity Developer

What you'll need
- Deep Unity experience shipping mobile games
- Strong C# skills
- Familiarity with Unity's animation and physics systems
"""

# A real specialist resume: Unity appears in every role, because that is the
# person's entire career.
SPECIALIST_RESUME = """
Sam Rivera - Unity Developer
sam@example.com

SUMMARY
Unity developer with eight years shipping mobile titles in Unity and C#.

EXPERIENCE
Bright Games - Senior Unity Developer, 2022 to Present
- Led the Unity client rewrite for a live title with 2 million monthly players.
- Built an addressables pipeline in Unity that cut load times by 40 percent.
- Mentored four engineers on Unity performance profiling and C# memory patterns.

Pixel Forge - Unity Developer, 2019 to 2022
- Shipped three mobile games built in Unity for iOS and Android.
- Owned the animation and physics layer of the Unity project.
- Wrote editor tooling in C# to automate art integration.

Northwind Interactive - Gameplay Programmer, 2017 to 2019
- Ported a legacy engine title to Unity and shipped it on two platforms.
- Implemented gameplay systems in C# against the Unity scripting API.

SKILLS
Unity, C#, mobile game development, animation systems, physics, profiling
"""


class StuffingDetectionTests(TestCase):
    def test_a_legitimate_specialist_resume_is_not_accused(self):
        # This is the regression that matters: a naive ratio-to-posting check
        # flags every specialist, because they write their own field far more
        # often than a posting does.
        report = match_job_description(SPECIALIST_JD, SPECIALIST_RESUME)
        self.assertEqual(report.stuffed_terms, [])
        self.assertIn('unity', report.matched_terms)

    def test_an_actual_wall_of_keywords_is_flagged(self):
        stuffed = 'Engineer.\n' + '\n'.join(['Unity'] * 60)
        report = match_job_description(SPECIALIST_JD, stuffed)
        self.assertIn('unity', report.stuffed_terms)

    def test_all_three_conditions_are_required(self):
        # High density and high multiplier, but below the absolute floor.
        few = 'Engineer.\n' + '\n'.join(['Unity'] * 4)
        self.assertEqual(match_job_description('Unity role.', few).stuffed_terms, [])

    def test_an_empty_resume_is_never_flagged(self):
        self.assertEqual(match_job_description(SPECIALIST_JD, '').stuffed_terms, [])


class DeterminismTests(TestCase):
    def test_the_same_inputs_produce_an_identical_report(self):
        first = match_job_description(JD, RESUME).as_dict()
        second = match_job_description(JD, RESUME).as_dict()
        self.assertEqual(first, second)


# A federal posting in the exact shape govjobs assembles: section label on its
# own line, body beneath. Trimmed from a live GC Jobs posting.
GC_JD = """Reference number: AUD26J-176819-000025
Selection process number: 2026-AUD-G-OTT-EA-211

Who can apply
Persons residing in Canada and Canadian citizens residing abroad.

Duties
Perform IT general control audits and IT risk assessments relating to
financial audit. Participate in ITGC audits, including planning and executing
audit procedures and documenting processes.

Intent of the process
This process may be used to establish a pool of qualified candidates to staff
similar or identical positions with various language requirements, and tenures
(indeterminate, term, deployment, acting, assignment, and interchange Canada).

Important messages
Preference will be given to veterans first, followed by Canadian citizens and
permanent residents, with the exception of jobs located in Nunavut or Yukon.
Applications received by email will not be accepted. The OAG reserves the right
to use top-down selection or random selection at any point in the process.

Essential qualifications
Experience in Kubernetes and Terraform. Experience conducting penetration
testing engagements.

Conditions of employment
Secret security clearance. Willingness to travel.
"""


class FederalTemplateSectionTests(TestCase):
    """GC Jobs postings are one Treasury Board template, so the sections that
    are identical across every posting have to stop competing with the parts
    that are not."""

    def setUp(self):
        self.terms = [entry['term'] for entry in extract_jd_terms(GC_JD)]

    def test_the_duties_a_posting_is_actually_about_survive(self):
        for real in ('itgc', 'audit procedures', 'kubernetes', 'terraform'):
            self.assertIn(real, self.terms)

    def test_a_whole_staffing_process_section_is_suppressed(self):
        # "Intent of the process" is pool/tenure mechanics, word for word the
        # same in every posting that has it.
        for noise in ('interchange', 'deployment', 'tenures', 'indeterminate'):
            self.assertNotIn(noise, self.terms)

    def test_the_important_messages_section_is_suppressed_whole(self):
        # Veterans' preference, the Nunavut/Yukon carve-out and the selection
        # mechanics are policy text, not this job.
        for noise in ('veterans', 'nunavut', 'yukon', 'permanent residents',
                      'top-down selection', 'random selection'):
            self.assertNotIn(noise, self.terms)

    def test_a_content_heading_ends_the_suppressed_section(self):
        # Conditions of employment follows Important messages in the template's
        # own order, so suppression has to lift again or the real requirement
        # is lost with the boilerplate.
        self.assertIn('security clearance', self.terms)

    def test_template_vocabulary_never_becomes_a_term(self):
        # Every federal posting carries these, so ranking on them ranks on
        # nothing. The meaningful version of each is a structured column.
        for noise in ('public service', 'selection process', 'reference number',
                      'language requirements', 'essential qualifications'):
            self.assertNotIn(noise, self.terms)

    def test_a_requirements_heading_still_boosts_through_the_content_check(self):
        # "Essential qualifications" is both a content heading (it ends
        # suppression) and a requirements heading (it turns the boost on).
        # Matching the first must not consume it before the second sees it.
        entries = {e['term']: e for e in extract_jd_terms(GC_JD)}
        self.assertTrue(entries['kubernetes']['in_requirements'])

    def test_language_requirements_in_prose_does_not_lift_suppression(self):
        # The template writes "...positions with various language requirements,
        # and tenures...", and the run splitter breaks that into a run of its
        # own. Treating it as a heading would resume extraction in the middle
        # of the boilerplate block.
        self.assertNotIn('interchange', self.terms)

    def test_a_private_sector_equity_heading_does_not_suppress_the_rest(self):
        # "Equity" is a compensation heading outside government. Suppressing
        # from there to the end of the document would gut an ordinary posting.
        terms = [e['term'] for e in extract_jd_terms(
            'Compensation\nSalary\nEquity\n\nRequirements\nRust and Postgres.'
        )]
        self.assertIn('rust', terms)
        self.assertIn('postgresql', terms)
