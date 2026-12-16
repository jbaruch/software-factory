from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import budgets

VALID = {"schema_version": 1, "currency": "USD", "monthly": {"x-api": 100, "github-actions": 0, "gcp": 12.5},
         "quota": {"claude": {"window": "weekly", "percent": 60}}}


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

    def test_no_file_means_no_budgets(self):
        self.assertEqual(budgets.load(self.path), {})

    def test_each_malformed_shape_is_refused_with_what_to_fix(self):
        for change, message in (
            ({"schema_version": 2}, "Set schema_version to 1"),
            ({"currency": "usd"}, "three-letter ISO 4217"),
            ({"monthly": [100]}, "monthly as an object"),
            ({"monthly": {"X API": 1}}, "lowercase words joined by hyphens"),
            ({"monthly": {"x-api": -1}}, "monthly.x-api as a number of USD at least 0"),
            ({"monthly": {"x-api": "100"}}, "monthly.x-api as a number"),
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
