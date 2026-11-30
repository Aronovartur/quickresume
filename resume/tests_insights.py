"""Tests for the application funnel insights (spec feature 3).

These are pure functions of plain data, so every case here is dict literals —
no fixtures, no database.
"""
import datetime

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from resume.models import Application, JobDescription
from resume.services.insights import (
    FORWARD, compute_delta, compute_insights, compute_timeline, sparkline_points,
)


def rows(**counts):
    return [{'stage': stage, 'count': count} for stage, count in counts.items()]


class ComputeInsightsTests(TestCase):
    def test_empty_input_reports_zeros_and_never_divides_by_zero(self):
        result = compute_insights([])

        self.assertEqual(result['total'], 0)
        self.assertEqual(result['rejected'], 0)
        self.assertEqual(result['ghosted'], 0)
        self.assertEqual([row['reached'] for row in result['funnel']], [0] * len(FORWARD))
        self.assertEqual([row['pct'] for row in result['funnel']], [0] * len(FORWARD))
        # prev == 0 must render an em dash, not raise.
        self.assertEqual([row['conv'] for row in result['funnel']], ['—'] * len(FORWARD))

    def test_every_application_at_saved(self):
        result = compute_insights(rows(saved=6))

        funnel = {row['stage']: row for row in result['funnel']}
        self.assertEqual(funnel['saved']['reached'], 6)
        self.assertEqual(funnel['saved']['pct'], 100)
        self.assertEqual(funnel['saved']['conv'], '100%')
        self.assertEqual(funnel['resume_ready']['reached'], 0)
        self.assertEqual(funnel['resume_ready']['conv'], '0%')
        # 'applied' now follows 'resume_ready', which nothing reached — no
        # baseline, so an em dash rather than a fabricated 0%.
        self.assertEqual(funnel['applied']['reached'], 0)
        self.assertEqual(funnel['applied']['conv'], '—')

        tiles = {tile['label']: tile['value'] for tile in result['tiles']}
        self.assertEqual(tiles['Total applications'], 6)
        self.assertEqual(tiles['Applied'], 0)
        # No applications past 'saved' means there is no denominator for a
        # response rate — it must read 0%, not crash.
        self.assertEqual(tiles['Response rate'], '0%')

    def test_a_single_offer_reaches_every_earlier_stage(self):
        result = compute_insights(rows(offer=1))

        self.assertEqual([row['reached'] for row in result['funnel']], [1] * len(FORWARD))
        self.assertEqual([row['conv'] for row in result['funnel']], ['100%'] * len(FORWARD))

        tiles = {tile['label']: tile['value'] for tile in result['tiles']}
        self.assertEqual(tiles['Offers'], 1)
        self.assertEqual(tiles['Interviews'], 1)
        self.assertEqual(tiles['Response rate'], '100%')

    def test_resume_ready_sits_between_saved_and_applied(self):
        # main added this stage; the tiles address stages by name precisely so
        # that inserting one cannot silently shift what they measure.
        result = compute_insights(rows(saved=1, resume_ready=2, applied=3, phone_screen=4))

        funnel = {row['stage']: row for row in result['funnel']}
        self.assertEqual(funnel['saved']['reached'], 10)
        self.assertEqual(funnel['resume_ready']['reached'], 9)
        self.assertEqual(funnel['applied']['reached'], 7)
        self.assertEqual(funnel['phone_screen']['reached'], 4)

        tiles = {tile['label']: tile['value'] for tile in result['tiles']}
        # "Applied" means at or past 'applied' — not at or past 'resume_ready'.
        self.assertEqual(tiles['Applied'], 7)
        # Response rate is reached(phone_screen) / applied, by name.
        self.assertEqual(tiles['Response rate'], f'{round(4 / 7 * 100)}%')

    def test_empty_middle_stage_still_counts_toward_reached(self):
        # An app sitting at Interview must count toward Phone Screen's `reached`
        # even though nothing is currently at Phone Screen.
        result = compute_insights(rows(saved=2, applied=3, interview=1))

        funnel = {row['stage']: row for row in result['funnel']}
        self.assertEqual(funnel['phone_screen']['count'], 0)
        self.assertEqual(funnel['phone_screen']['reached'], 1)
        self.assertEqual(funnel['applied']['reached'], 4)
        self.assertEqual(funnel['saved']['reached'], 6)

    def test_terminal_stages_are_excluded_from_the_funnel_but_reported(self):
        result = compute_insights(rows(applied=2, rejected=5, ghosted=1))

        self.assertEqual(result['total'], 8)
        self.assertEqual(result['rejected'], 5)
        self.assertEqual(result['ghosted'], 1)
        # Rejected/ghosted never appear as funnel rows.
        self.assertEqual([row['stage'] for row in result['funnel']], FORWARD)
        # ...but they do inflate the denominator for `pct`, which is share of
        # everything in this view.
        funnel = {row['stage']: row for row in result['funnel']}
        self.assertEqual(funnel['applied']['reached'], 2)
        self.assertEqual(funnel['applied']['pct'], 25)

        offers_tile = next(t for t in result['tiles'] if t['label'] == 'Offers')
        self.assertEqual(offers_tile['sub'], '5 rejected')

    def test_offers_tile_reads_so_far_when_nothing_was_rejected(self):
        result = compute_insights(rows(offer=1))
        offers_tile = next(t for t in result['tiles'] if t['label'] == 'Offers')
        self.assertEqual(offers_tile['sub'], 'so far')

    def test_unknown_stage_counts_toward_total_but_not_the_funnel(self):
        result = compute_insights(rows(saved=1, ghosted=2))
        self.assertEqual(result['total'], 3)
        funnel = {row['stage']: row for row in result['funnel']}
        self.assertEqual(funnel['saved']['reached'], 1)


