"""Explicit offline upgrade check. Supply the official 0.39.46 tarball and the installed Codex sandbox."""
import argparse
import asyncio
from contextlib import ExitStack, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import patch

import test_codex_worker as fixture


def seed(case, producer, sandbox, fail):
    """Run the published worker and its Git sandbox, substituting only native model transport."""
    owner = producer.factory
    case.writer()
    hook = case.repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexec pre-commit --version\n")
    hook.chmod(0o700)
    owner.git_run(".", "config", "core.hooksPath", ".git/hooks").check_returncode()
    record, assignment = case.launch_assignment(sandbox, write=True, commit_message=case.args.commit_message, execute=False)
    tool = case.root / "unsupported/bin"
    tool.mkdir(parents=True)
    (tool / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (tool / "pre-commit").chmod(0o700)
    payload = "".join(json.dumps(event) + "\n" for event in fixture.events("completed"))

    async def spawn(*argv, **options):
        case.spawns.append(argv)
        (case.repo / "feature.py").write_text("answer = 42\n")
        if fail:
            os.environ["PATH"] = str(tool) + os.pathsep + os.environ["PATH"]
        return await asyncio.create_subprocess_exec(sys.executable, "-c", f"print({payload!r}, end='')",
            stdout=asyncio.subprocess.PIPE, stdin=subprocess.DEVNULL, start_new_session=True)

    with patch.dict(os.environ), redirect_stdout(StringIO()):
        receipt = asyncio.run(producer.execute(case.args, spawn=spawn, mcp_servers=lambda *_: []))
    case.assertEqual(receipt["schema_version"], 8)
    case.assertEqual(receipt["state"], "failed" if fail else "completed", receipt["error"])
    case.assertNotIn("before_commit_retry", receipt)
    case.assertNotIn("commit_retry_evidence", receipt)
    if fail:
        case.assertEqual(receipt["error"], fixture.factory_commit.UNSUPPORTED_PRECOMMIT)
        case.assertIsNone(receipt["commit"]["staged_tree"])
        case.assertEqual(receipt["exit_code"], 0)
    else:
        with patch.object(owner, "status", return_value={"state": "exited"}):
            owner.collect_codex(case.path, "qa", case.rex, record, assignment)
    case.assertEqual(len(case.spawns), 1)


def refused_legacy(case, current, archive):
    owner, commit = current.factory, current.factory_commit
    args = case.args
    receipt = json.loads(args.receipt.read_bytes())
    record = owner.load_task(case.path)
    assignment = record["assignments"]["qa"]
    observed = dict(state="failed", role="backend", session_id=record["session_id"], exit={"exit_code": 1},
                    window_id=assignment["window_id"], block_id=assignment["block_id"])
    identity = receipt["repository_identity"]
    commit.prepare_writer(args, args.codex.resolve(), (case.repo, owner.git_common_dir("."), args.worktree_git_dir))
    policy, selected = commit.checked_precommit(args)
    case.assertTrue(selected)
    proof = dict(commit.capture_retry_evidence(args, identity, policy, commit.isolated_git), hook_policy=policy,
                 refusal=receipt["error"], scanner_sha256=hashlib.sha256((archive / "config/scanner.json").read_bytes()).hexdigest())
    paths = [case.path, args.events, args.receipt, args.worktree_git_dir / "index"]
    with patch.object(owner, "connect", return_value=case.rex), patch.object(owner, "status", return_value=observed):
        for changes, diagnostic in (({}, "pre-staging"), ({"commit_retry_evidence": proof}, "Legacy Codex receipt"),
                ({"before_commit_retry": {}}, "Legacy Codex receipt"), ({"schema_version": 10}, "does not match"),
                ({"schema_version": 9, "commit_retry_evidence": proof}, "Measured writer does not produce v9")):
            owner.save(args.receipt, {**receipt, **changes})
            before = [p.read_bytes() for p in paths]
            with patch.object(subprocess, "run", wraps=subprocess.run) as processes, case.assertRaisesRegex(owner.FactoryError, diagnostic):
                owner.retry_writer_commit(case.path, "qa", archive)
            for invocation in processes.call_args_list:
                argv = invocation.args[0]
                case.assertFalse(any("_commit_in_snapshot" in str(arg) for arg in argv))
                case.assertFalse(Path(argv[0]).name == "git" and "commit" in argv)
            case.assertEqual([p.read_bytes() for p in paths], before)
            case.assertFalse(args.receipt.with_suffix(".before-retry.json").exists())
            case.assertEqual(owner.git_commit(".", "HEAD"), args.candidate)
            case.assertEqual(len(case.spawns), 1)


def v8_controls(released_runtime):
    from test_antigravity_worker import AntigravityWorker
    from test_claude_execution import ClaudeWorker
    from test_grok_worker import GrokWorker

    for case, write in ((fixture.NativeResults(), False), (fixture.NativeResults(), True),
                        (ClaudeWorker(), False), (GrokWorker(), False), (AntigravityWorker(), False)):
        case.setUp()
        try:
            if isinstance(case, fixture.NativeResults):
                record, assignment = case.launch_assignment(write=write)
                key = "qa"
                with patch.object(fixture.factory, "status", return_value={"state": "exited"}):
                    fixture.factory.collect_codex(case.path, key, case.rex, record, assignment)
            elif isinstance(case, AntigravityWorker):
                key = "inspect"
                case.execute(case.args)
                case.collect(key)
            else:
                key = "inspect"
                case.execute()
                case.collect()
            files = (case.path, case.args.events, case.args.receipt)
            before = [p.read_bytes() for p in files]
            with fixture.archived_worker(released_runtime) as old:
                import integration
                task = old.factory.load_task(case.path)
                native = integration.collected_native(key, task, task["assignments"][key], observe_exit=False)[2]
                case.assertEqual(native["schema_version"], 8)
            case.assertEqual([p.read_bytes() for p in files], before)
        finally:
            case.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asset", type=Path)
    parser.add_argument("--codex", type=Path, required=True)
    args = parser.parse_args()
    source = fixture.factory.ROOT.parent
    if hashlib.sha256(args.asset.read_bytes()).hexdigest() != "e999079c75f0d41125c44a01fbaf59603b0b8a3f4bbd86f2c9e208e83460b075":
        parser.error("Supply the published software-factory-0.39.46.tar.gz")
    with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
        root = Path(temporary).resolve()
        stack.enter_context(patch.dict(os.environ, XDG_DATA_HOME=str(root / "data"), XDG_STATE_HOME=str(root / "state")))
        installed = fixture.factory.runtime_home() / "skill/runtime"
        name = "acr__jbaruch__software-factory__factory"
        old = root / "old/skills" / name
        new = root / "new/skills" / name
        with tarfile.open(args.asset) as bundle:
            bundle.extractall(root, filter="data")
        shutil.copytree(root / "software-factory-0.39.46/skills/factory", old)
        shutil.copytree(source, new, ignore=shutil.ignore_patterns("__pycache__"))

        def offer(skill, expected):
            result = subprocess.run([sys.executable, "-B", skill / "runtime/factory.py", "--help"],
                                    check=True, text=True, capture_output=True)
            version = (expected / "runtime/VERSION").read_text().strip()
            assert (installed / "VERSION").read_text().strip() == version
            assert fixture.factory.package_contents(installed.parent) == fixture.factory.package_contents(expected, offered=True)
            assert ("retry-commit" in result.stdout) == (version == "0.39.47")

        assert (old / "runtime/VERSION").read_text().strip() == "0.39.46"
        assert (new / "runtime/VERSION").read_text().strip() == "0.39.47"
        assert not installed.exists()
        offer(old, old)
        cases = []
        for fail in (False, True):
            case = fixture.NativeResults()
            case.setUp()
            stack.callback(case.doCleanups)
            with fixture.archived_worker(installed) as producer, patch.object(fixture, "factory", producer.factory):
                seed(case, producer, args.codex, fail)
            cases.append(case)
        offer(new, new)
        offer(old, new)
        # The standard fixtures resolve their packaged runtime beside tests/.
        checks = root / "checks"
        shutil.copytree(Path(__file__).resolve().parent, checks / "tests", ignore=shutil.ignore_patterns("__pycache__"))
        (checks / "skills").mkdir()
        (checks / "skills/factory").symlink_to(installed.parent, target_is_directory=True)
        subprocess.run([sys.executable, "-B", "-m", "unittest",
                        "test_abandoned_scratch.AbandonedScratch.test_v9_inventory_requires_the_frozen_codex_commit_mode",
                        "test_go_cache.LinkedCache.test_commit_receipt_versions_preserve_read_only_pid_and_exit_checks"],
                       cwd=checks / "tests", check=True)
        smoke = checks / "scripts/smoke_git.py"
        smoke.parent.mkdir()
        shutil.copy2(Path(__file__).resolve().parents[1] / "scripts/smoke_git.py", smoke)
        signed = subprocess.run([sys.executable, "-B", smoke, "--codex", args.codex], check=True, capture_output=True)
        signing = json.loads(signed.stdout)["checks"]
        assert len(signing) == 19 and all(value is True for value in signing.values())
        success, failed = cases
        with fixture.archived_worker(installed) as current:
            import integration
            record = current.factory.load_task(success.path)
            assignment = record["assignments"]["qa"]
            before = [p.read_bytes() for p in (success.path, success.args.receipt, success.args.events)]
            native = integration.collected_native("qa", record, assignment, observe_exit=False, current=False)[2]
            success.assertEqual(native["candidate"], assignment["result"]["candidate"])
            success.assertEqual([p.read_bytes() for p in (success.path, success.args.receipt, success.args.events)], before)
            with current.factory.chdir(failed.repo):
                refused_legacy(failed, current, old / "runtime")
            result = subprocess.run([sys.executable, "-B", installed / "factory.py", "--state-dir", failed.root,
                                     "abandoned-scratch"], check=True, capture_output=True)
            failed.assertEqual(json.loads(result.stdout), [])
        # Run the published owner directly. The older wrapper above correctly selected the upgrade.
        case = fixture.NativeResults()
        case.setUp()
        stack.callback(case.doCleanups)
        with fixture.archived_worker(installed) as current, patch.multiple(
                fixture, factory=current.factory, worker=current, factory_commit=current.factory_commit):
            runtime, observed, _ = case.refused_writer(str(args.codex), measured_writer=True)
            record = current.factory.load_task(case.path)
            assignment = record["assignments"]["qa"]
            with fixture.archived_worker(old / "runtime") as released:
                with case.assertRaisesRegex(released.factory.FactoryError, "does not match"):
                    released.factory.bound_codex_receipt("qa", record, assignment, case.args, failed=True)
            assignment["closed"] = dict(state="failed", exit=observed["exit"], reason=None,
                                        session_id=observed["session_id"], capture=None, at=1000)
            current.factory.save(case.path, record)
            cli = [sys.executable, "-B", str(installed / "factory.py"), "--state-dir", str(case.path.parent)]
            subprocess.run([*cli, "retry-commit", "--task", "task", "--id", "qa",
                            "--original-runtime", str(runtime)], check=True, stdout=subprocess.DEVNULL)
            subprocess.run([*cli, "codex-collect", "--task", "task", "--id", "qa"], check=True, stdout=subprocess.DEVNULL)
        from test_writer_transfer import TestGatesAfterImport
        imported = TestGatesAfterImport()
        imported.setUp()
        stack.callback(imported.doCleanups)
        imported.test_local_commit_retry_preserves_imported_bundle_and_usage()
        with fixture.archived_worker(old / "runtime") as released:
            for path, tag in ((case.path, 14), (imported.dst_path, 15)):
                raw = path.read_bytes()
                case.assertEqual(json.loads(raw)["schema_version"], tag)
                with case.assertRaisesRegex(released.factory.FactoryError, "Unsupported task schema"):
                    released.factory.load_task(path)
                case.assertEqual(path.read_bytes(), raw)
        v8_controls(old / "runtime")
    print("Published v8 success replayed, five legacy retries refused, v9/v14/v15 refused by 0.39.46, five v8 controls replayed, private 0.39.47 bytes verified, 19 signing checks passed")


if __name__ == "__main__":
    main()
