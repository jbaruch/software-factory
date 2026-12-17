import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import rules


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(TemporaryDirectory()))
        git("init", "-q", cwd=self.checkout)
        (self.checkout / "agents.yaml").write_text("schemaVersion: 2\n")
        (self.checkout / "notes.txt").write_text("base\n")
        git("add", ".", cwd=self.checkout)
        git("commit", "-q", "-m", "base", cwd=self.checkout)
        self.real_run = subprocess.run

    def installer(self, writes_lock=True, rewrites_manifest=True, fails=False):
        """Stand in for acr: optionally fail, write its lock, and add a line to the tracked manifest as acr does."""
        def run(command, cwd, **kwargs):
            if command[0] != "acr":
                return self.real_run(command, cwd=cwd, **kwargs)
            if fails:
                raise subprocess.CalledProcessError(1, command, "", "acr install: cannot reach github.com\n")
            if writes_lock:
                (Path(cwd) / ".agents").mkdir()
                (Path(cwd) / ".agents/registry.lock").write_text("{}")
            if rewrites_manifest:
                with open(Path(cwd) / "agents.yaml", "a") as manifest:
                    manifest.write("freshness: install\n")
            return subprocess.CompletedProcess(command, 0, "", "")
        return patch.object(rules.subprocess, "run", side_effect=run)

    def test_missing_rules_are_installed_and_the_rewritten_manifest_is_restored(self):
        (self.checkout / "notes.txt").write_text("the writer's own edit\n")
        with self.installer():
            self.assertEqual(rules.ensure(self.checkout), ["agents.yaml"])
        self.assertTrue((self.checkout / ".agents/registry.lock").exists())
        self.assertEqual((self.checkout / "agents.yaml").read_text(), "schemaVersion: 2\n")
        self.assertEqual((self.checkout / "notes.txt").read_text(), "the writer's own edit\n")

    def test_installed_rules_are_not_installed_again(self):
        (self.checkout / ".agents").mkdir()
        (self.checkout / ".agents/registry.lock").write_text("{}")
        with self.installer(fails=True):
            self.assertEqual(rules.ensure(self.checkout), ["agents.yaml"])

    def test_a_failed_install_refuses_the_worker_with_the_reason(self):
        with self.installer(fails=True), self.assertRaisesRegex(rules.RulesUnavailable, "cannot reach github.com"):
            rules.ensure(self.checkout)

    def test_an_install_that_leaves_no_rules_refuses_the_worker(self):
        with self.installer(writes_lock=False), self.assertRaisesRegex(rules.RulesUnavailable, "left no"):
            rules.ensure(self.checkout)

    def test_a_checkout_that_declares_no_rules_needs_none(self):
        with TemporaryDirectory() as bare:
            self.assertEqual(rules.ensure(bare), [])


if __name__ == "__main__":
    unittest.main()