class ComputeTimelineTests(TestCase):
    # A Wednesday, so the Sunday-start bucketing has something to do.
    TODAY = datetime.date(2026, 8, 26)

    def test_buckets_into_sunday_started_weeks_oldest_first(self):
        result = compute_timeline([], weeks=8, today=self.TODAY)

        self.assertEqual(len(result['counts']), 8)
        self.assertEqual(result['counts'], [0] * 8)
        self.assertEqual(result['starts'][-1], datetime.date(2026, 8, 23))   # Sunday
        self.assertEqual(result['starts'][0], datetime.date(2026, 7, 5))
        self.assertTrue(all(start.weekday() == 6 for start in result['starts']))

    def test_counts_land_in_the_right_week(self):
        dates = [
            datetime.date(2026, 8, 26),   # this week
            datetime.date(2026, 8, 23),   # this week, on the boundary Sunday
            datetime.date(2026, 8, 22),   # previous week (Saturday)
            datetime.date(2026, 7, 5),    # oldest week in range
        ]
        result = compute_timeline(dates, weeks=8, today=self.TODAY)

        self.assertEqual(result['counts'], [1, 0, 0, 0, 0, 0, 1, 2])

    def test_dates_outside_the_window_and_nones_are_dropped(self):
        dates = [
            datetime.date(2026, 7, 4),    # one day before the window opens
            datetime.date(2027, 1, 1),    # in the future
            None,
        ]
        result = compute_timeline(dates, weeks=8, today=self.TODAY)
        self.assertEqual(result['counts'], [0] * 8)

    def test_mixed_aware_and_naive_datetimes_do_not_raise(self):
        dates = [
            datetime.datetime(2026, 8, 25, 12, 0, tzinfo=datetime.timezone.utc),
            datetime.datetime(2026, 8, 25, 12, 0),
            datetime.date(2026, 8, 25),
        ]
        result = compute_timeline(dates, weeks=8, today=self.TODAY)
        self.assertEqual(sum(result['counts']), 3)


class ComputeDeltaTests(TestCase):
    def test_percent_change_against_the_previous_window(self):
        self.assertEqual(compute_delta([1, 1, 1, 1, 2, 2, 2, 2], 4), 100)
        self.assertEqual(compute_delta([4, 4, 4, 4, 2, 2, 2, 2], 4), -50)

    def test_no_baseline_returns_none_rather_than_infinite_growth(self):
        self.assertIsNone(compute_delta([0, 0, 0, 0, 3, 3, 3, 3], 4))
        self.assertIsNone(compute_delta([], 4))


class SparklinePointsTests(TestCase):
    def test_returns_none_for_degenerate_input(self):
        self.assertIsNone(sparkline_points([], 100, 20))
        self.assertIsNone(sparkline_points([5], 100, 20))
        self.assertIsNone(sparkline_points([0, 0, 0], 100, 20))

    def test_scales_to_the_box_with_the_peak_on_the_top_edge(self):
        points = sparkline_points([0, 1, 2], 100, 20)
        self.assertEqual(points, '0.0,20.0 50.0,10.0 100.0,0.0')


class ApplicationBoardInsightsPanelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('insights', password='pw')
        self.client.force_login(self.user)
        jd = JobDescription.objects.create(owner=self.user, title='Backend Engineer', content='x')
        Application.objects.create(owner=self.user, job_description=jd, stage='interview')

    def test_panel_renders_with_tiles_and_funnel(self):
        response = self.client.get(reverse('application_board'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Pipeline insights')
        self.assertContains(response, 'Total applications')
        self.assertContains(response, 'Live funnel')
        self.assertEqual(response.context['insights']['total'], 1)

    def test_panel_handles_a_user_with_no_applications(self):
        User.objects.create_user('empty', password='pw')
        self.client.force_login(User.objects.get(username='empty'))

        response = self.client.get(reverse('application_board'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'insights appear once you save your first one')
