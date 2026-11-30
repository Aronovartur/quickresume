"""Tests for the price-tier tabs on the Settings page's Available Models list."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from resume.services.openrouter import (
    PRICE_TIERS, OpenRouterService, blended_price_per_1m, group_models_by_price_tier, price_tier,
)


def per_token(dollars_per_million):
    return dollars_per_million / 1_000_000


def model(model_id, in_per_m, out_per_m, name=None):
    return {
        'id': model_id, 'name': name or model_id, 'context_length': 128000, 'description': '',
        'pricing': {'prompt': per_token(in_per_m), 'completion': per_token(out_per_m)},
    }


# Dollars per million tokens (input, output) for a spread of real-world price points.
EXAMPLES = {
    'expensive': [('opus-like', 15, 75), ('o1-like', 15, 60), ('exactly-ten-blended', 10, 10)],
    'moderate': [('sonnet-like', 3, 15), ('haiku-like', 1, 5), ('gpt4o-like', 2.5, 10), ('exactly-two', 2, 2)],
    'cheap': [('mid', 0.5, 0.5), ('flash-like', 0.3, 2.5), ('just-under-two', 1.9, 1.9)],
    'very_cheap': [('8b-instruct', 0.05, 0.05), ('mini-like', 0.15, 0.6), ('flash-lite-like', 0.1, 0.4),
                   ('free', 0, 0), ('just-under-half', 0.49, 0.49)],
}


class PriceTierTests(SimpleTestCase):
    def test_blend_weights_input_three_to_one(self):
        self.assertAlmostEqual(blended_price_per_1m(per_token(4), per_token(8)), 5.0)

    def test_each_example_lands_in_its_tier(self):
        for expected, rows in EXAMPLES.items():
            for name, price_in, price_out in rows:
                with self.subTest(model=name):
                    self.assertEqual(price_tier(per_token(price_in), per_token(price_out)), expected)

    def test_expensive_output_pulls_a_cheap_input_up(self):
        # $1 in / $5 out is not "cheap": the blend is $2.
        self.assertEqual(price_tier(per_token(1), per_token(5)), 'moderate')

    def test_free_is_in_the_cheapest_tier(self):
        self.assertEqual(price_tier(0, 0), 'very_cheap')

    def test_tabs_are_defined_dearest_first(self):
        self.assertEqual([key for key, *_ in PRICE_TIERS], ['expensive', 'moderate', 'cheap', 'very_cheap'])


class RankingAddsTierTests(SimpleTestCase):
    def test_ranked_models_carry_their_tier_and_blended_price(self):
        service = OpenRouterService.__new__(OpenRouterService)
        ranked = service.rank_models_for_resume([model('a/pricey', 15, 75), model('a/free', 0, 0)])
        by_id = {m['id']: m for m in ranked}
        self.assertEqual(by_id['a/pricey']['price_tier'], 'expensive')
        self.assertEqual(by_id['a/pricey']['blended_cost_per_1m'], 30.0)
        self.assertEqual(by_id['a/free']['price_tier'], 'very_cheap')
        self.assertEqual(by_id['a/free']['cost_tier'], 'Free')  # the older label is untouched


class GroupingTests(SimpleTestCase):
    def ranked(self):
        service = OpenRouterService.__new__(OpenRouterService)
        return service.rank_models_for_resume([
            model('anthropic/claude-opus', 15, 75), model('anthropic/claude-sonnet', 3, 15),
            model('google/flash', 0.3, 2.5), model('meta/llama-8b', 0.05, 0.05), model('ollama/local', 0, 0),
        ])

    def test_tabs_come_in_the_requested_order_with_labels(self):
        tabs = group_models_by_price_tier(self.ranked())
        self.assertEqual([t['label'] for t in tabs], ['Expensive', 'Moderate', 'Cheap', 'Very cheap'])

    def test_models_go_to_their_own_tab(self):
        tabs = {t['key']: [m['id'] for m in t['models']] for t in group_models_by_price_tier(self.ranked())}
        self.assertEqual(tabs['expensive'], ['anthropic/claude-opus'])
        self.assertEqual(tabs['moderate'], ['anthropic/claude-sonnet'])
        self.assertEqual(tabs['cheap'], ['google/flash'])
        self.assertCountEqual(tabs['very_cheap'], ['meta/llama-8b', 'ollama/local'])

    def test_ranking_order_is_kept_inside_a_tab(self):
        ranked = self.ranked()
        very_cheap = [m for m in group_models_by_price_tier(ranked)[3]['models']]
        order = [m['id'] for m in ranked if m['price_tier'] == 'very_cheap']
        self.assertEqual([m['id'] for m in very_cheap], order)

    def test_empty_tiers_are_still_present(self):
        tabs = group_models_by_price_tier([])
        self.assertEqual(len(tabs), 4)
        self.assertTrue(all(t['models'] == [] for t in tabs))

    def test_ranges_describe_each_tab(self):
        ranges = {t['key']: t['range'] for t in group_models_by_price_tier([])}
        self.assertEqual(ranges['expensive'], '$10 or more per 1M tokens')
        self.assertEqual(ranges['moderate'], '$2 to $10 per 1M tokens')
        self.assertEqual(ranges['cheap'], '$0.5 to $2 per 1M tokens')
        self.assertEqual(ranges['very_cheap'], 'under $0.5 per 1M tokens, including free')


class SettingsPageTabsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('tabs-owner')
        self.client.force_login(self.user)

    def get(self, models):
        with patch.object(OpenRouterService, 'get_models', return_value=models):
            return self.client.get(reverse('settings'))

    def test_four_tabs_in_order_with_counts_and_models_in_the_right_panel(self):
        response = self.get([
            model('anthropic/claude-opus', 15, 75, name='Opus Big'), model('meta/llama-8b', 0.05, 0.05, name='Llama Small'),
            model('ollama/local', 0, 0, name='Local One'),
        ])
        html = response.content.decode()
        order = [html.index(f'id="model-tab-{key}"') for key in ('expensive', 'moderate', 'cheap', 'very_cheap')]
        self.assertEqual(order, sorted(order))
        self.assertEqual([t['label'] for t in response.context['model_tabs']],
                         ['Expensive', 'Moderate', 'Cheap', 'Very cheap'])

        def panel(key):
            start = html.index(f'id="model-panel-{key}"')
            end = html.find('class="model-panel"', start + 10)
            return html[start:end if end != -1 else len(html)]

        self.assertIn('Opus Big', panel('expensive'))
        self.assertNotIn('Opus Big', panel('very_cheap'))
        self.assertIn('Llama Small', panel('very_cheap'))
        self.assertIn('Local One', panel('very_cheap'))
        self.assertIn('No models in this price range.', panel('moderate'))

    def test_the_tab_markup_is_accessible(self):
        html = self.get([model('a/b', 1, 1)]).content.decode()
        self.assertIn('role="tablist"', html)
        self.assertEqual(html.count('role="tab"'), 4)
        self.assertEqual(html.count('role="tabpanel"'), 4)
        self.assertIn('aria-controls="model-panel-cheap"', html)

    def test_total_count_is_still_shown(self):
        response = self.get([model('a/one', 1, 1), model('a/two', 20, 20)])
        self.assertContains(response, '2 models')

    def test_no_models_shows_the_old_empty_state_and_no_tabs(self):
        with patch.object(OpenRouterService, 'get_models', side_effect=RuntimeError('no provider')):
            response = self.client.get(reverse('settings'))
        self.assertNotContains(response, 'role="tablist"')
        self.assertContains(response, 'No models loaded.')


class VariablePricedModelTests(TestCase):
    """OpenRouter lists routers such as openrouter/auto with a price of -1: the cost depends on
    which model it picks. One such entry must never empty the whole list."""

    def setUp(self):
        self.user = get_user_model().objects.create_user('variable-owner')
        self.client.force_login(self.user)
        self.models = [
            model('anthropic/claude-sonnet', 3, 15, name='Sonnet Normal'),
            {'id': 'openrouter/auto', 'name': 'Auto Router', 'context_length': 2000000, 'description': '',
             'pricing': {'prompt': -1.0, 'completion': -1.0}},
        ]

    def test_ranking_does_not_raise_and_flags_the_model(self):
        service = OpenRouterService.__new__(OpenRouterService)
        by_id = {m['id']: m for m in service.rank_models_for_resume(self.models)}
        self.assertTrue(by_id['openrouter/auto']['variable_price'])
        self.assertFalse(by_id['anthropic/claude-sonnet']['variable_price'])
        self.assertEqual(by_id['openrouter/auto']['price_tier'], 'expensive')

    def test_a_variable_price_is_never_filed_as_cheap_and_never_shown_as_dollars(self):
        self.assertEqual(price_tier(-1.0, -1.0), 'expensive')
        self.assertEqual(price_tier(per_token(0.05), -1.0), 'expensive')  # either side being -1 is enough

    def test_one_variable_priced_model_does_not_empty_the_settings_list(self):
        with patch.object(OpenRouterService, 'get_models', return_value=self.models):
            response = self.client.get(reverse('settings'))
        self.assertContains(response, '2 models')
        self.assertContains(response, 'Sonnet Normal')
        self.assertContains(response, 'Auto Router')
        self.assertNotContains(response, 'No models loaded')
        self.assertContains(response, 'Varies')
        self.assertNotContains(response, '-1000000')

    def test_a_ranking_failure_is_reported_even_when_the_exception_has_no_message(self):
        with patch.object(OpenRouterService, 'get_models', return_value=self.models), \
                patch.object(OpenRouterService, 'rank_models_for_resume', side_effect=StopIteration()):
            response = self.client.get(reverse('settings'))
        self.assertContains(response, 'StopIteration')
