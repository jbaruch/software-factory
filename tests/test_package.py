"""Offline tests for the Factory package boundary."""

import tempfile
import unittest
from pathlib import Path

from scripts.check_design import ROOT, check


class PackageTest(unittest.TestCase):
    def test_published_skill_contains_only_instructions_and_selector(self):
        check()

    def test_refuse_runtime_packaged_with_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "skills/factory"
            reference = skill / "references/model-selection.md"
            reference.parent.mkdir(parents=True)
            (root / "agent-plugin.yaml").write_bytes((ROOT / "agent-plugin.yaml").read_bytes())
            for path in (skill / "SKILL.md", reference, skill / "budgets.py", skill / "burndown.py", skill / "closeout.py", skill / "dispatch.py",
                         skill / "native_routes.py",
                         skill / "reviewers.py", skill / "specialists.py", skill / "references/specialists.md",
                         skill / "references/model-ledger.md", skill / "reap.py", skill / "rules.py", skill / "seats.py"):
                path.write_bytes((ROOT / path.relative_to(root)).read_bytes())
            check(root)
            (skill / "launcher.py").touch()
            with self.assertRaisesRegex(ValueError, "only its instructions"):
                check(root)


if __name__ == "__main__":
    unittest.main()
