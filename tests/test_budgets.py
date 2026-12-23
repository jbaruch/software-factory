from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import budgets

VALID = {"schema_version": 3, "currency": "USD",
         "providers": {"x-api": {"monthly": 100, "reset_day": 15, "timezone": "America/Chicago", "enforced": True,
                                 "since": "2026-12-23"},
                       "typesafe": {"monthly": 20, "per_request": 0.002, "enforced": False},
                       "github-actions": {"monthly": 0},
                       "gcp": {"monthly": 12.5}},
         "quota": {"claude": {"window": "weekly", "percent": 60}}}


def provider(**budget):
    return {"providers": {**VALID["providers"], "x-api": budget}}


class BudgetsTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "budgets.json"

    def write(self, data):
        self.path.write_text(json.dumps(data) if not isinstance(data, str) else data)

    def test_a_valid_file_reads_back_unchanged(self):
        self.write(VALID)
        self.assertEqual(budgets.load(self.path), VALID)
        self.write({k: v for k, v in VALID.items() if k != "quota"})
        self.assertNotIn("quota", budgets.load(self.path))

    def test_older_versions_without_their_later_keys_stay_valid(self):
        for version, later in ((2, {"since"}), (1, {"since", "enforced"})):
            old = {**VALID, "schema_version": version,
                   "providers": {name: {k: v for k, v in budget.items() if k not in later}
                                 for name, budget in VALID["providers"].items()}}
            with self.subTest(version=version):
                self.write(old)
                self.assertEqual(budgets.load(self.path), old)

    def test_no_file_means_no_budgets(self):
        self.assertEqual(budgets.load(self.path), {})

    def test_each_malformed_shape_is_refused_with_what_to_fix(self):
        for change, message in (
            ({"schema_version": 4}, "Set schema_version to 1, 2 or 3"),
            ({"schema_version": True}, "Set schema_version to 1, 2 or 3"),
            ({"schema_version": 2}, "Set schema_version to 3 to use providers.x-api.since"),
            ({"schema_version": 1, **provider(monthly=1, enforced=True)},
             "Set schema_version to 2 to use providers.x-api.enforced"),
            (provider(monthly=1, since="2026-02-30"), "providers.x-api.since as a real date written YYYY-MM-DD"),
            (provider(monthly=1, since="2026-12-23T00:00"), "since as a real date"),
            (provider(monthly=1, since="20261223"), "since as a real date"),
            (provider(monthly=1, since=20261223), "since as a real date"),
            ({"currency": "usd"}, "three-letter ISO 4217"),
            ({"providers": [100]}, "providers as an object"),
            ({"providers": {"X API": {"monthly": 1}}}, "lowercase words joined by hyphens"),
            ({"providers": {"x-api": 100}}, "providers.x-api as an object"),
            (provider(monthly=-1), "providers.x-api.monthly as a number of USD at least 0"),
            (provider(monthly="100"), "providers.x-api.monthly as a number"),
            (provider(monthly=1, reset_day=0), "reset_day as a day of the month from 1 to 31"),
            (provider(monthly=1, reset_day=32), "reset_day as a day of the month from 1 to 31"),
            (provider(monthly=1, timezone="Mars/Olympus"), "timezone as an IANA zone"),
            (provider(monthly=1, per_request=-0.1), "per_request as a number of USD at least 0"),
            (provider(monthly=1, enforced="yes"), "providers.x-api.enforced as true or false"),
            (provider(monthly=1, enforced=1), "providers.x-api.enforced as true or false"),
            (provider(monthly=1, budget=5), "Remove the unknown keys ['budget'] from providers.x-api"),
            ({"monthly": {"x-api": 1}}, "Remove the unknown keys ['monthly']"),
            ({"quota": {"claude": {"window": "daily", "percent": 50}}}, "quota.claude as"),
            ({"quota": {"claude": {"window": "weekly", "percent": 101}}}, "quota.claude as"),
            ({"quota": []}, "quota as an object"),
            ({"budget": 1}, "Remove the unknown keys ['budget']"),
        ):
            with self.subTest(change=change):
                self.write({**VALID, **change})
                with self.assertRaisesRegex(budgets.BudgetError, message.replace("[", r"\[").replace("]", r"\]")):
                    budgets.load(self.path)
        self.write("{not json")
        with self.assertRaisesRegex(budgets.BudgetError, "Repair the JSON"):
            budgets.load(self.path)
        self.path.write_bytes(b'{"schema_version": 1, "currency": "\xff"}')
        with self.assertRaisesRegex(budgets.BudgetError, "Save .* as UTF-8 text"):
            budgets.load(self.path)
        # A zone directory such as "America" raises IsADirectoryError where tzdata is installed.
        self.write({**VALID, **provider(monthly=1, timezone="America")})
        with patch.object(budgets, "ZoneInfo", side_effect=IsADirectoryError(21, "Is a directory")), \
             self.assertRaisesRegex(budgets.BudgetError, "timezone as an IANA zone"):
            budgets.load(self.path)

    def test_the_command_line_validates_for_other_readers(self):
        self.write(VALID)
        with patch.object(sys, "stdout", new_callable=StringIO) as out:
            self.assertEqual(budgets.main([str(self.path)]), 0)
        self.assertEqual(json.loads(out.getvalue()), VALID)
        self.write({**VALID, "currency": "dollars"})
        with patch.object(sys, "stderr", new_callable=StringIO) as err:
            self.assertEqual(budgets.main([str(self.path)]), 1)
        self.assertIn("ISO 4217", err.getvalue())


if __name__ == "__main__":
    unittest.main()
