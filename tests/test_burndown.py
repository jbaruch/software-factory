from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import burndown


START = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
RESET = START + timedelta(hours=48)


class ProjectTest(unittest.TestCase):
    def test_average_covers_the_whole_period_without_history(self):
        # 61 points used in the 120 hours since the weekly window started, one of them possibly rounding.
        item = burndown.project(39, RESET, 168, START)
        self.assertEqual((item["average_burn_pph"], item["burn_pph"]), (0.5, 0.5))
        self.assertEqual((item["hours_to_empty"], item["projected_remaining_at_reset_pct"]), (78, 15))
        self.assertFalse(item["exhausts_before_reset"])
        self.assertNotIn("recent_burn_pph", item)

    def test_faster_recent_burn_overrides_the_average_and_marks_exhaustion(self):
        item = burndown.project(40, RESET, 168, START, recent=2)
        self.assertEqual((item["recent_burn_pph"], item["burn_pph"], item["hours_to_empty"]), (2, 2, 20))
        self.assertTrue(item["exhausts_before_reset"])
        self.assertEqual(item["projected_remaining_at_reset_pct"], 0)

    def test_slower_recent_burn_never_lowers_the_projection(self):
        self.assertEqual(burndown.project(39, RESET, 168, START, recent=0.1)["burn_pph"], 0.5)

    def test_one_rounded_point_in_a_fresh_window_is_not_burn(self):
        # A weekly window half an hour old showing 1% used is not on pace to run out.
        item = burndown.project(99, START + timedelta(hours=167.5), 168, START)
        self.assertEqual((item["burn_pph"], item["exhausts_before_reset"]), (0, False))

    def test_a_window_that_just_started_counts_as_an_hour_old(self):
        item = burndown.project(97, START + timedelta(hours=4, minutes=55), 5, START)
        self.assertEqual(item["average_burn_pph"], 2)

    def test_an_unused_window_never_runs_out(self):
        item = burndown.project(100, RESET, 168, START)
        self.assertEqual((item["burn_pph"], item["hours_to_empty"], item["exhausts_before_reset"]), (0, None, False))


class SpareTest(unittest.TestCase):
    def test_quota_about_to_expire_is_spare_and_a_draining_window_is_short(self):
        self.assertEqual(burndown.spare_pph(10, 2, 1), 4)
        self.assertEqual(round(burndown.spare_pph(50, 120, 0.8), 2), -0.38)

    def test_committed_launches_spend_the_window_first(self):
        self.assertEqual(burndown.spare_pph(10, 2, 1, committed=4), 2)

    def test_a_reset_within_the_hour_counts_as_an_hour_away(self):
        self.assertEqual(burndown.spare_pph(10, 0.1, 0), 10)


class TrackTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "state" / "history.sqlite3"

    def track(self, hours, remaining, reset=RESET):
        return burndown.track(self.path, [("codex", "10080m", reset, remaining)], START + timedelta(hours=hours))

    def launch(self, hours, pool="codex"):
        burndown.note_launch(self.path, pool, START + timedelta(hours=hours))

    def test_rate_comes_from_the_oldest_reading_of_the_last_six_hours(self):
        self.assertEqual(self.track(0, 60), ({}, {}))
        self.assertEqual(self.track(1, 58)[0], {("codex", "10080m"): 2})
        self.track(3, 54)
        # Hour 0 is now more than six hours old; hour 1 anchors the rate.
        self.assertEqual(self.track(7, 46)[0], {("codex", "10080m"): 2})

    def test_launch_cost_is_the_points_lost_per_launch_since_the_anchor(self):
        self.track(0, 60)
        for hours in (0.5, 1, 1.5):
            self.launch(hours)
        self.launch(1, pool="grok")
        self.assertEqual(self.track(2, 54), ({("codex", "10080m"): 3}, {("codex", "10080m"): 2}))

    def test_a_loss_within_rounding_measures_no_cost(self):
        self.track(0, 60)
        for hours in (0.5, 1, 1.5):
            self.launch(hours)
        self.assertEqual(self.track(2, 60), ({("codex", "10080m"): 0}, {}))

    def test_fewer_than_three_launches_measure_no_cost(self):
        self.track(0, 60)
        self.launch(0.5)
        self.launch(1)
        self.assertEqual(self.track(2, 54)[1], {})

    def test_readings_under_an_hour_apart_give_no_rate(self):
        self.track(0, 60)
        self.assertEqual(self.track(0.5, 59), ({}, {}))

    def test_a_rise_within_the_period_gives_no_rate(self):
        self.track(0, 60)
        self.assertEqual(self.track(2, 61), ({}, {}))

    def test_a_new_period_does_not_compare_with_the_last_one(self):
        self.track(0, 10)
        self.assertEqual(self.track(2, 95, reset=RESET + timedelta(days=7)), ({}, {}))

    def test_reset_periods_and_old_launches_are_removed_and_the_file_stays_private(self):
        self.track(0, 60)
        self.launch(0)
        self.track(49, 90, reset=RESET + timedelta(days=7))
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT schema_version, reset_at FROM readings").fetchall()
            launches = db.execute("SELECT COUNT(*) FROM launches").fetchone()[0]
        self.assertEqual(rows, [(1, (RESET + timedelta(days=7)).timestamp())])
        self.assertEqual(launches, 0)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_other_schema_versions_are_no_prior_state(self):
        self.track(0, 60)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE readings SET schema_version = 2")
        self.assertEqual(self.track(2, 50), ({}, {}))


if __name__ == "__main__":
    unittest.main()
