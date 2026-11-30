"""Slice 2: JD analysis, per-job scoring and selection, all in code."""
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from factbase.models import Accomplishment, FactJob
from factbase.services.analysis import analyze_jd, split_tiers
from factbase.services.scoring import (
    HARMFUL, HELPS, IRRELEVANT, apply_adjustment, choose_phrasing, score_accomplishment, select,
)
from factbase.services.tags import tag_text
from factbase.services.variants import save_variant
from resume.models import Application, JobDescription

IMPL_JD = """Implementation Specialist

About the role
You will lead onboarding for new enterprise customers.

Responsibilities:
- Run customer onboarding and go-live projects
- Configure the platform and build integrations with customer systems

Requirements:
- 3+ years of SaaS implementation experience
- Experience with REST APIs and data migration
- Strong stakeholder management

Nice to have:
- SQL
- Salesforce administration
"""


class AnalysisTests(SimpleTestCase):
    def test_tiers_follow_the_postings_headings(self):
        tiers = split_tiers(IMPL_JD)
        self.assertIn('REST APIs', tiers['must'])
        self.assertIn('Configure the platform', tiers['duties'])
        self.assertIn('SQL', tiers['nice'])

    def test_analysis_weights_tags_and_family_mix(self):
        a = analyze_jd('Implementation Specialist', IMPL_JD)
        self.assertEqual(a['top_family'], 'implementation')
        self.assertGreater(a['family_mix']['implementation'], 0.5)
        self.assertGreater(a['tag_weights']['api'], a['tag_weights']['sql'])
        self.assertIn('data-migration', a['tier_tags']['must'])
        self.assertEqual(a['seniority'], '')
        self.assertFalse(a['close'])

    def test_close_mix_and_seniority(self):
        a = analyze_jd('Junior Onboarding & Customer Success Manager',
                       'Requirements:\n- onboarding\n- renewals and churn\n- QBRs')
        self.assertEqual(a['seniority'], 'junior')
        self.assertEqual({a['top_family'], a['second_family']}, {'implementation', 'csm'})

    def test_no_signal_means_no_family(self):
        a = analyze_jd('Barista', 'Make coffee.')
        self.assertEqual(a['top_family'], '')
        self.assertEqual(a['family_mix'], {})


class ScoringTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('scorer')
        self.job = FactJob.objects.create(owner=self.user, heading='Acme | Implementation Specialist', order=0)
        self.analysis = analyze_jd('Implementation Specialist', IMPL_JD)

    def acc(self, fact, order=0, metric='', job=None):
        return Accomplishment.objects.create(owner=self.user, job=job or self.job, fact=fact, metric=metric,
                                             tags=tag_text(fact), order=order)

    def test_relevant_quantified_item_scores_high_with_reason(self):
        s = score_accomplishment(self.acc('Led onboarding and REST API integrations for 40 clients', metric='40'),
                                 self.analysis)
        self.assertEqual(s.kind, HELPS)
        self.assertEqual(s.score, 3)
        self.assertIn('must-have', s.reason)
        self.assertIn('quantified', s.reason)

    def test_irrelevant_is_minus_one(self):
        s = score_accomplishment(self.acc('Organized the office holiday party'), self.analysis)
        self.assertEqual((s.score, s.kind), (-1, IRRELEVANT))

    def test_harmful_overqualification_and_off_field(self):
        junior = analyze_jd('Junior Implementation Specialist', IMPL_JD)
        s = score_accomplishment(self.acc('Managed a team of 12 direct reports', metric='12'), junior)
        self.assertEqual(s.kind, HARMFUL)
        dev = analyze_jd('Software Developer', 'Requirements:\n- Python\n- REST APIs')
        s = score_accomplishment(self.acc('Exceeded quota through cold calling'), dev)
        self.assertEqual((s.kind, s.score), (HARMFUL, -2))

    def test_scores_stay_on_the_scale(self):
        for fact in ('x', 'onboarding', 'Led onboarding, integrations, REST API, data migration, SaaS rollout'):
            s = score_accomplishment(self.acc(fact, metric='5'), self.analysis)
            self.assertGreaterEqual(s.score, -3)
            self.assertLessEqual(s.score, 3)

    def test_choose_phrasing_uses_top_family_variant_or_asks_for_a_draft(self):
        acc = self.acc('Led onboarding for 40 clients', metric='40')
        text, family, draft = choose_phrasing(acc, self.analysis)
        self.assertEqual((text, family, draft), (acc.fact, '', 'implementation'))
        save_variant(acc, 'implementation', 'Took 40 clients from kickoff to go-live', provenance='hand_written')
        acc = Accomplishment.objects.prefetch_related('variants').get(pk=acc.pk)
        self.assertEqual(choose_phrasing(acc, self.analysis), ('Took 40 clients from kickoff to go-live',
                                                                'implementation', ''))

    def test_stale_variant_is_ignored(self):
        acc = self.acc('Led onboarding for 40 clients', metric='40')
        save_variant(acc, 'implementation', 'Led onboarding for many clients', provenance='hand_written')
        acc = Accomplishment.objects.prefetch_related('variants').get(pk=acc.pk)
        self.assertEqual(choose_phrasing(acc, self.analysis)[0], acc.fact)

    def test_close_families_pick_the_variant_closer_to_the_jd(self):
        acc = self.acc('Led onboarding for 40 clients', metric='40')
        save_variant(acc, 'implementation', 'Configured the platform for 40 clients', provenance='hand_written')
        save_variant(acc, 'csm', 'Kept 40 clients happy', provenance='hand_written')
        analysis = dict(self.analysis, close=True, top_family='csm', second_family='implementation',
                        family_mix={'csm': 0.45, 'implementation': 0.4})
        acc = Accomplishment.objects.prefetch_related('variants').get(pk=acc.pk)
        text, family, _ = choose_phrasing(acc, analysis)
        self.assertEqual(family, 'implementation')
        tie = dict(analysis, keywords=[])
        self.assertEqual(choose_phrasing(acc, tie)[:2], (acc.fact, ''))

    def test_select_respects_caps_duplicates_and_keeps_every_role(self):
        for i in range(9):
            self.acc(f'Led onboarding and REST API integration project number {i} for customers', order=i)
        old = FactJob.objects.create(owner=self.user, heading='Old Co | Barista', order=1)
        self.acc('Made coffee for the morning rush', job=old)
        self.acc('Managed a team of 4 direct reports', job=old, order=1, metric='4')
        jobs = list(FactJob.objects.filter(owner=self.user).prefetch_related('accomplishments__variants'))
        result = select(jobs, analyze_jd('Junior Implementation Specialist', IMPL_JD))
        first, second = result['jobs']
        self.assertLessEqual(len(first['items']), 6)
        self.assertEqual(len(second['items']), 1)  # kept for the timeline, harmful one cut
        self.assertEqual(second['items'][0]['text'], 'Made coffee for the morning rush')
        reasons = {d['reason'] for d in result['dropped']}
        self.assertTrue(any('Near-duplicate' in r or 'cap' in r for r in reasons))
        self.assertTrue(any('overqualification' in r for r in reasons))

    def test_model_adjustment_only_touches_ambiguous_scores(self):
        vague = score_accomplishment(self.acc('Handled configuration'), self.analysis)
        self.assertTrue(vague.ambiguous)
        adjusted = apply_adjustment(vague, {'delta': 5, 'reason': 'directly configures the platform'})
        self.assertEqual((adjusted.score, adjusted.source), (2, 'model'))
        strong = score_accomplishment(self.acc('Led onboarding and REST API integrations for 40 clients',
                                               metric='40'), self.analysis)
        self.assertEqual(apply_adjustment(strong, {'delta': -1, 'reason': 'x'}).score, 3)

    def test_score_preview_page(self):
        self.client.force_login(self.user)
        self.acc('Led onboarding for 40 clients', metric='40')
        app_jd = JobDescription.objects.create(owner=self.user, title='Implementation Specialist', content=IMPL_JD)
        Application.objects.get_or_create(owner=self.user, job_description=app_jd)
        page = self.client.get(reverse('factbase:score_preview'), {'jd': app_jd.pk})
        self.assertContains(page, 'implementation')
        self.assertContains(page, 'Matches')
