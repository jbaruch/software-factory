"""Explicit #288 conformance with the installed local sandbox, pre-commit and Gitleaks."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_codex_worker as fixture


class WriterCommitSandbox(unittest.TestCase):
    def setUp(self):
        self.case = fixture.NativeResults()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        selected = shutil.which("codex")
        self.assertIsNotNone(selected, "Supply the installed native Codex sandbox on PATH")
        self.sandbox = str(Path(selected or "").resolve(strict=True))

    def test_unusable_entry_point_refuses_before_native_spawn(self):
        case = self.case
        case.writer()
        case.probe.stop()
        case.args.codex = Path(self.sandbox)
        hook = case.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexec pre-commit --version\n")
        hook.chmod(0o700)
        self.assertEqual(fixture.factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        tool = case.root.resolve() / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", tool], check=True)
        entry = tool / "bin/pre-commit"
        entry.write_text(f"#!{tool}/bin/python\nraise SystemExit(126)\n")
        entry.chmod(0o700)
        with patch.dict(os.environ, PATH=str(entry.parent) + os.pathsep + os.environ["PATH"]):
            with self.assertRaisesRegex(fixture.factory.FactoryError, "restricted Git profile.*--id qa-repair"):
                case.execute()
        self.assertEqual(case.spawns, [])
        self.assertFalse(case.args.receipt.exists())

    def test_installed_hook_selects_its_anchor_then_its_path_fallback(self):
        import pre_commit
        case = self.case
        case.writer()
        case.probe.stop()
        case.args.codex = Path(self.sandbox)
        case.git_scope = fixture.factory_commit.isolated_git
        tool = case.root.resolve() / "installed hook"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", tool], check=True)
        anchor = tool / "bin/python"
        # Make the installer's modules available only while writing its real stock hook.
        self.assertEqual(fixture.factory.git_run(".", "config", "--unset", "core.hooksPath").returncode, 0)
        install_env = dict(os.environ, PYTHONPATH=str(Path(pre_commit.__file__).resolve().parents[1]),
                           PRE_COMMIT_HOME=str(case.root / "install-cache"))
        subprocess.run([anchor, "-m", "pre_commit", "install", "--hook-type", "pre-commit"],
                       check=True, capture_output=True, env=install_env)
        self.assertNotEqual(subprocess.run([anchor, "-mpre_commit", "--version"], capture_output=True).returncode, 0)
        # A healthy fallback must not mask an executable but broken anchor.
        command = shutil.which("pre-commit")
        self.assertIsNotNone(command)
        self.assertEqual(subprocess.run([command or "", "--version"], capture_output=True).returncode, 0)
        with self.assertRaisesRegex(fixture.factory.FactoryError, "installed hook.*-mpre_commit.*restricted Git profile"):
            case.execute()
        self.assertEqual(case.spawns, [])
        self.assertFalse(case.args.receipt.exists())
        fixture.factory_commit.prepare_writer(case.args, Path(self.sandbox), (case.repo,))
        # Repair the original anchor. The stock hook can now run without a PATH tool.
        config = tool / "pyvenv.cfg"
        config.write_text(config.read_text().replace("include-system-site-packages = false", "include-system-site-packages = true"))
        with patch.dict(os.environ, PATH=str(anchor.parent)):
            fixture.factory_commit.prepare_commit(case.args, scan=case.scan)
            anchor.unlink()
            with self.assertRaisesRegex(fixture.factory.FactoryError, "restore the installed hook's Python or its PATH"):
                fixture.factory_commit.prepare_commit(case.args, scan=case.scan)
        # The absent anchor selects the healthy PATH entry in the real profile.
        fixture.factory_commit.prepare_commit(case.args, scan=case.scan)

    def test_linked_split_index_capture_preserves_shared_base(self):
        self.case.check_original_index(sandbox=self.sandbox, split=True)

    def test_crlf_commit_collect_and_route(self):
        self.case.recover_and_route(self.sandbox, normalized="crlf")

    def test_filemode_commit_collect_and_route(self):
        self.case.recover_and_route(self.sandbox, normalized="mode")

    def test_retry_cli_collects_when_the_pane_is_lost_after_commit(self):
        case, factory = self.case, fixture.factory
        runtime, observed, attempts = case.refused_writer(self.sandbox, disappear=True)
        def status(*_):
            return {"state": "lost"} if factory.git_commit(".", "HEAD") != case.candidate else observed
        output = StringIO()
        with patch.object(factory, "connect", return_value=case.rex), patch.object(factory, "status", side_effect=status), redirect_stdout(output):
            self.assertEqual(factory.main(["--state-dir", str(case.root), "retry-commit", "--task", "task",
                                           "--id", "qa", "--original-runtime", str(runtime)]), 0)
        self.assertEqual(status()["state"], "lost")
        assignment = factory.load_task(case.path)["assignments"]["qa"]
        self.assertTrue(assignment["native_collected"])
        self.assertEqual(assignment["result"]["candidate"], json.loads(output.getvalue())["candidate"])
        self.assertEqual(attempts.read_text().splitlines(), ["commit"])
        self.assertEqual(len(case.spawns), 1)

    def test_hook_refusal(self):
        self.check_refusal("pre-commit refused", hook_exit=17)

    def test_scanner_refusal(self):
        self.check_refusal("Secret scan refused", secret=True)

    def check_refusal(self, reason, **options):
        case, factory = self.case, fixture.factory
        runtime, observed, attempts = case.refused_writer(self.sandbox, **options)
        with patch.object(factory, "connect", return_value=case.rex), patch.object(factory, "status", return_value=observed):
            with self.assertRaisesRegex(factory.FactoryError, reason):
                factory.retry_writer_commit(case.path, "qa", runtime)
            with self.assertRaisesRegex(factory.FactoryError, "unused attempt"):
                factory.retry_writer_commit(case.path, "qa", runtime)
        self.assertEqual(factory.git_commit(".", "HEAD"), case.candidate)
        self.assertEqual(attempts.read_text().splitlines(), ["commit"])
        self.assertEqual(len(case.spawns), 1)


if __name__ == "__main__":
    unittest.main()
