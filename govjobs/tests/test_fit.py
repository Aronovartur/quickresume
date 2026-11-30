"""Tests for the cheap fit score on government postings (keyword coverage + optional embeddings)."""
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from govjobs.models import GovJobPosting, PostingEmbedding, PostingMatch
from govjobs.services import fit
from resume.models import MasterResume
from surveillance.services.semantic_ranking import EmbeddingError

User = get_user_model()
GC = GovJobPosting.SOURCE_GC_JOBS

DATA_JD = (
    'Essential qualifications: experience with Python, SQL and Tableau dashboards. '
    'You must have experience with data analysis, data modelling and reporting. '
    'Experience with Kubernetes and Terraform is an asset.'
)
UNRELATED_JD = (
    'Essential qualifications: a valid commercial driver licence, forklift certification and '
    'experience operating loading dock equipment and warehouse inventory handling.'
)
RESUME = 'Data analyst. Built Tableau dashboards in Python and SQL for reporting and data analysis.'


def make(external_id, title='Analyst', description=DATA_JD, **extra):
    return GovJobPosting.objects.create(
        source=GC, external_id=external_id, title=title, department_or_ministry='Dept',
        source_url='https://example.gc.ca/', description=description, **extra)


class FitTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('fit-owner')
        self.master = MasterResume.objects.create(owner=self.user, name='Main', content=RESUME, is_default=True)


class PostingTextTests(FitTestCase):
    def test_regular_posting_uses_its_description(self):
        self.assertIn(DATA_JD, fit.posting_text(make('1')))

    def test_external_posting_without_fetched_text_has_nothing_to_score(self):
        posting = make('2', description='Hosted on the employer site.', external_url='https://x.example/job')
        self.assertEqual(fit.posting_text(posting), '')

    def test_external_posting_uses_the_fetched_text_not_the_hand_off_note(self):
        posting = make('3', description='Hosted on the employer site.', external_url='https://x.example/job',
                       external_description=DATA_JD)
        text = fit.posting_text(posting)
        self.assertIn('Tableau', text)
        self.assertNotIn('Hosted on', text)

    def test_empty_description_has_nothing_to_score(self):
        self.assertEqual(fit.posting_text(make('4', description='')), '')


class ScoreTests(FitTestCase):
    def test_scores_and_attaches_a_match(self):
        posting = make('1')
        self.assertEqual(fit.score_postings([posting], self.master), 0)
        self.assertGreater(posting.match.total_terms, 0)
        self.assertTrue(0 < posting.match.coverage <= 1)
        self.assertEqual(PostingMatch.objects.count(), 1)

    def test_relevant_posting_outscores_an_unrelated_one(self):
        relevant, unrelated = make('1'), make('2', description=UNRELATED_JD)
        fit.score_postings([relevant, unrelated], self.master)
        self.assertGreater(relevant.match.coverage, unrelated.match.coverage)

    def test_second_call_uses_the_cache(self):
        posting = make('1')
        fit.score_postings([posting], self.master)
        with mock.patch('resume.services.ats.jd.match.match_job_description') as match:
            fit.score_postings([posting], self.master)
        match.assert_not_called()

    def test_editing_the_resume_or_the_posting_rescoring(self):
        posting = make('1')
        fit.score_postings([posting], self.master)
        before = posting.match.coverage

        self.master.content = RESUME + ' Kubernetes and Terraform.'
        self.master.save()
        fit.score_postings([posting], self.master)
        self.assertGreater(posting.match.coverage, before)

        posting.description = UNRELATED_JD
        posting.save()
        fit.score_postings([posting], self.master)
        self.assertLess(posting.match.coverage, before)
        self.assertEqual(PostingMatch.objects.count(), 1)

    def test_budget_leaves_the_rest_for_the_next_load(self):
        postings = [make(str(i)) for i in range(3)]
        self.assertEqual(fit.score_postings(postings, self.master, budget=1), 2)
        self.assertEqual(sum(p.match is not None for p in postings), 1)

    def test_unscoreable_postings_get_no_match_and_are_not_counted_as_left(self):
        posting = make('1', description='Note.', external_url='https://x.example/job')
        self.assertEqual(fit.score_postings([posting], self.master, budget=0), 0)
        self.assertIsNone(posting.match)

    def test_rank_by_fit_puts_the_best_first_and_unscored_last(self):
        unrelated = make('1', description=UNRELATED_JD)
        pending = make('2', description='Note.', external_url='https://x.example/job')
        relevant = make('3')
        ordered, left = fit.rank_by_fit([unrelated, pending, relevant], self.master)
        self.assertEqual([p.external_id for p in ordered], ['3', '1', '2'])
        self.assertEqual(left, 0)


