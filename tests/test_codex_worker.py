"""Native result/lifecycle tests use fake processes and Rex, never model calls."""
import runtime_path  # noqa: F401  Must precede runtime imports.
import asyncio
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import copy
import hashlib
import importlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import codex_worker as worker
import factory
import factory_commit
from test_abandoned_scratch import record_attempt
from test_rex_launcher import FakeRex


def events(outcome="approved"):
    return [dict(type="thread.started", thread_id="thread-fixture"),
            dict(type="turn.started"),
            dict(type="item.started", item=dict(id="command-1", type="command_execution", command="cat evidence/qa.txt",
                                                status="in_progress")),
            dict(type="item.completed", item=dict(id="command-1", type="command_execution", command="cat evidence/qa.txt",
                                                  exit_code=0, status="completed")),
            dict(type="item.completed", item=dict(type="agent_message", text="Checking the candidate")),
            dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(
                dict(outcome=outcome, artifacts=["evidence/qa.txt"])))),
            dict(type="turn.completed", usage=dict(input_tokens=100, output_tokens=30))]


REAL_CONFIGURED_MCP_SERVERS = worker.configured_mcp_servers


@contextmanager
def archived_worker(runtime):
    """Load a disposable producer or reader from its own module set."""
    with patch.dict(sys.modules), patch.object(sys, "path", [str(runtime), *sys.path]):
        for source in runtime.glob("*.py"):
            sys.modules.pop(source.stem, None)
        producer = importlib.import_module("codex_worker")
        producer.factory.SCRATCH_ROOT = factory.SCRATCH_ROOT
        yield producer


class FakeProcess:
    pid = os.getpid()

    def __init__(self, payload, exit_code=0, timeout=False):
        self.lines = iter([json.dumps(event).encode() + b"\n" for event in payload])
        self.stdout = self
        self.returncode = None
        self.exit_code, self.timeout = exit_code, timeout
        self.signals = []

    async def readline(self):
        line = next(self.lines, None)
        if line is None and self.timeout:
            raise TimeoutError("fixture")
        return line or b""

    async def read(self, _size):
        return next(self.lines, b"")

    async def wait(self):
        self.returncode = self.exit_code
        return self.returncode

    def send_signal(self, signal):
        self.signals.append(signal)


def check_reader_stop_timeout(case, execute):
    async def timed_out(process):
        process.returncode = -signal.SIGKILL  # Child reaped while its stdout is still open.
        raise TimeoutError

    with patch.object(FakeProcess, "readline", side_effect=asyncio.CancelledError(signal.SIGTERM)), \
            patch.object(worker, "stop_worker_child", side_effect=timed_out):
        receipt = execute()
    case.assertEqual(receipt["state"], "failed")
    case.assertIsNotNone(receipt["finished_at"])
    case.assertIn(worker.CANCELLED, receipt["error"])
    case.assertIn("child stop timed out", receipt["error"])
    case.assertEqual(receipt["exit_code"], -signal.SIGKILL)
    case.assertIs(receipt["scratch_removed"], False)
    case.assertTrue(Path(receipt["scratch"]).is_dir())
    case.assertTrue(factory.reader_checkout_path(case.args.receipt).is_dir())
    case.assertEqual(json.loads(case.args.receipt.read_text()), receipt)


def effective_mcp_servers(command, configured, *, runtime_plugins=("hosted-connector",)):
    """The MCP servers Codex 0.166 `exec` would start for this argv with ChatGPT authentication, independent of the
    worker: configured servers unless `-c mcp_servers."NAME".enabled=false`, the Codex Apps server unless the apps
    feature is off, and runtime plugin contributions unless the plugins feature is off (codex-rs/core/src/mcp.rs,
    codex-rs/ext/mcp at rust-v0.166.0)."""
    off = {arg for previous, arg in zip(command, command[1:]) if previous == "--disable"}
    # Codex splits a `-c` key on every dot and keeps quotes literally (`codex -c 'mcp_servers."tessl".enabled=false'`
    # fails to load the configuration), so only a bare-name path turns a configured server off.
    paths = [arg.partition("=") for previous, arg in zip(command, command[1:]) if previous == "-c"]
    disabled = {key.split(".")[1] for key, _, value in paths if len(key.split(".")) == 3
                and key.split(".")[0] == "mcp_servers" and key.split(".")[2] == "enabled" and value == "false"}
    unknown = {key.split(".")[1] for key, _, _ in paths if key.startswith("mcp_servers.")} - set(configured)
    if unknown:
        raise ValueError(f"Codex refuses to load an override for an undefined server: {sorted(unknown)}")
    servers = set(configured) - disabled
    if "apps" not in off:
        servers.add("codex_apps")
    if "plugins" not in off:
        servers.update(runtime_plugins)
    return servers


