"""Slice 1: generation-method setting, fact base models, variant rules and the reviewed import."""
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from factbase.models import Accomplishment, AccomplishmentVariant, FactBaseImport, FactItem, FactJob
from factbase.services.facts import extract_metric, extract_scope, number_tokens
from factbase.services.importer import apply_import, normalize_master, preview, start_import
from factbase.services.method import get_generation_method, set_generation_method
from factbase.services.tags import clean_tags, tag_text
from factbase.services.variants import check_variant_text, save_variant
from resume.models import AppSettings, MasterResume, TailoredResume

MASTER = """# Jane Doe
jane@example.com | 555-123-4567

## Work Experience

**Acme Corp** | Senior Implementation Specialist
Toronto, ON | Jan 2019 - Mar 2022
- Led onboarding for 40 enterprise clients, cutting time to go-live by 35%
- Built REST API integrations with Salesforce for 12 customers
*Tools used: Python, Salesforce, Jira

### Initech | Support Specialist
@@ Remote | 2016 - 2018
- Resolved 1,200+ support tickets with a 98% CSAT score
- *Tools used: Zendesk, Jira*

## Projects

**Ledgerline** – ledgerline.io
Invoice reconciliation tool for small accounting teams. Built on Flask and SQLite
with a background worker for statement imports.

## Skills
Python, SQL, Salesforce, Jira

## Education
University of Toronto, B.Sc. Statistics
"""

CSM_MASTER = """Jane Doe

## Experience

### Acme Corp | Senior Implementation Specialist
@@ Toronto, ON | Jan 2019 - Mar 2022
- Guided 40 enterprise clients through onboarding and cut their time to go-live by 35%
- Ran quarterly business reviews for a book of 25 accounts
- Built REST API integrations with Salesforce for 12 customers

## Skills
Gainsight
"""


class FactHelperTests(SimpleTestCase):
    def test_metric_keeps_every_number_with_unit(self):
        self.assertEqual(extract_metric('Cut costs by $1.2M and churn by 35% across 1,200+ accounts'),
                         '$1.2M; 35%; 1,200+')

    def test_number_tokens_are_canonical(self):
        self.assertEqual(number_tokens('35 percent of 1,200 users'), {'35%', '1200'})

    def test_scope(self):
        self.assertIn('40 enterprise clients', extract_scope('Led onboarding for 40 enterprise clients'))

    def test_tags_come_from_the_vocabulary(self):
        self.assertEqual(tag_text('Led onboarding and built REST API integrations'),
                         ['api', 'integrations', 'leadership', 'onboarding', 'software-development'])
        self.assertEqual(clean_tags(['API', 'made-up', 'sql', 'sql']), ['api', 'sql'])


class NormalizeMasterTests(SimpleTestCase):
    def test_free_form_master_becomes_canonical(self):
        text = normalize_master(MASTER)
        self.assertTrue(text.startswith('Jane Doe\n'))
        self.assertIn('### Acme Corp | Senior Implementation Specialist\n@@ Toronto, ON | Jan 2019 - Mar 2022', text)
        self.assertIn('%% Python, Salesforce, Jira', text)
        self.assertIn('### Initech | Support Specialist\n@@ Remote | 2016 - 2018', text)
        self.assertIn('%% Zendesk, Jira', text)
        self.assertIn('## Projects', text)

    def test_preview_counts_roles_and_accomplishments(self):
        result = preview(normalize_master(MASTER))
        self.assertEqual([job['heading'] for job in result['jobs']],
                         ['Acme Corp | Senior Implementation Specialist', 'Initech | Support Specialist'])
        self.assertEqual(len(result['jobs'][0]['accomplishments']), 2)
        self.assertEqual(result['jobs'][0]['accomplishments'][0]['metric'], '40; 35%')
        self.assertEqual(result['warnings'], [])

    def test_preview_warns_about_bullets_outside_roles(self):
        result = preview('## Experience\n- orphan bullet\n')
        self.assertTrue(any('not under a role' in w for w in result['warnings']))
        self.assertTrue(any('No roles found' in w for w in result['warnings']))


class VariantRuleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('variants')
        job = FactJob.objects.create(owner=self.user, heading='Acme | CSM', meta='2019 - 2022')
        self.acc = Accomplishment.objects.create(
            owner=self.user, job=job, fact='Led onboarding for 40 clients, cutting go-live time by 35%',
            metric='40; 35%')

    def test_variant_must_keep_metrics(self):
        self.assertEqual(check_variant_text(self.acc, 'Onboarded 40 enterprise clients, 35% faster to go-live'), [])
        problems = check_variant_text(self.acc, 'Onboarded 40 enterprise clients quickly')
        self.assertTrue(any('35%' in p for p in problems))

    def test_variant_cannot_add_numbers_or_credentials(self):
        problems = check_variant_text(self.acc, 'PMP-certified lead onboarding 40 clients, 35% faster, saving $2M')
        self.assertTrue(any('Adds numbers' in p and '2' in p for p in problems))
        self.assertTrue(any('credentials' in p for p in problems))

    def test_save_variant_keeps_history_and_one_active(self):
        first = save_variant(self.acc, 'csm', 'Onboarded 40 clients 35% faster', provenance='hand_written')
        second = save_variant(self.acc, 'csm', 'Brought 40 clients live 35% faster', provenance='drafted')
        first.refresh_from_db()
        self.assertFalse(first.is_active)
        self.assertIsNotNone(first.replaced_at)
        self.assertTrue(second.is_active)
        self.assertEqual(self.acc.active_variant('csm'), second)
        with self.assertRaises(IntegrityError), transaction.atomic():
            AccomplishmentVariant.objects.create(accomplishment=self.acc, family='csm', text='x',
                                                 provenance='hand_written')


class ImportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('importer')
        self.master = MasterResume.objects.create(owner=self.user, name='Impl', target_role='implementation',
                                                  content=MASTER)

    def test_start_import_reads_master_without_changing_it(self):
        before = (self.master.content, self.master.updated_at)
        imp = start_import(self.user, self.master)
        self.master.refresh_from_db()
        self.assertEqual((self.master.content, self.master.updated_at), before)
        self.assertEqual(imp.mode, 'base')
        self.assertEqual(imp.family, 'implementation')
        self.assertEqual(imp.master_snapshot, MASTER)

    def test_cannot_import_someone_elses_master(self):
        other = User.objects.create_user('other')
        with self.assertRaises(ValidationError):
            start_import(other, self.master)

    def test_apply_seeds_the_fact_base(self):
        imp = start_import(self.user, self.master)
        counts = apply_import(imp)
        self.assertEqual(counts['jobs'], 2)
        self.assertEqual(counts['accomplishments'], 3)
        acme = FactJob.objects.get(owner=self.user, company='Acme Corp')
        self.assertEqual(acme.title, 'Senior Implementation Specialist')
        self.assertEqual(acme.meta, 'Toronto, ON | Jan 2019 - Mar 2022')
        self.assertEqual(acme.tools, 'Python, Salesforce, Jira')
        onboarding = acme.accomplishments.get(order=0)
        self.assertEqual(onboarding.metric, '40; 35%')
        self.assertIn('onboarding', onboarding.tags)
        api = acme.accomplishments.get(order=1)
        self.assertEqual(api.tools, 'Salesforce')
        kinds = sorted(FactItem.objects.filter(owner=self.user).values_list('kind', flat=True))
        self.assertEqual(kinds, ['education', 'header', 'project', 'skills'])
        project = FactItem.objects.get(owner=self.user, kind='project')
        self.assertEqual(project.heading, 'Ledgerline - ledgerline.io')
        self.assertEqual(project.text.count('\n'), 0)  # wrapped paragraph joined
        imp.refresh_from_db()
        self.assertEqual(imp.status, 'applied')
        with self.assertRaises(ValidationError):
            apply_import(imp)
        self.master.refresh_from_db()
        self.assertEqual(self.master.content, MASTER)

    def test_second_import_merges_variants_and_new_accomplishments(self):
        apply_import(start_import(self.user, self.master))
        csm = MasterResume.objects.create(owner=self.user, name='CSM', target_role='csm', content=CSM_MASTER)
        imp = start_import(self.user, csm)
        self.assertEqual(imp.mode, 'merge')
        counts = apply_import(imp)
        self.assertEqual(counts['jobs'], 0)
        self.assertEqual(counts['variants'], 1)
        self.assertEqual(counts['accomplishments'], 1)
        self.assertEqual(counts['duplicates'], 1)
        self.assertEqual(counts['skipped_sections'], ['Skills'])
        variant = AccomplishmentVariant.objects.get(family='csm')
        self.assertEqual(variant.provenance, 'imported')
        self.assertIn('Guided 40 enterprise clients', variant.text)
        self.assertEqual(variant.accomplishment.fact,
                         'Led onboarding for 40 enterprise clients, cutting time to go-live by 35%')
        self.assertTrue(Accomplishment.objects.filter(fact__startswith='Ran quarterly business reviews').exists())


class ViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('views')
        self.client.force_login(self.user)
        self.master = MasterResume.objects.create(owner=self.user, name='Impl', content=MASTER)

    def _settings_post(self, **data):
        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            return self.client.post(reverse('settings'), data)

    def test_generation_method_defaults_to_current_and_is_editable(self):
        self.assertEqual(get_generation_method(self.user), 'current')
        self.assertEqual(self._settings_post(generation_method='new').status_code, 302)
        self.assertEqual(get_generation_method(self.user), 'new')
        self._settings_post(generation_method='current')
        self.assertEqual(AppSettings.get('generation_method', user=self.user), 'current')

    def test_unknown_method_value_falls_back_to_current(self):
        AppSettings.set('generation_method', 'old', user=self.user)
        self.assertEqual(get_generation_method(self.user), 'current')

    def test_tailored_resume_records_current_by_default(self):
        field = TailoredResume._meta.get_field('generation_method')
        self.assertEqual(field.default, 'current')

    def test_sidebar_link_only_with_new_method(self):
        with patch('resume.views.OpenRouterService.get_models', return_value=[]), \
             patch('resume.views.OpenRouterService.get_account_credits', return_value={}):
            self.assertNotContains(self.client.get(reverse('master_resume_list')), 'Fact Base')
            set_generation_method(self.user, 'new')
            self.assertContains(self.client.get(reverse('master_resume_list')), 'Fact Base')

    def test_import_flow_through_views(self):
        response = self.client.post(reverse('factbase:import_start'), {'master_resume': self.master.pk})
        imp = FactBaseImport.objects.get(owner=self.user)
        self.assertRedirects(response, reverse('factbase:import_review', args=[imp.pk]))
        page = self.client.get(reverse('factbase:import_review', args=[imp.pk]))
        self.assertContains(page, 'Acme Corp | Senior Implementation Specialist')
        edited = imp.proposal.replace('- Resolved 1,200+ support tickets with a 98% CSAT score\n', '')
        self.client.post(reverse('factbase:import_review', args=[imp.pk]),
                         {'proposal': edited, 'family': 'csm', 'action': 'apply'})
        self.assertEqual(Accomplishment.objects.filter(owner=self.user).count(), 2)
        self.assertContains(self.client.get(reverse('factbase:home')), 'A')

    def test_other_users_cannot_see_imports_or_accomplishments(self):
        imp = start_import(self.user, self.master)
        apply_import(imp)
        acc = Accomplishment.objects.filter(owner=self.user).first()
        other = User.objects.create_user('nosy')
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse('factbase:import_review', args=[imp.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('factbase:accomplishment_edit', args=[acc.pk])).status_code, 404)

    def test_hand_written_variant_is_checked(self):
        apply_import(start_import(self.user, self.master))
        acc = Accomplishment.objects.get(owner=self.user, order=0, job__company='Acme Corp')
        url = reverse('factbase:accomplishment_edit', args=[acc.pk])
        bad = self.client.post(url, {'action': 'variant', 'family': 'csm', 'text': 'Onboarded many clients'})
        self.assertContains(bad, 'Missing the metric')
        self.assertFalse(acc.variants.exists())
        self.client.post(url, {'action': 'variant', 'family': 'csm',
                               'text': 'Brought 40 enterprise clients live 35% faster'})
        self.assertEqual(acc.variants.get().provenance, 'hand_written')