class SimilarityTests(FitTestCase):
    def embed(self, texts_to_vectors):
        def fake(user, texts):
            return [texts_to_vectors(t) for t in texts]
        return mock.patch('govjobs.services.fit.embed_texts', side_effect=fake)

    @staticmethod
    def vector(text):
        return [1.0, 0.0] if 'Tableau' in text else [0.0, 1.0]

    def test_embeds_only_what_is_stale_and_skips_postings_without_text(self):
        a, b = make('1'), make('2', description=UNRELATED_JD)
        make('3', description='Note.', external_url='https://x.example/job')
        with self.embed(self.vector):
            self.assertEqual(fit.embed_postings(self.user, GovJobPosting.objects.all()), 2)
            self.assertEqual(fit.embed_postings(self.user, GovJobPosting.objects.all()), 0)
        self.assertEqual(PostingEmbedding.objects.count(), 2)
        a.description = UNRELATED_JD
        a.save()
        with self.embed(self.vector):
            self.assertEqual(fit.embed_postings(self.user, GovJobPosting.objects.all()), 1)

    def test_ranks_by_cosine_and_sinks_unembedded(self):
        close, far, missing = make('1'), make('2', description=UNRELATED_JD), make('3', description=DATA_JD + ' More.')
        with self.embed(self.vector):
            fit.embed_postings(self.user, [close, far])
            ordered, unembedded = fit.rank_by_similarity(self.user, self.master, [far, missing, close])
        self.assertEqual([p.external_id for p in ordered], ['1', '2', '3'])
        self.assertAlmostEqual(ordered[0].similarity, 1.0)
        self.assertIsNone(ordered[2].similarity)
        self.assertEqual(unembedded, 1)


class ViewTests(FitTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.relevant = make('1', title='Data Analyst')
        self.unrelated = make('2', title='Dock Worker', description=UNRELATED_JD)
        self.pending = make('3', title='Hosted Elsewhere', description='Note.', external_url='https://x.example/job')

    def get(self, **params):
        return self.client.get(reverse('govjobs_posting_list'), params)

    def test_fit_column_shows_a_percentage(self):
        response = self.get()
        self.assertContains(response, '<th>Fit</th>', html=True)
        self.assertRegex(response.content.decode(), r'badge badge-\w+"\s+title="\d+ of \d+ key terms covered">\d+%')

    def test_no_master_resume_means_no_fit_column(self):
        self.master.delete()
        response = self.get()
        self.assertNotContains(response, '<th>Fit</th>', html=True)
        self.assertEqual(response.status_code, 200)

    def test_sort_by_fit_orders_best_first_and_keeps_the_sort_across_pages(self):
        response = self.get(sort='fit')
        titles = [p.title for p in response.context['postings']]
        self.assertEqual(titles, ['Data Analyst', 'Dock Worker', 'Hosted Elsewhere'])
        self.assertEqual(response.context['sort'], 'fit')

    def test_default_order_is_newest_first(self):
        titles = [p.title for p in self.get().context['postings']]
        self.assertEqual(titles, ['Hosted Elsewhere', 'Dock Worker', 'Data Analyst'])

    def test_pagination_links_keep_the_filters_and_sort(self):
        with mock.patch('govjobs.views.PAGE_SIZE', 1):
            response = self.get(sort='fit', state='open')
        self.assertContains(response, 'sort=fit&amp;state=open&page=2')

    def test_sort_by_meaning_reports_a_missing_ollama_instead_of_failing(self):
        with mock.patch('govjobs.views.fit.rank_by_similarity', side_effect=EmbeddingError('Set your Ollama server address')):
            response = self.get(sort='meaning')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Set your Ollama server address')
        self.assertEqual(response.context['sort'], '')

    def test_sort_by_meaning_shows_similarity(self):
        def rank(user, master, postings):
            for p in postings:
                p.similarity = 0.5
            return postings, 0
        with mock.patch('govjobs.views.fit.rank_by_similarity', side_effect=rank):
            response = self.get(sort='meaning')
        self.assertContains(response, '<th>Similarity</th>', html=True)
        self.assertContains(response, '0.50')

    def test_other_masters_can_be_chosen(self):
        other = MasterResume.objects.create(owner=self.user, name='Warehouse', content='forklift commercial driver licence')
        response = self.get(resume=other.pk, sort='fit')
        self.assertEqual(response.context['master'], other)
        self.assertEqual(response.context['postings'][0].title, 'Dock Worker')


class ScorePostingsCommandTests(FitTestCase):
    def call(self, *args):
        out = StringIO()
        call_command('score_postings', *args, stdout=out)
        return out.getvalue()

    def test_scores_open_postings_for_the_default_resume(self):
        make('1')
        make('2', is_active=False)
        output = self.call()
        self.assertIn('1 of 1 postings scored against "Main"', output)
        self.assertEqual(PostingMatch.objects.count(), 1)

    def test_accounts_without_a_master_are_skipped(self):
        User.objects.create_user('no-resume')
        make('1')
        self.assertEqual(self.call().count('scored against'), 1)

    def test_embed_failure_is_a_warning_not_a_crash(self):
        make('1')
        with mock.patch('govjobs.services.fit.embed_texts', side_effect=EmbeddingError('no ollama')):
            output = self.call('--embed')
        self.assertIn('not embedded: no ollama', output)
        self.assertEqual(PostingMatch.objects.count(), 1)