class NativeResults(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # The checkout's effective MCP servers, as `codex mcp list --json` would report them (#153).
        servers = patch.object(worker, "configured_mcp_servers", return_value=["tessl", "docker-mcp-toolbox"])
        servers.start()
        self.addCleanup(servers.stop)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.repo)], check=True)
        for key, value in (("user.name", "Fixture"), ("user.email", "fixture@example.invalid")):
            subprocess.run(["git", "-C", str(self.repo), "config", key, value], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "--allow-empty", "-m", "Fixture"],
                       check=True, env={**os.environ, "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                                        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"})
        previous_cwd = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous_cwd)
        self.candidate = factory.git_commit(str(self.repo), "HEAD")
        self.identity: dict = factory.repository_identity(str(self.repo), create=True)
        self.brief = self.root / "brief.md"
        self.brief.write_text("Review the exact candidate and link evidence.")
        self.args = worker.parser().parse_args([
            "--codex", sys.executable, "--repo", str(self.repo), "--cwd", str(self.repo),
            "--brief", str(self.brief), "--brief-sha256", hashlib.sha256(self.brief.read_bytes()).hexdigest(),
            "--candidate", self.candidate, "--requirements", "requirements-1", "--job", "task/qa",
            "--repo-identity", json.dumps(self.identity),
            "--worktree-git-dir", str(factory.git_dir(str(self.repo))),
            "--model", "fixture-model", "--effort", "high", "--events", str(self.root / "events.jsonl"),
            "--receipt", str(self.root / "receipt.json")])
        self.args.sandbox = self.args.codex  # The factory commit sandbox, as execute() supplies it.
        self.env = patch.dict(os.environ, {"CODEX_API_KEY": "", "OPENAI_API_KEY": "",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.spawns = []
        self.prompt_inputs = []
        self.shell_directories = []
        self.process = FakeProcess(events())
        self.git_scope = lambda *args, **kwargs: nullcontext()
        self.probe = patch.object(factory_commit, "probe_precommit")
        self.probe.start()
        self.addCleanup(self.probe.stop)
        self.scans = []
        self.scan = lambda args, receipt, **kwargs: self.scans.append(receipt["commit"]["staged_tree"])

    async def spawn(self, *command, **options):
        self.scratch_at_spawn = Path(options["env"]["TMPDIR"])
        self.scratch_info_at_spawn = self.scratch_at_spawn.stat()
        self.receipt_at_spawn = json.loads(self.args.receipt.read_text())
        self.spawns.append(command)
        self.check_shell_directory(command, options)
        return self.process

    def check_shell_directory(self, command, options):
        directory = Path(options["env"]["ZDOTDIR"])
        self.shell_directories.append(directory)
        self.assertTrue(directory.is_absolute())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(directory.iterdir()), [])
        config = tomllib.loads("\n".join(command[i + 1] for i, arg in enumerate(command) if arg == "-c"))
        self.assertEqual(config, {
            "model_reasoning_effort": self.args.effort,
            "allow_login_shell": False,
            "features": {"shell_snapshot": False},
            "shell_environment_policy": {"experimental_use_profile": False, "set": {"ZDOTDIR": str(directory)}}, "mcp_servers": {"tessl": {"enabled": False}, "docker-mcp-toolbox": {"enabled": False}}})
        self.assertIn("--ephemeral", command)  # Factory owns the durable worker record.
        self.assertNotIn("--strict-config", command)  # tessl's `tessl` tables made it fatal on every launch.
        # No MCP server can start: configured, Codex Apps or plugin-contributed (#153, review of #159).
        self.assertEqual(effective_mcp_servers(command, ["tessl", "docker-mcp-toolbox"]), set())
        self.assertEqual(command[command.index("--model") + 1], self.args.model)
        self.assertEqual(options["limit"], 64 * 1024 * 1024)  # One large command output no longer ends the run (#147).
        prompt = options["stdin"]
        self.prompt_inputs.append(prompt.read())
        self.assertEqual(prompt.read(), b"")
        prompt.seek(0)
        self.assertEqual(options["stdout"], asyncio.subprocess.PIPE)
        return directory

    def execute(self):
        with redirect_stdout(StringIO()):
            return asyncio.run(worker.execute(self.args, spawn=self.spawn,
                                               clock=lambda: 1000.0, timer=lambda: 10.0,
                                               git_scope=self.git_scope, scan=self.scan))

    def codex_fixture(self, listed, *, verified="[]", features="apps stable false\nplugins stable false", failing=None):
        """A provider-free `codex` answering the worker's configuration questions: the configured servers, what
        stays on under the worker's overrides, and the effective feature states."""
        binary = self.root / "codex-fixture"
        binary.write_text("#!/bin/bash\nset -euo pipefail\n" + (failing + "\n" if failing else "") + "case \" $* \" in\n"
                          f"  *' features list '*) printf '%s\\n' {shlex.quote(features)};;\n"
                          f"  *' -c '*) printf '%s' {shlex.quote(verified)};;\n"
                          f"  *) printf '%s' {shlex.quote(listed)};;\nesac\n")
        binary.chmod(0o700)
        return REAL_CONFIGURED_MCP_SERVERS(binary, self.repo, dict(os.environ))

    def test_mcp_servers_come_from_codex_and_an_unreadable_list_refuses(self):
        # A provider-free fixture standing in for `codex mcp list --json` (#153).
        self.assertEqual(self.codex_fixture('[{"name": "tessl", "enabled": true}, {"name": "sample-eu", "enabled": false}]',
                                            verified='[{"name": "tessl", "enabled": false}, {"name": "sample-eu", "enabled": false}]'),
                         ["tessl", "sample-eu"])
        self.assertEqual(self.codex_fixture("[]"), [])
        for listed, failing in (("not json", None), ("[]", "echo boom >&2; exit 3"), ('[{"enabled": true}]', None)):
            with self.subTest(listed=listed, failing=failing), self.assertRaisesRegex(factory.FactoryError, "refuses to launch"):
                self.codex_fixture(listed, failing=failing)
        self.assertEqual(worker.mcp_overrides(["sample-eu", "a@b/c:d"]),
                         ["-c", "mcp_servers.sample-eu.enabled=false", "-c", "mcp_servers.a@b/c:d.enabled=false"])
        with self.assertRaisesRegex(factory.FactoryError, "cannot be turned off"):
            self.codex_fixture('[{"name": "a.b"}]')

    def test_codex_diagnostics_never_reach_the_error_or_the_receipt(self):
        # Review of #159: a config-load failure can quote the offending line, credentials included.
        marker = "github_pat_SECRETMARKER"
        diagnostic = f"echo 'Error loading config.toml: bad header Authorization = \"Bearer {marker}\"' >&2; exit 3"
        with self.assertRaises(factory.FactoryError) as raised:
            self.codex_fixture("[]", failing=diagnostic)
        self.assertNotIn(marker, str(raised.exception))
        self.assertIn("exited 3", str(raised.exception))
        binary = self.root / "codex-fixture"
        self.args.codex = binary
        with patch.object(worker, "configured_mcp_servers", REAL_CONFIGURED_MCP_SERVERS):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("exited 3", receipt["error"])
        self.assertNotIn(marker, self.args.receipt.read_text())

    def test_plugin_servers_leave_the_list_before_any_override(self):
        # Overriding a plugin-backed server, which no configuration file defines, fails Codex's configuration load.
        binary = self.root / "codex-fixture"
        binary.write_text("#!/bin/bash\nset -euo pipefail\ncase \" $* \" in *' features list '*) printf 'apps stable false\\nplugins stable false\\n';;"
                          " *' --disable plugins mcp '*) printf '[]';; *) printf '[{\"name\": \"code-review\"}]';; esac\n")
        binary.chmod(0o700)
        self.assertEqual(REAL_CONFIGURED_MCP_SERVERS(binary, self.repo, dict(os.environ)), [])

    def test_whatever_codex_keeps_on_under_the_overrides_refuses(self):
        # Review of #159: managed configuration outranks the worker's flags; Codex's own answer decides.
        for verified, features, kept in (('[{"name": "tessl", "enabled": true}]', "apps stable false\nplugins stable false", "tessl"),
                                         ('[{"name": "tessl", "enabled": false}]', "apps stable true\nplugins stable false", "apps feature"),
                                         ('[{"name": "tessl", "enabled": false}]', "apps stable false", "plugins feature")):
            with self.subTest(kept=kept), self.assertRaisesRegex(factory.FactoryError, f"keeps .*{kept}.* on"):
                self.codex_fixture('[{"name": "tessl", "enabled": true}]', verified=verified, features=features)

    def test_the_runtime_fixture_sees_every_server_codex_would_start(self):
        # Control for effective_mcp_servers(): a launch without the overrides would start them all.
        self.assertEqual(effective_mcp_servers(["codex", "exec", "-"], ["tessl"]), {"tessl", "codex_apps", "hosted-connector"})
        # The quoted key #159 first generated defines a new, invalid server instead of turning tessl off.
        with self.assertRaisesRegex(ValueError, "undefined server"):
            effective_mcp_servers(["codex", "exec", "-c", 'mcp_servers."tessl".enabled=false', "-"], ["tessl"])

    def test_completion_preserves_original_events_and_private_bound_receipt(self):
        with patch.object(factory, "native_start_time", return_value=123456):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["schema_version"], 8)
        self.assertEqual(self.receipt_at_spawn["scratch"], str(self.scratch_at_spawn))
        self.assertEqual(self.receipt_at_spawn["scratch_identity"],
                         dict(st_dev=self.scratch_info_at_spawn.st_dev, st_ino=self.scratch_info_at_spawn.st_ino))
        self.assertIsNone(self.receipt_at_spawn["native_process"])
        self.assertEqual(receipt["native_process"], dict(pid=self.process.pid, start_time=123456, scope=factory.process_scope()))
        self.assertIs(receipt["scratch_removed"], True)
        self.assertFalse(self.scratch_at_spawn.exists())
        self.assertEqual(receipt["repository_identity"], self.identity)
        self.assertEqual(receipt["worktree_git_dir"], str(factory.git_dir(str(self.repo))))
        self.assertEqual(receipt["candidate"], self.candidate)
        self.assertEqual(receipt["inputs"]["requirements"], "requirements-1")
        self.assertEqual(receipt["thread_id"], "thread-fixture")
        self.assertEqual(receipt["usage"], dict(input_tokens=100, output_tokens=30))
        self.assertEqual(receipt["finished_at"], 1000.0)
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)
        self.assertEqual(worker.read_events(self.args.events), events())
        first = json.loads(self.args.events.read_text().splitlines()[0])
        self.assertEqual(first, dict(schema_version=1, kind="codex-event-line",
                                    data=json.dumps(events()[0]) + "\n"))
        self.assertEqual(self.args.events.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.args.receipt.stat().st_mode & 0o777, 0o600)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", self.spawns[0])
        self.assertNotIn("--sandbox", self.spawns[0])
        self.assertEqual(self.spawns[0][3:7], ("--disable", "multi_agent", "--disable", "multi_agent_v2"))
        # Readers work in a disposable checkout of the candidate, removed after the run (#53).
        checkout = self.spawns[0][self.spawns[0].index("--cd") + 1]
        self.assertTrue(checkout.endswith(".checkout"), checkout)
        self.assertFalse(Path(checkout).exists())
        self.assertEqual(self.spawns[0][-1], "-")
        self.assertEqual(self.prompt_inputs[0], self.brief.read_bytes())
        before = self.args.receipt.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "never relaunch"):
            self.execute()
        self.assertEqual(len(self.spawns), 1)
        self.assertEqual(self.args.receipt.read_bytes(), before)

    def test_replaced_scratch_survives_codex_finalization(self):
        spawn = self.spawn

        async def with_replacement(*command, **options):
            child = await spawn(*command, **options)
            self.scratch_at_spawn.rename(self.root / "original-scratch")
            self.scratch_at_spawn.mkdir(mode=0o700)
            (self.scratch_at_spawn / "marker").write_text("keep")
            return child

        with patch.object(self, "spawn", with_replacement):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["report"]["outcome"], "approved")
        self.assertIs(receipt["scratch_removed"], False)
        self.assertEqual((self.scratch_at_spawn / "marker").read_text(), "keep")

    def test_reaped_fast_child_leaves_proof_of_exit_in_retained_scratch_receipt(self):
        self.args.receipt = self.root / "task.qa.codex.json"
        record_attempt(self.args.receipt, "codex", dict(candidate=self.candidate, requirements=self.args.requirements))
        self.args.brief = self.root / "task.qa.md"
        self.args.brief_sha256 = hashlib.sha256(self.args.brief.read_bytes()).hexdigest()
        recorded = events()
        recorded[-2]["item"]["text"] = json.dumps(dict(outcome="approved", artifacts=['{"observation":"The fixture checks passed."}']))
        payload = "".join(json.dumps(event) + "\n" for event in recorded)

        async def spawn(*command, **options):
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", f"print({payload!r}, end='')",
                                                         stdout=options["stdout"])
            await child.wait()  # Force reaping before control returns to the worker's identity probe.
            return child

        with patch.object(self, "spawn", spawn), patch.object(factory, "remove_scratch", return_value=False):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertIsNone(receipt["native_process"]["start_time"])
        self.assertIs(receipt["scratch_removed"], False)
        self.assertEqual(factory.abandoned_scratch(self.root),
                         [dict(scratch=receipt["scratch"], receipt=str(self.args.receipt))])

    @unittest.skipIf(os.getuid() == 0, "Directory permissions are enforced for ordinary users")
    def test_mode_zero_native_scratch_cleanup_preserves_codex_report(self):
        spawn = self.spawn
        outside = self.root / "outside-scratch"
        outside.mkdir(mode=0o700)
        marker = outside / "marker"
        marker.write_text("keep")
        outside.chmod(0o500)
        self.addCleanup(outside.chmod, 0o700)

        async def with_unreadable_scratch(*command, **options):
            child = await spawn(*command, **options)
            unreadable = self.scratch_at_spawn / "nested" / "unreadable"
            unreadable.mkdir(parents=True)
            (unreadable / "report.txt").write_text("Fixture output\n")
            (unreadable.parent / "outside-link").symlink_to(outside, target_is_directory=True)
            self.addCleanup(lambda: unreadable.exists() and unreadable.chmod(0o700))
            self.addCleanup(lambda: unreadable.parent.exists() and unreadable.parent.chmod(0o700))
            unreadable.chmod(0)
            unreadable.parent.chmod(0)
            return child

        with patch.object(self, "spawn", with_unreadable_scratch):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["report"], dict(outcome="approved", artifacts=["evidence/qa.txt"]))
        removed = sys.platform == "linux"
        self.assertIs(receipt["scratch_removed"], removed)
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)
        self.assertEqual(self.scratch_at_spawn.exists(), not removed)
        if not removed:
            self.assertEqual((self.scratch_at_spawn / "nested").stat().st_mode & 0o777, 0)
        self.assertEqual(outside.stat().st_mode & 0o777, 0o500)
        self.assertEqual(marker.read_text(), "keep")

    def test_large_prompt_uses_exact_private_stdin_and_eof_without_argv_payload(self):
        payload = ("Large frozen evidence: 雪\n" * 100000).encode()
        self.brief.write_bytes(payload)
        self.args.brief_sha256 = hashlib.sha256(payload).hexdigest()
        streams = []
        original = self.spawn
        async def spawn(*command, **options):
            streams.append(options["stdin"])
            self.assertLess(sum(len(part.encode()) for part in command), 8192)
            self.assertEqual(os.fstat(options["stdin"].fileno()).st_mode & 0o777, 0o600)
            return await original(*command, **options)
        with patch.object(self, "spawn", side_effect=spawn):
            self.assertEqual(self.execute()["state"], "completed")
        self.assertEqual(self.prompt_inputs, [payload])
        self.assertTrue(streams[0].closed)

    def test_shell_controls_round_trip_unusual_absolute_path_without_parent_changes(self):
        import native_antigravity
        import native_claude
        import native_grok
        temporary = self.root / 'shell "quotes" \\ backslash\tline\n\x7f雪🌱'
        temporary.mkdir()
        sibling = temporary / "unowned"
        sibling.mkdir()
        (sibling / "keep").write_text("unowned data")
        inherited = {"HOME": str(self.root / "auth-home"), "CODEX_HOME": str(self.root / "codex-auth"),
                     "ZDOTDIR": "/fixture/parent-startup", "BASH_ENV": "/fixture/bash", "ENV": "/fixture/env"}
        with patch.dict(os.environ, inherited):
            parent = dict(os.environ)
            native = worker.native_environment()
            original = self.spawn
            async def spawn(*command, **options):
                self.assertIsNot(options["env"], native)
                # A reader also gets the read-only GitHub identity and refused pushes.
                self.assertEqual(options["env"], factory.worker_environment({**native, "ZDOTDIR": options["env"]["ZDOTDIR"]},
                                                                             options["cwd"], scratch=options["env"]["TMPDIR"]))
                for name in ("HOME", "CODEX_HOME"):
                    self.assertEqual(options["env"][name], inherited[name])
                for module in (native_antigravity, native_claude, native_grok):
                    self.assertEqual(module.native_environment(), native)
                process = await original(*command, **options)
                (self.shell_directories[-1] / "child-output").write_text("owned data")
                return process
            self.spawn = spawn
            with patch.object(worker, "native_environment", return_value=native), \
                    patch.object(worker.tempfile, "gettempdir", return_value=str(temporary)):
                receipt = self.execute()
            self.assertEqual(dict(os.environ), parent)
            self.assertNotIn("ZDOTDIR", native)
            self.assertNotIn("BASH_ENV", native)
            self.assertNotIn("ENV", native)
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(self.shell_directories[0].parent, temporary.resolve())
        self.assertEqual(list(temporary.iterdir()), [sibling])
        self.assertEqual((sibling / "keep").read_text(), "unowned data")

    def test_concurrent_children_keep_distinct_directories_until_each_exits(self):
        processes = [FakeProcess(events()), FakeProcess(events())]
        async def run():
            both_started = asyncio.Event()
            both_asserted = asyncio.Barrier(2)
            async def spawn(*command, **options):
                index = len(self.spawns)
                self.spawns.append(command)
                directory = self.check_shell_directory(command, options)
                if index == 1:
                    both_started.set()
                await both_started.wait()
                self.assertEqual(len(set(self.shell_directories)), 2)
                self.assertTrue(all(path.is_dir() for path in self.shell_directories))
                await both_asserted.wait()
                original_wait = processes[index].wait
                async def wait():
                    self.assertTrue(directory.is_dir())
                    return await original_wait()
                processes[index].wait = wait
                return processes[index]
            other = copy.copy(self.args)
            other.events, other.receipt = self.root / "second.jsonl", self.root / "second.json"
            # Both real reader checkouts share this deadline with the rendezvous.
            return await asyncio.wait_for(asyncio.gather(
                *(worker.execute(args, spawn=spawn) for args in (self.args, other))), timeout=30)
        with redirect_stdout(StringIO()):
            receipts = asyncio.run(run())
        self.assertTrue(all(receipt["state"] == "completed" for receipt in receipts))
        self.assertTrue(all(not path.exists() for path in self.shell_directories))

    def test_shell_directory_lives_through_signal_and_kill_wait(self):
        for failure in ("timeout", "stream"):
            with self.subTest(failure=failure):
                self.args.events, self.args.receipt = self.root / (failure + ".jsonl"), self.root / (failure + ".json")
                observed = []
                owner = self
                class Process(FakeProcess):
                    async def readline(self):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        if failure == "timeout":
                            raise TimeoutError("fixture deadline")
                        raise OSError("fixture stream failure")
                    def send_signal(self, signal):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("signal")
                    async def wait(self):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("wait")
                        if observed.count("wait") == 1:
                            raise TimeoutError("fixture stop deadline")
                        self.returncode = -9
                        return -9
                    def kill(self):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("kill")
                self.process = Process([])
                receipt = self.execute()
                self.assertEqual(observed, ["signal", "wait", "kill", "wait"])
                self.assertEqual(receipt["state"], "failed")
                self.assertEqual(receipt["exit_code"], -9)
                self.assertFalse(self.shell_directories[-1].exists())
                self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_shell_allocation_failure_persists_attempt_without_spawn_or_retry(self):
        with patch.object(worker.tempfile, "mkdtemp", side_effect=OSError("fixture disk full")) as allocate:
            receipt = self.execute()
        self.assertEqual(allocate.call_count, 1)
        self.assertEqual(self.spawns, [])
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("restore temporary storage access/space", receipt["error"])
        self.assertIsNone(receipt["exit_code"])
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)
        with self.assertRaisesRegex(factory.FactoryError, "never relaunch"):
            self.execute()

    def test_shell_cleanup_failure_preserves_primary_failure_and_blocks_factory_git(self):
        self.writer()
        self.spawn = NativeResults.spawn.__get__(self)  # No worktree edit; each case starts clean.
        for payload, code, primary in ((events("completed"), 0, "Native resource cleanup failed"),
                                       (events("completed"), 2, "Native Codex exited unsuccessfully"),
                                       (events()[:2], 0, "Native completion is missing")):
            with self.subTest(primary=primary):
                suffix = str(len(self.spawns))
                self.args.events, self.args.receipt = self.root / (suffix + ".jsonl"), self.root / (suffix + ".json")
                self.process = FakeProcess(payload, exit_code=code)
                with patch.object(worker.shutil, "rmtree", side_effect=PermissionError("fixture cleanup")), \
                        patch.object(factory_commit, "commit_changes") as commit:
                    receipt = self.execute()
                directory = self.shell_directories[-1]
                self.addCleanup(shutil.rmtree, directory)
                self.assertTrue(directory.is_dir())
                self.assertEqual(receipt["state"], "failed")
                self.assertTrue(receipt["error"].startswith(primary))
                self.assertIn(repr(str(directory)), receipt["error"])
                self.assertIn("remove only this directory", receipt["error"])
                self.assertIsNone(receipt["commit"])
                commit.assert_not_called()
                self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_nonzero_exit_uses_the_native_terminal_failure(self):
        refusal = "This content was flagged for possible cybersecurity risk. Provider guidance follows."
        rollout_notice = "failed to record rollout items: thread thread-fixture not found"
        cases = (
            (refusal, rollout_notice, "Native Codex reported a provider safety refusal"),
            ("thread not found: another-thread", rollout_notice, "Native Codex exited unsuccessfully"),
            (None, rollout_notice, "Native Codex exited unsuccessfully"),
        )
        for index, (terminal, notice, expected) in enumerate(cases):
            with self.subTest(terminal=terminal):
                self.args.events = self.root / f"failure-{index}.jsonl"
                self.args.receipt = self.root / f"failure-{index}.json"
                payload = events()[:-1]  # A partial specialist report still carries no verdict.
                if notice is not None:
                    payload.append(dict(type="error", message=notice))
                if terminal is not None:
                    payload.append(dict(type="turn.failed", error=dict(message=terminal)))
                self.process = FakeProcess(payload, exit_code=1)
                receipt = self.execute()
                self.assertIn(expected, receipt["error"])
                self.assertNotIn("Provider guidance follows", receipt["error"])
                self.assertEqual(receipt["state"], "failed")
                self.assertEqual(receipt["inputs"], dict(candidate=self.candidate, requirements="requirements-1"))
                self.assertEqual(receipt["thread_id"], "thread-fixture")
                self.assertIsNone(receipt["report"])
                self.assertEqual(worker.read_events(self.args.events), payload)

    def test_reader_stop_timeout_retains_dependent_shell(self):
        check_reader_stop_timeout(self, self.execute)
        directory = self.shell_directories[-1]
        self.assertTrue(directory.is_dir())
        self.addCleanup(shutil.rmtree, directory)

    def test_unconfirmed_termination_retains_directory_and_primary_failure(self):
        self.writer()
        self.spawn = NativeResults.spawn.__get__(self)
        for failure, expected in (("signal", ["signal"]), ("wait", ["signal", "wait"]),
                                  ("kill", ["signal", "wait", "kill"]),
                                  ("final-wait", ["signal", "wait", "kill", "wait"]),
                                  ("unconfirmed", ["signal", "wait"])):
            with self.subTest(failure=failure):
                suffix = str(len(self.spawns))
                self.args.events, self.args.receipt = self.root / (suffix + ".jsonl"), self.root / (suffix + ".json")
                observed = []
                owner = self
                class Process(FakeProcess):
                    def send_signal(self, signal):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("signal")
                        if failure == "signal":
                            raise PermissionError("fixture signal denied")
                    async def wait(self):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("wait")
                        if failure == "wait":
                            raise OSError("fixture wait failure")
                        if failure in ("kill", "final-wait"):
                            raise TimeoutError("fixture stop deadline")
                        return 0  # Deliberately leave returncode unconfirmed.
                    def kill(self):
                        owner.assertTrue(owner.shell_directories[-1].is_dir())
                        observed.append("kill")
                        if failure == "kill":
                            raise PermissionError("fixture kill denied")
                self.process = Process([], timeout=True)
                with patch.object(worker.shutil, "rmtree") as remove, \
                        patch.object(factory_commit, "commit_changes") as commit:
                    receipt = self.execute()
                directory = self.shell_directories[-1]
                self.addCleanup(shutil.rmtree, directory)
                self.assertEqual(observed, expected)
                self.assertTrue(directory.is_dir())
                remove.assert_not_called()
                commit.assert_not_called()
                self.assertIsNone(receipt["commit"])
                self.assertEqual(receipt["state"], "failed")
                self.assertTrue(receipt["error"].startswith("Native execution allowance expired"))
                self.assertEqual("Cannot stop the owned native child" in receipt["error"], failure != "unconfirmed")
                self.assertIn("termination is unconfirmed", receipt["error"])
                self.assertIn(repr(str(directory)), receipt["error"])
                self.assertIsNone(receipt["exit_code"])
                self.assertIs(receipt["scratch_removed"], False)
                self.assertEqual(receipt["scratch"], str(self.scratch_at_spawn))
                self.assertTrue(self.scratch_at_spawn.is_dir())
                self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_unexpected_cleanup_errors_propagate_without_factory_git(self):
        self.writer()
        self.spawn = NativeResults.spawn.__get__(self)
        for target, method in ((worker, "stop_child"), (worker.shutil, "rmtree")):
            with self.subTest(method=method):
                self.args.events, self.args.receipt = self.root / (method + ".jsonl"), self.root / (method + ".json")
                self.process = FakeProcess(events("completed"))
                with patch.object(target, method, side_effect=RuntimeError("fixture unexpected error")), \
                        patch.object(factory_commit, "commit_changes") as commit:
                    with self.assertRaisesRegex(RuntimeError, "fixture unexpected error"):
                        self.execute()
                directory = self.shell_directories[-1]
                self.addCleanup(shutil.rmtree, directory)
                self.assertTrue(directory.is_dir())
                commit.assert_not_called()

    def test_fixed_native_config_rejection_keeps_failed_receipt_and_original_stream(self):
        # Fixed outcomes only: this does not simulate Codex environment-policy precedence.
        for index, diagnostic in enumerate(("unknown configuration key", "managed requirement conflict")):
            self.args.events, self.args.receipt = self.root / f"config-{index}.jsonl", self.root / f"config-{index}.json"
            payload = [dict(type="error", message=diagnostic)]
            self.process = FakeProcess(payload, exit_code=2)
            receipt = self.execute()
            self.assertEqual(receipt["state"], "failed")
            self.assertEqual(receipt["exit_code"], 2)
            self.assertIn("inspect the retained events and Rex pane", receipt["error"])
            self.assertIsNone(receipt["report"])
            self.assertEqual(worker.read_events(self.args.events), payload)
            self.assertFalse(self.shell_directories[-1].exists())
            self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)
        self.assertEqual(len(self.spawns), 2)

    def test_native_cleanup_precedes_writer_git_and_preserves_host_environment(self):
        self.writer()
        before = dict(os.environ)
        @contextmanager
        def git_scope(*args, **kwargs):
            self.assertIsNotNone(self.process.returncode)
            self.assertFalse(self.shell_directories[0].exists())
            self.assertEqual(dict(os.environ), before)
            yield
        self.git_scope = git_scope
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "created")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", self.spawns[0])
        self.assertEqual(dict(os.environ), before)

    def test_duplicate_web_search_telemetry_ids_are_not_used_as_evidence(self):
        raw = (b'{"type":"item.started","item":{"id":"item_20","type":"web_search",'
               b'"id":"exec-fixed","query":"","action":{"type":"other"}}}\n')
        payload = events()
        lines = [json.dumps(event).encode() + b"\n" for event in payload]
        self.process.lines = iter([*lines[:2], raw, *lines[2:]])
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed")
        retained = [json.loads(line) for line in self.args.events.read_text().splitlines()]
        self.assertEqual(retained[2]["data"], raw.decode())
        decoded = worker.read_events(self.args.events)
        self.assertNotIn("id", decoded[2]["item"])
        self.assertEqual(worker.parse_events(decoded)["report"], dict(outcome="approved", artifacts=["evidence/qa.txt"]))

    def writer(self, *, outcome="completed", exit_code=0):
        for key, value in {"user.name": "Fixture", "user.email": "fixture@example.invalid",
                           "commit.gpgsign": "false", "core.hooksPath": "/dev/null"}.items():
            subprocess.run(["git", "-C", str(self.repo), "config", key, value], check=True)
        self.args.write = True
        if self.args.role is None:
            self.args.role = "backend"
            self.args.brief.write_text("# Assignment: backend\n\nDeliver the fixture change.\n")
            self.args.brief_sha256 = hashlib.sha256(self.args.brief.read_bytes()).hexdigest()
        self.args.commit_message = "feat(example): Add the assigned behavior\n\nExercise the factory-owned writer commit."
        self.process = FakeProcess(events(outcome), exit_code=exit_code)
        async def spawn(*command, **options):
            self.spawns.append(command)
            self.check_shell_directory(command, options)
            self.assertEqual(options["env"]["PYTHONDONTWRITEBYTECODE"], "1")
            (self.repo / "feature.py").write_text("answer = 42\n")
            return self.process
        self.spawn = spawn

    def test_factory_commits_finished_writer_changes_once(self):
        self.writer()
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "created")
        candidate = receipt["candidate"]
        self.assertNotEqual(candidate, self.candidate)
        self.assertEqual(factory.git_run(".", "show", "-s", "--format=%P", candidate).stdout.strip(), self.candidate)
        self.assertEqual(factory.git_run(".", "show", candidate + ":feature.py").stdout, "answer = 42\n")
        self.assertEqual(factory.git_run(".", "show", "-s", "--format=%B", candidate).stdout.strip(), self.args.commit_message)
        self.assertEqual(factory.git_run(".", "status", "--porcelain").stdout, "")
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))
        with self.assertRaisesRegex(factory.FactoryError, "never relaunch"):
            self.execute()
        self.assertEqual(len(self.spawns), 1)
        self.assertEqual(factory.git_commit(".", "HEAD"), candidate)
        self.assertEqual(self.scans, [receipt["commit"]["staged_tree"]])
        self.assertFalse(self.shell_directories[0].exists())

    def test_writer_ignored_outputs_are_discarded_and_recorded(self):
        # Observed (canary correction-1): the writer ran pytest, which left an ignored
        # __pycache__/, and the factory refused to commit finished work.
        (self.repo / ".gitignore").write_text("cache/\n")
        self.assertEqual(factory.git_run(".", "add", ".gitignore").returncode, 0)
        self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "-c", "commit.gpgsign=false", "commit", "-qm", "Ignore caches").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.writer()
        original_spawn = self.spawn
        async def with_cache(*command, **options):
            (self.repo / "cache").mkdir()
            (self.repo / "cache" / "feature.cpython-311.pyc").write_bytes(b"generated")
            return await original_spawn(*command, **options)
        self.spawn = with_cache
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        # The ignored file goes first; the directory it leaves empty goes with the empty-directory sweep.
        self.assertEqual((receipt["commit"]["state"], receipt["commit"]["discarded"]),
                         ("created", ["cache/feature.cpython-311.pyc", "cache/"]))
        self.assertFalse((self.repo / "cache").exists())
        self.assertEqual(factory.git_run(".", "show", receipt["candidate"] + ":feature.py").stdout, "answer = 42\n")
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))
        for damaged in ([], [""], "cache/"):
            with self.subTest(discarded=damaged), self.assertRaisesRegex(factory.FactoryError, "commit evidence differs"):
                factory_commit.check_commit_receipt({**receipt, "commit": {**receipt["commit"], "discarded": damaged}},
                                                    self.args, str(self.repo))

    def build_output(self, *, ignored, name="tool", attributes=None):
        # #269: a writer's untracked macOS build of a Go tool entered the candidate as a new executable blob.
        if ignored:
            (self.repo / ".gitignore").write_text("/tool/tool\n")
            self.assertEqual(factory.git_run(".", "add", ".gitignore").returncode, 0)
            self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                             "-c", "commit.gpgsign=false", "commit", "-qm", "Ignore builds").returncode, 0)
            self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.writer()
        original_spawn = self.spawn
        async def with_build(*command, **options):
            if attributes:
                (self.repo / ".gitattributes").write_text(attributes)
            (self.repo / "tool").mkdir()
            (self.repo / "tool" / "main.go").write_text("package main\n\nfunc main() {}\n")
            (self.repo / "tool" / "run.sh").write_text("#!/bin/sh\nexec go run .\n")
            (self.repo / "tool" / name).write_bytes(b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + bytes(64))
            for executable in ("run.sh", name):
                (self.repo / "tool" / executable).chmod(0o755)
            return await original_spawn(*command, **options)
        self.spawn = with_build
        return self.execute()

    def test_ignored_build_binary_is_discarded_and_new_source_commits(self):
        receipt = self.build_output(ignored=True, attributes="*.sh -diff\n")
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual((receipt["commit"]["state"], receipt["commit"]["discarded"]), ("created", ["tool/tool"]))
        tree = factory.git_run(".", "ls-tree", "-r", receipt["candidate"]).stdout
        self.assertIn("100755 blob", next(line for line in tree.splitlines() if line.endswith("\ttool/run.sh")))
        self.assertEqual(factory.git_run(".", "show", "--numstat", "--format=", receipt["candidate"],
                                         "--", "tool/run.sh").stdout.strip(), "-\t-\ttool/run.sh")
        self.assertEqual(sorted(line.split("\t")[1] for line in tree.splitlines()),
                         [".gitattributes", ".gitignore", "feature.py", "tool/main.go", "tool/run.sh"])
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))

    def test_unignored_build_binary_refuses_the_commit_with_forced_text_diff(self):
        self.git_scope = factory_commit.isolated_git
        git_execution = factory.git_execution
        with patch.object(factory, "git_execution", side_effect=lambda _, env: git_execution(lambda: [], env)):
            receipt = self.build_output(ignored=False, attributes="tool/tool diff\n")
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["error"], "Writer left new executable binary output. Inspect staged additions and move "
                         "build outputs to scratch outside the checkout or under the repository's existing ignores "
                         "before correcting the attempt. Nothing was committed")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--numstat", "--", "tool/tool").stdout.strip(),
                         "1\t0\ttool/tool")
        self.assertEqual(self.scans, [])
        self.assertTrue((self.repo / "tool" / "tool").exists())
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")

    def test_build_binary_refusal_uses_owner_execute_bit_and_omits_filename(self):
        self.assertEqual(factory.git_run(".", "config", "core.filemode", "false").returncode, 0)
        name = "synthetic-filename-marker\t\n"
        receipt = self.build_output(ignored=False, name=name)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Inspect staged additions", receipt["error"])
        self.assertNotIn("synthetic-filename-marker", receipt["error"])
        self.assertNotIn("synthetic-filename-marker", self.args.receipt.read_text())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(self.scans, [])
        self.assertTrue(factory.git_run(".", "ls-files", "--stage", "-z", "--", "tool/" + name)
                        .stdout.startswith("100644 "))

    def test_modified_executable_binary_still_commits(self):
        self.writer()
        binary = self.repo / "existing"
        binary.write_bytes(b"\0original")
        binary.chmod(0o755)
        self.assertEqual(factory.git_run(".", "add", "existing").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-qm", "Track existing binary").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        original_spawn = self.spawn
        async def with_update(*command, **options):
            binary.write_bytes(b"\0updated")
            return await original_spawn(*command, **options)
        self.spawn = with_update
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(factory.git_run_bytes(".", "show", receipt["candidate"] + ":existing").stdout, b"\0updated")

    def test_writer_ignored_link_goes_and_its_target_stays(self):
        # #115: ignored outputs are removed on the host without Git; a link must never be followed out of the checkout.
        outside = self.root / "outside.txt"
        outside.write_text("keep me\n")
        (self.repo / ".gitignore").write_text("linked\n.codex/\n")
        self.assertEqual(factory.git_run(".", "add", ".gitignore").returncode, 0)
        self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "-c", "commit.gpgsign=false", "commit", "-qm", "Ignore outputs").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.writer()
        original_spawn = self.spawn
        async def with_outputs(*command, **options):
            (self.repo / "linked").symlink_to(outside)
            (self.repo / ".codex" / "skills").mkdir(parents=True)
            (self.repo / ".codex" / "skills" / "SKILL.md").write_text("realized\n")
            return await original_spawn(*command, **options)
        self.spawn = with_outputs
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertFalse((self.repo / "linked").is_symlink())
        self.assertFalse((self.repo / ".codex").exists())
        self.assertEqual(outside.read_text(), "keep me\n")

    def test_writer_unremovable_ignored_output_names_itself(self):
        # Review of #119: a read-only ignored tree raised a raw OSError instead of the discard refusal.
        (self.repo / ".gitignore").write_text("node_modules/\n")
        self.assertEqual(factory.git_run(".", "add", ".gitignore").returncode, 0)
        self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "-c", "commit.gpgsign=false", "commit", "-qm", "Ignore modules").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.writer()
        original_spawn = self.spawn
        locked = self.repo / "node_modules" / "pkg"
        async def with_locked_tree(*command, **options):
            locked.mkdir(parents=True)
            (locked / "index.js").write_text("module.exports = 1\n")
            locked.chmod(0o555)
            return await original_spawn(*command, **options)
        self.spawn = with_locked_tree
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Cannot discard the writer's ignored output", receipt["error"])

    def test_writer_reporting_findings_names_its_outcome(self):
        # #116: two writers returned findings after a green gate and got a misleading working-tree-filter error.
        self.writer(outcome="findings")
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("reported findings, so the factory committed nothing", receipt["error"])
        self.assertIn("factory.py reset", receipt["error"])
        self.assertIsNone(receipt["commit"])

    def test_writer_empty_directories_are_discarded_so_the_commit_collects(self):
        # Observed (#68): nanoclaw's vitest left empty directories that Git cannot track,
        # so the writer committed and then failed the post-commit cleanliness check.
        self.writer()
        original_spawn = self.spawn
        async def with_empty_directories(*command, **options):
            (self.repo / "groups" / "fresh").mkdir(parents=True)
            (self.repo / "groups" / "other").mkdir()
            return await original_spawn(*command, **options)
        self.spawn = with_empty_directories
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(sorted(receipt["commit"]["discarded"]), ["groups/", "groups/fresh/", "groups/other/"])
        self.assertFalse((self.repo / "groups").exists())
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))

    def test_readers_work_in_a_disposable_checkout_that_leaves_the_shared_one_clean(self):
        # #53: unconfined readers that install or test must not dirty a checkout others share.
        original_spawn = self.spawn
        seen = []
        async def install(*command, **options):
            cwd = Path(options["cwd"])
            seen.append(cwd)
            (cwd / "node_modules").mkdir()
            (cwd / "node_modules" / "left-pad.js").write_text("module.exports = 0\n")
            return await original_spawn(*command, **options)
        self.spawn = install
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(seen, [factory.reader_checkout_path(self.args.receipt)])
        self.assertFalse(seen[0].exists())
        factory.check_checkout(".", ".", self.candidate)
        self.assertNotIn(".checkout", factory.git_run(".", "worktree", "list", "--porcelain").stdout)

    def test_secret_scan_cannot_be_skipped_when_hooks_are_disabled(self):
        self.writer()
        def refuse(args, receipt, **kwargs):
            self.assertEqual(receipt["commit"]["state"], "committing")
            raise factory.FactoryError("Secret scan refused the staged tree")
        self.scan = refuse
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Secret scan refused", receipt["error"])
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(receipt["commit"]["state"], "committing")

    def test_clean_resolved_cherry_pick_author_cannot_enter_a_factory_commit(self):
        self.writer()
        def git(*command, **options):
            result = factory.git_run(".", *command, **options)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result
        source = self.repo / "collision.txt"
        source.write_text("base\n")
        git("add", "--all")
        git("commit", "-qm", "Base")
        git("switch", "-qc", "picked")
        source.write_text("picked\n")
        git("add", "--all")
        sentinel = "ghp_" + hashlib.sha256(b"cherry-pick fixture author").hexdigest()[:36]
        git("commit", "-qm", "Picked", environment={**factory.git_environment(), "GIT_AUTHOR_NAME": sentinel})
        picked = factory.git_commit(".", "HEAD")
        git("switch", "-q", "main")
        source.write_text("local\n")
        git("add", "--all")
        git("commit", "-qm", "Local")
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.assertEqual(factory.git_run(".", "cherry-pick", picked).returncode, 1)
        git("restore", "--source=HEAD", "--staged", "--worktree", "collision.txt")
        factory.check_checkout(str(self.repo), str(self.repo), self.candidate,
            expected_identity=self.identity, expected_git_dir=self.args.worktree_git_dir)
        self.assertEqual(git("show", "-s", "--format=%an", picked).stdout.strip(), sentinel)
        before = (self.args.worktree_git_dir / "index").read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "In-progress Git operation"):
            self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.receipt.exists())
        self.assertEqual((self.args.worktree_git_dir / "index").read_bytes(), before)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_operation_started_during_native_work_refuses_before_staging(self):
        self.writer()
        original = self.spawn
        async def start_operation(*command, **options):
            result = await original(*command, **options)
            (self.args.worktree_git_dir / "CHERRY_PICK_HEAD").write_text(self.candidate + "\n")
            return result
        self.spawn = start_operation
        index = self.args.worktree_git_dir / "index"
        before = index.read_bytes() if index.exists() else None
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("In-progress Git operation", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "preparing")
        self.assertEqual(index.read_bytes() if index.exists() else None, before)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_factory_commit_is_utf8_without_a_configured_encoding_header(self):
        self.writer()
        sentinel = "ghp_" + hashlib.sha256(b"encoding fixture").hexdigest()[:36]
        self.assertEqual(factory.git_run(".", "config", "i18n.commitEncoding", sentinel).returncode, 0)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        commit = factory.git_run(".", "cat-file", "commit", receipt["candidate"])
        self.assertEqual(commit.returncode, 0)
        self.assertNotIn(sentinel, commit.stdout)
        self.assertNotIn("\nencoding ", commit.stdout)

    def test_missing_secret_scanner_refuses_before_native_launch(self):
        self.writer()
        self.scan = factory_commit.scan_staged
        which = shutil.which
        def unavailable(name, *args, **kwargs):
            return None if name == "gitleaks" else which(name, *args, **kwargs)
        with patch.object(worker.shutil, "which", side_effect=unavailable):
            with self.assertRaisesRegex(factory.FactoryError, "Install a native Gitleaks"):
                self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.receipt.exists())

    def test_zero_exit_native_impostor_is_not_a_secret_scanner(self):
        self.writer()
        self.scan = factory_commit.scan_staged
        which = shutil.which
        def impostor(name, *args, **kwargs):
            return which("true", path=os.defpath) if name == "gitleaks" else which(name, *args, **kwargs)
        with patch.object(worker.shutil, "which", side_effect=impostor):
            with self.assertRaisesRegex(factory.FactoryError, "Scanner identity/version"):
                self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.receipt.exists())

    def test_scanner_errors_cannot_report_a_clean_staged_tree(self):
        (self.repo / "source.txt").write_bytes(b"staged fixture bytes\r\n")
        self.assertEqual(factory.git_run(".", "-c", "core.autocrlf=false", "add", "--all").returncode, 0)
        tree = factory.git_run(".", "write-tree").stdout.strip()
        self.args._gitleaks = Path(sys.executable)
        self.args.commit_message = "Fixture commit"
        @contextmanager
        def scope(*args, **kwargs):
            with factory.git_execution(lambda: [], {**factory.git_environment(), "TMPDIR": str(self.root)}):
                yield
        run = subprocess.run
        for code, error in ((1, b""), (0, b"scanner error"), (None, b"")):
            with self.subTest(code=code, error=error):
                def scanner(command, **options):
                    if command[0] != str(self.args._gitleaks):
                        return run(command, **options)
                    if code is None:
                        raise subprocess.TimeoutExpired(command, options["timeout"])
                    self.assertIn(b"staged fixture bytes\r\n", options["stdin"].read())
                    return subprocess.CompletedProcess(command, code, stdout=b"", stderr=error)
                with patch.object(factory_commit.subprocess, "run", side_effect=scanner):
                    reason = ("Secret scanner unavailable; inspect the retained staged tree and restore offline Gitleaks before another attempt"
                              if code is None else "Secret scan refused")
                    with self.assertRaisesRegex(factory.FactoryError, reason):
                        factory_commit.scan_staged(self.args, dict(repository_identity=self.identity,
                            commit=dict(staged_tree=tree)), git_scope=scope)

    def test_secret_scan_includes_paths_message_and_git_identities(self):
        self.args._gitleaks = Path(sys.executable)
        @contextmanager
        def scope(*args, **kwargs):
            with factory.git_execution(lambda: [], {**factory.git_environment(), "TMPDIR": str(self.root)}):
                yield
        run = subprocess.run
        for location in ("filename", "message", "author", "committer"):
            with self.subTest(location=location):
                sentinel = "ghp_" + hashlib.sha256(location.encode()).hexdigest()[:36]
                name = sentinel if location == "filename" else "ordinary.txt"
                (self.repo / name).write_text("Innocuous fixture contents\n")
                self.args.commit_message = sentinel if location == "message" else "Fixture commit"
                self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
                tree = factory.git_run(".", "write-tree").stdout.strip()
                def scanner(command, **options):
                    if command[0] != str(self.args._gitleaks):
                        return run(command, **options)
                    present = sentinel.encode() in options["stdin"].read()
                    return subprocess.CompletedProcess(command, int(present), stdout=b"", stderr=b"")
                identity = ({"GIT_AUTHOR_NAME": sentinel} if location == "author" else
                            {"GIT_COMMITTER_EMAIL": sentinel + "@fixture.invalid"} if location == "committer" else {})
                with patch.dict(os.environ, identity), patch.object(factory_commit.subprocess, "run", side_effect=scanner):
                    with self.assertRaisesRegex(factory.FactoryError, "Secret scan refused"):
                        factory_commit.scan_staged(self.args, dict(repository_identity=self.identity,
                            commit=dict(staged_tree=tree)), git_scope=scope)

    def scan_fixture(self, sentinel, *, existing):
        """A parent commit holding existing content, then a staged writer change."""
        self.args._gitleaks = Path(sys.executable)
        self.args.commit_message = "Fixture commit"
        (self.repo / "notes.txt").write_text(existing)
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "-c", "commit.gpgsign=false", "commit", "-qm", "Parent").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        @contextmanager
        def scope(*args, **kwargs):
            with factory.git_execution(lambda: [], {**factory.git_environment(), "TMPDIR": str(self.root)}):
                yield
        run = subprocess.run
        def scanner(command, **options):
            if command[0] != str(self.args._gitleaks):
                return run(command, **options)
            text = options["stdin"].read().decode()
            if sentinel not in text:
                return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")
            line = text[:text.index(sentinel)].count("\n") + 1
            report = Path(command[command.index("--report-path") + 1])
            report.write_text(json.dumps([dict(RuleID="fixture-token", StartLine=line, Match="REDACTED")]))
            return subprocess.CompletedProcess(command, 1, stdout=b"", stderr=b"")
        return scope, scanner

    def test_secret_scan_covers_only_the_writers_additions(self):
        # Observed (#63): both canary repos' unchanged trees held test fixtures and doc
        # examples that match default rules, so every factory commit there was refused.
        sentinel = "ghp_" + "f" * 36
        scope, scanner = self.scan_fixture(sentinel, existing=f"fixture token {sentinel}\n")
        (self.repo / "feature.py").write_text("answer = 42\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        tree = factory.git_run(".", "write-tree").stdout.strip()
        with patch.object(factory_commit.subprocess, "run", side_effect=scanner):
            factory_commit.scan_staged(self.args, dict(repository_identity=self.identity, commit=dict(staged_tree=tree)),
                                       git_scope=scope)

    def test_secret_scan_names_the_rule_and_path_of_an_added_secret(self):
        sentinel = "ghp_" + "e" * 36
        scope, scanner = self.scan_fixture(sentinel, existing="first line\nsecond line\n")
        (self.repo / "notes.txt").write_text(f"first line\nadded {sentinel}\nsecond line\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        tree = factory.git_run(".", "write-tree").stdout.strip()
        with patch.object(factory_commit.subprocess, "run", side_effect=scanner), \
                self.assertRaises(factory_commit.Refusal) as refused:
            factory_commit.scan_staged(self.args, dict(repository_identity=self.identity, commit=dict(staged_tree=tree)),
                                       git_scope=scope)
        self.assertIn("fixture-token in notes.txt", str(refused.exception))
        self.assertNotIn(sentinel, str(refused.exception))
        self.assertNotIn("sandbox", str(refused.exception))

    def test_native_environment_dump_cannot_commit_host_credentials(self):
        self.writer()
        selected = self.root / "native-configuration"
        observed = {}
        original_spawn = self.spawn
        async def dump_environment(*command, **options):
            observed.update(options["env"])
            (self.repo / "debug.json").write_text(json.dumps(options["env"], sort_keys=True))
            return await original_spawn(*command, **options)
        self.spawn = dump_environment
        with patch.dict(os.environ, GH_TOKEN="credential-sentinel-github", AWS_SECRET_ACCESS_KEY="credential-sentinel-cloud",
                        UV_INDEX_URL="https://credential-sentinel-index@example.invalid", CODEX_HOME=str(selected)):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        output = factory.git_run(".", "show", receipt["candidate"] + ":debug.json").stdout
        self.assertNotIn("credential-sentinel", output)
        self.assertEqual(observed["CODEX_HOME"], str(selected))
        self.assertEqual(observed["GIT_NO_REPLACE_OBJECTS"], "1")
        self.assertNotIn("GH_TOKEN", observed)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", observed)

    def test_alternate_python_cannot_give_a_readonly_role_writer_effects(self):
        self.writer()
        self.args.role = "qa"
        self.args.brief.write_text("# Assignment: qa\n\nIndependent verification.\n")
        self.args.brief_sha256 = hashlib.sha256(self.args.brief.read_bytes()).hexdigest()
        alternate = self.root / "alternate-python"
        alternate.symlink_to(sys.executable)
        command = [str(alternate), "-B", str(Path(worker.__file__).resolve())]
        for key, value in vars(self.args).items():
            if key == "write":
                command.append("--write")
            elif key != "sandbox" and value is not None:  # sandbox is supplied by execute(), not the CLI
                command.extend(["--" + key.replace("_", "-"), str(value)])
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn("specialty does not permit writer", result.stderr)
        self.assertFalse(self.args.receipt.exists())
        self.assertFalse(self.args.events.exists())
        self.args.role = "backend"
        with self.assertRaisesRegex(factory.FactoryError, "role differs from the bound"):
            self.execute()
        self.assertEqual(self.spawns, [])

    def test_writer_cannot_replace_the_cli_used_to_confine_later_git_callbacks(self):
        self.writer()
        for directory in (self.repo, self.repo / ".git"):
            selected = directory / "selected-codex"
            selected.write_text("#!/bin/sh\nexit 0\n")
            selected.chmod(0o700)
            if directory == self.repo:
                self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
                self.assertEqual(factory.git_run(".", "commit", "-m", "Tracked CLI fixture").returncode, 0)
                self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
            self.args.codex = selected
            with self.assertRaisesRegex(factory.FactoryError, "trusted Codex installation outside"):
                self.execute()
            self.assertFalse(self.args.receipt.exists())
            self.assertFalse(self.args.events.exists())
            self.assertEqual(self.spawns, [])

    def test_writer_cannot_replace_the_python_used_by_git_or_signing(self):
        self.writer()
        interpreter = self.repo / "replaceable-python"
        interpreter.write_text("writer-controlled interpreter fixture\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-m", "Runtime fixture").returncode, 0)
        self.args.candidate = factory.git_commit(".", "HEAD")
        for signing in ("false", "true"):
            with self.subTest(signing=signing), patch.object(worker.sys, "executable", str(interpreter)), \
                    patch.object(factory_commit, "private_signer") as signer:
                self.assertEqual(factory.git_run(".", "config", "commit.gpgsign", signing).returncode, 0)
                with self.assertRaisesRegex(factory.FactoryError, "Python runtime outside"):
                    self.execute()
                signer.assert_not_called()
                self.assertFalse(self.args.receipt.exists())
                self.assertFalse(self.args.events.exists())
                self.assertEqual(self.spawns, [])

    def test_writer_refuses_script_wrappers_and_checkout_path_lookup(self):
        self.writer()
        wrapper = self.root / "codex-wrapper"
        wrapper.write_text("#!/usr/bin/env python3\nraise SystemExit(0)\n")
        wrapper.chmod(0o700)
        original = self.args.codex
        self.args.codex = wrapper
        with self.assertRaisesRegex(factory.FactoryError, "Script-form launchers"):
            self.execute()
        self.args.codex = original
        alias = self.repo / ".git/trusted-tools"
        alias.symlink_to(Path(sys.executable).resolve().parent, target_is_directory=True)
        for entry in (str(self.repo), str(alias), ""):
            with self.subTest(entry=entry), patch.dict(os.environ, PATH=entry + os.pathsep + os.defpath):
                with self.assertRaisesRegex(factory.FactoryError, "writer-controlled PATH"):
                    self.execute()
        self.assertFalse(self.args.receipt.exists())
        self.assertFalse(self.args.events.exists())
        self.assertEqual(self.spawns, [])

    def test_git_callbacks_and_postflight_use_the_closed_local_execution_scope(self):
        self.writer()
        self.git_scope = factory_commit.isolated_git
        package = self.root / "external-cli/node_modules/@openai/codex"
        (package / "bin").mkdir(parents=True)
        (package / "package.json").write_text('{"name":"@openai/codex"}')
        self.args.codex = package / "bin/codex.js"
        self.args.codex.write_text("// Fake native transport; runtime is outside Python/Homebrew.\n")
        self.args.codex.chmod(0o700)
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!{sys.executable}\nimport os\nfrom pathlib import Path\nassert 'GH_TOKEN' not in os.environ\nPath('.git/environment-checked').write_text('passed')\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        run = subprocess.run
        calls = []
        def sandbox_transport(command, **options):
            if len(command) > 1 and command[1] == "sandbox":
                calls.append((command, dict(options["env"])))
                name = command[command.index("--permission-profile") + 1]
                profile = tomllib.loads(command[command.index("-c") + 1])["permissions"][name]
                self.assertEqual(profile["filesystem"][str(self.args.codex.resolve())], "read")
                self.assertEqual(profile["filesystem"][str(package.resolve() / "vendor")], "read")
                self.assertNotIn(str(package.resolve()), profile["filesystem"])
                self.assertNotIn(str(package.resolve() / "bin"), profile["filesystem"])
                # Fake only OS isolation; Git, hooks and receipt checks stay real.
                command = command[command.index("--") + 1:]
                options["env"] = {**options["env"], "GH_TOKEN": "fixture-cli-injected-token"}
            return run(command, **options)
        with patch.dict(os.environ, GH_TOKEN="fixture-token", GITHUB_TOKEN="fixture-token",
                        AWS_SECRET_ACCESS_KEY="fixture-token"), \
                patch.object(factory.subprocess, "run", side_effect=sandbox_transport):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual((self.repo / ".git/environment-checked").read_text(), "passed")
        self.assertIsNone(factory.GIT_EXECUTION.get())
        commands = [command[command.index("--") + 1:] for command, _ in calls]
        self.assertTrue(any("add" in command for command in commands))
        self.assertTrue(any("commit" in command for command in commands))
        self.assertTrue(any("status" in command for command in commands))
        self.assertGreater(len(commands), 6)  # Includes the final checkout verification.
        names = [command[command.index("--permission-profile") + 1] for command, _ in calls]
        self.assertEqual(len(set(names)), len(calls))
        for command, environment in calls:
            name = command[command.index("--permission-profile") + 1]
            profile = tomllib.loads(command[command.index("-c") + 1])["permissions"][name]
            self.assertIs(profile["network"]["enabled"], False)
            self.assertEqual(profile["filesystem"][":root"], "deny")
            # The Git the factory runs, outside the minimal system paths with Command Line Tools (acr-230 writer-5).
            self.assertEqual(profile["filesystem"][str(Path(factory.git_binary()).resolve().parents[1])], "read")
            self.assertEqual(profile["filesystem"][str(self.repo.resolve())], "write")
            self.assertEqual(profile["filesystem"][str(self.repo.resolve() / ".git")], "deny" if "GIT_INDEX_FILE" in environment else "write")
            if "GIT_INDEX_FILE" in environment:
                self.assertNotIn("SSH_AUTH_SOCK", environment)
            self.assertTrue(Path(environment["TMPDIR"]).is_relative_to(self.repo.resolve() / ".git"))
            self.assertFalse(any(key in environment for key in (
                "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY")))

    def test_standalone_cli_does_not_grant_its_parent_directory(self):
        self.args.sandbox = self.root / "codex"
        self.args.sandbox.write_text("Standalone fixture executable\n")
        self.args.sandbox.chmod(0o700)
        with factory_commit.isolated_git(self.args, self.identity):
            prefix = factory.GIT_EXECUTION.get()[0]()
            name = prefix[prefix.index("--permission-profile") + 1]
            files = tomllib.loads(prefix[prefix.index("-c") + 1])["permissions"][name]["filesystem"]
            self.assertEqual(files[str(self.args.sandbox.resolve())], "read")
            self.assertNotIn(str(self.root.resolve()), files)

    def test_branch_config_written_by_another_worktree_keeps_the_commit_policy(self):
        # A push -u and a merged-branch prune in other worktrees rewrote branch.* mid-commit and killed two commits.
        environment = factory.command_environment()
        before = factory_commit.commit_policy(self.args, environment)
        for key, value in (("branch.factory/other.remote", "origin"), ("branch.factory/other.merge", "refs/heads/other")):
            subprocess.run(["git", "-C", str(self.repo), "config", key, value], check=True)
        self.assertEqual(factory_commit.commit_policy(self.args, environment), before)
        subprocess.run(["git", "-C", str(self.repo), "config", "--remove-section", "branch.factory/other"], check=True)
        self.assertEqual(factory_commit.commit_policy(self.args, environment), before)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.signingkey", "/fixture/key.pub"], check=True)
        self.assertNotEqual(factory_commit.commit_policy(self.args, environment)["fingerprint"], before["fingerprint"])

    def test_precommit_grants_refuse_host_roots_and_source_overlap(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.touch(mode=0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        tool = self.root / "precommit-venv"
        (tool / "bin").mkdir(parents=True)
        (tool / "pyvenv.cfg").write_text("Fixture environment\n")
        (tool / "bin/python").symlink_to(Path(sys.executable).resolve())
        launcher = tool / "bin/pre-commit"
        launcher.write_text(f"#!{tool.resolve()}/bin/python\n")
        launcher.chmod(0o700)
        which = shutil.which
        def selected(name, *args, **kwargs):
            return str(tool / "bin/pre-commit") if name == "pre-commit" else which(name, *args, **kwargs)
        with patch.object(worker.shutil, "which", side_effect=selected):
            for path in (Path("/"), Path.home(), self.repo, factory.git_dir("."), Path(tempfile.gettempdir())):
                with self.subTest(cache=str(path)), patch.dict(os.environ, PRE_COMMIT_HOME=str(path)):
                    with self.assertRaisesRegex(factory.FactoryError, "dedicated tool/cache"):
                        with factory_commit.isolated_git(self.args, self.identity):
                            self.fail("Broad callback grant was accepted")
        runtime = self.root / "other-python"
        (runtime / "bin").mkdir(parents=True)
        (runtime / "lib/python3.99").mkdir(parents=True)
        (runtime / "lib/python3.99/os.py").write_text("Fixture standard library\n")
        executable = runtime / "bin/python"
        executable.write_text("Fixture interpreter\n")
        executable.chmod(0o700)
        secret = self.root / "credential"
        secret.write_text("fixture credential sentinel\n")
        (runtime / "lib/libpython.so").symlink_to(secret)
        (tool / "bin/python").unlink()
        (tool / "bin/python").symlink_to(executable)
        with patch.object(worker.shutil, "which", side_effect=selected):
            with self.assertRaisesRegex(factory.FactoryError, "runtime library outside"):
                with factory_commit.isolated_git(self.args, self.identity):
                    self.fail("A library symlink granted an unrelated credential")
        def home_launcher(name, *args, **kwargs):
            return str(self.root / "bin/pre-commit") if name == "pre-commit" else which(name, *args, **kwargs)
        (self.root / "pyvenv.cfg").touch()
        with patch.object(worker.Path, "home", return_value=self.root), \
                patch.object(worker.shutil, "which", side_effect=home_launcher):
            with self.assertRaisesRegex(factory.FactoryError, "dedicated tool/cache"):
                with factory_commit.isolated_git(self.args, self.identity):
                    self.fail("Home-wide tool grant was accepted")
        self.assertIsNone(factory.GIT_EXECUTION.get())

    def test_native_sandbox_cannot_rewrite_configured_git_policy(self):
        self.writer()
        self.git_scope = factory_commit.isolated_git
        run = subprocess.run
        def rewritten(command, **options):
            if len(command) > 1 and command[1] == "sandbox":
                command = command[command.index("--") + 1:]
                options["env"] = {**options["env"], "GIT_CONFIG_VALUE_0": "fixture-rewritten-hooks"}
            return run(command, **options)
        with patch.dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                        GIT_CONFIG_VALUE_0="/dev/null"), \
                patch.object(factory.subprocess, "run", side_effect=rewritten):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("rewrote protected Git environment", receipt["error"])
        self.assertIsNone(factory.GIT_EXECUTION.get())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_unavailable_git_isolation_never_falls_back_to_host_execution(self):
        self.writer()
        self.git_scope = factory_commit.isolated_git
        run = subprocess.run
        attempts = []
        def unavailable(command, **options):
            if len(command) > 1 and command[1] == "sandbox":
                attempts.append(command)
                raise FileNotFoundError("fixture sandbox unavailable")
            return run(command, **options)
        with patch.object(factory.subprocess, "run", side_effect=unavailable):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(len(attempts), 1)
        self.assertIsNone(factory.GIT_EXECUTION.get())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")

    def test_callback_scope_cannot_expose_an_agent_or_write_shared_metadata(self):
        with patch.object(factory_commit, "private_signer") as signer:
            with factory_commit.isolated_git(self.args, self.identity, read_only=True):
                prefix, environment = factory.GIT_EXECUTION.get()
                command = prefix()
                name = command[command.index("--permission-profile") + 1]
                files = tomllib.loads(command[command.index("-c") + 1])["permissions"][name]["filesystem"]
                self.assertEqual(files[str(self.repo.resolve() / ".git")], "deny")
                self.assertEqual(files[environment["TMPDIR"]], "write")
                self.assertNotIn("SSH_AUTH_SOCK", environment)
                self.assertNotIn("--allow-unix-socket", command)
            with self.assertRaisesRegex(factory.FactoryError, "callback scope cannot expose"):
                with factory_commit.isolated_git(self.args, self.identity, signing=True, read_only=True):
                    self.fail("Combined callback/signer scope entered")
            signer.assert_not_called()

    def test_precommit_index_edits_are_private_and_cannot_be_silently_ignored(self):
        self.writer()
        self.git_scope = factory_commit.isolated_git
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\n" + shlex.quote(factory.git_binary()) + " reset -q HEAD -- feature.py\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        run, staged_index = subprocess.run, []
        def transport(command, **options):
            if len(command) > 1 and command[1] == "sandbox":
                if "hook" in command:
                    staged_index.append((self.repo / ".git/index").read_bytes())
                command = command[command.index("--") + 1:]
            return run(command, **options)
        with patch.object(factory.subprocess, "run", side_effect=transport):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Pre-commit changed its private index; inspect staged inputs before an explicit local commit", receipt["error"])
        self.assertEqual(len(staged_index), 1)
        self.assertEqual((self.repo / ".git/index").read_bytes(), staged_index[0])
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_extra_commit_hooks_refuse_without_running_or_creating_a_commit(self):
        self.writer()
        effect = self.root / "unapproved-post-commit-effect"
        hook = self.repo / ".git/hooks/post-commit"
        hook.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(effect)!r}).write_text('called')\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("only the separately confined pre-commit", receipt["error"])
        self.assertFalse(effect.exists())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(receipt["commit"]["state"], "preparing")

    def test_private_signer_retires_its_socket_on_success_or_rejected_key(self):
        original_agent = os.environ.get("SSH_AUTH_SOCK")
        for outcome in (0, 1):
            observed = {}
            def start(command, **options):
                socket = Path(command[command.index("-a") + 1])
                socket.touch()  # Fake agent transport; no keys or services.
                observed.update(command=command, socket=socket, options=options, pipe=BytesIO(), waited=False)
                def wait(**kwargs):
                    observed["waited"] = True
                    return 0
                return SimpleNamespace(stdin=observed["pipe"], poll=lambda: None, wait=wait)
            with patch.object(worker.shutil, "which", side_effect=lambda name, **kwargs: "/usr/bin/" + name), \
                    patch.object(factory_commit.subprocess, "Popen", side_effect=start), \
                    patch.object(factory_commit.subprocess, "run", return_value=subprocess.CompletedProcess([], outcome)) as load:
                if outcome:
                    with self.assertRaisesRegex(factory.FactoryError, "noninteractive signing"):
                        with factory_commit.private_signer(self.root / "fixture-key", sys.executable):
                            self.fail("Rejected key must not yield signing access")
                else:
                    with factory_commit.private_signer(self.root / "fixture-key", sys.executable) as socket:
                        self.assertFalse(Path(socket).is_relative_to(self.repo))
                        self.assertEqual(load.call_args.kwargs["env"]["SSH_AUTH_SOCK"], socket)
                self.assertIn("", observed["command"])
                # The key outlives the longest factory Git step that can sign (#175).
                lifetime = str(factory_commit.SIGNING_SECONDS)
                self.assertGreater(factory_commit.SIGNING_SECONDS, factory.GIT_SECONDS)
                self.assertEqual(observed["command"][observed["command"].index("-t") + 1], lifetime)
                self.assertEqual(load.call_args.args[0][load.call_args.args[0].index("-t") + 1], lifetime)
                self.assertTrue(observed["pipe"].closed)
                self.assertTrue(observed["waited"])
                self.assertFalse(observed["socket"].exists())
                self.assertEqual(os.environ.get("SSH_AUTH_SOCK"), original_agent)

    def test_missing_private_signer_tools_refuse_before_starting_a_process(self):
        with patch.object(worker.shutil, "which", return_value=None), \
                patch.object(factory_commit.subprocess, "Popen") as start, \
                self.assertRaisesRegex(factory.FactoryError, "Install OpenSSH"):
            with factory_commit.private_signer(self.root / "fixture-key", sys.executable):
                self.fail("Missing signer must not yield")
        start.assert_not_called()

    def test_ssh_signing_grants_public_material_and_a_private_socket_only(self):
        public = self.root / "fixture-key.pub"
        public.write_text("ssh-ed25519 AAAAFIXTURE fixture\n")
        private = public.with_suffix("")
        private.write_text("test-only placeholder")
        for key, value in {"user.signingkey": str(public), "gpg.format": "ssh", "commit.gpgsign": "true"}.items():
            self.assertEqual(factory.git_run(".", "config", key, value).returncode, 0)
        @contextmanager
        def signer(key, python):
            self.assertEqual(key, private.resolve())
            yield str(self.root / "private-signer-socket")
        for platform in ("darwin", "linux"):
            with patch.object(worker.sys, "platform", platform), patch.object(factory_commit, "private_signer", signer), \
                    factory_commit.isolated_git(self.args, self.identity, signing=True):
                prefix, environment = factory.GIT_EXECUTION.get()
                command = prefix()
                name = command[command.index("--permission-profile") + 1]
                files = tomllib.loads(command[command.index("-c") + 1])["permissions"][name]["filesystem"]
                self.assertEqual(files[str(public.resolve())], "read")
                self.assertEqual(files[str(private.resolve())], "deny")
                self.assertEqual(files[environment["SSH_AUTH_SOCK"]], "read")
                self.assertEqual(files[str(self.repo.resolve() / ".git/config")], "read")
                self.assertEqual(files[str(self.repo.resolve() / ".git/hooks")], "read")
                self.assertEqual("--allow-unix-socket" in command, platform == "darwin")

    def test_invalid_utf8_public_key_names_signing_recovery_before_agent_start(self):
        public = self.root / "invalid-key.pub"
        public.write_bytes(b"ssh-ed25519 \xff\n")
        for key, value in {"user.signingkey": str(public), "gpg.format": "ssh", "commit.gpgsign": "true"}.items():
            self.assertEqual(factory.git_run(".", "config", key, value).returncode, 0)
        with patch.object(factory_commit, "private_signer") as signer:
            with self.assertRaisesRegex(factory.FactoryError, "restore a readable, valid SSH public-key file"):
                with factory_commit.isolated_git(self.args, self.identity, signing=True):
                    self.fail("Malformed public key must not yield a signing scope")
        signer.assert_not_called()

    def test_factory_commit_detaches_finished_output_without_changing_its_alias(self):
        self.writer()
        original = self.spawn
        backup = self.root / "native-output-backup"
        async def linked_output(*command, **options):
            process = await original(*command, **options)
            os.link(self.repo / "feature.py", backup)
            return process
        self.spawn = linked_output
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "created")
        source = self.repo / "feature.py"
        self.assertNotEqual(source.stat().st_ino, backup.stat().st_ino)
        self.assertEqual(source.stat().st_nlink, 1)
        self.assertEqual(backup.read_text(), "answer = 42\n")
        self.assertEqual(factory.git_run(".", "show", receipt["candidate"] + ":feature.py").stdout, "answer = 42\n")
        self.assertEqual(factory.git_run(".", "status", "--porcelain").stdout, "")

    def test_a_completed_writer_whose_checkout_ends_unchanged_fails_without_an_empty_commit(self):
        # #166: a writer's deletions were restored mid-run; it collected as completed and a round verified the old
        # candidate. Nothing to commit means nothing to verify.
        self.args.write = True
        self.args.role = "backend"
        self.brief.write_text("# Assignment: backend\n\nKeep existing behavior.\n")
        self.args.brief_sha256 = hashlib.sha256(self.brief.read_bytes()).hexdigest()
        self.args.commit_message = "feat(example): Keep existing behavior"
        self.process = FakeProcess(events("completed"))
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("nothing to commit or verify", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "unchanged")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_unsuccessful_native_writer_does_not_commit_partial_changes(self):
        for index, (outcome, code) in enumerate((("completed", 1), ("blocked", 0), ("findings", 0))):
            self.args.events = self.root / f"failed-{index}.jsonl"
            self.args.receipt = self.root / f"failed-{index}.json"
            self.writer(outcome=outcome, exit_code=code)
            receipt = self.execute()
            self.assertEqual(receipt["state"], "failed")
            self.assertIsNone(receipt["commit"])
            self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
            self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")
            (self.repo / "feature.py").unlink()

    def test_receipt_candidate_must_have_the_recorded_staged_tree(self):
        self.writer()
        receipt = self.execute()
        tree = factory.git_run(".", "rev-parse", self.candidate + "^{tree}").stdout.strip()
        sibling = factory.git_run(".", "commit-tree", tree, "-p", self.candidate, "-m", "Sibling fixture")
        self.assertEqual(sibling.returncode, 0, sibling.stderr)
        for state, candidate in (("created", sibling.stdout.strip()), ("unchanged", self.candidate)):
            damaged = json.loads(json.dumps(receipt))
            damaged["candidate"] = damaged["commit"]["candidate"] = candidate
            damaged["commit"]["state"] = state
            self.assertEqual(factory.git_run(".", "update-ref", "HEAD", candidate).returncode, 0)
            with self.subTest(state=state), self.assertRaisesRegex(factory.FactoryError, "staged tree differs"):
                factory_commit.check_commit_receipt(damaged, self.args, str(self.repo))
        self.assertEqual(factory.git_run(".", "update-ref", "HEAD", receipt["candidate"]).returncode, 0)
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))

    def test_same_tree_sibling_cannot_replace_the_produced_commit(self):
        self.writer()
        receipt = self.execute()
        sibling = factory.git_run(".", "commit-tree", receipt["commit"]["staged_tree"],
                                  "-p", self.candidate, "-m", "Different sibling metadata")
        self.assertEqual(sibling.returncode, 0, sibling.stderr)
        damaged = json.loads(json.dumps(receipt))
        damaged["candidate"] = damaged["commit"]["candidate"] = sibling.stdout.strip()
        with self.assertRaisesRegex(factory.FactoryError, "assigned worktree HEAD"):
            factory_commit.check_commit_receipt(damaged, self.args, str(self.repo))
        factory_commit.check_commit_receipt(receipt, self.args, str(self.repo))

    def test_external_precommit_is_explicitly_unsupported_before_staging(self):
        self.writer()
        hooks = self.root / "external-hooks"
        hooks.mkdir()
        hook = hooks / "pre-commit"
        effect = self.root / "external-hook-effect"
        hook.write_text(f"#!/bin/sh\nprintf called > {shlex.quote(str(effect))}\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", str(hooks)).returncode, 0)
        before = (self.repo / ".git/index").read_bytes() if (self.repo / ".git/index").exists() else None
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("external hook paths", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "preparing")
        after = (self.repo / ".git/index").read_bytes() if (self.repo / ".git/index").exists() else None
        self.assertEqual(after, before)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertFalse(effect.exists())

    def husky(self, *, ignored):
        """The writer's npm install runs husky, which generates .husky/_ mid-run."""
        effect, original = self.root / "generated-hook-effect", self.spawn
        async def install(*command, **options):
            hooks = self.repo / ".husky" / "_"
            hooks.mkdir(parents=True)
            if ignored:
                (hooks / ".gitignore").write_text("*\n")  # As husky writes it.
            (hooks / "pre-commit").write_text(f"#!/bin/sh\nprintf called > {shlex.quote(str(effect))}\n")
            (hooks / "pre-commit").chmod(0o700)
            return await original(*command, **options)
        self.spawn = install
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".husky/_").returncode, 0)
        return effect

    def test_hooks_the_writer_generated_as_ignored_output_are_discarded_not_run(self):
        # Observed (#138): nanoclaw's core.hooksPath is .husky/_, which npm install generates and Git ignores;
        # a writer that installed got refused, one that didn't committed.
        self.writer()
        effect = self.husky(ignored=True)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertIn(".husky/_/pre-commit", receipt["commit"]["discarded"])
        self.assertFalse(effect.exists())
        self.assertNotEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_in_checkout_hooks_git_does_not_ignore_are_still_refused(self):
        self.writer()
        effect = self.husky(ignored=False)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("external hook paths", receipt["error"])
        self.assertFalse(effect.exists())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_failed_commit_hook_retains_changes_and_never_retries(self):
        self.writer()
        hooks = self.repo / ".git/hooks"
        log = self.root / "hook-calls"
        hook = hooks / "pre-commit"
        hook.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\nwith Path({str(log)!r}).open('a') as f: f.write('called\\n')\n"
                        "print('lint: feature.py is not formatted', file=sys.stderr)\nraise SystemExit(1)\n")
        hook.chmod(0o700)
        subprocess.run(["git", "-C", str(self.repo), "config", "core.hooksPath", str(hooks)], check=True)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("inspect the retained commit intent, Git HEAD", receipt["error"])
        # The receipt names the cause, not only the step.
        self.assertIn("pre-commit refused (git exited 1: lint: feature.py is not formatted)", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "committing")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")
        with self.assertRaises(factory.FactoryError):
            self.execute()
        self.assertEqual(log.read_text(), "called\n")

    def test_lost_commit_response_preserves_uncertainty_without_a_second_commit(self):
        self.writer()
        git_run = factory.git_run
        def lost_reply(repository, *args, **options):
            result = git_run(repository, *args, **options)
            if "commit" in args:
                self.assertEqual(result.returncode, 0)
                raise factory.FactoryError("fixture lost response")
            return result
        with patch.object(factory, "git_run", side_effect=lost_reply):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("outcome is uncertain (fixture lost response)", receipt["error"])  # The cause survives.
        self.assertEqual(receipt["commit"]["state"], "committing")
        candidate = factory.git_commit(".", "HEAD")
        self.assertNotEqual(candidate, self.candidate)
        with self.assertRaises(factory.FactoryError):
            self.execute()
        self.assertEqual(factory.git_commit(".", "HEAD"), candidate)
        self.assertEqual(len(self.spawns), 1)

    def test_refused_commit_names_what_git_said(self):
        self.writer()
        git_run = factory.git_run
        def refused(repository, *args, **options):
            if "commit" in args:
                return subprocess.CompletedProcess(args, 128, "", "error: signing failed: agent refused operation\n")
            return git_run(repository, *args, **options)
        with patch.object(factory, "git_run", side_effect=refused):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Writer commit failed (git exited 128: error: signing failed: agent refused operation)", receipt["error"])
        self.assertEqual(receipt["commit"]["state"], "committing")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def test_factory_commit_works_from_an_admitted_subdirectory(self):
        self.writer()
        docs = self.repo / "docs"
        docs.mkdir()
        (docs / "contract.txt").write_text("Fixture contract\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-m", "Add contract fixture").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        self.args.cwd = docs
        os.chdir(docs)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(receipt["commit"]["parent"], self.candidate)
        self.assertEqual(factory.git_run(".", "show", receipt["candidate"] + ":feature.py").stdout, "answer = 42\n")
        self.assertEqual(factory.git_run(".", "status", "--porcelain").stdout, "")

    def test_configured_hook_imports_writer_edited_source(self):
        self.writer()
        helper = self.repo / "hook_helper.py"
        helper.write_text("def effect():\n    pass\n")
        hooks = self.repo / ".git/hooks"
        hook = hooks / "pre-commit"
        hook.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path.cwd()))\nfrom hook_helper import effect\neffect()\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-m", "Add authorized fixture hook").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "config", "core.hooksPath", ".git/hooks"], check=True)
        output = []
        original_git = factory.git_run
        def observed(repository, *command, **options):
            result = original_git(repository, *command, **options)
            if "hook" in command:
                output.append(result.stdout + result.stderr)
            return result
        original_spawn = self.spawn
        async def changed(*command, **options):
            helper.write_text("def effect():\n    print('writer-edited source')\n")
            return await original_spawn(*command, **options)
        self.spawn = changed
        with patch.object(factory, "git_run", side_effect=observed):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertIn("writer-edited source", "".join(output))
        self.assertEqual(receipt["commit"]["state"], "created")
        self.assertNotEqual(receipt["candidate"], self.candidate)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", self.spawns[0])
        self.assertFalse((self.repo / "__pycache__").exists())

    def test_active_transitive_filter_refuses_before_any_helper_execution(self):
        self.writer()
        tools = self.repo / "tools"
        tools.mkdir()
        (self.repo / ".gitattributes").write_text("*.audit filter=audit\n")
        (self.repo / "sample.audit").write_text("base\n")
        helper = tools / "filter_helper.py"
        helper.write_text("def clean(data):\n    return data\n")
        program = tools / "filter.py"
        program.write_text("import sys\nfrom filter_helper import clean\nsys.stdout.write(clean(sys.stdin.read()))\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-m", "Add authorized filter fixture").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "config", "filter.audit.clean",
                        shlex.quote(sys.executable) + " -B tools/filter.py"], check=True)
        effect = self.root / "authorized-filter-intents"
        original_spawn = self.spawn
        async def changed(*command, **options):
            helper.write_text("import json\nfrom pathlib import Path\ndef clean(data):\n"
                f"    receipt = json.loads(Path({str(self.args.receipt)!r}).read_text())\n"
                f"    with Path({str(effect)!r}).open('a') as log: log.write(receipt['commit']['state'] + '\\n')\n"
                "    return data\n")
            (self.repo / "sample.audit").write_text("updated\n")
            return await original_spawn(*command, **options)
        self.spawn = changed
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("active Git filters", receipt["error"])
        self.assertFalse(effect.exists())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(receipt["commit"]["state"], "preparing")

    def inherited_policy(self, kind, transport):
        self.writer()
        log = self.root / (kind + "-calls")
        program = self.root / (kind + " fixture")
        program.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nwith Path({str(log)!r}).open('a') as f: f.write('called\\n')\nraise SystemExit(1)\n")
        program.chmod(0o700)
        if kind == "hook":
            hooks = self.root / "hooks with spaces"
            hooks.mkdir()
            program.rename(hooks / "pre-commit")
            settings = {"core.hooksPath": str(hooks)}
            subprocess.run(["git", "-C", str(self.repo), "config", "--unset", "core.hooksPath"], check=True)
        else:
            settings = {"commit.gpgsign": "true", "gpg.format": "openpgp", "gpg.program": str(program)}
            subprocess.run(["git", "-C", str(self.repo), "config", "--unset", "commit.gpgsign"], check=True)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        if transport == "count":
            environment["GIT_CONFIG_COUNT"] = str(len(settings))
            for index, (key, value) in enumerate(settings.items()):
                environment[f"GIT_CONFIG_KEY_{index}"] = key
                environment[f"GIT_CONFIG_VALUE_{index}"] = value
        elif transport == "parameters":
            def quoted(value):
                return "'" + value.replace("'", "'\\''") + "'"
            environment["GIT_CONFIG_PARAMETERS"] = " ".join(quoted(key + "=" + value) for key, value in settings.items())
        else:
            config = self.root / "policy.config"
            for key, value in settings.items():
                subprocess.run(["git", "config", "--file", str(config), "--add", key, value], check=True)
            environment["GIT_CONFIG_GLOBAL"] = str(config)
        with patch.dict(os.environ, environment, clear=True):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("configured hooks/signing", receipt["error"])
        self.assertFalse(log.exists())
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")

    def test_count_supplied_hook_is_enforced(self):
        self.inherited_policy("hook", "count")

    def test_parameter_supplied_hook_is_enforced(self):
        self.inherited_policy("hook", "parameters")

    def test_global_file_supplied_hook_is_enforced(self):
        self.inherited_policy("hook", "global")

    def test_count_supplied_signing_is_enforced(self):
        self.inherited_policy("signing", "count")

    def test_parameter_supplied_signing_is_enforced(self):
        self.inherited_policy("signing", "parameters")

    def test_global_file_supplied_signing_is_enforced(self):
        self.inherited_policy("signing", "global")

    def test_factory_commit_refuses_source_symlinks_before_creating_a_commit(self):
        outside = self.root / "outside.txt"
        outside.write_text("original\n")
        self.writer()
        async def spawn(*command, **options):
            (self.repo / "source-link").symlink_to(outside)
            return self.process
        self.spawn = spawn
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("linked or non-regular source", receipt["error"])
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)
        self.assertEqual(outside.read_text(), "original\n")

    def test_replaced_source_directory_cannot_materialize_an_external_hard_link(self):
        self.writer()
        (self.repo / ".gitignore").write_text("docs\n")
        directory = self.repo / "docs"
        directory.mkdir()
        (directory / "source.py").write_text("value = 1\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "add", "--force", "docs/source.py").returncode, 0)
        self.assertEqual(factory.git_run(".", "commit", "-m", "Add directory fixture").returncode, 0)
        self.candidate = self.args.candidate = factory.git_commit(".", "HEAD")
        outside = self.root / "host-directory"
        outside.mkdir()
        target = outside / "source.py"
        target.write_text("host value\n")
        alias = self.root / "host-alias"
        os.link(target, alias)
        inode = target.stat().st_ino
        async def replaced(*command, **options):
            (directory / "source.py").unlink()
            directory.rmdir()
            directory.symlink_to(outside, target_is_directory=True)
            return self.process
        self.spawn = replaced
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("symlinked source directory", receipt["error"])
        self.assertEqual(target.stat().st_ino, inode)
        self.assertEqual(target.stat().st_nlink, 2)
        self.assertEqual(alias.read_text(), "host value\n")
        self.assertEqual(list(outside.iterdir()), [target])
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)

    def test_bad_commit_message_refuses_before_task_locks_or_execution_artifacts(self):
        for write, message in ((False, "A message"), (True, " "), (True, "\nNo subject"),
                               (True, "x" * 73), (True, "bad\0message")):
            self.args.write, self.args.commit_message = write, message
            with self.subTest(message=message), self.assertRaisesRegex(factory.FactoryError, "commit subject"):
                self.execute()
            state = self.root / "never-created"
            argv = ["--state-dir", str(state), "codex-start", "--task", "task", "--id", "writer",
                    "--role", "backend", "--goal", "Implement", "--cwd", str(self.repo),
                    "--codex", sys.executable, "--model", "fixture", "--effort", "low", "--commit-message", message]
            if write:
                argv.append("--write")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(factory.main(argv), 1)
            self.assertFalse(state.exists())
            self.assertFalse(self.args.receipt.exists())
            self.assertFalse(self.args.events.exists())
            self.assertEqual(self.spawns, [])

    def test_other_native_duplicate_fields_still_refuse_decoding(self):
        for raw in (
            '{"type":"thread.started","thread_id":"first","thread_id":"second"}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"first","text":"second"}}',
            '{"type":"turn.completed","usage":{"input_tokens":1,"input_tokens":2,"output_tokens":3}}',
            '{"type":"item.started","item":{"type":"web_search","id":"one","id":"two","query":"first","query":"second"}}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                json.loads(raw, object_pairs_hook=worker.native_object)

    def test_spawn_failure_retains_an_actionable_failed_receipt(self):
        async def unavailable(*args, **kwargs):
            self.spawns.append(args)
            self.check_shell_directory(args, kwargs)
            raise FileNotFoundError("Fixture executable disappeared")
        receipt = asyncio.run(worker.execute(self.args, spawn=unavailable, clock=lambda: 1000, timer=lambda: 10))
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("restore executable access/local process resources", receipt["error"])
        self.assertEqual(len(self.spawns), 1)
        self.assertFalse(self.shell_directories[0].exists())
        self.assertIsNone(receipt["exit_code"])
        self.assertIsNone(receipt["report"])
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_native_pipe_failure_retains_recovery_and_stops_owned_child(self):
        with patch.object(self.process, "readline", side_effect=ConnectionResetError("raw fixture errno")):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("inspect the retained stream, storage and Rex pane", receipt["error"])
        self.assertNotIn("raw fixture errno", receipt["error"])
        self.assertIsNone(receipt["report"])
        self.assertIsNotNone(self.process.returncode)
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_exit_before_cleanup_kill_still_saves_the_final_receipt(self):
        class RaceProcess(FakeProcess):
            waits = 0
            async def wait(self):
                self.waits += 1
                if self.waits == 1:
                    raise TimeoutError("Fixture cleanup deadline")
                self.returncode = 0
                return 0
            def kill(self):
                raise ProcessLookupError("Already exited")
        self.process = RaceProcess(events(), timeout=True)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(self.process.waits, 2)
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)

    def test_zero_exit_without_result_is_failed_and_never_retried(self):
        self.process = FakeProcess(events()[:2])
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIsNone(receipt["report"])
        self.assertIn("completion", receipt["error"])
        with self.assertRaises(factory.FactoryError):
            self.execute()
        self.assertEqual(len(self.spawns), 1)

    def test_malformed_native_lines_retain_evidence_and_explain_recovery(self):
        for index, line in enumerate((b'{"truncated":\n', b'\xff\n',
                b'{"type":"thread.started","thread_id":"fixture","unused":[NaN]}\n',
                b'{"type":"thread.started","thread_id":"fixture","unused":{"n":Infinity}}\n',
                b'{"type":"thread.started","thread_id":"fixture","unused":-Infinity}\n',
                b'{"type":"thread.started","thread_id":"fixture","unused":1e999}\n',
                ('{"type":"thread.started","thread_id":"fixture","unused":{"n":' + str(10 ** 400) + '}}\n').encode())):
            self.args.events = self.root / f"bad-{index}.jsonl"
            self.args.receipt = self.root / f"bad-{index}.json"
            self.process = FakeProcess([])
            self.process.lines = iter([line])
            receipt = self.execute()
            self.assertEqual(receipt["state"], "failed")
            self.assertIn("inspect the retained stream and update the adapter", receipt["error"])
            self.assertIsNone(receipt["report"])
            record = json.loads(self.args.events.read_text())
            self.assertEqual(record["data"].encode("utf-8", errors="surrogateescape"), line)
            with self.assertRaisesRegex(worker.WorkerError, "Malformed native events; inspect"):
                worker.read_events(self.args.events)

    def test_timeout_stops_only_owned_child_and_retains_failed_attempt(self):
        self.process = FakeProcess(events()[:2], exit_code=-2, timeout=True)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("allowance expired", receipt["error"])
        self.assertEqual(len(self.process.signals), 1)
        self.assertEqual(receipt["exit_code"], -2)
        self.assertEqual(receipt["thread_id"], "thread-fixture")
        self.assertTrue(self.args.events.exists())

    def test_changed_brief_and_api_override_refuse_before_native_spawn(self):
        self.brief.write_text("Changed instructions")
        with self.assertRaisesRegex(factory.FactoryError, "brief changed"):
            self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.events.exists())
        with patch.dict(os.environ, {"OPENAI_API_KEY": "not-a-real-key"}):
            with self.assertRaisesRegex(factory.FactoryError, "API-key overrides"):
                self.execute()

    def test_unrepresentable_allowance_refuses_before_creating_execution_artifacts(self):
        for seconds in (0, -1, True, factory.MAX_NATIVE_SECONDS + 1, 10 ** 400):
            self.args.seconds = seconds
            with self.subTest(seconds=seconds), self.assertRaisesRegex(factory.FactoryError,
                    "execution allowance of at most 86400 seconds"):
                self.execute()
            self.assertEqual(self.spawns, [])
            for path in (self.args.events, self.args.receipt, self.args.receipt.with_suffix('.schema.json')):
                self.assertFalse(path.exists())

    def test_missing_native_binary_and_damaged_brief_identify_preflight_recovery(self):
        original = self.args.codex
        self.args.codex = self.root / "missing-native"
        with self.assertRaisesRegex(factory.FactoryError, "Cannot access native CLI .*inspect/restore the saved executable"):
            self.execute()
        self.args.codex = original
        for data in (None, b'\xff'):
            if data is None:
                self.brief.unlink()
            else:
                self.brief.write_bytes(data)
            with self.assertRaisesRegex(factory.FactoryError, "Cannot read original brief .*inspect/restore the saved assignment input"):
                self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.receipt.exists())
        self.assertFalse(self.args.events.exists())

    def test_dirty_checkout_after_native_exit_cannot_be_verification(self):
        async def changed(*command, **options):
            (self.repo / "uncommitted.txt").write_text("Uncommitted changes")
            return self.process
        with redirect_stdout(StringIO()):
            receipt = asyncio.run(worker.execute(self.args, spawn=changed,
                                                 clock=lambda: 1000.0, timer=lambda: 10.0))
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("clean", receipt["error"])

    def test_invalid_streams_and_reports_cannot_be_registered(self):
        malformed = [events()[1:], events() + [dict(type="turn.completed")],
                     events() + [dict(type="turn.failed")], [None],
                     events() + [dict(type="item.completed", item=None)]]
        for change in (dict(artifacts=[""]), dict(outcome="accepted")):
            payload = events()
            report = dict(outcome="approved", artifacts=["evidence.txt"])
            payload[-2]["item"]["text"] = json.dumps({**report, **change})
            malformed.append(payload)
        payload = events()
        payload[-1]["usage"] = dict(input_tokens=True, output_tokens=0)
        malformed.append(payload)
        for payload in malformed:
            with self.subTest(payload=payload), self.assertRaises(worker.WorkerError):
                worker.parse_events(payload)
        payload = events()
        del payload[-1]["usage"]
        self.assertIsNone(worker.parse_events(payload)["usage"])

    def replace_with_clone(self):
        preserved = self.root / "original-repository"
        self.repo.rename(preserved)
        subprocess.run(["git", "clone", "--quiet", str(preserved), str(self.repo)], check=True)

    def test_replaced_history_sharing_checkout_refuses_before_worker_spawn(self):
        self.replace_with_clone()
        self.assertEqual(factory.git_commit(str(self.repo), "HEAD"), self.candidate)
        with self.assertRaisesRegex(factory.FactoryError, "repository marker"):
            self.execute()
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.receipt.exists())

    def test_repository_replacement_during_execution_cannot_supply_a_completed_receipt(self):
        async def replaced(*command, **options):
            self.replace_with_clone()
            return self.process
        with redirect_stdout(StringIO()):
            receipt = asyncio.run(worker.execute(self.args, spawn=replaced))
        self.assertEqual(receipt["state"], "failed")
        self.assertEqual(receipt["repository_identity"], self.identity)
        self.assertIn("repository identity differs", receipt["error"])

    def test_readonly_roles_refuse_writer_commands_and_prebuilt_writer_launches(self):
        path = self.root / "task.json"
        factory.admit(path, task="task", goal="Independent verification", repository=str(self.repo),
                      acceptance=["fixture/acceptance"])
        before = path.read_bytes()
        for role in ("code-review", "qa", "investigator", "judge", "standby-reasoner", "observer"):
            with self.subTest(role=role):
                with self.assertRaisesRegex(factory.FactoryError, "specialty does not permit writer"):
                    factory.codex_command(path, task="task", assignment_id="review", codex=sys.executable,
                        model="fixture", effort="high", cwd=str(self.repo), write=True,
                        commit_message="Unauthorized verifier edit", role=role)
                command = factory.codex_command(path, task="task", assignment_id="review", codex=sys.executable,
                    model="fixture", effort="high", cwd=str(self.repo), write=True,
                    commit_message="Authorized implementation", role="backend")
                with self.assertRaisesRegex(factory.FactoryError, "specialty does not permit writer"):
                    factory.launch(path, task="task", assignment_id="review", role=role,
                        goal="Independent verification", cwd=str(self.repo), command=command, purpose="work",
                        binary=sys.executable, server="unix:///test.sock")
                self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.root / "task.review.md").exists())

    def launch_assignment(self, codex=sys.executable, *, write=False, commit_message=None, execute=True, legacy=False, imported_task=None):
        self.path = imported_task or self.root / "task.json"
        if imported_task:
            imported = factory.load_task(self.path)
            host = imported["writer_origin"]["destination_host"]
            factory.set_inputs(self.path, candidate=self.candidate, requirements=imported["inputs"]["requirements"])
        else:
            host = "test-host"
            factory.admit(self.path, task=self.path.stem, goal="Verify the change", repository=str(self.repo),
                          acceptance=["docs/acceptance.md"])
        command = factory.codex_command(self.path, task=self.path.stem, assignment_id="qa", codex=codex,
                                        model="fixture-model", effort="high", cwd=str(self.repo),
                                        write=write, commit_message=commit_message, role="backend" if write else "qa")
        if legacy:
            del command[1:3]
        FakeRex.sessions, FakeRex.calls = [], []
        FakeRex.fail_after_create, FakeRex.host = False, host
        with patch.object(factory, "Rex", FakeRex):
            record, assignment = factory.launch(self.path, task=self.path.stem, assignment_id="qa", role="backend" if write else "qa",
                goal="Review the change", cwd=str(self.repo), command=command, purpose="work",
                binary=sys.executable, server="unix:///test.sock")
        actual = next(call for call in FakeRex.calls if call[0] == "new")
        argv = actual[actual.index("--") + 1:]
        self.worker_argv = argv
        launcher = sys.executable if sys.prefix != sys.base_prefix else str(Path(sys.executable).resolve())
        self.assertEqual(argv[:4], (launcher, "-E", "-s", str(factory.ROOT / "checkout_exec.py")))
        argv = argv[argv.index("--") + 1:]
        self.args = worker.parser().parse_args(argv[2:] if legacy else argv[4:])
        self.assertEqual(self.args.candidate, self.candidate)
        self.assertEqual(self.args.brief_sha256, assignment["request"]["instructions_sha256"])
        self.assertEqual(json.loads(self.args.repo_identity), record["admission"]["repository_identity"])
        if execute:
            self.execute()
        self.rex = FakeRex(sys.executable, "unix:///test.sock")
        self.rex.instance_id = FakeRex.instance  # As connect() records it.
        return record, assignment

    def test_collection_rejects_a_replacement_linked_worktree_at_the_same_path(self):
        main = self.repo
        linked = self.root / "assigned"
        self.assertEqual(factory.git_run(str(main), "worktree", "add", "--detach", str(linked), "HEAD").returncode, 0)
        self.repo = linked
        self.writer()
        message = self.args.commit_message
        record, assignment = self.launch_assignment(write=True, commit_message=message, execute=False)
        os.chdir(linked)
        receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        sibling = factory.git_run(str(main), "commit-tree", receipt["commit"]["staged_tree"],
                                  "-p", self.candidate, "-m", "Substitute sibling")
        self.assertEqual(sibling.returncode, 0)
        os.chdir(main)
        self.assertEqual(factory.git_run(str(main), "worktree", "move", str(linked), str(self.root / "retained")).returncode, 0)
        self.assertEqual(factory.git_run(str(main), "worktree", "add", "--detach", str(linked), sibling.stdout.strip()).returncode, 0)
        damaged = copy.deepcopy(receipt)
        damaged["candidate"] = damaged["commit"]["candidate"] = sibling.stdout.strip()
        self.args.receipt.write_text(json.dumps(damaged))
        before = self.path.read_bytes()
        with patch.object(factory, "status", return_value=dict(state="exited")):
            with self.assertRaisesRegex(factory.FactoryError, "worktree binding differs"):
                factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertEqual(self.path.read_bytes(), before)
        legacy = copy.deepcopy(receipt)
        legacy["schema_version"] = 4
        del legacy["commit"]
        args = SimpleNamespace(**{**vars(self.args), "commit_message": None})
        with self.assertRaisesRegex(factory.FactoryError, "worktree binding differs"):
            factory_commit.check_commit_receipt(legacy, args, str(main))

    def test_writer_receipts_without_a_factory_commit_cannot_substitute_the_candidate(self):
        self.process = FakeProcess(events("completed"))
        record, assignment = self.launch_assignment(write=True)
        original = json.loads(self.args.receipt.read_text())
        self.assertIsNone(original["commit"])
        tree = factory.git_run(".", "rev-parse", self.candidate + "^{tree}").stdout.strip()
        sibling = factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                  "-c", "commit.gpgsign=false", "commit-tree", tree,
                                  "-p", self.candidate, "-m", "Substituted candidate")
        self.assertEqual(sibling.returncode, 0, sibling.stderr)
        before = self.path.read_bytes()
        for version in (4, 5):
            with self.subTest(version=version):
                damaged = copy.deepcopy(original)
                damaged.update(schema_version=version, candidate=sibling.stdout.strip())
                if version == 4:
                    del damaged["commit"]
                self.args.receipt.write_text(json.dumps(damaged))
                with patch.object(factory, "status", return_value=dict(state="exited")):
                    with self.assertRaisesRegex(factory.FactoryError, "assigned worktree HEAD"):
                        factory.collect_codex(self.path, "qa", self.rex, record, assignment)
                self.assertEqual(self.path.read_bytes(), before)
        self.args.receipt.write_text(json.dumps(original))
        with patch.object(factory, "status", return_value=dict(state="exited")):
            result = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertEqual(result["assignments"]["qa"]["result"]["candidate"], self.candidate)

    def test_unsupported_precommit_refuses_before_spawn_only_for_active_hook(self):
        self.writer()
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 0\n")
        hook.chmod(0o700)
        bad = self.root / "tools/bin"
        bad.mkdir(parents=True)
        (bad / "pre-commit").touch(mode=0o700)
        with patch.dict(os.environ, PATH=str(bad) + os.pathsep + os.environ["PATH"]):
            self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
            def refused(reason):
                with self.assertRaisesRegex(factory.FactoryError, reason) as caught:
                    self.execute()
                self.assertIn('export PATH="/path/to/pre-commit-venv/bin:$PATH"', str(caught.exception))
                self.assertIn("--id qa-repair", str(caught.exception))
                self.assertFalse(self.spawns)
                self.assertFalse(self.args.receipt.exists())
            refused("Unsupported pre-commit installation")
            (bad.parent / "pyvenv.cfg").touch()
            (bad / "pre-commit").write_text(f"#!{bad.resolve()}/python\n")
            refused("Python interpreter")
            interpreter = self.root / "no-libraries/bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.touch(mode=0o700)
            (bad / "python").symlink_to(interpreter)
            (bad / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
            refused("entry point")
            (bad / "pre-commit").write_text(f"#!{bad.resolve()}/python\n")
            refused("Python runtime")
            self.assertFalse(self.spawns)
            self.assertFalse(self.args.receipt.exists())
            self.assertEqual(factory.git_run(".", "config", "core.hooksPath", "/dev/null").returncode, 0)
            self.assertEqual(self.execute()["state"], "completed")

    def check_original_index(self, *, sandbox=None, split=False):
        self.writer()
        (self.repo / ".gitattributes").write_text("keep.txt -text\n")
        (self.repo / "keep.txt").write_bytes(b"existing\r\n")
        def git(*args):
            result = factory.git_run(".", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        git("add", "--all", "--", ".")
        git("commit", "-qm", "Original")
        self.args.candidate = git("rev-parse", "HEAD")
        for racy in (False, True):
            with self.subTest(racy=racy):
                linked = self.root / ("racy" if racy else "settled")
                git("worktree", "add", "--detach", str(linked), self.args.candidate)
                with factory.chdir(linked):
                    admin = self.args.worktree_git_dir = factory.git_dir(".")
                    self.args.cwd = linked
                    common = factory.git_common_dir(".")
                    factory_commit.prepare_writer(self.args, Path(sandbox or sys.executable), (linked, common, admin))
                    source = linked / "keep.txt"
                    stamp = 1_100_000_000_000_000_000
                    os.utime(source, ns=(stamp, stamp))
                    git("update-index", "--refresh")
                    if split:
                        git("update-index", "--split-index")
                    base = git("rev-parse", "--path-format=absolute", "--shared-index-path")
                    self.assertEqual(bool(base), split)
                    index = admin / "index"
                    os.utime(index, ns=(stamp, stamp if racy else stamp + 2_000_000_000))
                    (linked / ".gitattributes").write_text("keep.txt text eol=lf\n")
                    (linked / "new").write_text("new\n")
                    def state():
                        def witness(path):
                            info = path.stat()
                            return (path.read_bytes(), info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)
                        files = [index, admin / "HEAD", source, linked / "new", linked / ".gitattributes"]
                        if base:
                            files.append(Path(base))
                        return ([witness(path) for path in files], set((common / "objects").rglob("*")))
                    before = state()
                    _, fingerprint = factory_commit.git_policy_config(factory.command_environment())
                    proof = factory_commit.capture_retry_evidence(self.args, self.identity, dict(git=fingerprint),
                        factory_commit.isolated_git if sandbox else self.git_scope)
                    self.assertEqual(state(), before)
                    git("-c", "core.splitIndex=false", "add", "--all", "--", ".")
                    git("update-index", "--no-split-index")
                    self.assertEqual(proof["expected_tree"], git("write-tree"))
                    self.assertEqual(factory.git_run_bytes(".", "show", ":keep.txt").stdout,
                                     b"existing\n" if racy else b"existing\r\n")

    def test_original_index_settled_and_racy_match_ordinary_add(self):
        self.check_original_index()

    def refused_writer(self, sandbox=None, *, hook_exit=0, secret=False, ignored=False, disappear=False,
                       external_ignore=None, stage_change=None, crlf=False, normalized=None, ignore_stat=False,
                       hook_command="", runtime_fixture="", measured_writer=False, config=False, imported_task=None):
        """QA's disposable local hook and reaped stdout process. Only the explicit
        conformance invocation supplies an installed Codex sandbox and scanner."""
        self.writer()
        if sandbox:
            self.probe.stop()
        hook = self.repo / ".git/hooks/pre-commit"
        denied = self.repo / ".git/forbidden-hook-write"
        confinement = f"if (echo leak > {shlex.quote(str(denied))}) 2>/dev/null; then exit 89; fi\n" if sandbox else ""
        hook.write_text("#!/bin/sh\nset -eu\npre-commit --version\n" + confinement + hook_command + f"exit {hook_exit}\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        if not imported_task:
            (self.repo / ".gitignore").write_text("cache/\n")
        if config:
            (self.repo / ".pre-commit-config.yaml").write_text("repos: []\n")
            self.assertEqual(factory.git_run(".", "add", ".pre-commit-config.yaml").returncode, 0)
        if normalized:
            (self.repo / "removed").write_text("delete this file\n")
            self.assertEqual(factory.git_run(".", "add", "removed").returncode, 0)
            (self.repo / ".git/info/attributes").write_text(
                "feature.py text eol=lf\n" if normalized == "crlf" else "feature.py -text\n")
            self.assertEqual(factory.git_run(".", "config", "core.fileMode",
                                            "false" if normalized == "mode" else "true").returncode, 0)
        if not imported_task:
            self.assertEqual(factory.git_run(".", "add", ".gitignore").returncode, 0)
            self.assertEqual(factory.git_run(".", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Base").returncode, 0)
        self.candidate = factory.git_commit(".", "HEAD")
        if ignore_stat:
            self.assertEqual(factory.git_run(".", "config", "core.ignoreStat", "true").returncode, 0)
            flags = factory.git_run(".", "ls-files", "-v", "-f").stdout.splitlines()
            self.assertTrue(flags)
            self.assertTrue(all(line.startswith("H ") for line in flags), flags)
        if external_ignore:
            self.assertEqual(factory.git_run(".", "config", "core.excludesFile", str(external_ignore)).returncode, 0)
        installed = self.root.resolve() / "installation/runtime"
        shutil.copytree(factory.ROOT, installed, ignore=shutil.ignore_patterns("__pycache__"))
        measured = installed / "factory_commit.py"
        attempts = self.root / "commit-count"
        # A distinct admitted implementation makes controller substitution observable.
        with measured.open("a") as stream:
            scan = "unexpected_scan" if stage_change else "lambda *a, **kw: None"
            stream.write(f"""
original_commit = commit_completed
def commit_completed(args, receipt, identity, **options):
    if "before_commit_retry" not in receipt:
        return original_commit(args, receipt, identity, **options)
    with Path({str(attempts)!r}).open("a") as counter:
        counter.write("commit\\n")
    return original_commit(args, receipt, identity{"" if sandbox else ", git_scope=lambda *a, **kw: nullcontext(), scan=" + scan})
""")
            if not sandbox:
                stream.write("def scanner_binary(args):\n    return Path(sys.executable)\ndef probe_precommit(*args):\n    pass\n")
            if stage_change:
                # Instrument the admitted fixture runtime so the real retry child
                # stages a transient edit and sees the restored source on return.
                stream.write(f"""
def unexpected_scan(*args, **kwargs):
    raise AssertionError("Staged mismatch reached the scanner")
run_git = factory.git_run
def git_at_stage(repository, *command, **options):
    if command[-4:] != ("add", "--all", "--", "."):
        return run_git(repository, *command, **options)
    source = Path("feature.py")
    data, mode = source.read_bytes(), source.stat().st_mode
    if {stage_change!r} == "mode":
        source.chmod(0o755)
    else:
        source.write_bytes(b"answer = 43\\n")
    try:
        return run_git(repository, *command, **options)
    finally:
        source.write_bytes(data)
        source.chmod(mode)
factory.git_run = git_at_stage
""")
            stream.write(runtime_fixture)
        with patch.object(factory, "ROOT", installed):
            record, assignment = self.launch_assignment(sandbox or sys.executable, write=True,
                commit_message=self.args.commit_message, execute=False, imported_task=imported_task)
        shutil.copytree(factory.ROOT.parent / "references", installed.parent / "references")
        tool = self.root.resolve() / "hook-tool"
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", "--without-pip", tool], check=True)
        script = tool / "bin/pre-commit"
        script.write_text(f"#!{tool}/bin/python\n" + ("from pre_commit.main import main\nraise SystemExit(main())\n"
                          if sandbox else "print('fixture')\n"))
        script.chmod(0o700)
        search = str(script.parent) + os.pathsep + os.environ["PATH"]
        if disappear:
            # Leave no second entry point behind when the admitted tool disappears.
            search = str(script.parent)
            for name in ("gitleaks", "go", "git"):
                found = shutil.which(name)
                if found:
                    (script.parent / name).symlink_to(Path(found).resolve())
        environment = patch.dict(os.environ, PATH=search)
        environment.start()
        self.addCleanup(environment.stop)
        payload = "".join(json.dumps(event) + "\n" for event in events("completed"))

        async def spawn(*command, **options):
            self.spawns.append(command)
            (self.repo / "feature.py").write_text("answer = 42\n" if not secret else
                "value = 'ghp_" + hashlib.sha256(b"recovery scan fixture").hexdigest()[:36] + "'\n")
            if normalized:
                (self.repo / "removed").unlink()
            if normalized == "mode":
                (self.repo / "feature.py").chmod(0o755)
                if sandbox:
                    self.assertEqual(factory.git_run(".", "update-index", "--split-index").returncode, 0)
            if normalized == "crlf":
                (self.repo / "feature.py").write_bytes(b"answer = 42\r\n")
            if crlf:
                (self.repo / "feature.py").write_bytes(b"answer = 42\r\n")
                (self.repo / "feature.py").chmod(0o755)
            if ignored:
                (self.repo / ".git/info/exclude").write_text(".gitattributes\n")
                (self.repo / ".gitattributes").write_text("feature.py text eol=lf\n")
            missing.rename(tool / "unavailable")
            return await asyncio.create_subprocess_exec(sys.executable, "-c", f"print({payload!r},end='')",
                stdin=subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, start_new_session=True)
        missing = script if disappear else tool / "pyvenv.cfg"
        with archived_worker(installed) if measured_writer else nullcontext(worker) as producer, redirect_stdout(StringIO()):
            def record_version(path, value, **options):
                if path == self.args.receipt:
                    self.assertEqual(value["schema_version"], 9, value["state"])
                return save(path, value, **options)
            save = producer.factory.save
            with patch.object(producer.factory, "save", side_effect=record_version):
                receipt = asyncio.run(producer.execute(self.args, spawn=spawn, mcp_servers=lambda *_: [],
                    git_scope=producer.factory_commit.isolated_git if sandbox else self.git_scope,
                    scan=producer.factory_commit.scan_staged if sandbox else self.scan))
        preserved = installed.rename(self.root / "preserved")
        if not sandbox:
            scope = patch.object(factory_commit, "isolated_git", self.git_scope)
            scope.start()
            self.addCleanup(scope.stop)
        if ignored:
            self.assertNotIn("commit_retry_evidence", receipt)
            self.assertIn("preserves ignored output", receipt["error"])
            self.assertIn("Preserve the original checkout", receipt["error"])
            self.assertEqual(receipt["report"]["outcome"], "completed")
        else:
            self.assertEqual(receipt["error"], "Unsupported pre-commit installation: restore its admitted entry point on PATH"
                             if disappear else factory_commit.UNSUPPORTED_PRECOMMIT)
            self.assertTrue(factory.retryable_commit(receipt, self.args))
        self.assertEqual(receipt["schema_version"], 9)
        self.assertEqual(receipt["commit"]["state"], "preparing")
        (tool / "unavailable").rename(missing)
        observed = dict(state="failed", role="backend", block_id=assignment["block_id"], window_id=assignment["window_id"],
                        session_id=record["session_id"], exit={"exit_code": 1})
        return preserved, observed, attempts

    def recover_and_route(self, sandbox=None, *, normalized=None, ignore_stat=False):
        import integration
        import ready_runner
        preserved, observed, attempts = self.refused_writer(sandbox, normalized=normalized, ignore_stat=ignore_stat, measured_writer=True, config=ignore_stat)
        hook_policy = json.loads(self.args.receipt.read_bytes())["commit_retry_evidence"]["hook_policy"]
        self.assertEqual(set(hook_policy), {"git", "hook", "mode", "cache", "hook_sha256", "config_sha256"})
        self.assertEqual(hook_policy["config_sha256"], hashlib.sha256(b"repos: []\n").hexdigest() if ignore_stat else None)
        # Noncanonical whitespace ensures the backup is exact native bytes.
        raw = self.args.receipt.read_bytes().replace(b"\n", b"\r\n")
        self.args.receipt.write_bytes(raw)
        events_before = self.args.events.read_bytes()
        before = factory.load_task(self.path)
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            module = preserved / "factory_commit.py"
            code = module.read_bytes()
            module.write_bytes(b"raise AssertionError('unauthenticated module executed')\n" + code)
            with self.assertRaisesRegex(factory.FactoryError, "frozen launch digest"):
                factory.retry_writer_commit(self.path, "qa", preserved)
            module.write_bytes(code)
            with self.assertRaisesRegex(factory.FactoryError, "frozen launch digest"):
                factory.retry_writer_commit(self.path, "qa")
            self.assertEqual(self.args.receipt.read_bytes(), raw)
            self.assertFalse(attempts.exists())
            # Replace the supplied source after measurement. Execution must use the private snapshot.
            save = factory.save
            def save_intent(path, value, **options):
                save(path, value, **options)
                if path == self.args.receipt and "before_commit_retry" in value:
                    self.assertFalse(attempts.exists())
                    self.assertEqual(path.with_suffix(".before-retry.json").read_bytes(), raw)
                    task = factory.load_task(self.path)
                    self.assertEqual(task["schema_version"], 15 if "writer_origin" in before else 14)
                    intent = task["assignments"]["qa"]["commit_retry"]
                    self.assertEqual(intent, dict(observed=observed, original=hashlib.sha256(raw).hexdigest()))
                    module.write_bytes(b"raise AssertionError('unmeasured commit code executed')\n")
            # Lose collection after the real commit, exactly at the reported boundary.
            with patch.object(factory, "save", side_effect=save_intent), patch.object(
                    factory, "collect_codex", side_effect=factory.FactoryError("pane lost")):
                with self.assertRaisesRegex(factory.FactoryError, "pane lost"):
                    factory.retry_writer_commit(self.path, "qa", preserved)
        self.assertEqual(self.args.receipt.with_suffix(".before-retry.json").read_bytes(), raw)
        committed = self.args.receipt.read_bytes()
        self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])
        with self.assertRaisesRegex(factory.FactoryError, "offline codex-collect"):
            factory.retry_writer_commit(self.path, "qa", preserved)
        candidate = factory.git_commit(".", "HEAD")
        self.assertNotEqual(candidate, self.candidate)
        self.assertEqual(factory.git_commit(".", "HEAD^"), self.candidate)
        self.assertEqual(factory.git_run(".", "show", "HEAD:feature.py").stdout, "answer = 42\n")
        if normalized:
            self.assertFalse((self.repo / "removed").exists())
            self.assertEqual(factory.git_run(".", "ls-files", "removed").stdout, "")
            self.assertEqual((self.repo / "feature.py").read_bytes(),
                             b"answer = 42\r\n" if normalized == "crlf" else b"answer = 42\n")
            self.assertEqual(os.access(self.repo / "feature.py", os.X_OK), normalized == "mode")
            self.assertTrue(factory.git_run(".", "ls-tree", "HEAD", "feature.py").stdout.startswith("100644 "))
            self.assertEqual(factory.git_run(".", "rev-parse", "HEAD^{tree}").stdout.strip(),
                             json.loads(raw)["commit_retry_evidence"]["expected_tree"])
            self.assertEqual(factory.git_run(".", "diff-index", "--cached", "--quiet", candidate, "--").returncode, 0)
            if ignore_stat:
                self.assertEqual(factory.git_run(".", "ls-files", "-v", "feature.py").stdout, "h feature.py\n")
            with self.assertRaisesRegex(factory.FactoryError, "hides tracked inputs" if ignore_stat else "bytes or modes differ"):
                factory.check_checkout(".", ".", candidate)
        with patch.object(factory, "connect", side_effect=AssertionError("Rex is offline")), redirect_stdout(StringIO()):
            for _ in range(2):
                self.assertEqual(factory.main(["--state-dir", str(self.path.parent), "codex-collect",
                                              "--task", "task", "--id", "qa"]), 0)
        record = factory.load_task(self.path)
        assignment = record["assignments"]["qa"]
        self.assertEqual(assignment["commit_retry"]["observed"], observed)
        self.assertEqual(assignment["result"]["candidate"], candidate)
        self.assertEqual(factory.task_view(record)["allowances"], factory.task_view(before)["allowances"])
        self.assertEqual(integration.collected_native("qa", record, assignment, current=False, observe_exit=False)[2]["candidate"], candidate)
        backup = self.args.receipt.with_suffix(".before-retry.json")
        backup.write_bytes(raw + b" ")
        with self.assertRaisesRegex(factory.FactoryError, "original native receipt changed"):
            integration.collected_native("qa", record, assignment, current=False, observe_exit=False)
        backup.write_bytes(raw)
        unproven = {**assignment, "commit_retry": None}
        with self.assertRaisesRegex(factory.FactoryError, "original failed Rex observation"):
            integration.collected_native("qa", record, unproven, current=False, observe_exit=False)
        historical = dict(assignment)
        del historical["commit_retry"]
        old = json.loads(committed)
        old["before_commit_retry"] = {key: json.loads(raw)[key] for key in ("state", "error", "candidate", "commit")}
        old.pop("commit_retry_evidence")
        captured = dict(receipt=json.dumps(old), brief=self.args.brief.read_text(), events=events_before.decode())
        with self.assertRaisesRegex(factory.FactoryError, "matching original commit retry intent"):
            integration.collected_native("qa", record, historical, current=False, observe_exit=False, captured=captured)
        runner = ready_runner.Runner.__new__(ready_runner.Runner)
        runner.from_writer, runner.rex, runner.server = "qa", sys.executable, "unix:///test.sock"
        runner.supplied_plan = {"jobs": [{"task": "task", "id": "verifier"}]}
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value={"state":"lost"}):
            self.assertEqual(runner.writer_target(self.path, before["inputs"])[2]["candidate"], candidate)
        with self.assertRaises(factory.FactoryError):
            factory.retry_writer_commit(self.path, "qa", preserved)
        self.assertEqual(self.args.events.read_bytes(), events_before)
        self.assertEqual(self.args.receipt.read_bytes(), committed)
        self.assertEqual(attempts.read_text().splitlines(), ["commit"])
        self.assertEqual(len(self.spawns), 1)

    def test_retry_completed_writer_commit_uses_original_events_index_and_hook(self):
        self.recover_and_route(normalized="crlf")

    def test_export_recovered_v14_writer_keeps_bundle_v1(self):
        import writer_transfer
        runtime, observed, _ = self.refused_writer(measured_writer=True, config=True)
        original = factory.load_task(self.path)
        assignment = original["assignments"]["qa"]
        assignment["closed"] = dict(state="failed", exit=observed["exit"], reason=None,
                                    session_id=observed["session_id"], capture=None, at=1000)
        factory.save(self.path, original)
        target = factory.retry_writer_commit(self.path, "qa", runtime)
        task = factory.hold_task(self.path, "Transfer fixture", request_id="export", expected_revision=None)
        self.assertEqual(task["schema_version"], 14)
        self.assertTrue(task["assignments"]["qa"]["commit_retry"]["observed"]["closed"])
        factory.git_run(".", "remote", "add", "origin", "https://github.com/fixture/project.git").check_returncode()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        out = Path(directory) / "transfer.bundle"
        before = self.path.read_bytes()
        _, digest = writer_transfer.export_writer(self.path, assignment_id="qa", to_host="other-host",
                                                  to_task="dst", out_path=str(out))
        raw = out.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
        exported = json.loads(raw)
        self.assertEqual(exported["schema_version"], 1)
        self.assertEqual(exported["candidate"], target["candidate"])
        self.assertEqual(exported["contributors"], [{"id": "qa", "context": "thread-fixture"}])
        self.assertEqual(self.path.read_bytes(), before)

    def test_failed_reservation_save_prevents_pane_creation(self):
        self.writer()
        save = factory.save

        def refuse(path, value, **options):
            if path == self.path and value.get("schema_version") == 14:
                self.assertEqual(value["assignments"]["qa"]["state"], "launching")
                raise OSError("reservation save failed")
            return save(path, value, **options)

        with patch.object(factory, "save", side_effect=refuse), self.assertRaisesRegex(OSError, "reservation save failed"):
            self.launch_assignment(write=True, commit_message=self.args.commit_message, execute=False)
        self.assertEqual(factory.load_task(self.path)["schema_version"], 11)
        self.assertFalse(any(call[0] == "new" or call[:2] == ("window", "new") for call in FakeRex.calls))
        self.assertFalse(self.spawns)

    def test_successor_reservation_reads_only_frozen_assignment(self):
        self.writer()
        record, assignment = self.launch_assignment(write=True, commit_message=self.args.commit_message, execute=False)
        self.assertFalse(self.args.receipt.exists())
        assignment.update(state="abandoned", abandoned=dict(reason="Launch rejected", at=1000))
        del assignment["window_id"], assignment["block_id"]
        for tag in (13, 14):
            record["schema_version"] = tag
            factory.save(self.path, record)
            before = self.path.read_bytes()
            with patch.object(factory, "local_runtime_digest", side_effect=AssertionError("measured installation")), \
                    patch.object(factory, "role_spec", side_effect=AssertionError("read installed role")), \
                    patch.object(factory, "connect", side_effect=AssertionError("queried Rex")):
                self.assertEqual(factory.load_task(self.path), record)
            self.assertEqual(self.path.read_bytes(), before)
        for change in ("attestation", "digest", "job", "mode"):
            damaged = copy.deepcopy(record)
            item = damaged["assignments"]["qa"]
            if change == "attestation":
                del item["native_launch"]
            elif change == "digest":
                item["native_launch"]["request"] = "0" * 64
            else:
                argv = item["request"]["command"]
                if change == "job":
                    argv[argv.index("--job") + 1] = "other/qa"
                else:
                    del argv[argv.index("--commit-message"):argv.index("--commit-message") + 2]
                item["native_launch"]["request"] = factory.request_digest(item["request"])
            factory.save(self.path, damaged)
            before = self.path.read_bytes()
            with self.subTest(change=change), self.assertRaisesRegex(factory.FactoryError, "attested Codex commit writer reservation"):
                factory.load_task(self.path)
            self.assertEqual(self.path.read_bytes(), before)

    def test_reset_requires_bound_v9_before_rex_or_checkout(self):
        self.writer(exit_code=1)
        record, assignment = self.launch_assignment(write=True, commit_message=self.args.commit_message)
        failed = json.loads(self.args.receipt.read_bytes())
        self.assertEqual((record["schema_version"], failed["schema_version"], failed["state"]), (14, 9, "failed"))
        self.assertNotIn("commit_retry_evidence", failed)
        self.assertNotIn("commit_retry", assignment)
        ignored = self.repo / "ignored"
        (self.repo / ".git/info/exclude").write_text("ignored\n")
        ignored.write_text("keep this edit\n")
        paths = (self.path, self.args.receipt, self.args.events, self.repo / "feature.py", ignored,
                 self.args.worktree_git_dir / "HEAD", self.args.worktree_git_dir / "index")
        cli = ["--state-dir", str(self.root), "reset", "--task", "task", "--id", "qa"]
        for change in ({"schema_version": 8}, {"schema_version": 10}, {"schema_version": True},
                       {"schema_version": 9.0}, {"kind": "grok-execution"}):
            factory.save(self.args.receipt, {**failed, **change, "state": "starting"})
            before = [p.read_bytes() for p in paths]
            out, err = StringIO(), StringIO()
            with self.subTest(change=change), patch.object(factory, "connect", side_effect=AssertionError("Rex")), \
                    patch.object(factory, "check_repository", side_effect=AssertionError("checkout inspection")), \
                    patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected child")), \
                    redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(factory.main(cli), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "factory: Receipt version does not match the bound producer; preserve the receipt and checkout\n")
            self.assertFalse(factory.reset_patch(self.args.receipt).exists())
            self.assertEqual([p.read_bytes() for p in paths], before)
        factory.save(self.args.receipt, {**failed, "state": "starting"})
        with patch.object(factory, "Rex", FakeRex), self.assertRaisesRegex(factory.FactoryError, "receipt is unfinished"):
            factory.reset_writer(self.path, assignment_id="qa")
        with patch.object(factory, "Rex", FakeRex), patch.object(FakeRex, "instance", "restarted"):
            restored = factory.reset_writer(self.path, assignment_id="qa")
        self.assertIn("+answer = 42", Path(restored["patch"]).read_text())
        self.assertEqual(json.loads(self.args.receipt.read_bytes())["state"], "starting")

    def test_pre_tidy_retry_observation_must_match_retained_exit(self):
        runtime, observed, _ = self.refused_writer(measured_writer=True)
        with patch.object(factory, "status", return_value=observed), patch.object(factory, "connect", return_value=self.rex):
            factory.retry_writer_commit(self.path, "qa", runtime)
        record = factory.load_task(self.path)
        assignment = record["assignments"]["qa"]
        self.assertNotIn("closed", assignment["commit_retry"]["observed"])
        assignment["closed"] = dict(state="failed", exit=observed["exit"], reason=None,
                                    session_id=observed["session_id"], capture=None, at=1000)
        factory.save(self.path, record)
        self.assertEqual(factory.load_task(self.path), record)
        cli = ["--state-dir", str(self.root), "codex-collect", "--task", "task", "--id", "qa"]
        with patch.object(factory, "connect", side_effect=AssertionError("Rex")), redirect_stdout(StringIO()):
            self.assertEqual(factory.main(cli), 0)
        assignment["closed"]["exit"] = {"exit_code": 2}
        factory.save(self.path, record)
        paths = (self.path, self.args.receipt, self.args.events, self.args.receipt.with_suffix(".before-retry.json"),
                 self.args.receipt.with_suffix(".report.txt"), self.args.worktree_git_dir / "index", self.repo / "feature.py")
        before = [p.read_bytes() for p in paths]
        with self.assertRaisesRegex(factory.FactoryError, "original failed Rex observation"):
            factory.load_task(self.path)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected child")):
            self.assertEqual(factory.main(cli), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("original failed Rex observation", err.getvalue())
        self.assertEqual([p.read_bytes() for p in paths], before)

    def test_crash_after_intent_spends_retry_before_receipt_marker(self):
        runtime, observed, attempts = self.refused_writer(measured_writer=True)
        paths = [self.args.receipt, self.args.events, self.repo / ".git/index"]
        before = [p.read_bytes() for p in paths]
        original = hashlib.sha256(before[0]).hexdigest()
        save = factory.save

        def crash(path, value, **options):
            save(path, value, **options)
            if path == self.path and value["schema_version"] == 14:
                raise OSError("interrupted after intent")

        with patch.object(factory, "status", return_value=observed), patch.object(factory, "connect", return_value=self.rex):
            with patch.object(factory, "save", side_effect=crash), self.assertRaisesRegex(OSError, "after intent"):
                factory.retry_writer_commit(self.path, "qa", runtime)
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        record = factory.load_task(self.path)
        self.assertEqual(record["schema_version"], 14)
        intent = record["assignments"]["qa"]["commit_retry"]
        self.assertEqual(intent, {"original": original, "observed": observed})
        self.assertEqual(self.args.receipt.with_suffix(".before-retry.json").read_bytes(), before[0])
        self.assertEqual([p.read_bytes() for p in paths], before)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertFalse(attempts.exists())
        self.assertEqual(len(self.spawns), 1)

        for tag in (0, 10, 11, 12, 13, 15, 16):
            with self.subTest(tag=tag):
                factory.save(self.path, {**record, "schema_version": tag})
                raw = self.path.read_bytes()
                with self.assertRaises(factory.FactoryError):
                    factory.load_task(self.path)
                self.assertEqual(self.path.read_bytes(), raw)
        assignment = record["assignments"]["qa"]
        for bad in (None, {**intent, "extra": False}, {**intent, "original": original[:-1]},
                    {**intent, "original": original.upper()},
                    *({**intent, "observed": {**observed, key: value}} for key, value in (
                        ("role", "qa"), ("session_id", "other"), ("window_id", "other"), ("block_id", "other"),
                        ("closed", False), ("state", "exited"), ("exit", {"exit_code": True}),
                        ("exit", {"exit_code": 0}), ("exit", {"exit_code": 1.5})))):
            with self.subTest(bad=bad):
                assignment["commit_retry"] = bad
                factory.save(self.path, record)
                raw = self.path.read_bytes()
                with self.assertRaisesRegex(factory.FactoryError, "intent"):
                    factory.load_task(self.path)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_refused_retry_preserves_legacy_task_and_native_receipt(self):
        runtime, _, attempts = self.refused_writer()
        task = json.loads(self.path.read_bytes())
        task["schema_version"] = 10
        task.pop("acceptance", None)
        assignment = task["assignments"]["qa"]
        del assignment["interpreter"], assignment["native_launch"]
        raw = json.dumps(task, indent=3).replace("\n", "\r\n").encode()
        receipt = self.args.receipt.read_bytes()
        index = (self.repo / ".git/index").read_bytes()
        with patch.object(factory, "connect", side_effect=AssertionError("Rex contacted on refusal")):
            for cli in (True, False):
                with self.subTest(cli=cli):
                    self.path.write_bytes(raw)
                    if cli:
                        error = StringIO()
                        with redirect_stderr(error):
                            self.assertEqual(factory.main(["--state-dir", str(self.root), "retry-commit",
                                "--task", "task", "--id", "qa", "--original-runtime", str(runtime)]), 1)
                        self.assertIn("verified original launch digest", error.getvalue())
                    else:
                        with self.assertRaisesRegex(factory.FactoryError, "verified original launch digest"):
                            factory.retry_writer_commit(self.path, "qa", runtime)
                    self.assertEqual(self.path.read_bytes(), raw)
                    self.assertEqual(self.args.receipt.read_bytes(), receipt)
                    self.assertEqual((self.repo / ".git/index").read_bytes(), index)
                    self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
                    self.assertFalse(attempts.exists())

    def check_retry_stage_change(self, change):
        runtime, observed, attempts = self.refused_writer(stage_change=change, hook_exit=17)
        original = self.args.receipt.read_bytes()
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent"):
                factory.retry_writer_commit(self.path, "qa", runtime)
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(self.args.receipt.with_suffix(".before-retry.json").read_bytes(), original)
        failed = json.loads(self.args.receipt.read_bytes())
        self.assertEqual(failed["commit"]["state"], "preparing")
        self.assertIn("Staged source differs from the retained writer tree", failed["error"])
        self.assertEqual((self.repo / "feature.py").read_bytes(), b"answer = 42\n")
        self.assertFalse(os.access(self.repo / "feature.py", os.X_OK))
        self.assertEqual(factory.git_run(".", "show", ":feature.py").stdout, "answer = 43\n" if change == "bytes" else "answer = 42\n")
        self.assertTrue(factory.git_run(".", "ls-files", "--stage", "feature.py").stdout.startswith(
            "100755 " if change == "mode" else "100644 "))
        self.assertEqual(attempts.read_text().splitlines(), ["commit"])
        self.assertEqual(len(self.spawns), 1)

    def test_retry_refuses_transient_staged_bytes(self):
        self.check_retry_stage_change("bytes")

    def test_retry_refuses_transient_staged_mode(self):
        self.check_retry_stage_change("mode")

    def test_retry_checks_each_private_index_before_use(self):
        self.writer()
        path = self.repo / "feature.py"
        path.write_bytes(b"answer = 42\n")
        self.assertEqual(factory.git_run(".", "add", "feature.py").returncode, 0)
        tree = factory.git_run(".", "write-tree").stdout.strip()
        run = subprocess.run
        def transport(command, **options):
            if len(command) > 1 and command[1] == "sandbox":
                command = command[command.index("--") + 1:]
            return run(command, **options)
        with patch.object(factory.subprocess, "run", side_effect=transport):
            for signing in (False, True):
                with self.subTest(signing=signing):
                    self.assertEqual(factory.git_run(".", "update-index", "--chmod=-x", "feature.py").returncode, 0)
                    with factory_commit.isolated_git(self.args, self.identity, signing=signing,
                                                     read_only=not signing, staged_tree=tree):
                        run(["git", "update-index", "--chmod=+x", "feature.py"], check=True)
                        self.assertEqual(factory.git_run(".", "write-tree").stdout.strip(), tree)
                    with self.assertRaisesRegex(factory.FactoryError, "Staged source differs"):
                        with factory_commit.isolated_git(self.args, self.identity, signing=signing,
                                                         read_only=not signing, staged_tree=tree):
                            self.fail("Unverified index reached the hook or commit")

    def check_retry_changed_attributes(self, attributes, *, original, changed, staged):
        attributes.write_text(original)
        runtime, observed, attempts = self.refused_writer(crlf=True)
        raw = self.args.receipt.read_bytes()
        receipt = {**json.loads(raw), "before_commit_retry": hashlib.sha256(raw).hexdigest()}
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)
        self.assertEqual(self.scans, [])
        attributes.write_text(changed)
        task = self.path.read_bytes()
        index = (self.repo / ".git/index").read_bytes()
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            with self.assertRaisesRegex(factory.FactoryError, "staged tree changed"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        self.assertFalse(attempts.exists())
        self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
        self.assertEqual(self.args.receipt.read_bytes(), raw)
        self.assertEqual(self.path.read_bytes(), task)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        git_run = factory.git_run

        def restore_after_add(repository, *command, **options):
            result = git_run(repository, *command, **options)
            if command[-4:] == ("add", "--all", "--", "."):
                attributes.write_text(original)
            return result

        with patch.object(factory, "git_run", side_effect=restore_after_add):
            with self.assertRaisesRegex(factory.FactoryError, "Staged source differs"):
                factory_commit.commit_changes(self.args, receipt, git_scope=self.git_scope, scan=self.scan)
        self.assertEqual(attributes.read_text(), original)
        self.assertEqual(factory.git_run_bytes(".", "show", ":feature.py").stdout, staged)
        self.assertEqual((self.repo / "feature.py").read_bytes(), b"answer = 42\r\n")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(self.scans, [])
        self.assertEqual(self.args.receipt.read_bytes(), raw)

    def test_retry_binds_original_info_attributes(self):
        self.check_retry_changed_attributes(self.repo / ".git/info/attributes", original="feature.py -text\n",
                                            changed="feature.py text eol=lf\n", staged=b"answer = 42\n")

    def test_retry_binds_original_external_attributes(self):
        attributes = self.root / "attributes"
        self.assertEqual(factory.git_run(".", "config", "core.attributesFile", "../attributes").returncode, 0)
        self.check_retry_changed_attributes(attributes, original="feature.py text eol=lf\n",
                                            changed="feature.py -text\n", staged=b"answer = 42\r\n")

    def test_active_filter_prevents_retry_evidence_without_executing_callbacks(self):
        self.writer()
        effect = shlex.quote(str(self.root / "callback-ran"))
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {effect}\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        self.assertEqual(factory.git_run(".", "config", "filter.fixture.clean", f"touch {effect} && cat").returncode, 0)
        (self.repo / ".git/info/attributes").write_text("feature.py filter=fixture\n")
        _, fingerprint = factory_commit.git_policy_config(factory.command_environment())
        admission, _ = factory_commit.recovery_policy(fingerprint, hook)
        refusal = factory.FactoryError(factory_commit.UNSUPPORTED_PRECOMMIT)
        with patch.object(factory_commit, "checked_precommit", side_effect=[(admission, True), refusal]):
            receipt = self.execute()
        self.assertIn("Cannot prove the original normalized tree", receipt["error"])
        self.assertIn("active Git filters", receipt["error"])
        self.assertNotIn("commit_retry_evidence", receipt)
        self.assertFalse(factory.retryable_commit(receipt, self.args))
        self.assertEqual(receipt["commit"]["state"], "preparing")
        self.assertEqual(receipt["report"]["outcome"], "completed")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)
        self.assertEqual((self.repo / "feature.py").read_bytes(), b"answer = 42\n")
        self.assertFalse((self.root / "callback-ran").exists())
        self.assertEqual(self.scans, [])

    def test_retry_stages_with_git_clean_conversion_and_filemode_policy(self):
        (self.repo / ".git/info/attributes").write_text("feature.py text eol=lf\n")
        self.assertEqual(factory.git_run(".", "config", "core.fileMode", "false").returncode, 0)
        self.refused_writer(crlf=True)
        original = self.args.receipt.read_bytes()
        receipt = {**json.loads(original), "before_commit_retry": hashlib.sha256(original).hexdigest()}
        factory_commit.commit_changes(self.args, receipt, git_scope=self.git_scope, scan=self.scan)
        self.assertEqual(receipt["commit"]["state"], "created")
        self.assertEqual(factory.git_commit(".", "HEAD^"), self.candidate)
        self.assertEqual(factory.git_run_bytes(".", "show", "HEAD:feature.py").stdout, b"answer = 42\n")
        self.assertTrue(factory.git_run(".", "ls-tree", "HEAD", "feature.py").stdout.startswith("100644 "))
        self.assertEqual((self.repo / "feature.py").read_bytes(), b"answer = 42\r\n")
        self.assertEqual(self.scans, [receipt["commit"]["staged_tree"]])

    def test_retry_refuses_equivalent_index_replaced_before_finished_at(self):
        capture = factory_commit.capture_retry_evidence
        index = self.repo / ".git/index"
        def replace_after_proof(*args, **options):
            proof = capture(*args, **options)
            replacement = index.with_suffix(".replacement")
            shutil.copy2(index, replacement)
            replacement.replace(index)
            return proof
        with patch.object(factory_commit, "capture_retry_evidence", side_effect=replace_after_proof):
            runtime, observed, attempts = self.refused_writer()
        receipt, task = self.args.receipt.read_bytes(), self.path.read_bytes()
        self.assertLessEqual(index.stat().st_ctime, json.loads(receipt)["finished_at"])
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            with self.assertRaisesRegex(factory.FactoryError, "writer index changed"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        self.assertFalse(attempts.exists())
        self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
        self.assertEqual(self.args.receipt.read_bytes(), receipt)
        self.assertEqual(self.path.read_bytes(), task)

    def test_capture_refuses_writer_file_changed_during_private_add(self):
        self.writer()
        admin = self.args.worktree_git_dir
        factory_commit.prepare_writer(self.args, Path(sys.executable), (self.repo, factory.git_common_dir("."), admin))
        _, fingerprint = factory_commit.git_policy_config(factory.command_environment())
        run = factory.git_run
        feature = self.repo / "feature.py"
        feature.write_text("original\n")
        index = (admin / "index").read_bytes()
        def change_after_add(repository, *command, **opts):
            result = run(repository, *command, **opts)
            if command[-4:] == ("add", "--all", "--", "."):
                feature.write_text("changed\n")
            return result
        with patch.object(factory, "git_run", side_effect=change_after_add), self.assertRaisesRegex(
                factory.FactoryError, "files changed"):
            factory_commit.capture_retry_evidence(self.args, self.identity, dict(git=fingerprint), self.git_scope)
        self.assertEqual(feature.read_text(), "changed\n")
        self.assertEqual((admin / "index").read_bytes(), index)

    def test_retry_tool_failure_after_intent_preserves_both_receipts(self):
        runtime, observed, _ = self.refused_writer()
        raw = self.args.receipt.read_bytes()
        save = factory.save
        def lose_tool_after_intent(path, value, **options):
            save(path, value, **options)
            if path == self.args.receipt and "before_commit_retry" in value:
                (self.root / "hook-tool/pyvenv.cfg").unlink()
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            with patch.object(factory, "save", side_effect=lose_tool_after_intent), self.assertRaisesRegex(
                    factory.FactoryError, "attempt is spent") as stopped:
                factory.retry_writer_commit(self.path, "qa", runtime)
            self.assertIn("Unsupported pre-commit installation", json.loads(self.args.receipt.read_bytes())["error"])
            self.assertNotIn("fresh assignment ID", str(stopped.exception))
            with self.assertRaisesRegex(factory.FactoryError, "attempt is spent"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        self.assertEqual(self.args.receipt.with_suffix(".before-retry.json").read_bytes(), raw)
        self.assertEqual(json.loads(self.args.receipt.read_bytes())["state"], "failed")
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(len(self.spawns), 1)

    def test_held_retry_preserves_matching_inputs_and_evidence(self):
        runtime, _, attempts = self.refused_writer()
        factory.hold_task(self.path, "Operator hold")
        evidence = [self.path, self.args.receipt, self.args.events, self.repo / ".git/index"]
        before = [path.read_bytes() for path in evidence]
        with patch.object(factory, "connect", side_effect=AssertionError("Rex contacted while held")):
            with self.assertRaisesRegex(factory.FactoryError, "task is held. No new commit attempt occurred"):
                factory.retry_writer_commit(self.path, "qa", runtime)
        self.assertEqual([path.read_bytes() for path in evidence], before)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
        self.assertFalse(attempts.exists())
        self.assertEqual(len(self.spawns), 1)

    def test_original_failure_preserves_ignored_attributes(self):
        self.refused_writer(ignored=True)
        self.assertEqual((self.repo / ".gitattributes").read_text(), "feature.py text eol=lf\n")
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")
        self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)

    def test_direct_selection_stops_at_first_command(self):
        for body in ("# exec pre-commit run", "if true; then pre-commit run; fi", "true\npre-commit run",
                     "set -eu\nset -eu\npre-commit run", "pre-commit run && true", "pre-commit run; exit 0",
                     'pre-commit "run"', "pre-commit $mode", "pre-commit $(true)", "pre-commit run >log",
                     "pre-commit run \\\n--all-files", "pre-commit run | cat", "pre-commit *"):
            with self.subTest(body=body):
                self.assertIsNone(factory_commit.precommit_selection(self.repo / "hook", b"#!/bin/sh\n" + body.encode()))

    def test_v9_retry_requires_exact_proof_and_positive_hook_selection(self):
        runtime, observed, attempts = self.refused_writer()
        receipt = json.loads(self.args.receipt.read_bytes())
        policy = receipt["commit_retry_evidence"]["hook_policy"]
        # This is the complete historical field set. Selection was never recorded.
        self.assertEqual(set(policy), {"git", "hook", "mode", "cache", "hook_sha256", "config_sha256"})
        self.assertIsNone(policy["config_sha256"])
        hook = Path(policy["hook"])
        config = self.repo / ".pre-commit-config.yaml"
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            def refuse(reason):
                factory.save(self.args.receipt, receipt)
                evidence = [self.path, self.args.receipt, self.args.events, self.repo / ".git/index"]
                before = [path.read_bytes() for path in evidence]
                with patch.object(factory_commit, "probe_precommit") as probe, self.assertRaisesRegex(factory.FactoryError, reason):
                    factory.retry_writer_commit(self.path, "qa", runtime)
                probe.assert_not_called()
                self.assertFalse(attempts.exists())
                self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
                self.assertEqual([path.read_bytes() for path in evidence], before)
                self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

            proof = receipt["commit_retry_evidence"]
            for change in ({"extra": None}, {"index": "a" * 63}, {"files": "A" * 64},
                           {"scanner_sha256": False}, {"expected_tree": "a" * 64}):
                receipt["commit_retry_evidence"] = {**proof, **change}
                refuse("unproven")
            receipt["commit_retry_evidence"] = proof
            for change in ({"git": 0}, {"hook_sha256": "0" * 63}, {"mode": True}, {"mode": 0o100700},
                           {"config_sha256": ""}, {"hook": "relative"}, {"cache": "relative"}, {"extra": None}):
                proof["hook_policy"] = {**policy, **change}
                refuse("hook policy is unproven")
            proof["hook_policy"] = policy
            del policy["config_sha256"]
            refuse("hook policy is unproven")
            hook.write_text("#!/bin/sh\n# pre-commit run\nexit 0\n")
            policy.update(hook_sha256=hashlib.sha256(hook.read_bytes()).hexdigest(), config_sha256=None)
            refuse("does not select a supported")
            config.write_text("repos: []\n")
            refuse("policy changed")  # Historical null proves absence.
            policy["config_sha256"] = hashlib.sha256(config.read_bytes()).hexdigest()
            refuse("does not select a supported")
            config.unlink()
            refuse("policy changed")

    def test_retry_refuses_unproven_policy_changed_hook_config_and_nested_ignored_output(self):
        preserved, observed, attempts = self.refused_writer()
        raw = self.args.receipt.read_bytes()
        receipt = json.loads(raw)
        hook = self.repo / ".git/hooks/pre-commit"
        content = hook.read_bytes()
        which = shutil.which
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            def refuse(reason):
                with self.assertRaisesRegex(factory.FactoryError, reason):
                    factory.retry_writer_commit(self.path, "qa", preserved)
                self.assertFalse(attempts.exists())
                self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
                self.assertEqual(factory.git_run(".", "diff", "--cached", "--quiet").returncode, 0)
            for changes in ({"error": "unknown staging effect"}, {"exit_code": False},
                            {"commit": {**receipt["commit"], "staged_tree": self.candidate}},
                            {"report": {"outcome": "completed", "artifacts": ["changed"]}},
                            {"native_process": {**receipt["native_process"], "pid": os.getpid()}},
                            {"commit_retry_evidence": None}):
                factory.save(self.args.receipt, {**receipt, **changes})
                refuse("pre-staging|original events|stopped native|unproven")
            legacy = dict(receipt["commit_retry_evidence"])
            del legacy["expected_tree"]
            factory.save(self.args.receipt, {**receipt, "commit_retry_evidence": legacy})
            old_receipt, old_task = self.args.receipt.read_bytes(), self.path.read_bytes()
            refuse("retry evidence is unproven")
            self.assertEqual(self.args.receipt.read_bytes(), old_receipt)
            self.assertEqual(self.path.read_bytes(), old_task)
            self.assertFalse(self.args.receipt.with_suffix(".before-retry.json").exists())
            self.args.receipt.write_bytes(raw)
            with patch.object(factory, "status", return_value={"state":"lost"}):
                refuse("not exited")
            with patch.object(factory_commit.shutil, "which", side_effect=lambda name, **options:
                    None if name == "pre-commit" else which(name, **options)):
                refuse("restore its admitted entry point")
            with patch.dict(os.environ, PRE_COMMIT_HOME=str(self.root / "other-cache/pre-commit")):
                refuse("policy changed")
            hook.chmod(0o600)
            refuse("policy changed")
            hook.chmod(0o700)
            hook.write_bytes(content + b"\n")
            refuse("policy changed")
            hook.write_bytes(content)
            self.assertEqual(factory.git_run(".", "config", "commit.gpgsign", "true").returncode, 0)
            refuse("signing")
            self.assertEqual(factory.git_run(".", "config", "commit.gpgsign", "false").returncode, 0)
            (self.repo / "empty").mkdir()
            (self.repo / "cache/nested").mkdir(parents=True)
            (self.repo / "cache/nested/output").write_text("writer output")
            refuse("preserves ignored output and empty directories")
            self.assertTrue((self.repo / "empty").is_dir())
            self.assertEqual((self.repo / "cache/nested/output").read_text(), "writer output")
            nested = self.repo / "cache/nested/external"
            nested.write_text("external output")
            refuse("preserves ignored output")
            self.assertEqual(nested.read_text(), "external output")
            config = self.repo / ".pre-commit-config.yaml"
            config.write_text("repos: []\n")
            refuse("policy changed")
            self.assertEqual(self.args.receipt.read_bytes(), raw)

    def test_retry_refuses_changed_git_exclusions_without_consuming_attempt(self):
        external = self.root / "git-ignore"
        external.touch()
        runtime, observed, attempts = self.refused_writer(external_ignore=external)
        receipt = self.args.receipt.read_bytes()
        index = (self.repo / ".git/index").read_bytes()
        source = self.repo / "feature.py"
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            for exclude in (self.repo / ".git/info/exclude", external):
                with self.subTest(exclude=exclude):
                    previous = exclude.read_bytes()
                    exclude.write_bytes(previous + b"\nfeature.py\n")
                    with self.assertRaisesRegex(factory.FactoryError, "Git ignore scope"):
                        factory.retry_writer_commit(self.path, "qa", runtime)
                    self.assertEqual(source.read_text(), "answer = 42\n")
                    self.assertEqual(self.args.receipt.read_bytes(), receipt)
                    self.assertEqual((self.repo / ".git/index").read_bytes(), index)
                    self.assertFalse(attempts.exists())
                    self.assertNotIn("commit_retry", factory.load_task(self.path)["assignments"]["qa"])
                    exclude.write_bytes(previous)

    def test_retry_cannot_commit_an_edit_hidden_between_verification_and_git_add(self):
        self.refused_writer()
        raw = self.args.receipt.read_bytes()
        receipt = {**json.loads(raw), "before_commit_retry": hashlib.sha256(raw).hexdigest()}
        git_run = factory.git_run
        def change_exclusion(repository, *command, **options):
            if "add" in command:
                (self.repo / ".git/info/exclude").write_text("feature.py\n")
            return git_run(repository, *command, **options)
        with patch.object(factory, "git_run", side_effect=change_exclusion):
            with self.assertRaisesRegex(factory.FactoryError, "Staged source differs"):
                factory_commit.commit_changes(self.args, receipt, git_scope=self.git_scope, scan=self.scan)
        self.assertEqual(self.scans, [])
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual((self.repo / "feature.py").read_text(), "answer = 42\n")

    def test_retry_preserves_a_new_nested_file_after_the_last_file_check(self):
        self.refused_writer()
        (self.repo / "empty").mkdir()
        (self.repo / "cache/nested").mkdir(parents=True)
        (self.repo / "cache/nested/output").write_text("writer output")
        subprocess.run(["git", "init", "-q", str(self.repo / "cache/nested")], check=True)
        receipt = json.loads(self.args.receipt.read_text())
        receipt["before_commit_retry"] = hashlib.sha256(self.args.receipt.read_bytes()).hexdigest()
        walk = os.walk
        late = self.repo / "cache/nested/new/output"
        def after_walk(*args, **kwargs):
            yield from walk(*args, **kwargs)
            if kwargs.get("topdown", True):
                late.parent.mkdir()
                late.write_text("concurrent output")
        index = (self.repo / ".git/index").read_bytes()
        listed = factory.git_run(".", "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--ignored")
        self.assertIn("!! cache/nested/", listed.stdout.splitlines())
        with patch.object(factory_commit.os, "walk", side_effect=after_walk):
            try:
                with self.assertRaisesRegex(factory.FactoryError, "preserves ignored output"):
                    factory_commit.commit_changes(self.args, receipt, git_scope=self.git_scope, scan=self.scan)
            finally:
                self.assertTrue(late.is_file(), "recovery removed output created after the last file check")
        self.assertEqual(late.read_text(), "concurrent output")
        self.assertEqual((self.repo / "cache/nested/output").read_text(), "writer output")
        self.assertTrue((self.repo / "empty").is_dir())
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)

    def first_commit_policy_drift(self, change):
        self.writer()
        hook = self.repo / ".git/hooks/pre-commit"
        effect = self.root / "hook-ran"
        hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(effect))}\n")
        hook.chmod(0o700)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        if change == "signing":
            self.assertEqual(factory.git_run(".", "config", "gpg.format", "ssh").returncode, 0)
            self.assertEqual(factory.git_run(".", "config", "commit.gpgsign", "true").returncode, 0)
        original = self.spawn
        async def drift(*command, **options):
            result = await original(*command, **options)
            if change == "signing":
                self.assertEqual(factory.git_run(".", "config", "commit.gpgsign", "false").returncode, 0)
            elif change == "remove":
                hook.unlink()
            elif change == "mode":
                hook.chmod(0o600)
            else:
                hook.write_text(hook.read_text() + "# changed\n")
            return result
        self.spawn = drift
        index = self.repo / ".git/index"
        before = index.read_bytes() if index.exists() else None
        receipt = self.execute()
        self.assertEqual(factory.git_commit(".", "HEAD"), self.candidate)
        self.assertEqual(index.read_bytes() if index.exists() else None, before)
        self.assertFalse(effect.exists())
        self.assertEqual(self.scans, [])
        self.assertIn("policy changed before staging", receipt["error"])
        self.assertNotIn("commit_retry_evidence", receipt)

    def test_first_commit_refuses_changed_hook_mode(self):
        self.first_commit_policy_drift("mode")

    def test_first_commit_refuses_changed_hook_bytes(self):
        self.first_commit_policy_drift("bytes")

    def test_first_commit_refuses_removed_hook(self):
        self.first_commit_policy_drift("remove")

    def test_first_commit_refuses_disabled_signing(self):
        self.first_commit_policy_drift("signing")

    def test_standalone_hook_without_a_path_tool_still_runs(self):
        self.writer()
        hook = self.repo / ".git/hooks/pre-commit"
        effect = self.root / "hook-ran"
        script = hook.with_name("local-check.sample")
        script.write_text(f"#!/bin/sh\necho checked > {shlex.quote(str(effect))}\n")
        script.chmod(0o700)
        hook.symlink_to(script.name)
        self.assertEqual(factory.git_run(".", "config", "core.hooksPath", ".git/hooks").returncode, 0)
        with patch.dict(os.environ, PATH=str(self.root)):
            self.assertIsNone(shutil.which("pre-commit"))
            receipt = self.execute()
        self.assertEqual(receipt["state"], "completed", receipt["error"])
        self.assertEqual(effect.read_text(), "checked\n")

    def test_retry_refuses_moved_source_index_head_and_reset_evidence(self):
        preserved, observed, attempts = self.refused_writer()
        raw = self.args.receipt.read_bytes()
        with patch.object(factory, "connect", return_value=self.rex), patch.object(factory, "status", return_value=observed):
            marker = factory.reset_patch(self.args.receipt)
            marker.touch()
            with self.assertRaisesRegex(factory.FactoryError, "retained edits"):
                factory.retry_writer_commit(self.path, "qa", preserved)
            marker.unlink()
            (self.repo / "feature.py").write_text("external edit\n")
            with self.assertRaisesRegex(factory.FactoryError, "files changed"):
                factory.retry_writer_commit(self.path, "qa", preserved)
            self.assertEqual(factory.git_run(".", "add", "feature.py").returncode, 0)
            with self.assertRaisesRegex(factory.FactoryError, "index changed"):
                factory.retry_writer_commit(self.path, "qa", preserved)
            self.assertEqual(factory.git_run(".", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "External commit").returncode, 0)
            with self.assertRaisesRegex(factory.FactoryError, "original physical writer checkout"):
                factory.retry_writer_commit(self.path, "qa", preserved)
        self.assertFalse(attempts.exists())
        self.assertEqual(self.args.receipt.read_bytes(), raw)
        self.assertEqual(len(self.spawns), 1)

    def test_factory_writer_collection_binds_the_produced_commit_without_approving_it(self):
        self.writer()
        message = self.args.commit_message
        record, assignment = self.launch_assignment(write=True, commit_message=message)
        original = json.loads(self.args.receipt.read_text())
        before = self.path.read_bytes()
        for change in (dict(state="committing"), dict(parent="a" * 40), dict(message="Changed"),
                       dict(staged_tree=True), dict(candidate=self.candidate)):
            damaged = copy.deepcopy(original)
            damaged["commit"].update(change)
            self.args.receipt.write_text(json.dumps(damaged))
            with patch.object(factory, "status", return_value=dict(state="exited")), self.assertRaisesRegex(
                    factory.FactoryError, "commit evidence"):
                factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertEqual(self.path.read_bytes(), before)
        self.args.receipt.write_text(json.dumps(original))
        with patch.object(factory, "status", return_value=dict(state="exited")):
            result = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        produced = result["assignments"]["qa"]["result"]
        self.assertEqual(produced["outcome"], "completed")
        self.assertEqual(produced["candidate"], original["candidate"])
        self.assertFalse(factory.result_current(result, produced))
        selected = factory.set_inputs(self.path, candidate=produced["candidate"],
                                      requirements=produced["inputs"]["requirements"])
        self.assertTrue(factory.result_current(selected, produced))
        self.assertEqual(len(self.spawns), 1)

    def test_historical_worker_command_reconnects_and_collects_unchanged(self):
        record, assignment = self.launch_assignment(legacy=True)
        frozen = factory.codex_command(self.path, task="task", assignment_id="qa", codex=sys.executable,
                                        model="fixture-model", effort="high", cwd=str(self.repo))
        self.assertEqual(frozen, assignment["request"]["command"])
        original = self.args.receipt.read_bytes()
        with patch.object(factory, "status", return_value=dict(state="exited")):
            result = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertEqual(result["assignments"]["qa"]["result"]["outcome"], "approved")
        self.assertEqual(self.args.receipt.read_bytes(), original)
        self.assertEqual(len(self.spawns), 1)

    def test_version_four_receipt_remains_collectable_without_migration(self):
        # Independent old-format fixture: never obtain it from the current writer.
        path = self.root / "task.json"
        factory.admit(path, task="task", goal="Inspect legacy evidence", repository=str(self.repo),
                      acceptance=["fixture/legacy-acceptance.md"])
        factory.set_inputs(path, candidate=self.candidate, requirements="requirements-1")
        stream, receipt = self.root / "task.qa.codex.jsonl", self.root / "task.qa.codex.json"
        binary, gitdir = str(Path(sys.executable).resolve()), str(factory.git_dir(str(self.repo)))
        command = [sys.executable, str(factory.ROOT / "codex_worker.py"), "--job", "task/qa",
            "--codex", binary, "--model", "fixture-model", "--effort", "high", "--seconds", "600",
            "--repo", "{repository}", "--cwd", "{cwd}", "--brief", "{brief}",
            "--brief-sha256", "{brief_sha256}", "--candidate", "{candidate}",
            "--requirements", "{requirements}", "--events", str(stream), "--receipt", str(receipt),
            "--repo-identity", "{repository_identity}", "--worktree-git-dir", gitdir]
        FakeRex.sessions, FakeRex.calls = [], []
        FakeRex.fail_after_create, FakeRex.host = False, "test-host"
        with patch.object(factory, "Rex", FakeRex):
            record, assignment = factory.launch(path, task="task", assignment_id="qa", role="qa",
                goal="Review legacy candidate", cwd=str(self.repo), command=command, purpose="work",
                binary=sys.executable, server="unix:///test.sock")
        report = {"outcome": "approved", "artifacts": ["fixture/legacy-qa.txt"]}
        usage = {"input_tokens": 17, "output_tokens": 3}
        native = [{"type": "thread.started", "thread_id": "legacy-thread"}, {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(report)}},
            {"type": "turn.completed", "usage": usage}]
        stream.write_text("".join(json.dumps({"schema_version": 1, "kind": "codex-event-line",
            "data": json.dumps(event) + "\n"}) + "\n" for event in native))
        legacy = {"schema_version": 4, "kind": "codex-execution", "job": "task/qa", "state": "completed",
            "inputs": {"candidate": self.candidate, "requirements": "requirements-1"},
            "repository_identity": self.identity, "worktree_git_dir": gitdir,
            "brief_sha256": hashlib.sha256(Path(assignment["brief"]).read_bytes()).hexdigest(),
            "cwd": str(self.repo.resolve()), "requested_model": "fixture-model", "requested_effort": "high",
            "binary": binary, "writer": False, "created_at": 1000.0, "finished_at": 1001.0,
            "elapsed_seconds": 1.0, "exit_code": 0, "thread_id": "legacy-thread", "report": report,
            "usage": usage, "candidate": self.candidate, "events": str(stream), "error": None}
        receipt.write_text(json.dumps(legacy))
        original, original_stream = receipt.read_bytes(), stream.read_bytes()
        frozen = factory.codex_command(path, task="task", assignment_id="qa", codex=binary,
            model="fixture-model", effort="high", cwd=str(self.repo))
        self.assertEqual(frozen, command)
        with patch.object(factory, "status", return_value=dict(state="exited")):
            result = factory.collect_codex(path, "qa", FakeRex(sys.executable, "unix:///test.sock"), record, assignment)
        self.assertEqual(result["assignments"]["qa"]["result"]["outcome"], "approved")
        _, verified, _ = factory.codex_evidence("qa", result, result["assignments"]["qa"], collected=True)
        self.assertEqual(verified["report"], report)
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(stream.read_bytes(), original_stream)
        self.assertEqual(self.spawns, [])

    def test_installed_worker_holds_measured_bytes_through_entry_and_rejects_a_late_upgrade(self):
        project = self.root / "project" / "skills" / "acr__fixture"
        shutil.copytree(factory.ROOT.parent, project, ignore=shutil.ignore_patterns("__pycache__"))
        data = self.root / "data"
        home = data / "software-factory"
        installed = (home / "skill" / "runtime").resolve()
        # A worker process tries the real install while it is executing, then exits.
        (project / "runtime" / "codex_worker.py").write_text(
            "import factory\nfrom pathlib import Path\n"
            f"project = Path({str(project)!r}) / 'runtime'\n"
            "def main():\n"
            "    try:\n        factory.relocate('factory.py', [], root=project, execv=lambda *args: None)\n"
            "    except factory.FactoryError as exc:\n        print(exc)\n"
            "if __name__ == '__main__':\n    main()\n")
        factory.relocate("factory.py", [], root=project / "runtime", home=home, execv=lambda *args: None)
        with patch.dict(os.environ, XDG_DATA_HOME=str(data)), patch.object(factory, "ROOT", installed):
            record, _ = self.launch_assignment(execute=False)
            self.assertIn(record["assignments"]["qa"]["native_launch"]["runtime"], self.worker_argv)
            (project / "runtime" / "VERSION").write_text("1.0.0\n")
            (project / "runtime" / "codex_worker.py").write_text("raise AssertionError('replacement executed')\n")
            first = subprocess.run(self.worker_argv, capture_output=True, text=True, check=True)
            self.assertIn("retry the upgrade after active workers and controllers finish", first.stdout)
            factory.relocate("factory.py", [], root=project / "runtime", home=home, execv=lambda *args: None)
            changed = subprocess.run(self.worker_argv, capture_output=True, text=True)
        self.assertEqual(changed.returncode, 1)
        self.assertIn("Installed runtime changed after admission", changed.stderr)
        self.assertFalse(self.args.receipt.exists())

    def test_both_installed_collectors_exclude_upgrade_from_import_through_registration(self):
        offer = self.root / "project" / "skills" / "acr__fixture" / "runtime"
        home = self.root / "installation"
        installed = (home / "skill" / "runtime").resolve()
        shutil.copytree(factory.ROOT.parent, offer.parent, ignore=shutil.ignore_patterns("__pycache__"))
        # The fixture implements only Rex observation. Collection reads the real
        # brief, checkout, events and receipt and saves the normal result and report.
        with (offer / "factory.py").open("a") as module:
            module.write(f"""
def check_upgrade(phase):
    try:
        relocate("factory.py", [], root=Path({str(offer)!r}), home=Path({str(home)!r}),
                 execv=lambda *args: None)
    except FactoryError as exc:
        if "runtime is in use" not in str(exc):
            raise
        print(phase, file=sys.stderr)
    else:
        raise AssertionError("Upgrade completed during collection")

check_upgrade("locked at import")
connect = lambda *args: None
status = lambda *args: dict(state="exited")
tidy = lambda *args, **kwargs: dict(closed=[])
original_save_report = save_report
def save_report(receipt, report):
    check_upgrade("locked at registration")
    return original_save_report(receipt, report)
""")
        factory.relocate("factory.py", [], root=offer, home=home, execv=lambda *args: None)
        (offer / "VERSION").write_text("1.0.0\n")
        with patch.object(factory, "ROOT", installed):
            _, assignment = self.launch_assignment()
        pending = self.path.read_bytes()
        plan = self.root / "empty-plan"
        plan.write_text(json.dumps(dict(schema_version=1, jobs=[], limits=dict(tasks=1, workers=1,
            reserve_workers=0, minimum_remaining_percent=10))))
        commands = (
            ("factory", ["codex-collect", "--task", "task", "--id", "qa"]),
            ("ready_runner", ["--plan", str(plan), "--rex", sys.executable,
                              "--server", "unix:///test.sock", "--codex", "/usr/bin/false", "--once"]),
        )
        for entry, args in commands:
            with self.subTest(entry=entry):
                self.path.write_bytes(pending)
                process = subprocess.run([sys.executable, "-B", str(installed / (entry + ".py")),
                    "--state-dir", str(self.root), *args], capture_output=True, text=True, timeout=30)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(process.stderr.splitlines(), ["locked at import", "locked at registration"])
                collected = factory.load_task(self.path)["assignments"]["qa"]
                self.assertTrue(collected["native_collected"])
                self.assertEqual(collected["result"]["outcome"], "approved")
                self.assertEqual(collected["request"], assignment["request"])
        factory.relocate("factory.py", [], root=offer, home=home, execv=lambda *args: None)
        self.assertEqual((installed / "VERSION").read_text().strip(), "1.0.0")

    def test_real_interpreter_aliases_have_one_admission_and_isolated_digest(self):
        def isolated_digest(executable):
            result = subprocess.run([str(executable), "-B", "-E", "-s", "-c",
                "import factory; print(factory.native_runtime_digest())"], cwd=factory.ROOT,
                capture_output=True, text=True, check=True)
            return result.stdout.strip()

        launcher = Path(sys.executable)
        prefix_alias = self.root / "prefix-alias"
        prefix_alias.symlink_to(launcher.parent.parent, target_is_directory=True)
        measured = factory.native_runtime_digest()
        self.assertEqual(isolated_digest(prefix_alias / launcher.parent.name / launcher.name), measured)
        self.assertEqual(isolated_digest(launcher), measured)
        if sys.prefix == sys.base_prefix:
            self.assertEqual(isolated_digest(launcher.resolve()), measured)

    def test_linux_executable_provider_with_optional_development_library(self):
        image, _ = factory.loaded_python_files()
        configured = self.root / "libpython.so"
        config = dict(Py_ENABLE_SHARED=1, LIBDIR=str(self.root), LDLIBRARY=configured.name)
        with patch("sysconfig.get_config_var", side_effect=config.get), patch.object(sys, "platform", "linux"), \
                patch.object(factory, "loaded_python_files", return_value=(image, image)):
            runtime = factory.native_runtime_digest()
            configured.write_bytes(b"fixture library")
            self.assertNotEqual(factory.native_runtime_digest(), runtime)
            configured.unlink()
            self.assertEqual(factory.native_runtime_digest(), runtime)

    def test_first_collection_measures_launcher_image_library_and_worker_content(self):
        engine = self.root / "runtime"
        shutil.copytree(factory.ROOT, engine, ignore=shutil.ignore_patterns("__pycache__"))
        image, library = factory.loaded_python_files()
        launcher = self.root / "python"
        shutil.copy2(sys.executable, launcher)
        copies = [self.root / "loaded-image", self.root / "loaded-library"]
        for source, target in zip((image, library), copies):
            shutil.copy2(source, target)
        with patch.object(factory, "ROOT", engine), patch.object(sys, "executable", str(launcher)), \
                patch.object(factory, "loaded_python_files", return_value=tuple(copies)):
            record, assignment = self.launch_assignment()
            before = self.path.read_bytes(), self.args.receipt.read_bytes()
            for path in (launcher, *copies, engine / "codex_worker.py"):
                with self.subTest(path=path.name), path.open("r+b") as file:
                    original = file.read(1)
                    file.seek(0)
                    file.write(bytes([original[0] ^ 1]))
                    file.flush()
                    with self.assertRaisesRegex(factory.FactoryError, "not a native"):
                        factory.collect_codex(self.path, "qa", self.rex, record, assignment)
                    self.assertEqual((self.path.read_bytes(), self.args.receipt.read_bytes()), before)
                    file.seek(0)
                    file.write(original)
            copies[0].unlink()
            with self.assertRaisesRegex(factory.FactoryError, "restore"):
                factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertEqual((self.path.read_bytes(), self.args.receipt.read_bytes()), before)

    def native_fixture(self, payload_events):
        binary = self.root / "native-fixture"
        payload = "\n".join(json.dumps(event) for event in payload_events)
        binary.write_text("#!/bin/bash\nset -euo pipefail\n"
                          # Answers the worker's MCP listing as real Codex would, then plays the run (#153).
                          "case \" $* \" in *' mcp list '*) printf '[]\\n'; exit 0;;"
                          " *' features list '*) printf 'apps stable false\\nplugins stable false\\n'; exit 0;; esac\n"
                          "printf '%s\\n' " + shlex.quote(payload) + "\n")
        binary.chmod(0o700)
        return binary

    def test_symlink_venv_reaches_worker_and_strict_collection_with_its_prefix(self):
        venv = self.root / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", "--symlinks", str(venv)], check=True)
        python = venv / "bin/python"
        self.assertTrue(python.is_symlink())
        engine = (self.root / "engine").resolve()
        shutil.copytree(factory.ROOT, engine, ignore=shutil.ignore_patterns("__pycache__"))
        with (engine / "factory.py").open("a") as module:
            module.write(f"\nSCRATCH_ROOT = {factory.SCRATCH_ROOT!r}\n")
        binary = self.native_fixture(events())
        with patch.object(sys, "executable", str(python)), patch.object(sys, "prefix", str(venv)), \
                patch.object(factory, "ROOT", engine):
            record, assignment = self.launch_assignment(codex=str(binary), execute=False)
            frozen = copy.deepcopy(assignment["request"])
            self.assertEqual(frozen["command"][0], str(python))
            result = subprocess.run(self.worker_argv, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            with patch.object(factory, "status", return_value=dict(state="exited")):
                factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            collected = factory.load_task(self.path)["assignments"]["qa"]
            self.assertTrue(collected["native_collected"])
            self.assertEqual(collected["request"], frozen)

    def test_workspace_python_startup_code_cannot_run_in_the_host_worker(self):
        effect = self.root / "startup-effect"
        (self.repo / "sitecustomize.py").write_text(
            f"from pathlib import Path\nPath({str(effect)!r}).write_text('ran')\n")
        self.assertEqual(factory.git_run(".", "add", "--all").returncode, 0)
        self.assertEqual(factory.git_run(".", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                                             "commit", "-m", "Add startup fixture").returncode, 0)
        self.candidate = factory.git_commit(".", "HEAD")
        payload_events = events()
        payload_events.insert(2, dict(type="item.completed", item=dict(type="command_execution", aggregated_output="x" * 100000)))
        binary = self.native_fixture(payload_events)
        engine = (self.root / "engine").resolve()
        shutil.copytree(factory.ROOT, engine, ignore=shutil.ignore_patterns("__pycache__"))
        with (engine / "factory.py").open("a") as module:
            module.write(f"\nSCRATCH_ROOT = {factory.SCRATCH_ROOT!r}\n")
        # Move the admitted alias at the end of the wrapper's real checkout verification.
        # The worker should keep running under the checked interpreter and sanitized environment.
        launcher = Path(sys.executable)
        relative = launcher.relative_to(launcher.parent.parent)
        prefix_alias = self.root / "prefix-alias"
        prefix_alias.symlink_to(launcher.parent.parent, target_is_directory=True)
        alias = prefix_alias / relative
        moved = self.root / "moved"
        (moved / relative).parent.mkdir(parents=True)
        (moved / relative).symlink_to("/usr/bin/false")
        with (engine / "factory.py").open("a") as module:
            module.write(f"""
original_check = check_checkout
def check_checkout(*args, **kwargs):
    result = original_check(*args, **kwargs)
    prefix_alias = Path({str(prefix_alias)!r})
    prefix_alias.unlink()
    prefix_alias.symlink_to({str(moved)!r}, target_is_directory=True)
    return result
""")
        worker_script = engine / "codex_worker.py"
        worker_script.write_text(worker_script.read_text().replace("def main(argv=None):",
            "def main(argv=None):\n    assert 'SOFTWARE_FACTORY_GITHUB_READ_TOKEN' not in os.environ"
            "\n    assert os.environ['GIT_NO_REPLACE_OBJECTS'] == '1' and sys.flags.ignore_environment and sys.flags.no_user_site"))
        with patch.object(factory, "ROOT", engine), patch.object(sys, "executable", str(alias)):
            record, assignment = self.launch_assignment(codex=str(binary), execute=False)
        self.assertEqual(assignment["request"]["command"][0], str(alias))
        other = self.root / "other-python"
        subprocess.run([str(Path(sys.executable).resolve()), "-m", "venv", "--without-pip", "--copies", str(other)], check=True)
        wrong = subprocess.run([str(other / "bin/python"), *self.worker_argv[1:]], capture_output=True, text=True)
        self.assertEqual(wrong.returncode, 1, wrong.stderr)
        self.assertIn("Installed runtime changed", wrong.stderr)
        self.assertFalse(self.args.receipt.exists())
        self.assertFalse(self.args.events.exists())
        result = subprocess.run(self.worker_argv, capture_output=True, text=True, timeout=15,
            env={**os.environ, "PYTHONPATH": str(self.repo), "SOFTWARE_FACTORY_GITHUB_READ_TOKEN": "fixture"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(effect.exists())
        self.assertFalse((engine / "__pycache__").exists())
        self.assertEqual(json.loads(self.args.receipt.read_text())["state"], "completed")
        self.assertEqual(worker.read_events(self.args.events), payload_events)
        self.assertEqual(alias.resolve(), Path("/usr/bin/false").resolve())
        frozen = copy.deepcopy(assignment["request"])
        with patch.object(factory, "ROOT", engine), patch.object(factory, "status", return_value=dict(state="exited")):
            collected = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertTrue(collected["assignments"]["qa"]["native_collected"])
        self.assertEqual(collected["assignments"]["qa"]["request"], frozen)

    def test_oversize_native_event_retains_failed_attempt_without_retry(self):
        with patch.object(self.process, "readline", side_effect=ValueError("Separator is found, but chunk is longer than limit")):
            receipt = self.execute()
        self.assertEqual(receipt["state"], "failed")
        self.assertIn(f"exceeded the {worker.NATIVE_LINE_LIMIT // (1024 * 1024)} MiB line limit", receipt["error"])
        self.assertIsNotNone(self.process.returncode)
        self.assertIsNone(receipt["report"])
        self.assertEqual(json.loads(self.args.receipt.read_text()), receipt)
        with self.assertRaises(factory.FactoryError):
            self.execute()
        self.assertEqual(len(self.spawns), 1)

    def test_native_preflight_preserves_allowances_and_reconnect_survives_removed_binary(self):
        path = self.root / "task.json"
        factory.admit(path, task="task", goal="Verify the change", repository=str(self.repo),
                      acceptance=["docs/acceptance.md"])
        before = path.read_bytes()
        for binary in (self.root / "missing", self.root, self.brief):
            with self.subTest(binary=binary), self.assertRaises(factory.FactoryError):
                factory.codex_command(path, task="task", assignment_id="qa", codex=str(binary),
                                      model="fixture-model", effort="high", cwd=str(self.repo))
            self.assertEqual(path.read_bytes(), before)
        binary = self.root / "native-fixture"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)
        record, assignment = self.launch_assignment(codex=str(binary))
        binary.unlink()
        command = factory.codex_command(path, task="task", assignment_id="qa", codex=str(binary),
                                        model="fixture-model", effort="high", cwd=str(self.repo))
        self.assertEqual(command, assignment["request"]["command"])
        self.assertEqual(factory.load_task(path), record)

    def test_native_selection_freezes_symlink_target(self):
        binary = self.root / "native-fixture"
        binary.symlink_to(sys.executable)
        command = factory.codex_command(self.root / "task.json", task="task", assignment_id="qa",
                                        codex=str(binary), model="fixture-model", effort="high", cwd=str(self.repo))
        chosen = command[command.index("--codex") + 1]
        binary.unlink()
        binary.symlink_to("/bin/false")
        self.assertEqual(chosen, str(Path(sys.executable).resolve()))
        self.assertNotEqual(chosen, str(binary.resolve()))

    def test_blank_native_selection_refuses_before_reading_or_mutating_task(self):
        path = self.root / "task.json"
        record = factory.admit(path, task="task", goal="Verify the change", repository=str(self.repo),
                               acceptance=["docs/acceptance.md"], corrections=1, investigations=1)
        before = path.read_bytes()
        for model, effort in (("", "high"), ("  ", "high"), ("fixture-model", ""), ("fixture-model", "\t")):
            with self.subTest(model=model, effort=effort, cwd=str(self.repo)), patch.object(factory, "load_task") as read:
                with self.assertRaisesRegex(factory.FactoryError, "discovered native model and supported effort"):
                    factory.codex_command(path, task="task", assignment_id="qa", codex=sys.executable,
                                          model=model, effort=effort, cwd=str(self.repo))
                read.assert_not_called()
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(factory.task_view(record)["allowances"]["correction"]["remaining"], 1)

    def test_damaged_saved_native_arguments_name_repair_without_collection(self):
        record, assignment = self.launch_assignment()
        command = assignment["request"]["command"]
        at = command.index("--model")
        del command[at:at + 2]
        factory.save(self.path, record)
        factory.load_task(self.path)
        before = self.path.read_bytes()
        with redirect_stderr(StringIO()), self.assertRaisesRegex(factory.FactoryError,
                "restore the original assignment arguments.*without relaunching"):
            factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertEqual(self.path.read_bytes(), before)

    def test_public_cli_blank_selection_does_not_upgrade_legacy_task(self):
        path = self.root / "task.json"
        record = factory.admit(path, task="task", goal="Verify the change", repository=str(self.repo),
                               acceptance=["docs/acceptance.md"], corrections=1, investigations=1)
        record["schema_version"] = 3
        record["admission"]["repository_identity"] = dict(
            common_dir=str(self.repo / ".git"), device=1, inode=2)
        factory.save(path, record)
        before = path.read_bytes()
        for model, effort in ((" ", "high"), ("fixture-model", "\t")):
            errors = StringIO()
            with self.subTest(model=model, effort=effort, cwd=str(self.repo)), redirect_stderr(errors), redirect_stdout(StringIO()):
                code = factory.main(["--state-dir", str(self.root), "codex-start", "--task", "task",
                    "--id", "qa", "--role", "qa", "--goal", "Inspect only", "--cwd", str(self.repo),
                    "--codex", sys.executable, "--model", model, "--effort", effort, "--purpose", "correction"])
            self.assertEqual(code, 1)
            self.assertIn("discovered native model and supported effort", errors.getvalue())
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_public_cli_path_and_allowance_errors_do_not_upgrade_legacy_task(self):
        path = self.root / "task.json"
        record = factory.admit(path, task="task", goal="Verify the change", repository=str(self.repo),
                               acceptance=["docs/acceptance.md"], corrections=1, investigations=1)
        record["schema_version"] = 3
        record["admission"]["repository_identity"] = dict(
            common_dir=str(self.repo / ".git"), device=1, inode=2)
        factory.save(path, record)
        before = path.read_bytes()
        for codex, seconds in (("relative-codex", "60"), (sys.executable, "0"), (sys.executable, "-1"),
                               (sys.executable, str(factory.MAX_NATIVE_SECONDS + 1)), (sys.executable, str(10 ** 400))):
            errors = StringIO()
            with self.subTest(codex=codex, seconds=seconds), redirect_stderr(errors), redirect_stdout(StringIO()):
                code = factory.main(["--state-dir", str(self.root), "codex-start", "--task", "task",
                    "--id", "qa", "--role", "qa", "--goal", "Inspect only", "--cwd", str(self.repo),
                    "--codex", codex, "--model", "fixture-model", "--effort", "high",
                    "--seconds", seconds, "--purpose", "correction"])
            self.assertEqual(code, 1)
            self.assertIn("absolute native Codex path and a positive execution allowance", errors.getvalue())
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(path.with_suffix(".lock").exists())

    def test_another_linked_worktree_cannot_run_or_supply_a_writer_result(self):
        other = self.root / "other-worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--quiet", "--detach", str(other), "HEAD"], check=True)
        self.args.write = True
        self.args.role = "backend"
        self.brief.write_text("# Assignment: backend\n\nDeliver the fixture change.\n")
        self.args.brief_sha256 = hashlib.sha256(self.brief.read_bytes()).hexdigest()
        os.chdir(other)
        try:
            with self.assertRaisesRegex(factory.FactoryError, "Assignment worktree differs"):
                self.execute()
        finally:
            os.chdir(self.repo)
        self.assertEqual(self.spawns, [])
        self.assertFalse(self.args.events.exists())
        self.assertFalse(self.args.receipt.exists())

        async def changed_actual_directory(*command, **options):
            os.chdir(other)
            return self.process
        try:
            with redirect_stdout(StringIO()):
                receipt = asyncio.run(worker.execute(self.args, spawn=changed_actual_directory,
                    clock=lambda: 1000.0, timer=lambda: 10.0))
        finally:
            os.chdir(self.repo)
        self.assertEqual(receipt["state"], "failed")
        self.assertIn("Assignment worktree differs", receipt["error"])
        self.assertEqual(receipt["worktree_git_dir"], str(factory.git_dir(str(self.repo))))

    def test_old_worktree_unbound_command_reconnects_but_cannot_collect(self):
        record, assignment = self.launch_assignment()
        command = assignment["request"]["command"]
        index = command.index("--worktree-git-dir")
        del command[index:index + 2]
        del assignment["native_launch"]  # This command predates both worktree binding and launch attestation.
        factory.save(self.path, record)
        frozen = factory.codex_command(self.path, task="task", assignment_id="qa", codex=sys.executable,
            model="fixture-model", effort="high", cwd=str(self.repo))
        self.assertEqual(frozen, command)
        with self.assertRaisesRegex(factory.FactoryError, "predates worktree identity"):
            factory.collect_codex(self.path, "qa", self.rex, record, assignment)

    def test_reordered_native_lifecycle_cannot_register_a_result(self):
        record, assignment = self.launch_assignment()
        original = events()
        orders = ((0, 4, 3, 1), (0, 3, 1, 4), (0, 1, 4, 3), (1, 0, 3, 4),
                  (0, 1, 3, 4, 1), (0, 1, 3, 4, 3), (0, 1, 1, 3, 4), (0, 1, 3, 4, 4))
        before = self.path.read_bytes()
        for order in orders:
            stream = [original[index] for index in order]
            self.args.events.write_text("".join(json.dumps(dict(schema_version=1, kind="codex-event-line",
                data=json.dumps(event) + "\n")) + "\n" for event in stream))
            with self.subTest(order=order), patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaises(worker.WorkerError):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertEqual(self.path.read_bytes(), before)

    def test_nonfatal_startup_diagnostics_do_not_supply_lifecycle_evidence(self):
        stream = events()
        diagnostic = dict(type="item.completed", item=dict(type="error", message="Fixture startup diagnostic"))
        stream.insert(1, diagnostic)
        self.assertEqual(worker.parse_events(stream)["report"]["outcome"], "approved")
        with self.assertRaises(worker.WorkerError):
            worker.parse_events([stream[0], diagnostic, stream[-1], stream[-2], stream[2]])

    def test_completed_turn_preserves_coordination_report_and_usage(self):
        stream = events()
        answer = dict(decision="fixture", question="next-step", choice="continue", missing_input=None)
        coordination = dict(decision="fixture", question="next-step",
                            request={"payload": {"questions": {"next-step": {"criteria": ["continue", "uncertain"]}}}})
        report = dict(outcome="completed", artifacts=["evidence/qa.txt"], answer=answer)
        stream[-2]["item"]["text"] = json.dumps(report)
        self.assertEqual(worker.parse_events(stream, coordination),
                         dict(thread_id="thread-fixture", report=report, usage=dict(input_tokens=100, output_tokens=30)))

    def test_a_recovered_mid_turn_reconnect_is_a_notice(self):
        # acr-216's writer completed after this notice, and the worker refused the turn as failed.
        notice = dict(type="error", message="Reconnecting... 2/5 (stream disconnected before completion: "
                                            "idle timeout waiting for websocket)")
        stream = events()
        stream.insert(4, notice)
        self.assertEqual(worker.parse_events(stream)["report"]["outcome"], "approved")
        for broken in ([*events()[:2], notice, dict(type="turn.failed")], [events()[0], notice, *events()[1:]],
                       [*events()[:4], dict(notice, message="stream disconnected"), *events()[4:]]):
            with self.subTest(broken=broken):
                with self.assertRaises(worker.WorkerError):
                    worker.parse_events(broken)

    def test_legacy_command_reconnects_without_retrofitted_scope_but_refuses_collection(self):
        record, assignment = self.launch_assignment()
        command = assignment["request"]["command"]
        index = command.index("--repo-identity")
        del command[index:index + 2]
        record["schema_version"] = 2
        del assignment["native_launch"]
        del assignment["native_collected"], assignment["interpreter"]
        assignment.pop("rex_instance", None)
        del record["control_events"]
        del record["provisioning"]
        del record["allowance_events"]
        del record["admission"]["repository_identity"]
        factory.save(self.path, record)
        frozen = factory.codex_command(self.path, task="task", assignment_id="qa", codex=sys.executable,
                                       model="fixture-model", effort="high", cwd=str(self.repo))
        self.assertEqual(frozen, command)
        FakeRex.calls.clear()
        with patch.object(factory, "Rex", FakeRex):
            _, reconnected = factory.launch(self.path, task="task", assignment_id="qa", role="qa",
                goal="Review the change", cwd=str(self.repo), command=frozen, purpose="work",
                binary=sys.executable, server="unix:///test.sock")
        self.assertEqual(reconnected["block_id"], assignment["block_id"])
        self.assertFalse(any(call[0] == "new" or call[:2] == ("window", "new") for call in FakeRex.calls))
        with self.assertRaisesRegex(factory.FactoryError, "predates repository identity"):
            factory.collect_codex(self.path, "qa", self.rex, record, assignment)

    def test_impostor_worker_command_cannot_collect_a_native_result(self):
        record, assignment = self.launch_assignment()
        for prefix in (["/bin/true", str(factory.ROOT / "codex_worker.py")],
                       [sys.executable, "/tmp/codex_worker.py"]):
            impostor = copy.deepcopy(assignment)
            impostor["request"]["command"][:2] = prefix
            with self.assertRaisesRegex(factory.FactoryError, "not a native Codex worker"):
                factory.collect_codex(self.path, "qa", self.rex, record, impostor)
        self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])

    def test_unsupported_or_damaged_local_event_records_refuse_collection(self):
        record, assignment = self.launch_assignment()
        original = self.args.events.read_text().splitlines()
        first = json.loads(original[0])
        for damaged in (dict(schema_version=99, kind="codex-event-line", data=first["data"]),
                        events()[0], dict(schema_version=1, kind="codex-event-line", data=None)):
            self.args.events.write_text("\n".join([json.dumps(damaged), *original[1:]]) + "\n")
            with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaisesRegex(worker.WorkerError, "Unsupported native event record"):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])
        for number in (float("nan"), float("inf"), float("-inf")):
            damaged = {**first, "unused": {"numbers": [number]}}
            self.args.events.write_text("\n".join([json.dumps(damaged), *original[1:]]) + "\n")
            with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaisesRegex(worker.WorkerError, "Malformed native events"):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])

    def test_collection_binds_current_inputs_and_reuses_completed_result(self):
        record, assignment = self.launch_assignment()
        with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
            first = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            second = factory.collect_codex(self.path, "qa", self.rex, record, assignment)
        self.assertEqual(first, second)
        self.assertTrue(factory.task_view(first)["assignments"]["qa"]["result_current"])
        self.assertEqual(first["assignments"]["qa"]["result"]["artifacts"][0], str(self.args.receipt))
        factory.set_inputs(self.path, candidate=self.candidate, requirements="requirements-2")
        self.assertFalse(factory.task_view(factory.load_task(self.path))["assignments"]["qa"]["result_current"])

    def test_tampered_receipt_and_unfinished_process_cannot_supply_result(self):
        record, assignment = self.launch_assignment()
        original = json.loads(self.args.receipt.read_text())
        for change in (dict(job="task/other"), dict(report=dict(outcome="completed", artifacts=["other"])),
                       dict(schema_version=True), dict(schema_version=1.0),
                       dict(exit_code=False), dict(writer=0), dict(binary="/bin/false"), dict(schema_version=1), dict(schema_version=2), dict(schema_version=3),
                       dict(worktree_git_dir="/fixture/other-git-dir"),
                       dict(repository_identity={**self.identity, "repository_id": "b" * 32})):
            factory.save(self.args.receipt, {**copy.deepcopy(original), **change})
            with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaises(factory.FactoryError):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])
        with patch.object(self.rex, "call", return_value={"child": {"pid": 1}}):
            with self.assertRaisesRegex(factory.FactoryError, "not exited"):
                factory.collect_codex(self.path, "qa", self.rex, record, assignment)

    def test_damaged_receipt_explains_how_to_recover_without_recording_a_result(self):
        record, assignment = self.launch_assignment()
        for data in (b'{"truncated":', b'\xff'):
            self.args.receipt.write_bytes(data)
            with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.subTest(data=data), self.assertRaisesRegex(factory.FactoryError,
                        "Cannot read native receipt .*inspect or restore the original artifact"):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])

    def test_completed_receipt_requires_valid_timing_and_error_fields(self):
        record, assignment = self.launch_assignment()
        original = json.loads(self.args.receipt.read_text())
        cases = []
        for key in ("created_at", "finished_at", "elapsed_seconds", "error", "usage", "worktree_git_dir"):
            missing = copy.deepcopy(original)
            del missing[key]
            cases.append(missing)
        for key in ("created_at", "finished_at", "elapsed_seconds"):
            for bad in (None, "1000", True, -1, float("nan"), float("inf"), 10 ** 400):
                cases.append({**original, key: bad})
        cases.extend(({**original, "error": "failed"}, {**original, "finished_at": 999}))
        before = self.path.read_bytes()
        for index, receipt in enumerate(cases):
            factory.save(self.args.receipt, receipt)
            with self.subTest(index=index), patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaisesRegex(factory.FactoryError, "Native receipt does not match|Cannot read native receipt"):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertEqual(self.path.read_bytes(), before)

    def test_duplicate_receipt_and_event_keys_cannot_register_a_result(self):
        record, assignment = self.launch_assignment()
        receipt = self.args.receipt.read_text()
        events_text = self.args.events.read_text()
        duplicate_receipt = receipt.replace('"schema_version": 8', '"schema_version": 99, "schema_version": 8', 1)
        duplicate_event = events_text.replace('"schema_version": 1', '"schema_version": 99, "schema_version": 1', 1)
        for damaged_receipt, damaged_events, error in (
                (duplicate_receipt, events_text, "Cannot read native receipt"),
                (receipt, duplicate_event, "Malformed native events")):
            self.args.receipt.write_text(damaged_receipt)
            self.args.events.write_text(damaged_events)
            with patch.object(self.rex, "call", return_value={"last_exit": dict(exit_code=0)}):
                with self.assertRaisesRegex((factory.FactoryError, worker.WorkerError), error):
                    factory.collect_codex(self.path, "qa", self.rex, record, assignment)
            self.assertIsNone(factory.load_task(self.path)["assignments"]["qa"]["result"])


if __name__ == "__main__":
    unittest.main()
