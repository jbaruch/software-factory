"""Explicit #288 conformance with the installed local sandbox, pre-commit and Gitleaks."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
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

    def test_standalone_hook_commits_unused_config_with_broken_incidental_tool(self):
        case, factory = self.case, fixture.factory
        case.writer()
        case.probe.stop()
        case.args.codex = Path(self.sandbox)
        case.git_scope = fixture.factory_commit.isolated_git
        case.scan = fixture.factory_commit.scan_staged
        config = case.repo / ".pre-commit-config.yaml"
        config.write_text("repos: []\n")
        self.assertEqual(factory.git_run(".", "add", config.name).returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-qm", "Track config").returncode, 0)
        case.args.candidate = factory.git_commit(".", "HEAD")
        hook = case.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\ntouch -t 200101010101 .pre-commit-config.yaml\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        tool = case.root / "incidental"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", tool], check=True)
        entry = tool / "bin/pre-commit"
        entry.write_text(f"#!{tool}/bin/python\nraise SystemExit(126)\n")
        entry.chmod(0o700)
        self.assertEqual(subprocess.run([entry, "--version"]).returncode, 126)
        spawn = case.spawn
        edited = "# Ordinary writer edit\n" + config.read_text()
        async def edit(*command, **options):
            config.write_text(edited)
            return await spawn(*command, **options)
        case.spawn = edit
        with patch.dict(os.environ, PATH=str(entry.parent) + os.pathsep + os.environ["PATH"]):
            receipt = case.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "created")
        self.assertEqual(len(case.spawns), 1)
        self.assertEqual(time.localtime(config.stat().st_mtime).tm_year, 2001)
        self.assertEqual(factory.git_run(".", "show", "HEAD:" + config.name).stdout, edited)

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

    def test_ignore_stat_flag_created_by_git_allows_proved_offline_collection(self):
        self.case.recover_and_route(self.sandbox, normalized="crlf", ignore_stat=True)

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

    def test_hook_private_index_refusal(self):
        self.check_refusal("Pre-commit changed its private index", hook_command="git reset -q HEAD -- feature.py\n")

    def test_scanner_timeout(self):
        # Inject only the scanner process timeout in the measured retry child.
        self.check_refusal("Secret scanner unavailable", runtime_fixture="""
run_process = subprocess.run
def timeout_scan(command, *args, **kwargs):
    if "stdin" in command and "--gitleaks-ignore-path" in command:
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    return run_process(command, *args, **kwargs)
subprocess.run = timeout_scan
""")

    def test_settlement_rejects_a_different_cached_tree(self):
        self.check_settlement_change('factory.git_run(".", "update-index", "--force-remove", "feature.py")',
                                     "Staged source differs from the retained writer tree")

    def test_settlement_rejects_changed_raw_file_hidden_by_git(self):
        self.check_settlement_change('Path("feature.py").write_bytes(b"changed after commit")', "files changed")

    def check_settlement_change(self, change, reason):
        self.check_refusal(reason, created=True, normalized="crlf", ignore_stat=True, runtime_fixture=f"""
save_receipt = factory.save
def change_after_commit(path, receipt, **options):
    save_receipt(path, receipt, **options)
    if receipt["commit"]["state"] == "created":
        factory.save = save_receipt
        {change}
factory.save = change_after_commit
""")

    def check_refusal(self, reason, *, created=False, **options):
        case, factory = self.case, fixture.factory
        runtime, observed, attempts = case.refused_writer(self.sandbox, **options)
        original = case.args.receipt.read_bytes()
        events = case.args.events.read_bytes()
        with patch.object(factory, "connect", return_value=case.rex), patch.object(factory, "status", return_value=observed):
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent") as stopped:
                factory.retry_writer_commit(case.path, "qa", runtime)
            failed = json.loads(case.args.receipt.read_bytes())
            self.assertEqual(failed["state"], "failed")
            self.assertIn(reason, failed["error"])
            self.assertIn("checkout, index, HEAD, events, intent and both receipts", str(stopped.exception))
            self.assertNotIn(reason, str(stopped.exception))
            self.assertNotIn("another attempt", str(stopped.exception))
            self.assertNotIn("explicit local commit", str(stopped.exception))
            self.assertNotIn("codex-collect", str(stopped.exception))
            evidence = [case.path, case.args.receipt, case.args.events, case.repo / ".git/index"]
            before = [path.read_bytes() for path in evidence]
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent") as repeated:
                factory.retry_writer_commit(case.path, "qa", runtime)
            self.assertNotIn("codex-collect", str(repeated.exception))
            self.assertEqual([path.read_bytes() for path in evidence], before)
        head = factory.git_commit(".", "HEAD")
        if created:
            self.assertEqual(failed["commit"]["state"], "created")
            self.assertEqual(failed["commit"]["candidate"], head)
            self.assertEqual(factory.git_commit(".", "HEAD^"), case.candidate)
        else:
            self.assertEqual(head, case.candidate)
            self.assertEqual(factory.git_run(".", "write-tree").stdout.strip(), failed["commit"]["staged_tree"])
        self.assertEqual(case.args.events.read_bytes(), events)
        self.assertEqual(case.args.receipt.with_suffix(".before-retry.json").read_bytes(), original)
        self.assertEqual(attempts.read_text().splitlines(), ["commit"])
        self.assertEqual(len(case.spawns), 1)


if __name__ == "__main__":
    unittest.main()
