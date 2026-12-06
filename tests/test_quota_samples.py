from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from skills.factory import dispatch, quota_samples


AT = datetime(2024, 12, 5, 12, tzinfo=timezone.utc)
RESET = AT + timedelta(hours=10)


def native_read(remaining, minutes=0, reset=RESET, shared=None):
    evidence = {
        "snapshot": "Native included allowance",
        "observed_at": (AT + timedelta(minutes=minutes)).timestamp(),
        "windows": [{"name": "weekly", "remaining_pct": remaining, "reset_at": reset}],
    }
    if shared is not None:
        evidence["shared_pool"] = shared
    return evidence


class SampleTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root) / "quota-samples-v1.sqlite3"

    def measure(self, remaining, minutes=0, reset=RESET):
        evidence = native_read(remaining, minutes, reset)
        quota_samples.add_measured_burn({"grok": evidence}, self.path)
        return evidence["windows"][0].get("burn_pph")

    def test_refills_compare_with_an_anchor_instead_of_resampling_each_seat(self):
        self.assertIsNone(self.measure(60))
        self.assertIsNone(self.measure(60, 2))
        self.assertIsNone(self.measure(59, 4))
        self.assertAlmostEqual(self.measure(58, 6) or 0, 20)
        self.assertAlmostEqual(self.measure(58, 7) or 0, 20)
        self.assertIsNone(self.measure(58, 12))
        self.assertAlmostEqual(self.measure(55, 15) or 0, 20)

    def test_reset_increase_and_staleness_each_clear_the_measurement(self):
        self.assertIsNone(self.measure(70))
        self.assertAlmostEqual(self.measure(69, 30) or 0, 2)
        self.assertIsNone(self.measure(72, 35))
        self.assertAlmostEqual(self.measure(70, 65) or 0, 4)
        new_reset = RESET + timedelta(days=7)
        self.assertIsNone(self.measure(69, 70, new_reset))
        self.assertIsNone(self.measure(50, 195, new_reset))

    def test_a_rounded_unchanged_reading_is_not_zero_and_missing_reset_is_not_measured(self):
        self.assertIsNone(self.measure(50))
        self.assertIsNone(self.measure(50, 30))
        evidence = native_read(30, 40)
        del evidence["windows"][0]["reset_at"]
        quota_samples.add_measured_burn({"grok": evidence}, self.path)
        self.assertNotIn("burn_pph", evidence["windows"][0])
        self.assertAlmostEqual(self.measure(48, 60) or 0, 2)

    def test_shared_windows_reuse_a_single_sample_and_old_reads_do_not_replace_it(self):
        first = native_read(40, shared="claude")
        quota_samples.add_measured_burn({"claude": first}, self.path)
        second = native_read(38, 30, shared="claude")
        alias = native_read(38, 30, shared="claude")
        quota_samples.add_measured_burn({"claude": second, "claude/fable": alias}, self.path)
        self.assertEqual(second["windows"][0]["burn_pph"], 4)
        self.assertEqual(alias["windows"][0]["burn_pph"], 4)
        late = native_read(50, 20, shared="claude")
        quota_samples.add_measured_burn({"claude": late}, self.path)
        self.assertNotIn("burn_pph", late["windows"][0])
        final = native_read(36, 60, shared="claude")
        quota_samples.add_measured_burn({"claude": final}, self.path)
        self.assertEqual(final["windows"][0]["burn_pph"], 4)

    def test_unreadable_history_does_not_override_the_live_window(self):
        self.path.write_text("invalid quota samples")
        evidence = native_read(20)
        with redirect_stderr(StringIO()) as err:
            quota_samples.add_measured_burn({"claude": evidence}, self.path)
        self.assertIn("using live quota only", err.getvalue())
        self.assertNotIn("burn_pph", evidence["windows"][0])
        self.assertEqual(evidence["windows"][0]["remaining_pct"], 20)

    def test_projection_distinguishes_negative_runway_from_the_current_limit(self):
        evidence = native_read(30)
        evidence["windows"][0]["burn_pph"] = 4
        choice_input = dispatch.usage_for_jev(evidence, 2, AT)
        window = choice_input["windows"][0]
        self.assertEqual(window["hours_to_empty"], 7.5)
        self.assertEqual(window["hours_to_reset"], 10)
        self.assertEqual(window["projected_remaining_pct_at_reset"], -10)
        self.assertEqual(window["remaining_pct"], 30)
        self.assertNotIn("observed_at", choice_input)
        self.assertEqual(choice_input["new_launches"], 2)
