"""Tests for the missing-term split (rewordable vs real gap) and its display."""
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from resume.models import Application, AtsReport, JobDescription, MasterResume, TailoredResume
from resume.services.ats.jd.match import match_job_description
from resume.services.keyword_gaps import split_missing_terms

JD = ('Required: Python, Kubernetes and Terraform. Python and Kubernetes are required. '
      'Terraform experience is a plus.')
MASTER = 'Backend engineer. Wrote Python services and deployed them with Docker. Managed Kubernetes clusters.'
TAILORED = 'Backend engineer. Wrote Python services.'  # dropped Kubernetes, never had Terraform


def coverage():
    return match_job_description(JD, TAILORED).as_dict()


class SplitMissingTermsTests(SimpleTestCase):
    def test_terms_the_master_supports_are_rewordable_and_the_rest_are_gaps(self):
        split = split_missing_terms(coverage(), MASTER)
        self.assertIn('kubernetes', split['rewordable'])
        self.assertIn('terraform', split['gaps'])
        self.assertNotIn('terraform', split['rewordable'])
        self.assertNotIn('kubernetes', split['gaps'])

    def test_every_missing_term_lands_in_exactly_one_group(self):
        report = coverage()
        split = split_missing_terms(report, MASTER)
        self.assertEqual(sorted(split['rewordable'] + split['gaps']), sorted(report['missing_terms']))
        self.assertFalse(set(split['rewordable']) & set(split['gaps']))

    def test_potential_coverage_only_counts_what_the_master_can_back(self):
        report = coverage()
        split = split_missing_terms(report, MASTER)
        self.assertEqual(split['current_pct'], round(100 * report['weighted_coverage']))
        self.assertGreater(split['potential_pct'], split['current_pct'])
        self.assertLess(split['potential_pct'], 100)  # terraform is a real gap

    def test_a_master_that_backs_nothing_leaves_potential_equal_to_current(self):
        split = split_missing_terms(coverage(), 'Chef and sommelier.')
        self.assertEqual(split['rewordable'], [])
        self.assertEqual(split['potential_pct'], split['current_pct'])

    def test_stems_and_aliases_count_as_support(self):
        split = split_missing_terms(coverage(), 'I manage k8s and kubernetes deployments daily.')
        self.assertIn('kubernetes', split['rewordable'])

    def test_nothing_to_classify_returns_none(self):
        self.assertIsNone(split_missing_terms(None, MASTER))
        self.assertIsNone(split_missing_terms({}, MASTER))
        self.assertIsNone(split_missing_terms(coverage(), ''))
        full = match_job_description(JD, JD).as_dict()  # nothing missing
        self.assertIsNone(split_missing_terms(full, MASTER))


class KeywordGapViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('gaps-owner')
        self.client.force_login(self.user)
        self.jd = JobDescription.objects.create(owner=self.user, title='SRE', content=JD)
        self.app = Application.objects.create(owner=self.user, job_description=self.jd)
        self.master = MasterResume.objects.create(owner=self.user, name='Master', content=MASTER)
        self.resume = TailoredResume.objects.create(
            owner=self.user, master_resume=self.master, application=self.app, content=TAILORED)
        AtsReport.objects.create(tailored_resume=self.resume, score=90, jd_coverage=coverage())

    def get(self):
        return self.client.get(reverse('tailored_resume_detail', args=[self.resume.pk]))

    def test_detail_page_separates_rewordable_terms_from_gaps(self):
        html = self.get().content.decode()
        self.assertIn('Your master resume already supports these', html)
        self.assertIn('Your master resume never mentions these', html)
        reword, gap = html.split('Your master resume already supports these')[1].split('Your master resume never mentions these')
        self.assertIn('kubernetes', reword)
        self.assertNotIn('terraform', reword)
        self.assertIn('terraform', gap)

    def test_uses_the_master_snapshot_taken_at_generation_time(self):
        # The master was edited afterwards to claim Terraform; the draft was made from the old text.
        self.master.content = MASTER + ' Terraform expert.'
        self.master.save()
        self.resume.generation_inputs = {'master_resume': {'content': MASTER}}
        self.resume.save()
        html = self.get().content.decode()
        reword = html.split('Your master resume already supports these')[1].split('Your master resume never mentions these')[0]
        self.assertNotIn('terraform', reword)

    def test_without_a_master_the_plain_missing_list_is_shown(self):
        TailoredResume.objects.filter(pk=self.resume.pk).update(master_resume=None)
        html = self.get().content.decode()
        self.assertIn('The posting asks for these and the resume does not mention them', html)
        self.assertNotIn('Your master resume already supports these', html)
