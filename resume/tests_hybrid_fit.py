"""Hybrid fit is a pure function of the two stored halves: dict literals, no model calls."""
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase

from resume.models import AtsReport, FitAssessment, JobDescription, MasterResume
from resume.services.hybrid_fit import compute_hybrid_fit, hybrid_fit_for


def cov(weighted, total=20, stuffed=()):
    return {'weighted_coverage': weighted, 'total_terms': total, 'stuffed_terms': list(stuffed)}


class ComputeHybridFitTests(SimpleTestCase):
    def test_neither_signal_yields_no_verdict(self):
        fit = compute_hybrid_fit(None, '')
        self.assertIsNone(fit.score)
        self.assertEqual(fit.level, '')
        self.assertEqual(fit.sources, ())

    def test_zero_term_coverage_is_not_a_signal(self):
        # A posting that yielded no terms must not read as "0% covered" — that would punish the
        # resume for the posting's emptiness.
        fit = compute_hybrid_fit(cov(0.0, total=0), 'strong')
        self.assertEqual(fit.sources, ('model',))
        self.assertEqual(fit.score, 85)

    def test_blend_is_weighted_toward_the_model(self):
        fit = compute_hybrid_fit(cov(0.60), 'strong')      # 0.6*85 + 0.4*60 = 75
        self.assertEqual(fit.score, 75)
        self.assertEqual(fit.level, 'strong')
        self.assertEqual(fit.sources, ('coverage', 'model'))
        self.assertFalse(fit.partial)
        self.assertEqual(fit.disagreement, '')

    def test_coverage_only_is_marked_partial(self):
        fit = compute_hybrid_fit(cov(0.5), '')
        self.assertEqual(fit.score, 50)
        self.assertEqual(fit.level, 'moderate')
        self.assertTrue(fit.partial)

    def test_model_only_is_marked_partial(self):
        fit = compute_hybrid_fit(None, 'weak')
        self.assertEqual((fit.score, fit.level, fit.partial), (25, 'weak', True))

    def test_low_coverage_but_strong_model_flags_wording_gap(self):
        fit = compute_hybrid_fit(cov(0.2), 'strong')
        self.assertEqual(fit.disagreement, 'covered_by_meaning')
        self.assertIn('re-phrasing', fit.explanation)

    def test_high_coverage_but_weak_model_flags_real_gap(self):
        fit = compute_hybrid_fit(cov(0.9), 'weak', 'Needs 5 years of people management.')
        self.assertEqual(fit.disagreement, 'covered_by_words')
        self.assertEqual(fit.critical_gap, 'Needs 5 years of people management.')

    def test_adjacent_tiers_are_not_a_disagreement(self):
        self.assertEqual(compute_hybrid_fit(cov(0.5), 'strong').disagreement, '')
        self.assertEqual(compute_hybrid_fit(cov(0.9), 'moderate').disagreement, '')

    def test_none_identified_gap_is_dropped(self):
        self.assertEqual(compute_hybrid_fit(cov(0.5), 'moderate', 'None identified.').critical_gap, '')

    def test_stuffed_terms_pass_through_without_changing_score(self):
        clean = compute_hybrid_fit(cov(0.6), 'moderate')
        stuffed = compute_hybrid_fit(cov(0.6, stuffed=['unity']), 'moderate')
        self.assertEqual(clean.score, stuffed.score)
        self.assertEqual(stuffed.stuffed_terms, ('unity',))

    def test_out_of_range_coverage_is_clamped(self):
        self.assertEqual(compute_hybrid_fit(cov(7.0), '').score, 100)
        self.assertEqual(compute_hybrid_fit(cov(-1.0), '').score, 0)

    def test_unknown_model_level_is_ignored(self):
        fit = compute_hybrid_fit(cov(0.5), 'excellent')
        self.assertEqual(fit.sources, ('coverage',))


class HybridFitForTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u', password='x')
        self.master = MasterResume.objects.create(owner=self.user, name='m', content='x', is_default=True)
        self.jd = JobDescription.objects.create(owner=self.user, title='T', content='c')

    def test_reads_both_stored_halves(self):
        AtsReport.objects.create(
            master_resume=self.master, job_description=self.jd, source='content', score=80,
            jd_coverage=cov(0.5),
        )
        FitAssessment.objects.create(job_description=self.jd, master_resume=self.master, fit_level='moderate')
        fit = hybrid_fit_for(self.jd)
        self.assertEqual(fit.sources, ('coverage', 'model'))
        self.assertEqual(fit.score, 53)  # 0.6*55 + 0.4*50

    def test_missing_halves_do_not_raise(self):
        self.assertIsNone(hybrid_fit_for(self.jd).score)


class FitAssessmentGroundingTests(TestCase):
    """The model is told which keywords the scan missed, as leads rather than verdicts."""

    def setUp(self):
        from resume.models import AppSettings
        self.user = User.objects.create_user('g', password='x')
        self.master = MasterResume.objects.create(owner=self.user, name='m', content='resume', is_default=True)
        self.jd = JobDescription.objects.create(owner=self.user, title='T', content='posting')
        AppSettings.set('fit_assessment_enabled', '1', user=self.user)
        AppSettings.set('utility_model', 'cheap/model', user=self.user)

    def _run(self):
        from unittest.mock import Mock, patch
        from resume.services.generation import run_fit_assessment
        fake = Mock()
        fake.assess_fit_level.return_value = {
            'content': 'FIT LEVEL: Moderate\nCRITICAL GAP: None identified.',
            'prompt_tokens': 1, 'completion_tokens': 1, 'cost_usd': 0,
        }
        with patch('resume.services.generation.OpenRouterService', return_value=fake):
            run_fit_assessment(self.jd)
        return fake.assess_fit_level

    def test_passes_missing_terms_from_the_coverage_report(self):
        AtsReport.objects.create(
            master_resume=self.master, job_description=self.jd, source='content', score=70,
            jd_coverage={**cov(0.4), 'missing_terms': ['kubernetes', 'terraform']},
        )
        call = self._run()
        self.assertEqual(call.call_args.kwargs['missing_terms'], ['kubernetes', 'terraform'])

    def test_call_is_unchanged_without_a_coverage_report(self):
        call = self._run()
        self.assertNotIn('missing_terms', call.call_args.kwargs)

    def test_prompt_frames_terms_as_leads_not_gaps(self):
        from unittest.mock import patch
        from resume.services.openrouter import OpenRouterService
        service = OpenRouterService.__new__(OpenRouterService)
        with patch.object(OpenRouterService, '_call_model', return_value={}) as call:
            service.assess_fit_level('r', 'j', 'm', missing_terms=['kubernetes'])
        system, user = (m['content'] for m in call.call_args.args[0])
        self.assertIn('lead', system)
        self.assertIn('different words', system)
        self.assertTrue(user.endswith('UNMATCHED TERMS: kubernetes'))

    def test_prompt_is_unchanged_without_terms(self):
        from unittest.mock import patch
        from resume.services.openrouter import OpenRouterService
        service = OpenRouterService.__new__(OpenRouterService)
        with patch.object(OpenRouterService, '_call_model', return_value={}) as call:
            service.assess_fit_level('r', 'j', 'm')
        system, user = (m['content'] for m in call.call_args.args[0])
        self.assertNotIn('UNMATCHED', system + user)
