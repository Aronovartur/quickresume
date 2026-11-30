"""Slice 3: drafting, approval, assembly, verification and the end-to-end new-method run."""
import json
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from factbase.models import Accomplishment, AccomplishmentVariant, FactJob, FactGenerationRun, FactItem, VariantDraft
from factbase.services.assemble import assemble, fact_base_text
from factbase.services.importer import apply_import, start_import
from factbase.services.method import set_generation_method
from factbase.services.pipeline import create_run, decide_drafts, load_jobs, run_stage
from factbase.tests_import import MASTER
from factbase.tests_scoring import IMPL_JD
from resume.models import AppSettings, JobDescription, MasterResume, TailoredResume
from surveillance.models import CronJobRun


class FakeService:
    """Answers drafting and adjustment calls; anything else is not expected."""

    def __init__(self, drafts=None):
        self.drafts = drafts or {}
        self.calls = []

    def call_messages(self, messages, model_id, **kwargs):
        name = kwargs['response_format']['json_schema']['name']
        payload = json.loads(messages[1]['content'])
        self.calls.append((name, model_id, payload))
        if name == 'variant_drafts':
            rows = [{'id': item['id'], 'text': self.drafts.get(item['fact'], '')} for item in payload['items']]
            content = json.dumps({'drafts': rows})
        else:
            content = json.dumps({'adjustments': [{'id': i['id'], 'delta': 1, 'reason': 'clearly relevant'}
                                                  for i in payload['items']]})
        return {'content': content, 'prompt_tokens': 100, 'completion_tokens': 20, 'cost_usd': 0.001}

    def qa_check_resume(self, *args, **kwargs):
        raise RuntimeError('QA is not under test here')


ONBOARDING = 'Led onboarding for 40 enterprise clients, cutting time to go-live by 35%'
API = 'Built REST API integrations with Salesforce for 12 customers'


class PipelineTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user('pipeline')
        self.master = MasterResume.objects.create(owner=self.user, name='Impl', content=MASTER)
        apply_import(start_import(self.user, self.master))
        self.jd = JobDescription.objects.create(owner=self.user, title='Implementation Specialist', content=IMPL_JD)
        self.service = FakeService({
            ONBOARDING: 'Took 40 enterprise clients from kickoff to go-live 35% faster',
            API: 'Delivered Salesforce REST API integrations for customers',  # drops the 12: must be flagged
        })

    def _run_to_approval(self):
        run = create_run(self.user, self.jd, 'test/model')
        run = run_stage(run.pk, service=self.service)
        run.refresh_from_db()
        return run

    def test_end_to_end(self):
        run = self._run_to_approval()
        self.assertEqual(run.status, 'needs_approval')
        self.assertEqual(run.analysis['top_family'], 'implementation')
        drafts = {d.accomplishment.fact: d for d in run.drafts.select_related('accomplishment')}
        self.assertIn(ONBOARDING, drafts)
        self.assertIn(API, drafts)
        self.assertEqual(drafts[ONBOARDING].problems, [])
        self.assertTrue(any('12' in p for p in drafts[API].problems))
        name, model, payload = self.service.calls[0]
        self.assertEqual((name, model), ('variant_drafts', 'test/model'))
        self.assertNotIn('Implementation Specialist\n\nAbout the role', json.dumps(payload))  # no posting text

        decisions = {d.pk: ('approve' if fact == ONBOARDING else 'reject', d.text) for fact, d in drafts.items()}
        self.assertEqual(decide_drafts(run, decisions), [])
        run.refresh_from_db()
        self.assertEqual(run.status, 'assembling')
        variant = AccomplishmentVariant.objects.get(accomplishment__fact=ONBOARDING, family='implementation')
        self.assertEqual((variant.provenance, variant.source_application_id), ('drafted', run.application_id))
        self.assertFalse(AccomplishmentVariant.objects.filter(accomplishment__fact=API).exists())

        run = run_stage(run.pk, service=self.service)
        run.refresh_from_db()
        self.assertEqual(run.status, 'done', run.error)
        tailored = run.tailored_resume
        self.assertEqual(tailored.generation_method, 'new')
        self.assertEqual(tailored.master_resume, self.master)
        content = tailored.content
        self.assertIn('- Took 40 enterprise clients from kickoff to go-live 35% faster', content)
        self.assertIn(f'- {API}', content)  # rejected draft -> default phrasing
        self.assertIn('%% Python, Salesforce, Jira', content)
        self.assertIn('@@ Toronto, ON | Jan 2019 - Mar 2022', content)
        self.assertIn('Ledgerline', content)
        self.assertIn('University of Toronto, B.Sc. Statistics', content)
        self.assertTrue(content.startswith('Jane Doe'))
        run.application.refresh_from_db()
        self.assertEqual(run.application.stage, 'resume_ready')
        self.assertEqual(tailored.revisions.count(), 1)
        self.assertEqual(tailored.generation_inputs['method'], 'new')
        self.assertIn('[New method]', tailored.notes)
        self.assertNotIn('[Fidelity check]', tailored.notes)  # dates and tools trace to the fact base
        self.assertGreater(tailored.cost_usd, 0)

    def test_job_without_a_family_needs_no_drafts(self):
        jd = JobDescription.objects.create(owner=self.user, title='Barista', content='Make coffee.')
        run = run_stage(create_run(self.user, jd, 'test/model').pk, service=self.service)
        run.refresh_from_db()
        self.assertEqual(run.status, 'done', run.error)
        self.assertEqual(self.service.calls, [])
        self.assertIn(ONBOARDING, run.tailored_resume.content)
        self.assertNotIn('Fidelity check', run.tailored_resume.notes)

    def test_approving_an_edit_that_breaks_the_facts_is_refused(self):
        run = self._run_to_approval()
        draft = run.drafts.get(accomplishment__fact=ONBOARDING)
        errors = decide_drafts(run, {draft.pk: ('approve', 'Onboarded lots of enterprise clients')})
        self.assertTrue(errors)
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'pending')
        run.refresh_from_db()
        self.assertEqual(run.status, 'needs_approval')
        with self.assertRaises(ValidationError):
            run.status = 'done'
            run.save()
            decide_drafts(run, {})

    def test_utility_model_adjusts_only_ambiguous_scores(self):
        AppSettings.set('utility_model', 'test/utility', user=self.user)
        job = FactJob.objects.get(owner=self.user, company='Acme Corp')
        Accomplishment.objects.create(owner=self.user, job=job, fact='Handled configuration requests',
                                      tags=['configuration'], order=9)
        run = self._run_to_approval()
        names = [c[0] for c in self.service.calls]
        self.assertEqual(names[0], 'score_adjustments')
        self.assertEqual(self.service.calls[0][1], 'test/utility')
        adjusted = [s for s in run.selection['scores'].values() if s['source'] == 'model']
        self.assertTrue(all(s['ambiguous'] for s in adjusted))

    def test_create_run_guards(self):
        with self.assertRaises(ValidationError):
            create_run(self.user, self.jd, 'anthropic/claude:batch')
        create_run(self.user, self.jd, 'test/model')
        with self.assertRaises(ValidationError):
            create_run(self.user, self.jd, 'test/model')  # one active run per job
        empty = User.objects.create_user('empty')
        jd = JobDescription.objects.create(owner=empty, title='x', content='y')
        with self.assertRaises(ValidationError):
            create_run(empty, jd, 'test/model')

    def test_assembly_keeps_every_role_and_caps_projects(self):
        for i in range(6):
            FactItem.objects.create(owner=self.user, kind='project', section_title='Projects',
                                    heading=f'Extra {i}', text='A side project.', order=50 + i)
        jobs = load_jobs(self.user)
        items = list(FactItem.objects.filter(owner=self.user))
        text = assemble(jobs, items, {job.pk: [job.accomplishments.all()[0].fact] for job in jobs})
        self.assertEqual(text.count('### Extra'), 3)  # 4 projects in total
        self.assertIn('### Initech | Support Specialist', text)
        self.assertIn('Extra 5', fact_base_text(jobs, items))

    def test_worker_marks_failures(self):
        run = create_run(self.user, self.jd, 'test/model')
        worker = CronJobRun.objects.create(command_name='run_factbase_generation', triggered_by=self.user)
        FactGenerationRun.objects.filter(pk=run.pk).update(worker=worker)
        with patch('factbase.management.commands.run_factbase_generation.run_stage',
                   side_effect=RuntimeError('provider down')):
            with self.assertRaises(Exception):
                call_command('run_factbase_generation', job_run_id=worker.pk)
        run.refresh_from_db()
        self.assertEqual((run.status, run.error), ('failed', 'provider down'))


class GenerateViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('genviews')
        self.client.force_login(self.user)
        master = MasterResume.objects.create(owner=self.user, name='Impl', content=MASTER)
        apply_import(start_import(self.user, master))
        self.jd = JobDescription.objects.create(owner=self.user, title='Implementation Specialist', content=IMPL_JD)
        self.patches = [patch('resume.views.OpenRouterService.get_models', return_value=[]),
                        patch('resume.views.select_master_resume', return_value=(None, ''))]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_current_method_keeps_the_existing_generate_page(self):
        response = self.client.get(reverse('generate_resume'), {'jd': self.jd.pk})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'resume/generate_resume.html')

    def test_new_method_redirects_and_switching_back_restores_it(self):
        set_generation_method(self.user, 'new')
        response = self.client.get(reverse('generate_resume'), {'jd': self.jd.pk})
        self.assertRedirects(response, reverse('factbase:generate') + f'?jd={self.jd.pk}')
        once = self.client.get(reverse('generate_resume'), {'method': 'current'})
        self.assertTemplateUsed(once, 'resume/generate_resume.html')
        set_generation_method(self.user, 'current')
        self.assertEqual(self.client.get(reverse('generate_resume')).status_code, 200)

    def test_generate_and_approve_through_views(self):
        with patch('factbase.views.launch_run') as launch:
            response = self.client.post(reverse('factbase:generate'),
                                        {'job_description': self.jd.pk, 'model_id': 'test/model'})
        run = FactGenerationRun.objects.get(owner=self.user)
        self.assertRedirects(response, reverse('factbase:run_detail', args=[run.pk]))
        launch.assert_called_once()
        run_stage(run.pk, service=FakeService({ONBOARDING: 'Took 40 enterprise clients live 35% faster'}))
        page = self.client.get(reverse('factbase:run_detail', args=[run.pk]))
        self.assertContains(page, 'Approve new phrasings')
        draft = VariantDraft.objects.get(run=run, accomplishment__fact=ONBOARDING)
        data = {f'action_{d.pk}': 'reject' for d in run.drafts.all()}
        data.update({f'action_{draft.pk}': 'approve', f'text_{draft.pk}': draft.text})
        with patch('factbase.views.launch_run') as launch:
            self.client.post(reverse('factbase:run_decide', args=[run.pk]), data)
        launch.assert_called_once()
        run.refresh_from_db()
        self.assertEqual(run.status, 'assembling')

    def test_runs_are_private(self):
        run = create_run(self.user, self.jd, 'test/model')
        self.client.force_login(User.objects.create_user('nosy2'))
        self.assertEqual(self.client.get(reverse('factbase:run_detail', args=[run.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse('factbase:run_decide', args=[run.pk])).status_code, 404)


class CurrentMethodUnaffectedTests(TestCase):
    def test_current_pipeline_still_records_current(self):
        user = User.objects.create_user('current')
        self.assertEqual(TailoredResume._meta.get_field('generation_method').default, 'current')
        from resume.services import generation
        self.assertFalse(hasattr(generation, 'factbase'))
