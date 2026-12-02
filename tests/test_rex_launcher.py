"""Failure/restart tests use a fake server; no live sessions or providers."""
import runtime_path  # noqa: F401  Must precede runtime imports.
import json
import copy
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

import factory


def capture_writer_handoff(wrapper):
    program = """
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).parent))
import checkout_exec

def stop_before_native(*args, **kwargs):
    print(json.dumps(dict(os.environ)))

with (
    patch.object(os, "execve", side_effect=AssertionError("Expected managed Python entry")),
    patch.object(checkout_exec.runpy, "run_path", side_effect=stop_before_native) as worker,
):
    assert checkout_exec.main(sys.argv[2:]) == 0
    worker.assert_called_once()
"""
    return json.loads(subprocess.check_output([*wrapper[:3], "-B", "-c", program, *wrapper[3:]], text=True))


class FakeRex:
    sessions = []
    calls = []
    fail_after_create = False
    host = "test-host"
    instance = "test-instance"  # Tests that restart the server restore this in cleanup.
    exits = {}  # Block ID -> exit code of a finished process; tests restore this in cleanup.

    def __init__(self, binary, server):
        self.binary, self.server = str(binary), server
        self.instance_id: str | None = None

    @classmethod
    def writer_environment(cls):
        actual = [call for call in cls.calls if call[0] == "new" or call[:2] == ("window", "new")][-1]
        return capture_writer_handoff(actual[actual.index("--") + 1:])

    @staticmethod
    def require_block(session, block_id):
        if not any(block["block_id"] == block_id for window in session.get("windows", [])
                   for layer in window["layers"] for block in layer["blocks"]):
            raise factory.FactoryError(f'block target "{block_id}" not found')

    def session(self, session_id):
        for item in self.sessions:
            if item["session_id"] == session_id:
                return item
        raise factory.FactoryError(f'session target "{session_id}" not found')

    def call(self, *args, **kwargs) -> Any:
        type(self).calls.append(args)
        if args[0] == "whoami":
            return {"host_id": type(self).host, "instance_id": type(self).instance}
        if args[0] == "ls":
            return {"sessions": self.sessions}
        if args[:2] == ("session", "inspect"):
            return self.session(args[2])
        if (args[:2] == ("block", "call") and args[-1] == "process") or args[0] == "capture":
            session = self.session(args[args.index("-s") + 1])
            block_id = args[args.index("-b") + 1]
            self.require_block(session, block_id)
            if args[0] == "capture":
                return f"output of {block_id}\n"
            if block_id in type(self).exits:
                return {"last_exit": {"exit_code": type(self).exits[block_id]}}
            return {"last_exit": None, "child": {"pid": 1}}
        if args[:2] == ("block", "close"):
            session = self.session(args[args.index("-s") + 1])
            self.require_block(session, args[-1])
            for window in list(session["windows"]):
                for layer in window["layers"]:
                    layer["blocks"] = [block for block in layer["blocks"] if block["block_id"] != args[-1]]
                if not any(layer["blocks"] for layer in window["layers"]):
                    session["windows"].remove(window)  # Closing a tab's last block closes the tab.
            return ""
        if args[0] == "kill":
            self.sessions.remove(self.session(args[1]))
            return ""
        if args[0] == "send-key":
            self.require_block(self.session(args[args.index("-s") + 1]), args[args.index("-b") + 1])
            return ""
        if args[0] == "new" or args[:2] == ("window", "new"):
            created_sessions = sum(call[0] == "new" for call in type(self).calls)
            if args[0] == "new":
                session = {"session_id": "session-test" if created_sessions == 1 else f"session-test-{created_sessions}",
                           "label": args[1], "windows": []}
                self.sessions.append(session)
                label = args[args.index("--window") + 1]
            else:
                session = self.session(args[3])
                label = args[4]
            # Rex never reuses a pane ID, even across sessions or after tabs close. Some
            # tests clear the call log, so live windows also bound the next number.
            number = max(sum(call[0] == "new" or call[:2] == ("window", "new") for call in type(self).calls),
                         1 + max((int(window["window_id"].rsplit("-", 1)[1]) for item in self.sessions
                                  for window in item.get("windows", []) if window["window_id"].startswith("window-")),
                                 default=0))
            window = dict(window_id=f"window-{number}", label=label,
                          layers=[dict(blocks=[dict(block_id=f"block-{number}")])])
            session["windows"].append(window)
            if self.fail_after_create:
                raise subprocess.TimeoutExpired("rex", 20)
            created = dict(window_id=window["window_id"], block_ids=[f"block-{number}"])
            return dict(session_id=session["session_id"], initial_windows=[created]) if args[0] == "new" else created
        raise AssertionError(args)


class NativeLauncher(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "task.json"
        FakeRex.sessions, FakeRex.calls = [], []
        FakeRex.fail_after_create, FakeRex.host = False, "test-host"
        self.patcher = patch.object(factory, "Rex", FakeRex)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.arguments = dict(task="task", assignment_id="qa", role="qa", goal="Inspect only",
                              cwd=str(self.root), command=[sys.executable, "{instructions}"],
                              binary=sys.executable, server="unix:///test.sock")

    def start(self, **changes):
        return factory.launch(self.path, **{**self.arguments, **changes})

    def restart_rex(self):
        FakeRex.instance = "restarted-instance"
        self.addCleanup(setattr, FakeRex, "instance", "test-instance")

    def finish(self, assignment, code=0):
        FakeRex.exits = {**FakeRex.exits, assignment["block_id"]: code}
        self.addCleanup(setattr, FakeRex, "exits", {})

    def creation_calls(self):
        return [args for args in FakeRex.calls
                if args[0] == "new" or args[:2] == ("window", "new")]

    def test_repeated_assignment_reuses_exact_block(self):
        first = self.start()
        second = self.start()
        self.assertEqual(first[1]["block_id"], second[1]["block_id"])
        self.assertEqual(len(self.creation_calls()), 1)

    def test_valid_task_and_assignment_names_cannot_overwrite_another_brief(self):
        arguments = {key: value for key, value in self.arguments.items()
                     if key not in ("task", "assignment_id", "goal")}
        _, first = factory.launch(self.root / "a-b.json", task="a-b", assignment_id="c",
                                  goal="First independent scope", **arguments)
        original = Path(first["brief"]).read_bytes()
        _, second = factory.launch(self.root / "a.json", task="a", assignment_id="b-c",
                                   goal="Second independent scope", **arguments)
        self.assertNotEqual(first["brief"], second["brief"])
        self.assertEqual(Path(first["brief"]).read_bytes(), original)
        self.assertIn("Second independent scope", Path(second["brief"]).read_text())

    def test_role_instructions_are_passed_as_one_argument_without_shell(self):
        self.start()
        command = self.creation_calls()[0]
        self.assertIn("--shell=none", command)
        self.assertIn("# Assignment: qa", command[-1])
        self.assertIn("Inspect only", command[-1])

    def test_timeout_after_create_recovers_without_relaunch(self):
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start()
        pending = json.loads(self.path.read_text())
        self.assertEqual(pending["assignments"]["qa"]["state"], "launching")
        FakeRex.fail_after_create = False
        record, assignment = self.start()
        self.assertEqual(assignment["block_id"], "block-1")
        self.assertEqual(record["session_id"], "session-test")
        self.assertEqual(len(self.creation_calls()), 1)

    def test_missing_timed_out_launch_is_not_blindly_retried(self):
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start()
        FakeRex.sessions.clear()
        FakeRex.fail_after_create = False
        with self.assertRaisesRegex(factory.FactoryError, "outcome unknown"):
            self.start()
        self.assertEqual(len(self.creation_calls()), 1)

    def test_wrong_create_ids_keep_pending_intent_and_reconcile_without_relaunch(self):
        original_call = FakeRex.call
        def wrong_ids(rex, *args, **kwargs):
            response: dict = copy.deepcopy(original_call(rex, *args, **kwargs))
            if args[0] == "new":
                response["initial_windows"][0]["block_ids"] = ["wrong-block"]
            elif args[:2] == ("window", "new"):
                response["window_id"] = "wrong-window"
            return response
        for identity, role in (("qa", "qa"), ("security", "security")):
            with patch.object(FakeRex, "call", wrong_ids):
                with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain.*pane IDs differ"):
                    self.start(assignment_id=identity, role=role)
            pending = factory.load_task(self.path)["assignments"][identity]
            self.assertEqual(pending["state"], "launching")
            self.assertNotIn("block_id", pending)
            self.assertNotIn("window_id", pending)
            _, assignment = self.start(assignment_id=identity, role=role)
            self.assertEqual(assignment["state"], "launched")
        self.assertEqual(len(self.creation_calls()), 2)

    def test_another_specialist_gets_same_session_and_separate_window(self):
        first = self.start()
        second = self.start(assignment_id="security", role="security")
        self.assertEqual(first[0]["session_id"], second[0]["session_id"])
        self.assertNotEqual(first[1]["block_id"], second[1]["block_id"])
        self.assertIn("--focus=false", self.creation_calls()[-1])

    def test_timed_out_second_window_recovers_by_exact_marker(self):
        self.start()
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start(assignment_id="security", role="security")
        FakeRex.fail_after_create = False
        _, assignment = self.start(assignment_id="security", role="security")
        self.assertEqual(assignment["block_id"], "block-2")
        self.assertEqual(len(self.creation_calls()), 2)

    def test_changed_input_does_not_reuse_an_old_assignment(self):
        self.start()
        with self.assertRaisesRegex(factory.FactoryError, "different inputs"):
            self.start(goal="A changed task")
        self.assertEqual(len(self.creation_calls()), 1)

    def test_changed_endpoint_or_host_cannot_launch_more_work(self):
        self.start()
        with self.assertRaisesRegex(factory.FactoryError, "another Rex endpoint"):
            self.start(server="unix:///other.sock")
        FakeRex.host = "another-host"
        with self.assertRaisesRegex(factory.FactoryError, "differs"):
            self.start(assignment_id="security", role="security")
        self.assertEqual(len(self.creation_calls()), 1)

    def test_rex_endpoint_space_alias_dials_original_pin_in_both_directions(self):
        literal = "unix:///Rex sockets/control socket.sock"
        escaped = "unix:///Rex%20sockets/control%20socket.sock"
        for task, pinned, supplied in (("literal", literal, escaped), ("escaped", escaped, literal)):
            with self.subTest(pinned=pinned):
                self.path = self.root / f"{task}.json"
                self.start(task=task, server=pinned)
                record = factory.load_task(self.path)
                saved = self.path.read_bytes()
                FakeRex.calls.clear()
                rex = factory.connect(record, server=supplied)
                self.assertEqual(rex.server, pinned)
                self.assertEqual(rex.instance_id, FakeRex.instance)
                self.assertEqual(record["rex"]["server"], pinned)
                self.assertEqual(FakeRex.calls, [
                    ("whoami", "--json"), ("session", "inspect", record["session_id"], "--json"),
                ])
                self.assertEqual(self.path.read_bytes(), saved)

    def test_rex_endpoint_space_alias_still_refuses_a_different_host(self):
        record, _ = self.start(server="unix:///Rex sockets/control.sock")
        FakeRex.host = "another-host"
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "Connected Rex host differs"):
            factory.connect(record, server="unix:///Rex%20sockets/control.sock")
        self.assertEqual(FakeRex.calls, [("whoami", "--json")])

    def test_rex_endpoint_space_alias_refuses_changed_or_ambiguous_spellings(self):
        record, _ = self.start()
        FakeRex.calls.clear()
        for pinned, supplied in (
            ("unix:///Rex sockets/control.sock", "unix:///Rex%20sockets/other.sock"),
            ("unix:///Rex sockets/control.sock", "unix:///Rex%20sockets/./control.sock"),
            ("unix:///Rex sockets/control.sock", "unix:///Rex%20sockets/dir/../control.sock"),
            ("unix:///Rex sockets/control.sock", "unix:///Rex%20sockets%2Fcontrol.sock"),
            ("unix:///Rex sockets/control sock.sock", "unix:///Rex%20sockets/control sock.sock"),
            ("unix:///Rex sockets/control.sock", "unix:///Rex%2520sockets/control.sock"),
            ("unix:///Rex 100%/control.sock", "unix:///Rex%20100%/control.sock"),
            ("unix:///Rex sockets/%63ontrol.sock", "unix:///Rex%20sockets/%63ontrol.sock"),
            ("unix:///Rex sockets/control.sock?", "unix:///Rex%20sockets/control.sock?"),
            ("unix:///Rex sockets/control.sock#part", "unix:///Rex%20sockets/control.sock#part"),
            ("unix://localhost/Rex sockets/control.sock", "unix://localhost/Rex%20sockets/control.sock"),
            ("unix:////Rex sockets/control.sock", "unix:////Rex%20sockets/control.sock"),
            ("tcp://host/Rex sockets/control.sock", "tcp://host/Rex%20sockets/control.sock"),
        ):
            with self.subTest(pinned=pinned, supplied=supplied):
                record["rex"]["server"] = pinned
                self.assertIs(factory.check_pins(record, server=pinned), record["rex"])
                with self.assertRaisesRegex(factory.FactoryError, "another Rex endpoint"):
                    factory.connect(record, server=supplied)
        self.assertEqual(FakeRex.calls, [])

    def test_pending_effect_prevents_unrelated_new_launch(self):
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start()
        with self.assertRaisesRegex(factory.FactoryError, "pending assignment"):
            self.start(assignment_id="security", role="security")

    def test_concurrent_task_mutations_and_path_traversal_are_rejected(self):
        with factory.task_lock(self.root, "task"):
            with self.assertRaisesRegex(factory.FactoryError, "Another command"):
                with factory.task_lock(self.root, "task"):
                    self.fail("Second mutation acquired lock")
        with self.assertRaises(factory.FactoryError):
            with factory.task_lock(self.root, "../escape"):
                self.fail("Invalid path accepted")

    def test_process_exit_is_not_task_acceptance(self):
        record, assignment = self.start()
        rex = FakeRex(sys.executable, "unix:///test.sock")
        rex.instance_id = "test-instance"
        with patch.object(rex, "call", return_value={"last_exit": {"exit_code": 0}}):
            result = factory.status(rex, record, assignment)
        self.assertEqual(result["state"], "exited")
        self.assertNotIn("accepted", result)

    def test_rex_restart_reports_lost_instead_of_a_restored_shell(self):
        record, assignment = self.start()
        self.assertEqual(assignment["rex_instance"], "test-instance")
        restored_shell = {"last_exit": None, "child": {"pid": 1, "path": "/bin/zsh"}}
        rex = factory.connect(record)
        with patch.object(rex, "call", return_value=restored_shell):
            self.assertEqual(factory.status(rex, record, assignment)["state"], "running")
        self.restart_rex()
        rex = factory.connect(record)
        with patch.object(rex, "call", side_effect=AssertionError("A restored shell is not the original process")):
            result = factory.status(rex, record, assignment)
        self.assertEqual(result["state"], "lost")
        self.assertIn("restarted", result["reason"])
        self.assertIsNone(result["exit"])
        self.assertEqual(result["block_id"], assignment["block_id"])

    def test_status_fetches_the_server_instance_when_not_connected(self):
        record, assignment = self.start()
        self.restart_rex()
        FakeRex.calls.clear()
        self.assertEqual(factory.status(FakeRex(sys.executable, "unix:///test.sock"), record, assignment)["state"], "lost")
        self.assertEqual(FakeRex.calls, [("whoami", "--json")])

    def test_legacy_assignment_without_instance_keeps_process_observation(self):
        record, _ = self.start()
        del record["assignments"]["qa"]["rex_instance"]
        record["schema_version"] = 9
        factory.save(self.path, record)
        migrated = factory.load_task(self.path)
        self.assertEqual(migrated["schema_version"], 11)
        self.assertNotIn("rex_instance", migrated["assignments"]["qa"])
        self.restart_rex()
        rex = factory.connect(migrated)
        with patch.object(rex, "call", return_value={"last_exit": {"exit_code": 0}}):
            self.assertEqual(factory.status(rex, migrated, migrated["assignments"]["qa"])["state"], "exited")

    def test_rex_instance_is_validated_and_newer_than_legacy_schemas(self):
        record, _ = self.start()
        for value in ("", 7, None):
            damaged = copy.deepcopy(record)
            damaged["assignments"]["qa"]["rex_instance"] = value
            factory.save(self.path, damaged)
            with self.subTest(value=value), self.assertRaisesRegex(factory.FactoryError, "Invalid Rex server instance"):
                factory.load_task(self.path)
        legacy = copy.deepcopy(record)
        legacy["schema_version"] = 9
        factory.save(self.path, legacy)
        with self.assertRaisesRegex(factory.FactoryError, "Legacy assignment has newer fields"):
            factory.load_task(self.path)

    def test_duplicate_task_keys_refuse_mutation_without_losing_history(self):
        self.start()
        text = self.path.read_text()
        self.path.write_text(text.replace('"assignments": {', '"assignments": {}, "assignments": {', 1))
        damaged = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "restore the original task record"):
            factory.hold_task(self.path, "Review")
        self.assertEqual(self.path.read_bytes(), damaged)

    def test_pending_launch_cannot_retain_any_pane_ids(self):
        record, _ = self.start()
        record["assignments"]["qa"]["state"] = "launching"
        factory.save(self.path, record)
        with self.assertRaisesRegex(factory.FactoryError, "Pending launch has pane IDs"):
            self.start()
        self.assertEqual(len(self.creation_calls()), 1)

    def test_persisted_assignments_cannot_alias_a_pane_or_marker(self):
        self.start()
        original, _ = self.start(assignment_id="security", role="security")
        for key in ("window_label", "window_id", "block_id"):
            record = copy.deepcopy(original)
            record["assignments"]["security"][key] = record["assignments"]["qa"][key]
            factory.save(self.path, record)
            with self.subTest(key=key), self.assertRaisesRegex(factory.FactoryError,
                    "Duplicate assignment pane|window marker differs"):
                factory.load_task(self.path)

    def test_complete_pane_tuple_swaps_and_cross_task_session_identity_refuse_before_rex(self):
        self.start()
        original, _ = self.start(assignment_id="security", role="security")
        swapped = copy.deepcopy(original)
        keys = ("window_label", "window_id", "block_id")
        for key in keys:
            swapped["assignments"]["qa"][key], swapped["assignments"]["security"][key] = (
                swapped["assignments"]["security"][key], swapped["assignments"]["qa"][key])
        # A line's tasks share its session; another task's own session (before lines) is still foreign.
        crossed = copy.deepcopy(original)
        crossed["session_label"] = "factory-other-0123abcd"
        for record in (swapped, crossed):
            factory.save(self.path, record)
            before = self.path.read_bytes()
            FakeRex.calls.clear()
            with self.assertRaises(factory.FactoryError):
                self.start()
            self.assertEqual(FakeRex.calls, [])
            self.assertEqual(self.path.read_bytes(), before)

    def test_a_lines_tasks_share_its_session_and_other_lines_get_their_own(self):
        # The operator asked for one Rex session per factory line: every nanoclaw agent in one, every ACR agent in another.
        record, qa = self.start()
        other, other_qa = factory.launch(self.root / "other.json", **{**self.arguments, "task": "other"})
        factory.save(self.root / "acr.json", factory.new_task("acr", "acr"))
        acr, acr_qa = factory.launch(self.root / "acr.json", **{**self.arguments, "task": "acr"})
        self.assertEqual(len(FakeRex.sessions), 2)
        self.assertEqual(record["session_id"], other["session_id"])
        self.assertNotEqual(record["session_id"], acr["session_id"])
        self.assertEqual({item["label"] for item in FakeRex.sessions}, {"default", "acr"})
        self.assertTrue(qa["window_label"].startswith("task:qa-qa-"))
        self.assertTrue(other_qa["window_label"].startswith("other:qa-qa-"))
        self.finish(qa)
        rex = factory.connect(record)
        self.assertFalse(factory.tidy(self.path, rex, factory.load_task(self.path))["session_closed"])  # "other" runs in it.
        self.finish(other_qa)
        self.assertTrue(factory.tidy(self.root / "other.json", rex, factory.load_task(self.root / "other.json"))["session_closed"])
        self.assertEqual([item["label"] for item in FakeRex.sessions], ["acr"])

    def test_a_line_joins_its_coordinators_session_and_never_closes_it(self):
        # The operator found a release tab in factory-nanoclaw beside the foreman's own nanoclaw session.
        foreman: dict[str, Any] = dict(session_id="session-foreman", label="nanoclaw", windows=[dict(
            window_id="window-900", label="claude", layers=[dict(blocks=[dict(block_id="block-900")])])])
        FakeRex.sessions.append(foreman)
        factory.save(self.root / "nc.json", factory.new_task("nc", "nanoclaw"))
        record, qa = factory.launch(self.root / "nc.json", **{**self.arguments, "task": "nc"})
        self.assertEqual((record["session_id"], record["session_label"]), ("session-foreman", "nanoclaw"))
        self.assertFalse(any(call[0] == "new" for call in FakeRex.calls))
        self.assertEqual([window["label"] for window in foreman["windows"]], ["claude", qa["window_label"]])
        self.finish(qa)
        rex = factory.connect(record)
        report = factory.tidy(self.root / "nc.json", rex, factory.load_task(self.root / "nc.json"))
        self.assertEqual(report, dict(closed=["qa"], running=[], session_closed=False))
        self.assertEqual(FakeRex.sessions, [foreman])
        self.assertEqual([window["label"] for window in foreman["windows"]], ["claude"])

    def test_tasks_from_the_factory_line_sessions_join_the_line_named_session(self):
        # 0.36 recorded factory-<line>; a task holding that session keeps it, one holding none joins the line's.
        factory.save(self.root / "held.json", factory.new_task("held", "nanoclaw"))
        held, _ = factory.launch(self.root / "held.json", **{**self.arguments, "task": "held"})
        FakeRex.sessions[0]["label"] = held["session_label"] = "factory-nanoclaw"
        factory.save(self.root / "held.json", held)
        again, _ = factory.launch(self.root / "held.json", **{**self.arguments, "task": "held", "assignment_id": "security", "role": "security"})
        self.assertEqual((again["session_id"], again["session_label"]), (held["session_id"], "factory-nanoclaw"))
        idle = factory.new_task("idle", "nanoclaw")
        idle["session_label"] = "factory-nanoclaw"
        factory.save(self.root / "idle.json", idle)
        joined, _ = factory.launch(self.root / "idle.json", **{**self.arguments, "task": "idle"})
        self.assertEqual(joined["session_label"], "nanoclaw")
        self.assertNotEqual(joined["session_id"], held["session_id"])
        self.assertEqual(sorted(item["label"] for item in FakeRex.sessions), ["factory-nanoclaw", "nanoclaw"])

    def test_cli_tidy_never_closes_the_line_session_under_a_launch(self):
        # Review of #113: a CLI tidy holding only its task lock could kill the session another task was launching into.
        record, qa = self.start()
        self.finish(qa)
        with factory.execution_lock(self.root):  # Another task of the line is mid-launch.
            report, failed = factory.tidy_tasks(self.root)
        self.assertFalse(failed)
        self.assertEqual(report["task"], dict(closed=["qa"], running=[], session_closed=False))
        self.assertEqual(len(FakeRex.sessions), 1)
        report, failed = factory.tidy_tasks(self.root)
        self.assertEqual((failed, report["task"]["session_closed"], FakeRex.sessions), (False, True, []))

    def test_line_moves_only_a_task_with_nothing_running(self):
        record, qa = self.start()
        with self.assertRaisesRegex(factory.FactoryError, "assignments open"):
            factory.move_line(self.path, "nanoclaw")
        self.finish(qa)
        factory.tidy(self.path, factory.connect(record), factory.load_task(self.path))
        moved = factory.move_line(self.path, "nanoclaw")
        self.assertEqual((moved["line"], moved["session_id"], moved["session_label"]), ("nanoclaw", None, "nanoclaw"))
        self.assertEqual(factory.load_task(self.path)["line"], "nanoclaw")

    def test_lost_assignment_history_refuses_another_live_launch(self):
        self.start()
        record, _ = self.start(assignment_id="security", role="security")
        del record["assignments"]["security"]
        factory.save(self.path, record)
        with self.assertRaisesRegex(factory.FactoryError, "windows differ from saved history"):
            self.start(assignment_id="backend", role="backend")
        self.assertEqual(len(self.creation_calls()), 2)

    def window(self, assignment):
        return next(window for window in FakeRex.sessions[0]["windows"]
                    if window["window_id"] == assignment["window_id"])

    def test_operator_split_rename_and_extra_tab_never_block_the_task(self):
        self.start()
        record, security = self.start(assignment_id="security", role="security")
        qa = record["assignments"]["qa"]
        self.window(qa)["layers"][0]["blocks"].append({"block_id": "operator-split"})
        self.window(security)["label"] = "watching-security"
        FakeRex.sessions[0]["windows"].append(dict(window_id="operator-window", label="notes",
                                                   layers=[dict(blocks=[dict(block_id="operator-block")])]))
        rex = factory.connect(record)
        for assignment in (qa, security):
            self.assertEqual(factory.status(rex, record, assignment)["state"], "running")
        record, backend = self.start(assignment_id="backend", role="backend")
        self.assertEqual(backend["state"], "launched")
        self.assertEqual(len(self.creation_calls()), 3)

    def test_closed_tab_is_lost_without_blocking_other_assignments(self):
        self.start()
        record, security = self.start(assignment_id="security", role="security")
        qa = record["assignments"]["qa"]
        FakeRex.sessions[0]["windows"].remove(self.window(qa))
        rex = factory.connect(record)
        closed = factory.status(rex, record, qa)
        self.assertEqual(closed["state"], "lost")
        self.assertIn("closed outside the factory", closed["reason"])
        self.assertEqual(factory.status(rex, record, security)["state"], "running")
        _, backend = self.start(assignment_id="backend", role="backend")
        self.assertEqual(backend["state"], "launched")

    def test_killed_session_is_kept_as_lost_and_new_work_opens_a_new_session(self):
        record, qa = self.start()
        FakeRex.sessions.clear()
        rex = factory.connect(record)
        self.assertEqual(factory.status(rex, record, qa)["state"], "lost")
        record, security = self.start(assignment_id="security", role="security")
        self.assertEqual(security["state"], "launched")
        self.assertEqual(record["session_id"], "session-test-2")
        self.assertEqual([call[0] for call in self.creation_calls()], ["new", "new"])
        closed = factory.load_task(self.path)["assignments"]["qa"]["closed"]
        self.assertEqual((closed["state"], closed["session_id"], closed["capture"]), ("lost", "session-test", None))
        self.assertIn("closed outside the factory", closed["reason"])

    def test_tidy_closes_finished_tabs_with_their_output_and_keeps_running_ones(self):
        self.start()
        record, security = self.start(assignment_id="security", role="security")
        qa = record["assignments"]["qa"]
        self.finish(qa)
        rex = factory.connect(record)
        self.assertEqual(factory.tidy(self.path, rex, record), dict(closed=["qa"], running=["security"], session_closed=False))
        saved = factory.load_task(self.path)
        closed = saved["assignments"]["qa"]["closed"]
        self.assertEqual((closed["state"], closed["exit"], closed["reason"]), ("exited", {"exit_code": 0}, None))
        self.assertEqual(Path(closed["capture"]).read_text(), "output of block-1\n")
        self.assertEqual(Path(closed["capture"]).stat().st_mode & 0o077, 0)
        self.assertEqual([window["label"] for window in FakeRex.sessions[0]["windows"]], [security["window_label"]])
        retained = factory.status(rex, saved, saved["assignments"]["qa"])
        self.assertEqual((retained["state"], retained["closed"], retained["session_id"]), ("exited", True, "session-test"))
        self.assertEqual(factory.captured(rex, saved, saved["assignments"]["qa"]), "output of block-1\n")
        self.assertEqual(factory.status(rex, saved, saved["assignments"]["security"])["state"], "running")
        self.finish(security, 1)
        self.assertEqual(factory.tidy(self.path, rex, saved), dict(closed=["security"], running=[], session_closed=True))
        self.assertEqual(FakeRex.sessions, [])
        saved = factory.load_task(self.path)
        self.assertIsNone(saved["session_id"])
        self.assertEqual(saved["session_label"], factory.line_session_label("default"))
        self.assertEqual(saved["assignments"]["security"]["closed"]["state"], "failed")
        _, reconnected = self.start()
        self.assertEqual(reconnected["closed"]["state"], "exited")
        record, backend = self.start(assignment_id="backend", role="backend")
        self.assertEqual((record["session_id"], backend["state"]), ("session-test-2", "launched"))

    def test_tidy_keeps_restart_lost_tabs_without_capturing_the_restored_shell(self):
        record, qa = self.start()
        self.restart_rex()
        rex = factory.connect(record)
        FakeRex.calls.clear()
        self.assertEqual(factory.tidy(self.path, rex, record)["closed"], ["qa"])
        self.assertFalse(any(call[0] == "capture" for call in FakeRex.calls))
        self.assertEqual(FakeRex.sessions, [])
        saved = factory.load_task(self.path)
        closed = saved["assignments"]["qa"]["closed"]
        self.assertEqual((closed["state"], closed["exit"], closed["capture"]), ("lost", None, None))
        with self.assertRaisesRegex(factory.FactoryError, "without retained output: Rex server restarted"):
            factory.captured(rex, saved, saved["assignments"]["qa"])

    def test_tidy_leaves_operator_splits_and_tabs_in_place(self):
        record, qa = self.start()
        self.window(qa)["layers"][0]["blocks"].append({"block_id": "operator-split"})
        FakeRex.sessions[0]["windows"].append(dict(window_id="operator-window", label="notes",
                                                   layers=[dict(blocks=[dict(block_id="operator-block")])]))
        self.finish(qa)
        self.assertEqual(factory.tidy(self.path, factory.connect(record), record),
                         dict(closed=["qa"], running=[], session_closed=False))
        blocks = [block["block_id"] for window in FakeRex.sessions[0]["windows"]
                  for layer in window["layers"] for block in layer["blocks"]]
        self.assertEqual(blocks, ["operator-split", "operator-block"])
        self.assertEqual(factory.load_task(self.path)["session_id"], "session-test")

    def test_interrupted_tidy_retries_the_close_without_recapturing(self):
        record, qa = self.start()
        self.finish(qa)
        rex = factory.connect(record)
        original = rex.call
        def fail_close(*args, **kwargs):
            if args[:2] == ("block", "close"):
                raise factory.FactoryError("Rex command failed")
            return original(*args, **kwargs)
        with patch.object(rex, "call", side_effect=fail_close), self.assertRaises(factory.FactoryError):
            factory.tidy(self.path, rex, record)
        saved = factory.load_task(self.path)
        self.assertEqual(saved["assignments"]["qa"]["closed"]["state"], "exited")
        self.assertEqual(len(FakeRex.sessions[0]["windows"]), 1)
        # The output is already retained; the next tidy closes the leftover tab without recapturing.
        FakeRex.calls.clear()
        self.assertEqual(factory.tidy(self.path, rex, saved), dict(closed=[], running=[], session_closed=True))
        self.assertFalse(any(call[0] == "capture" for call in FakeRex.calls))
        self.assertEqual(FakeRex.sessions, [])

    def test_inspection_preserves_legacy_bytes_until_actual_reconciliation(self):
        record, qa = self.start()
        self.finish(qa)
        factory.tidy(self.path, factory.connect(record), record, close_session=False)
        record, pending = self.start(assignment_id="later")
        record["schema_version"] = 11
        factory.save(self.path, record)
        original = self.path.read_bytes()
        cli = ["--state-dir", str(self.root)]
        for action, args in [("show", []), ("status", ["--id", "qa"]), ("capture", ["--id", "qa"]),
                             ("status", ["--id", "later"]), ("capture", ["--id", "later"])]:
            with self.subTest(action=action, args=args), redirect_stdout(StringIO()):
                self.assertEqual(factory.main([*cli, action, "--task", "task", *args]), 0)
                self.assertEqual(self.path.read_bytes(), original)
        window, block = pending.pop("window_id"), pending.pop("block_id")
        pending["state"] = "launching"
        factory.save(self.path, record)
        original = self.path.read_bytes()
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(factory.main([*cli, "capture", "--task", "task", "--id", "later"]), 0)
            self.assertEqual(json.loads(output.getvalue())["text"], f"output of {block}\n")
        self.assertEqual(self.path.read_bytes(), original)
        with redirect_stdout(StringIO()):
            self.assertEqual(factory.main([*cli, "status", "--task", "task", "--id", "later"]), 0)
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["schema_version"], 11)
        self.assertEqual((saved["assignments"]["later"]["window_id"], saved["assignments"]["later"]["block_id"]),
                         (window, block))

    def test_closed_tab_records_are_validated(self):
        record, qa = self.start()
        self.finish(qa)
        factory.tidy(self.path, factory.connect(record), record)
        saved = factory.load_task(self.path)
        for change in (dict(state="running"), dict(state="failed"), dict(exit=dict(exit_code=1)), dict(exit=None), dict(reason="extra"), dict(session_id=""),
                       dict(capture="relative.txt"), dict(at=-1), dict(extra=True)):
            damaged = copy.deepcopy(saved)
            damaged["assignments"]["qa"]["closed"].update(change)
            factory.save(self.path, damaged)
            with self.subTest(change=change), self.assertRaisesRegex(factory.FactoryError, "Invalid closed tab record"):
                factory.load_task(self.path)
        legacy = copy.deepcopy(saved)
        legacy["schema_version"] = 9
        legacy["assignments"]["qa"].pop("rex_instance")
        factory.save(self.path, legacy)
        with self.assertRaisesRegex(factory.FactoryError, "Legacy assignment has newer fields"):
            factory.load_task(self.path)

    def test_tidy_cli_reports_every_task_and_capture_reads_retained_output(self):
        record, qa = self.start()
        factory.launch(self.root / "other.json", **{**self.arguments, "task": "other"})
        factory.save(self.root / "idle.json", factory.new_task("idle"))
        self.finish(qa)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(factory.main(["--state-dir", str(self.root), "tidy"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["task"], dict(closed=["qa"], running=[], session_closed=False))  # "other" still runs in it.
        self.assertEqual(report["other"]["running"], ["qa"])
        self.assertEqual(report["idle"], dict(closed=[], running=[], session_closed=False))
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(factory.main(["--state-dir", str(self.root), "capture", "--task", "task", "--id", "qa"]), 0)
        self.assertEqual(json.loads(output.getvalue()), dict(task="task", id="qa", text="output of block-1\n"))

    def test_empty_session_omits_its_window_list(self):
        record, qa = self.start()
        del FakeRex.sessions[0]["windows"]
        rex = factory.connect(record)
        self.assertEqual(factory.status(rex, record, qa)["state"], "lost")

    def test_unreachable_rex_is_never_reported_as_a_lost_pane(self):
        record, qa = self.start()
        rex = factory.connect(record)
        with patch.object(rex, "call", side_effect=factory.FactoryError("Cannot reach the pinned Rex binary/server")):
            with self.assertRaisesRegex(factory.FactoryError, "Cannot reach"):
                factory.status(rex, record, qa)

    def reject_creation(self):
        """Rex refuses the request outright, e.g. after a CLI flag was renamed."""
        original = FakeRex.call
        def reject(rex, *args, **kwargs):
            if args[0] == "new" or args[:2] == ("window", "new"):
                type(rex).calls.append(args)
                raise factory.FactoryError("Error: unknown flag: --focus")
            return original(rex, *args, **kwargs)
        patcher = patch.object(FakeRex, "call", reject)
        patcher.start()
        return patcher

    def test_cancel_interrupts_only_a_running_native_worker(self):
        # A judgment launched on a goal known to be wrong had to run its full six minutes (#90).
        record, qa = self.start()
        rex = factory.connect(record)
        with self.assertRaisesRegex(factory.FactoryError, "Only a native factory worker"):
            factory.cancel_assignment(rex, record, assignment_id="qa")
        self.assertNotIn("send-key", [call[0] for call in FakeRex.calls])
        with patch.object(factory, "native_harness", return_value="claude"):
            self.assertEqual(factory.cancel_assignment(rex, record, assignment_id="qa")["state"], "running")
            self.assertEqual(FakeRex.calls[-1], ("send-key", "-s", record["session_id"], "-b", qa["block_id"], "ctrl+c"))
            self.finish(qa, code=1)
            with self.assertRaisesRegex(factory.FactoryError, "is failed, not running"):
                factory.cancel_assignment(rex, record, assignment_id="qa")
            with self.assertRaisesRegex(factory.FactoryError, "Only a launched assignment"):
                factory.cancel_assignment(rex, record, assignment_id="absent")

    def test_rejected_first_launch_can_be_abandoned_and_the_task_moves_on(self):
        patcher = self.reject_creation()
        with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain"):
            self.start()
        patcher.stop()
        record = factory.load_task(self.path)
        rex = factory.connect(record)
        with self.assertRaisesRegex(factory.FactoryError, "factory.py abandon"):
            factory.reconcile(rex, record, record["assignments"]["qa"])
        with self.assertRaisesRegex(factory.FactoryError, "pending assignment.*abandon"):
            self.start(assignment_id="security", role="security")
        record = factory.abandon_launch(self.path, rex, assignment_id="qa", reason="Rex rejected an unknown flag")
        abandoned = factory.load_task(self.path)["assignments"]["qa"]
        self.assertEqual((abandoned["state"], abandoned["abandoned"]["reason"]), ("abandoned", "Rex rejected an unknown flag"))
        self.assertEqual(factory.status(rex, record, abandoned)["state"], "abandoned")
        with self.assertRaisesRegex(factory.FactoryError, "use a new explicit ID"):
            self.start()
        _, security = self.start(assignment_id="security", role="security")
        self.assertEqual(security["state"], "launched")
        self.assertEqual(len(FakeRex.sessions), 1)

    def test_rejected_additional_window_can_be_abandoned(self):
        self.start()
        patcher = self.reject_creation()
        with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain"):
            self.start(assignment_id="security", role="security")
        patcher.stop()
        record = factory.load_task(self.path)
        factory.abandon_launch(self.path, factory.connect(record), assignment_id="security", reason="Rex rejected it")
        _, backend = self.start(assignment_id="backend", role="backend")
        self.assertEqual(backend["state"], "launched")

    def test_abandon_refuses_a_launch_whose_pane_exists_or_is_not_pending(self):
        FakeRex.fail_after_create = True
        with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain"):
            self.start()
        FakeRex.fail_after_create = False
        record = factory.load_task(self.path)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "reconcile the launch with status instead"):
            factory.abandon_launch(self.path, factory.connect(record), assignment_id="qa", reason="Wrong guess")
        self.assertEqual(self.path.read_bytes(), before)
        record, _ = self.start()
        for identity, reason in (("qa", "Already launched"), ("missing", "Unknown"), ("qa", "  ")):
            with self.subTest(identity=identity), self.assertRaises(factory.FactoryError):
                factory.abandon_launch(self.path, factory.connect(record), assignment_id=identity, reason=reason)
        FakeRex.fail_after_create = True
        with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain"):
            self.start(assignment_id="security", role="security")
        FakeRex.fail_after_create = False
        record = factory.load_task(self.path)
        with self.assertRaisesRegex(factory.FactoryError, "pane with this launch marker exists"):
            factory.abandon_launch(self.path, factory.connect(record), assignment_id="security", reason="Wrong guess")

    def test_abandoned_launch_records_are_validated(self):
        patcher = self.reject_creation()
        with self.assertRaises(factory.FactoryError):
            self.start()
        patcher.stop()
        record = factory.load_task(self.path)
        factory.abandon_launch(self.path, factory.connect(record), assignment_id="qa", reason="Rex rejected it")
        saved = factory.load_task(self.path)
        for change in (dict(abandoned=dict(reason="", at=1)), dict(abandoned=dict(reason="x", at=-1)),
                       dict(abandoned=None), dict(window_id="window-1", block_id="block-1"), dict(state="launching")):
            damaged = copy.deepcopy(saved)
            damaged["assignments"]["qa"].update(change)
            factory.save(self.path, damaged)
            with self.subTest(change=change), self.assertRaisesRegex(factory.FactoryError, "Invalid abandoned launch|pane IDs"):
                factory.load_task(self.path)
        legacy = copy.deepcopy(saved)
        legacy["schema_version"] = 9
        legacy["assignments"]["qa"].pop("rex_instance")
        factory.save(self.path, legacy)
        with self.assertRaisesRegex(factory.FactoryError, "Invalid abandoned launch"):
            factory.load_task(self.path)

    def test_abandon_cli_records_the_operator_decision(self):
        patcher = self.reject_creation()
        with self.assertRaises(factory.FactoryError):
            self.start()
        patcher.stop()
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(factory.main(["--state-dir", str(self.root), "abandon", "--task", "task", "--id", "qa",
                                           "--reason", "Rex rejected an unknown flag"]), 0)
        self.assertEqual(json.loads(output.getvalue())["assignments"]["qa"]["state"], "abandoned")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(factory.main(["--state-dir", str(self.root), "status", "--task", "task", "--id", "qa"]), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "abandoned")

    def test_retained_tabs_and_abandoned_launches_answer_while_rex_is_down(self):
        record, qa = self.start()
        self.finish(qa)
        factory.tidy(self.path, factory.connect(record), record)
        patcher = self.reject_creation()
        with self.assertRaises(factory.FactoryError):
            self.start(assignment_id="security", role="security")
        patcher.stop()
        record = factory.load_task(self.path)
        factory.abandon_launch(self.path, factory.connect(record), assignment_id="security", reason="Rex rejected it")
        down = patch.object(FakeRex, "call", side_effect=factory.FactoryError("Cannot reach the pinned Rex binary/server"))
        with down:
            for action, identity, expected in (("status", "qa", '"state": "exited"'), ("capture", "qa", "output of block-1"),
                                               ("status", "security", '"state": "abandoned"')):
                output = StringIO()
                with self.subTest(action=action, identity=identity), redirect_stdout(output):
                    self.assertEqual(factory.main(["--state-dir", str(self.root), action, "--task", "task", "--id", identity]), 0)
                    self.assertIn(expected, output.getvalue())
            error = StringIO()
            with redirect_stderr(error):
                self.assertEqual(factory.main(["--state-dir", str(self.root), "--server", "unix:///other.sock",
                                               "status", "--task", "task", "--id", "qa"]), 1)
                self.assertEqual(factory.main(["--state-dir", str(self.root), "capture", "--task", "task", "--id", "security"]), 1)
        self.assertIn("pinned to another Rex endpoint", error.getvalue())
        self.assertIn("launch was abandoned", error.getvalue())

    def test_operator_tab_names_resembling_markers_never_block_the_task(self):
        record, _ = self.start()
        for label in ("notes-20261108", "build-deadbeef", "my-qa-tab-0badcafe"):
            FakeRex.sessions[0]["windows"].append(dict(window_id="operator-" + label, label=label,
                                                       layers=[dict(blocks=[dict(block_id="operator-" + label)])]))
        _, security = self.start(assignment_id="security", role="security")
        self.assertEqual(security["state"], "launched")
        FakeRex.sessions[0]["windows"].append(dict(window_id="ghost", label="qa-ghost-deadbeef",
                                                   layers=[dict(blocks=[dict(block_id="ghost-block")])]))
        with self.assertRaisesRegex(factory.FactoryError, "windows differ from saved history"):
            factory.connect(factory.load_task(self.path))

    def test_malformed_rex_views_have_actionable_compatibility_diagnostics(self):
        record, _ = self.start()
        original = copy.deepcopy(FakeRex.sessions[0])
        damaged = [[], {}, {**original, "windows": None}, {**original, "windows": [None]},
                   {**original, "windows": [{**original["windows"][0], "layers": [None]}]}]
        for value in damaged:
            rex = FakeRex(sys.executable, "unix:///test.sock")
            with patch.object(rex, "call", return_value=value), self.subTest(value=value):
                with self.assertRaisesRegex(factory.FactoryError, "inspect the pinned binary/server API"):
                    factory.check_session(rex, record, record["session_id"])


class TaskAdmission(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.path = self.state / "task.json"
        self.repo = self.root / "repo"
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.repo)], check=True)
        self.commit("Fixture")
        FakeRex.sessions, FakeRex.calls = [], []
        FakeRex.fail_after_create, FakeRex.host = False, "test-host"
        self.patcher = patch.object(factory, "Rex", FakeRex)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def commit(self, message):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                        "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "--allow-empty", "-m", message],
                       check=True, env={**os.environ, "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                                        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"})

    def admit(self, **changes):
        arguments = dict(task="task", goal="Verify the example", repository=str(self.repo),
                         acceptance=["docs/example.md#acceptance"], corrections=1, investigations=1)
        return factory.admit(self.path, **{**arguments, **changes})

    def test_inputs_and_launch_require_local_promisor_objects(self):
        pin = self.admit()["inputs"]["candidate"]
        self.commit("Candidate")
        git = [factory.git_binary(), "-C", str(self.repo)]
        candidate = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        remote = self.root / "promisor.git"
        file_transport = dict(factory.git_environment(), GIT_ALLOW_PROTOCOL="file")
        subprocess.run([*git, "clone", "--quiet", "--bare", "--no-local", str(self.repo), str(remote)],
                       check=True, env=file_transport)
        subprocess.run([*git, "remote", "add", "fixture", str(remote)], check=True)
        subprocess.run([*git, "config", "remote.fixture.promisor", "true"], check=True)
        inputs = ["--state-dir", str(self.state), "inputs", "--task", "task",
                  "--candidate", candidate, "--requirements", "local-v1"]
        def local_object_status(oid):
            offline = dict(factory.git_environment(), GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1")
            return subprocess.run([*git, "cat-file", "-e", oid], capture_output=True, env=offline).returncode

        original = self.path.read_bytes()
        for missing in (pin, candidate):
            with self.subTest(missing=missing):
                obj = self.repo / ".git/objects" / missing[:2] / missing[2:]
                held = self.root / missing
                obj.rename(held)
                self.assertNotEqual(local_object_status(missing), 0)
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
                    self.assertNotEqual(factory.main(inputs), 0)
                self.assertIn("fetch the missing objects as foreman", errors.getvalue())
                self.assertNotEqual(local_object_status(missing), 0)
                self.assertEqual(self.path.read_bytes(), original)
                held.rename(obj)
        with redirect_stdout(StringIO()):
            self.assertEqual(factory.main(inputs), 0)
        self.assertEqual(factory.load_task(self.path)["inputs"]["candidate"], candidate)
        selected = self.path.read_bytes()
        obj = self.repo / ".git/objects" / candidate[:2] / candidate[2:]
        obj.rename(self.root / candidate)
        with self.assertRaisesRegex(factory.FactoryError, "fetch the missing objects as foreman"):
            self.start()
        self.assertEqual(self.path.read_bytes(), selected)
        self.assertNotEqual(local_object_status(candidate), 0)
        # Positive control: ordinary Git can materialize this exact commit from the disposable promisor.
        subprocess.run([*git, "cat-file", "-e", candidate], check=True, capture_output=True, env=file_transport)
        self.assertEqual(local_object_status(candidate), 0)

    def start(self, **changes):
        arguments = dict(task="task", assignment_id="qa", role="qa", goal="Inspect only",
                         cwd=str(self.repo), command=[sys.executable, "{instructions}"],
                         binary=sys.executable, server="unix:///test.sock", purpose="work")
        return factory.launch(self.path, **{**arguments, **changes})

    def creation_calls(self):
        return [args for args in FakeRex.calls
                if args[0] == "new" or args[:2] == ("window", "new")]

    def extend(self, **changes):
        return factory.extend_allowance(self.path, **{**dict(purpose="correction", additional=1,
            expected_limit=1, request_id="approved-one", reason="Operator approved one additional correction",
            clock=lambda: 1000), **changes})

    def test_allowance_addition_preserves_scope_history_and_hold(self):
        self.admit()
        self.start(purpose="correction")
        self.report()
        factory.hold_task(self.path, "Keep this operator hold", request_id="pause-one", clock=lambda: 1000)
        original, calls = factory.load_task(self.path), list(FakeRex.calls)
        extended = self.extend()
        self.assertEqual(extended["admission"], original["admission"])
        for field in ("assignments", "inputs", "hold", "control_events", "rex", "session_id"):
            self.assertEqual(extended[field], original[field])
        self.assertEqual(factory.task_view(extended)["allowances"]["correction"], dict(limit=2, used=1, remaining=1))
        self.assertEqual(extended["allowance_events"], [dict(id="approved-one", purpose="correction",
            previous_limit=1, additional=1, reason="Operator approved one additional correction", at=1000)])
        self.assertEqual(FakeRex.calls, calls)
        self.assertEqual(self.admit()["admission"], original["admission"])
        with self.assertRaisesRegex(factory.FactoryError, "Task is paused"):
            self.start(assignment_id="correction-two", purpose="correction")
        factory.hold_task(self.path, None, request_id="resume-one", clock=lambda: 1000)
        self.start(assignment_id="correction-two", purpose="correction")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "allowance exhausted"):
            self.start(assignment_id="correction-three", purpose="correction")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(factory.task_view(factory.load_task(self.path))["allowances"]["correction"],
                         dict(limit=2, used=2, remaining=0))

    def test_a_completed_current_judge_ruling_grants_one_correction_round(self):
        # nanoclaw asked the operator nine times in a day for +1 rounds a judge had already specified.
        self.admit()
        def ruling(identity, outcome="completed"):
            self.start(assignment_id=identity, role="judge")
            self.report(assignment_id=identity, outcome=outcome)
        ruling("judge-1")
        granted = self.extend(request_id="judge-1-round", reason="Judge ruled a six-line docstring fix", judge="judge-1")
        self.assertEqual(granted["allowance_events"][-1]["judge"], "judge-1")
        self.assertEqual(factory.task_view(granted)["allowances"]["correction"]["limit"], 2)
        self.assertEqual(self.extend(request_id="judge-1-round", reason="Judge ruled a six-line docstring fix",
                                     judge="judge-1"), granted)
        ruling("judge-blocked", "blocked")
        self.start()
        self.report()
        before = self.path.read_bytes()
        for change, message in ((dict(judge="judge-1"), "already granted"), (dict(judge="judge-blocked"), "completed ruling"),
                                (dict(judge="qa"), "completed ruling"), (dict(judge="absent"), "completed ruling"),
                                (dict(judge="judge-1", additional=2), "exactly one"),
                                (dict(judge="judge-1", purpose="investigation", expected_limit=1), "exactly one")):
            with self.subTest(change=change), self.assertRaisesRegex(factory.FactoryError, message):
                self.extend(**{**dict(request_id="refused", expected_limit=2), **change})
            self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaisesRegex(factory.ControlConflict, "different inputs"):
            self.extend(request_id="judge-1-round", reason="Judge ruled a six-line docstring fix")
        for number in (2, 3):
            ruling(f"judge-{number}")
            self.extend(request_id=f"judge-{number}-round", expected_limit=number, judge=f"judge-{number}")
        ruling("judge-4")
        with self.assertRaisesRegex(factory.FactoryError, "operator's approval"):
            self.extend(request_id="judge-4-round", expected_limit=4, judge="judge-4")
        record = self.extend(request_id="operator-round", expected_limit=4)  # The operator still can.
        self.assertEqual(factory.task_view(record)["allowances"]["correction"]["limit"], 5)
        # Each damage leaves the limit chain intact, so only the judge rules refuse it.
        damaged = []
        for change in (dict(additional=2), dict(purpose="investigation", previous_limit=1), dict(judge=7)):
            variant = copy.deepcopy(granted)
            variant["allowance_events"][0].update(change)
            damaged.append(variant)
        for change in (dict(judge="judge-2"), dict(judge="judge-4")):  # A repeated ruling; a fourth judge round.
            variant = copy.deepcopy(record)
            variant["allowance_events"][-1].update(change)
            damaged.append(variant)
        for variant in damaged:
            factory.save(self.path, variant)
            with self.subTest(event=variant["allowance_events"]), self.assertRaises(factory.FactoryError):
                factory.load_task(self.path)
        factory.save(self.path, granted)
        factory.load_task(self.path)

    def test_a_stale_judge_ruling_grants_nothing(self):
        record = self.admit()
        self.start(assignment_id="judge", role="judge")
        self.report(assignment_id="judge", outcome="completed")
        factory.set_inputs(self.path, candidate=record["inputs"]["candidate"], requirements="requirements-2")
        with self.assertRaisesRegex(factory.FactoryError, "current inputs"):
            self.extend(judge="judge")

    def test_allowance_replay_after_lost_reply_and_later_decisions_never_adds_twice(self):
        self.admit()
        original_save = factory.save
        def lost_reply(*args, **kwargs):
            original_save(*args, **kwargs)
            raise OSError("Reply lost after the saved addition")
        with patch.object(factory, "save", side_effect=lost_reply), self.assertRaises(OSError):
            self.extend()
        self.extend(request_id="approved-two", expected_limit=2)
        self.extend(purpose="investigation", request_id="investigation-one")
        before = self.path.read_bytes()
        replay = self.extend()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(replay["allowance_events"]), 3)
        self.assertEqual(factory.task_view(replay)["allowances"],
                         dict(correction=dict(limit=3, used=0, remaining=3), investigation=dict(limit=2, used=0, remaining=2)))
        self.assertEqual(FakeRex.calls, [])

    def test_allowance_invalid_stale_and_conflicting_requests_leave_history_unchanged(self):
        self.admit()
        self.extend()
        before = self.path.read_bytes()
        for change in (dict(request_id="stale"), dict(additional=2), dict(reason="Other decision"),
                       dict(purpose="work"), dict(purpose=[]), dict(additional=True), dict(additional=0),
                       dict(additional=-1), dict(expected_limit=True), dict(expected_limit=-1),
                       dict(request_id="../other"), dict(reason=" "), dict(clock=lambda: float("inf"))):
            request: dict = dict(change)
            if "clock" in request:
                request.update(request_id="clock-test", expected_limit=2)
            with self.subTest(change=change), self.assertRaises(factory.FactoryError):
                self.extend(**request)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_allowance_damaged_or_downgraded_history_refuses_without_rewriting(self):
        self.admit()
        original = self.extend()
        variants = []
        for change in (dict(previous_limit=0), dict(additional=True), dict(additional=-1), dict(purpose="work"),
                       dict(id="../other"), dict(reason=""), dict(at=float("nan")), dict(extra=True)):
            record = copy.deepcopy(original)
            record["allowance_events"][0].update(change)
            variants.append(record)
        record = copy.deepcopy(original)
        record["allowance_events"].append(copy.deepcopy(record["allowance_events"][0]))
        variants.extend([record, {**original, "allowance_events": None}, {**original, "schema_version": 5},
                         {key: value for key, value in original.items() if key != "allowance_events"}])
        for record in variants:
            with self.subTest(record=record):
                factory.save(self.path, record)
                before = self.path.read_bytes()
                with self.assertRaises(factory.FactoryError):
                    factory.load_task(self.path)
                self.assertEqual(self.path.read_bytes(), before)

    def test_allowance_migration_preserves_exhaustion_across_earlier_owners(self):
        self.admit()
        self.start(purpose="correction")
        original = factory.load_task(self.path)
        legacy = {key: value for key, value in copy.deepcopy(original).items() if key not in {"allowance_events", "provisioning"}}
        for assignment in legacy["assignments"].values():
            del assignment["native_collected"]
            assignment.pop("rex_instance", None)
        legacy["schema_version"] = 5
        factory.save(self.path, legacy)
        # Migration never invents the server instance a legacy launch ran on.
        expected = copy.deepcopy(original)
        for assignment in expected["assignments"].values():
            del assignment["rex_instance"]
        migrated = factory.load_task(self.path)
        self.assertEqual(migrated, expected)
        self.assertEqual(factory.task_view(migrated)["allowances"]["correction"], dict(limit=1, used=1, remaining=0))
        with self.assertRaisesRegex(factory.FactoryError, "allowance exhausted"):
            self.start(assignment_id="another", purpose="correction")
        prototype = {**legacy, "schema_version": 6, "provisioning": None}
        factory.save(self.path, prototype)
        migrated = factory.load_task(self.path)
        self.assertEqual(migrated, expected)
        self.assertEqual(factory.task_view(migrated)["allowances"]["correction"], dict(limit=1, used=1, remaining=0))

    def test_allowance_cli_returns_effective_limits_without_a_provider_or_rex(self):
        self.admit()
        code, output, errors = self.cli("extend-allowance", "--task", "task", "--purpose", "correction",
            "--additional", "1", "--expected-limit", "1", "--request-id", "operator-one", "--reason", "Approved by operator")
        self.assertEqual((code, errors), (0, ""))
        result = json.loads(output)
        self.assertEqual(result["admission"]["limits"]["correction"], 1)
        self.assertEqual(result["allowances"]["correction"], dict(limit=2, used=0, remaining=2))
        self.assertEqual(FakeRex.calls, [])

    def cli(self, *arguments):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = factory.main(["--state-dir", str(self.state), *arguments])
        return result, output.getvalue(), errors.getvalue()

    def test_admission_is_idempotent_and_inspection_is_offline(self):
        first = self.admit()
        self.assertEqual(self.admit(), first)
        result, output, errors = self.cli("show", "--task", "task")
        self.assertEqual((result, errors), (0, ""))
        view = json.loads(output)
        self.assertEqual(view["admission"]["goal"], "Verify the example")
        self.assertEqual(view["admission"]["acceptance"], ["docs/example.md#acceptance"])
        expected_head = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()
        self.assertEqual(view["admission"]["initial_candidate"], expected_head)
        marker = self.repo / ".git" / factory.REPOSITORY_MARKER
        value = json.loads(marker.read_text())
        self.assertEqual(value["schema_version"], 1)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(view["admission"]["repository_identity"], dict(
            common_dir=str((self.repo / ".git").resolve()), repository_id=value["repository_id"]))
        self.assertEqual(view["allowances"]["correction"], dict(limit=1, used=0, remaining=1))
        self.assertIsNone(view["rex"])
        self.assertEqual(FakeRex.calls, [])

    def test_repository_replacement_cannot_rebind_inputs_or_completed_results(self):
        self.admit()
        self.start()
        before = self.path.read_bytes()
        self.repo.rename(self.root / "original-repo")
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.repo)], check=True)
        self.commit("An unrelated repository")
        for action in (lambda: self.admit(),
                       lambda: factory.set_inputs(self.path, candidate="HEAD", requirements="v2"),
                       lambda: self.report(candidate="HEAD", outcome="completed"),
                       lambda: self.start(assignment_id="security", role="security")):
            FakeRex.calls.clear()
            with self.assertRaisesRegex(factory.FactoryError, "admitted repository pin"):
                action()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_history_sharing_clone_cannot_replace_the_admitted_repository(self):
        self.admit()
        self.start()
        original = factory.load_task(self.path)
        before = self.path.read_bytes()
        preserved = self.root / "original-repository"
        self.repo.rename(preserved)
        subprocess.run(["git", "clone", "--quiet", str(preserved), str(self.repo)], check=True)
        self.commit("Replacement-only change")
        initial = original["admission"]["initial_candidate"]
        self.assertEqual(factory.git_commit(str(self.repo), initial), initial)
        self.assertFalse((self.repo / ".git" / factory.REPOSITORY_MARKER).exists())
        for action in (lambda: factory.set_inputs(self.path, candidate="HEAD", requirements="v2"),
                       lambda: self.report(candidate="HEAD", outcome="completed"),
                       lambda: self.start(assignment_id="security", role="security"), lambda: self.admit()):
            FakeRex.calls.clear()
            with self.assertRaisesRegex(factory.FactoryError, "repository (pin|marker|identity)"):
                action()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_git_process_failures_explain_recovery_before_mutation(self):
        self.admit()
        before = self.path.read_bytes()
        for error, explained in ((FileNotFoundError("git"), "restore Git availability and checkout access"),
                                 (subprocess.TimeoutExpired("git", 600), "did not finish within 600 seconds")):
            with patch.object(factory.subprocess, "run", side_effect=error):
                for action in (lambda: factory.git_commit(str(self.repo), "HEAD"),
                               lambda: factory.git_common_dir(str(self.repo)),
                               lambda: factory.check_checkout(str(self.repo), str(self.repo), "a" * 40)):
                    with self.assertRaisesRegex(factory.FactoryError, explained):
                        action()
            self.assertEqual(self.path.read_bytes(), before)

    def test_replacement_clone_cannot_borrow_a_linked_repository_marker(self):
        self.admit()
        before = self.path.read_bytes()
        original = self.root / "preserved"
        self.repo.rename(original)
        subprocess.run(["git", "clone", "--quiet", str(original), str(self.repo)], check=True)
        source = original / ".git" / factory.REPOSITORY_MARKER
        marker = self.repo / ".git" / factory.REPOSITORY_MARKER
        contents = source.read_bytes()
        for kind in ("symlink", "hardlink"):
            if kind == "symlink":
                marker.symlink_to(source)
            else:
                os.link(source, marker)
            with self.subTest(kind=kind), self.assertRaisesRegex(factory.FactoryError, "repository marker"):
                factory.set_inputs(self.path, candidate="HEAD", requirements="v2")
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(source.read_bytes(), contents)
            self.assertEqual(FakeRex.calls, [])
            marker.unlink()

    def test_repository_marker_requires_private_owner_permissions(self):
        self.admit()
        marker = self.repo / ".git" / factory.REPOSITORY_MARKER
        before = self.path.read_bytes()
        marker.chmod(0o644)
        with self.assertRaisesRegex(factory.FactoryError, "repository marker"):
            self.start()
        marker.chmod(0o600)
        with patch.object(factory.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(factory.FactoryError, "repository marker"):
                self.start()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_damaged_task_entries_cannot_reset_holds_or_attempt_history(self):
        self.admit()
        self.start(purpose="correction")
        factory.hold_task(self.path, "Operator hold")
        preserved = self.state / "preserved.json"
        self.path.rename(preserved)
        before = preserved.read_bytes()
        FakeRex.calls.clear()
        for kind in ("dangling", "symlink", "directory", "fifo"):
            if kind in {"dangling", "symlink"}:
                self.path.symlink_to(self.state / "missing.json" if kind == "dangling" else preserved)
            elif kind == "directory":
                self.path.mkdir()
            else:
                os.mkfifo(self.path)
            for action in (self.admit, lambda: self.start(purpose=None), lambda: factory.load_task(self.path)):
                with self.subTest(kind=kind), self.assertRaisesRegex(factory.FactoryError, "restore access to its original state file"):
                    action()
                self.assertEqual(preserved.read_bytes(), before)
                self.assertTrue(os.path.lexists(self.path))
                self.assertEqual(FakeRex.calls, [])
            if kind == "directory":
                self.path.rmdir()
            else:
                self.path.unlink()

    def test_candidate_local_git_cannot_run_before_parent_or_wrapper_refusal(self):
        self.admit()
        self.start()
        created = self.creation_calls()[0]
        command = created[created.index("--") + 1:]
        before = self.path.read_bytes()
        effect = self.root / "unexpected-git-effect"
        helper = self.repo / "git"
        helper.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(effect)!r}).write_text('ran')\n")
        helper.chmod(0o700)
        FakeRex.calls.clear()
        environment = {**os.environ, "PATH": "." + os.pathsep + os.environ.get("PATH", os.defpath)}
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(factory.FactoryError):
                self.start(assignment_id="second")
        result = subprocess.run(command, cwd=self.repo, env=environment, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("checkout-exec:", result.stderr)
        self.assertFalse(effect.exists())
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_python_startup_cannot_run_unverified_checkout_code(self):
        self.admit()
        self.start()
        created = self.creation_calls()[0]
        command = created[created.index("--") + 1:]
        before = self.path.read_bytes()
        effect = self.root / "unexpected-startup-effect"
        (self.repo / "sitecustomize.py").write_text(
            f"from pathlib import Path\nPath({str(effect)!r}).write_text('ran')\n")
        result = subprocess.run(command, cwd=self.repo, env={**os.environ, "PYTHONPATH": ".",
            "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("checkout-exec:", result.stderr)
        self.assertFalse(effect.exists())
        self.assertEqual(self.path.read_bytes(), before)

    def test_recycled_filesystem_identity_cannot_authorize_a_replacement(self):
        original = self.admit()
        common = self.repo / ".git"
        old_stat = common.stat()
        self.repo.rename(self.root / "preserved")
        subprocess.run(["git", "clone", "--quiet", str(self.root / "preserved"), str(self.repo)], check=True)
        factory.save(common / factory.REPOSITORY_MARKER,
                     dict(schema_version=1, repository_id="b" * 32))
        real_stat = Path.stat

        def recycled_stat(path, *args, **kwargs):
            return old_stat if path == common else real_stat(path, *args, **kwargs)

        before = self.path.read_bytes()
        with patch.object(Path, "stat", recycled_stat):
            self.assertEqual(common.stat().st_ino, old_stat.st_ino)
            self.assertNotEqual(factory.repository_identity(str(self.repo)), original["admission"]["repository_identity"])
            with self.assertRaisesRegex(factory.FactoryError, "repository pin"):
                factory.set_inputs(self.path, candidate="HEAD", requirements="replacement")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_replacement_between_repository_and_checkout_checks_cannot_launch(self):
        self.admit()
        before = self.path.read_bytes()
        check = factory.check_repository

        def replace_after_check(admission):
            check(admission)
            self.repo.rename(self.root / "preserved")
            subprocess.run(["git", "clone", "--quiet", str(self.root / "preserved"), str(self.repo)], check=True)
            factory.save(self.repo / ".git" / factory.REPOSITORY_MARKER,
                         dict(schema_version=1, repository_id="b" * 32))

        with patch.object(factory, "check_repository", side_effect=replace_after_check):
            with self.assertRaisesRegex(factory.FactoryError, "repository identity differs"):
                self.start(purpose="correction")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])
        self.assertFalse((self.state / "task.qa.md").exists())

    def test_missing_or_damaged_marker_never_heals_existing_admission(self):
        self.admit()
        marker = self.repo / ".git" / factory.REPOSITORY_MARKER
        before = self.path.read_bytes()
        for content in (None, "{}", '{"schema_version":true,"repository_id":"' + "a" * 32 + '"}',
                        '{"schema_version":2,"repository_id":"' + "a" * 32 + '"}',
                        '{"schema_version":1,"schema_version":1,"repository_id":"' + "a" * 32 + '"}'):
            if content is None:
                marker.unlink()
            else:
                marker.write_text(content)
            for action in (lambda: self.admit(), lambda: self.start()):
                with self.assertRaisesRegex(factory.FactoryError, "marker"):
                    action()
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(marker.read_text() if marker.exists() else None, content)
        self.assertEqual(FakeRex.calls, [])

    def test_marker_publication_uses_existing_concurrent_winner(self):
        marker = self.repo / ".git" / factory.REPOSITORY_MARKER
        winner = dict(schema_version=1, repository_id="a" * 32)
        link = os.link

        def publish_winner(source, target):
            marker.write_text(json.dumps(winner))
            marker.chmod(0o600)
            link(source, target)

        with patch.object(factory.os, "link", side_effect=publish_winner):
            record = self.admit()
        self.assertEqual(record["admission"]["repository_identity"]["repository_id"], "a" * 32)
        self.assertEqual(json.loads(marker.read_text()), winner)
        self.assertEqual(list(marker.parent.glob(".saving-*")), [])

    def test_replacement_during_revision_reads_cannot_admit_select_or_report(self):
        commit = factory.git_commit
        for action in ("admit", "inputs", "result"):
            with self.subTest(action=action):
                if action != "admit":
                    self.admit()
                    self.start()
                before = self.path.read_bytes() if self.path.exists() else None

                def replace_after_revision(repository, revision):
                    candidate = commit(repository, revision)
                    if revision == "HEAD":
                        self.repo.rename(self.root / "preserved")
                        subprocess.run(["git", "clone", "--quiet", str(self.root / "preserved"), str(self.repo)], check=True)
                    return candidate

                with patch.object(factory, "git_commit", side_effect=replace_after_revision):
                    with self.assertRaisesRegex(factory.FactoryError, "repository (marker|identity)"):
                        if action == "admit":
                            self.admit()
                        elif action == "inputs":
                            factory.set_inputs(self.path, candidate="HEAD", requirements="v2")
                        else:
                            self.report(candidate="HEAD", outcome="completed")
                self.assertEqual(self.path.read_bytes() if self.path.exists() else None, before)
                # Restore this fixed fixture for the next independent mutation.
                shutil.rmtree(self.repo)
                (self.root / "preserved").rename(self.repo)

    def test_spawn_consumer_refuses_replacement_after_checkout_check(self):
        self.admit()
        check = factory.check_checkout

        def replace_after_check(*args, **kwargs):
            check(*args, **kwargs)
            self.repo.rename(self.root / "preserved")
            subprocess.run(["git", "clone", "--quiet", str(self.root / "preserved"), str(self.repo)], check=True)

        with patch.object(factory, "check_checkout", side_effect=replace_after_check):
            self.start(command=[sys.executable, "-c", "print('UNAUTHORIZED')"])
        created = self.creation_calls()[0]
        argv = created[created.index("--") + 1:]
        result = subprocess.run(argv, cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("repository marker", result.stderr)
        self.assertEqual(len(self.creation_calls()), 1)

    def test_spawn_consumer_executes_in_the_verified_working_directory(self):
        self.admit()
        self.start(command=[sys.executable, "-c", "print('VERIFIED')"])
        created = self.creation_calls()[0]
        argv = created[created.index("--") + 1:]
        result = subprocess.run(argv, cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "VERIFIED\n", ""))
        for identity in ("null", "{", '{"repository_id":"a"}'):
            damaged = list(argv)
            damaged[damaged.index("--identity") + 1] = identity
            refused = subprocess.run(damaged, cwd=self.repo, capture_output=True, text=True, check=False)
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            self.assertIn("repository pin", refused.stderr)

    def test_ambient_git_overrides_cannot_authorize_a_different_checkout(self):
        record = self.admit()
        other = self.root / "copy"
        subprocess.run(["git", "clone", "--quiet", str(self.repo), str(other)], check=True)
        before = self.path.read_bytes()
        environment = {"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(other),
                       "GIT_INDEX_FILE": str(self.repo / ".git" / "index"),
                       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "status.showUntrackedFiles",
                       "GIT_CONFIG_VALUE_0": "no"}
        with patch.dict(os.environ, environment):
            factory.check_repository(record["admission"])
            with self.assertRaisesRegex(factory.FactoryError, "checkout differs"):
                self.start(cwd=str(other))
            result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
                "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
                "--candidate", record["inputs"]["candidate"], "--", sys.executable,
                "-c", "print('UNAUTHORIZED')"], cwd=other, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("repository marker", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_ignored_overlay_refuses_parent_and_spawn_consumer(self):
        (self.repo / ".gitignore").write_text("local_config.py\n")
        subprocess.run(["git", "-C", str(self.repo), "add", ".gitignore"], check=True)
        self.commit("Declare an ignored local configuration")
        record = self.admit()
        (self.repo / "local_config.py").write_text("VALUE = 'uncommitted'\n")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "uncommitted inputs"):
            self.start()
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable,
            "-c", "import local_config; print(local_config.VALUE)"],
            cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("uncommitted inputs", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_spawn_consumer_does_not_pass_git_overrides_to_the_command(self):
        record = self.admit()
        other = self.root / "copy"
        subprocess.run(["git", "clone", "--quiet", str(self.repo), str(other)], check=True)
        command = [sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable, "-c",
            "import subprocess; subprocess.run(['git','branch','from-wrapper'],check=True)"]
        environment = {**os.environ, "GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                       "GIT_INDEX_FILE": str(other / ".git" / "index")}
        result = subprocess.run(command, cwd=self.repo, env=environment, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        for path, expected in ((self.repo, 0), (other, 1)):
            observed = subprocess.run(["git", "-C", str(path), "show-ref", "--verify", "--quiet",
                                       "refs/heads/from-wrapper"], check=False)
            self.assertEqual(observed.returncode, expected)

    def test_spawn_consumer_preserves_environment_supplied_commit_identity(self):
        record = self.admit()
        environment = {**os.environ, "GIT_AUTHOR_NAME": "Fixture Author",
            "GIT_AUTHOR_EMAIL": "author@example.invalid", "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
            "GIT_COMMITTER_NAME": "Fixture Committer", "GIT_COMMITTER_EMAIL": "committer@example.invalid",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable, "-c",
            "import subprocess; subprocess.run(['git','-c','commit.gpgsign=false','-c','core.hooksPath=/dev/null','commit','--quiet','--allow-empty','-m','Identity fixture'],check=True)"],
            cwd=self.repo, env=environment, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        identity = subprocess.check_output(["git", "-C", str(self.repo), "log", "-1", "--format=%an|%ae|%cn|%ce"], text=True).strip()
        self.assertEqual(identity, "Fixture Author|author@example.invalid|Fixture Committer|committer@example.invalid")

    def test_spawn_consumer_preserves_git_transport_and_prompt_settings(self):
        record = self.admit()
        settings = {"GIT_SSH_COMMAND": "ssh -o BatchMode=yes", "GIT_ASKPASS": "/fixture/askpass",
                    "GIT_SSL_CAINFO": "/fixture/ca.pem", "GIT_TERMINAL_PROMPT": "1",
                    "GIT_ALLOW_PROTOCOL": "file", "GIT_NO_LAZY_FETCH": "0"}
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable, "-c",
            "import json,os,sys; expected=json.loads(sys.argv[1]); sys.exit(0 if all(os.environ.get(k)==v for k,v in expected.items()) else 2)",
            json.dumps(settings)], cwd=self.repo, env={**os.environ, **settings},
            capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_spawn_consumer_preserves_configured_credential_helpers(self):
        record = self.admit()
        helper = self.root / "credential-fixture.py"
        helper.write_text("import sys\nsys.stdin.read()\nprint('username=fixture\\npassword=fixture')\n")
        value = "!" + shlex.quote(sys.executable) + " " + shlex.quote(str(helper))
        pairs = [("credential.helper", ""), ("credential.helper", value)]
        quote = lambda text: "'" + text.replace("'", "'\\''") + "'"
        auth_file = self.root / "auth-config"
        for key, item in pairs:
            subprocess.run(["git", "config", "--file", str(auth_file), "--add", key, item], check=True)
        settings = [dict(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0=pairs[0][0], GIT_CONFIG_VALUE_0="",
                         GIT_CONFIG_KEY_1=pairs[1][0], GIT_CONFIG_VALUE_1=value),
                    dict(GIT_CONFIG_PARAMETERS=" ".join(quote(k) + "=" + quote(v) for k, v in pairs)),
                    dict(GIT_CONFIG_GLOBAL=str(auth_file))]
        command = [sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable, "-c",
            "import subprocess; p=subprocess.run(['git','-c','credential.interactive=never','credential','fill'],input='protocol=fixture\\nhost=example.invalid\\n\\n',capture_output=True,text=True,check=True); assert 'username=fixture\\n' in p.stdout and 'password=fixture\\n' in p.stdout"]
        for index, extra in enumerate(settings):
            environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
            environment.update(extra)
            result = subprocess.run(command, cwd=self.repo, env=environment, capture_output=True, text=True, check=False)
            with self.subTest(format=index):
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_spawn_consumer_refuses_source_routing_configuration(self):
        record = self.admit()
        command = [sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable, "-c", "print('UNAUTHORIZED')"]
        environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.worktree", GIT_CONFIG_VALUE_0=str(self.repo))
        result = subprocess.run(command, cwd=self.repo, env=environment, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Inherited Git configuration contains source-routing options", result.stderr)

    def test_checkout_guards_do_not_execute_configured_clean_filters(self):
        source = self.repo / "sample.audit"
        source.write_text("committed\n")
        (self.repo / ".gitattributes").write_text("*.audit filter=audit\n")
        effect = self.root / "unexpected-filter-effect"
        (self.repo / "filter.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            f"Path({str(effect)!r}).write_text('called')\n"
            "sys.stdout.write(sys.stdin.read())\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--all"], check=True)
        self.commit("Identity filter fixture")
        subprocess.run(["git", "-C", str(self.repo), "config", "filter.audit.clean",
                        shlex.quote(sys.executable) + " -B filter.py"], check=True)
        record = self.admit()
        os.utime(source, ns=(946684800000000000, 946684800000000000))
        self.start()
        result = subprocess.run([sys.executable, "-B", str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable,
            "-c", "print('verified')"], cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (0, "verified\n"), result.stderr)
        self.assertFalse(effect.exists())
        # Establish that the fixture really executes on a stat-invalidated status.
        self.assertEqual(factory.git_run(str(self.repo), "status", "--porcelain").stdout, "")
        self.assertTrue(effect.exists())

    def test_stat_hints_cannot_hide_changed_source_bytes(self):
        source = self.repo / "source.txt"
        source.write_bytes(b"committed\n")
        os.utime(source, ns=(946684800000000000, 946684800000000000))
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Tracked source")
        record = self.admit()
        for key, value in (("core.trustctime", "false"), ("core.checkStat", "minimal")):
            subprocess.run(["git", "-C", str(self.repo), "config", key, value], check=True)
        source.write_bytes(b"concealed\n")
        os.utime(source, ns=(946684800000000000, 946684800000000000))
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "source bytes or modes differ"):
            self.start()
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable,
            "-c", "print('must not launch')"], cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("source bytes or modes differ", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_filemode_config_cannot_hide_changed_executable_mode(self):
        source = self.repo / "source.txt"
        source.write_bytes(b"committed\n")
        source.chmod(0o755)
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Executable source")
        self.admit()
        subprocess.run(["git", "-C", str(self.repo), "config", "core.filemode", "false"], check=True)
        source.chmod(0o644)
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
        with self.assertRaisesRegex(factory.FactoryError, "source bytes or modes differ"):
            self.start()
        self.assertEqual(FakeRex.calls, [])

    def assert_source_refuses_at_both_launch_boundaries(self, record,
            error="uncommitted inputs|source bytes or modes differ"):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, error):
            self.start()
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable,
            "-c", "print('must not launch')"], cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertRegex(result.stderr, error)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def git_with_replacements(self, *args):
        # Observe the substituted object in this synthetic repo, even inside a Factory writer.
        env = {k: v for k, v in os.environ.items() if k != "GIT_NO_REPLACE_OBJECTS"}
        return subprocess.check_output(["git", "-C", str(self.repo), *args], env=env)

    def test_replacement_commit_cannot_substitute_selected_source(self):
        source = self.repo / "source.txt"
        source.write_text("original\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Original source")
        original = factory.git_commit(str(self.repo), "HEAD")
        record = self.admit()
        source.write_text("substitute\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Substitute source")
        substitute = factory.git_commit(str(self.repo), "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "reset", "--soft", original], check=True)
        subprocess.run(["git", "-C", str(self.repo), "replace", original, substitute], check=True)
        self.assertEqual(self.git_with_replacements("status", "--porcelain"), b"")
        self.assert_source_refuses_at_both_launch_boundaries(record)

    def test_child_git_reads_unreplaced_candidate_in_a_clean_checkout(self):
        source = self.repo / "source.txt"
        source.write_text("original\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Original source")
        original = factory.git_commit(str(self.repo), "HEAD")
        source.write_text("substitute\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Substitute source")
        substitute = factory.git_commit(str(self.repo), "HEAD")
        subprocess.run(["git", "-C", str(self.repo), "reset", "--quiet", "--hard", original], check=True)
        subprocess.run(["git", "-C", str(self.repo), "replace", original, substitute], check=True)
        self.assertEqual(self.git_with_replacements("show", "HEAD:source.txt"), b"substitute\n")
        self.admit()
        self.start(command=[sys.executable, "-c", "import subprocess; subprocess.run(['git','show','HEAD:source.txt'],check=True)"])
        call = self.creation_calls()[0]
        result = subprocess.run(call[call.index("--") + 1:], cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "original\n", ""))

    def test_spawn_consumer_cannot_substitute_another_linked_worktree(self):
        self.admit()
        other = self.root / "other-worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--quiet", "--detach", str(other), "HEAD"], check=True)
        self.assertEqual(factory.repository_identity(str(self.repo)), factory.repository_identity(str(other)))
        self.assertNotEqual(factory.git_dir(str(self.repo)), factory.git_dir(str(other)))
        self.start(command=[sys.executable, "-c", "print('UNAUTHORIZED')"])
        call = self.creation_calls()[0]
        result = subprocess.run(call[call.index("--") + 1:], cwd=other, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("Assignment worktree differs", result.stderr)

    def test_warmed_untracked_cache_cannot_hide_added_input(self):
        package = self.repo / "package"
        package.mkdir()
        (package / "source.py").write_text("VALUE = 'committed'\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "package"], check=True)
        self.commit("Package source")
        record = self.admit()
        for key, value in (("core.untrackedCache", "true"), ("core.trustctime", "false"),
                           ("core.checkStat", "minimal")):
            subprocess.run(["git", "-C", str(self.repo), "config", key, value], check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--untracked-cache"], check=True)
        fixed = 946684800000000000
        for path in (package, self.repo):
            os.utime(path, ns=(fixed, fixed))
        for _ in range(2):
            self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
        (package / "local_config.py").write_text("VALUE = 'uncommitted'\n")
        for path in (package, self.repo):
            os.utime(path, ns=(fixed, fixed))
        self.assert_source_refuses_at_both_launch_boundaries(record)

    def test_empty_untracked_directory_cannot_change_revision_bound_inputs(self):
        package = self.repo / "package"
        package.mkdir()
        (package / "source.py").write_text("VALUE = 'committed'\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "package"], check=True)
        self.commit("Package source")
        record = self.admit()
        (package / "feature.enabled").mkdir()
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
        self.assert_source_refuses_at_both_launch_boundaries(record)

    def test_source_symlinks_cannot_import_external_or_git_metadata_inputs(self):
        external = self.root / "external-config"
        external.write_text("unversioned\n")
        (self.repo / "source.py").write_text("VALUE = 'committed'\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.py"], check=True)
        self.commit("Regular source")
        self.admit()
        link = self.repo / "input"
        for index, target in enumerate((str(external), ".git/config", "source.py")):
            if link.is_symlink():
                link.unlink()
            link.symlink_to(target)
            subprocess.run(["git", "-C", str(self.repo), "add", "input"], check=True)
            self.commit("Symlink fixture " + str(index))
            record = factory.set_inputs(self.path, candidate=factory.git_commit(str(self.repo), "HEAD"),
                                        requirements="link-fixture-" + str(index))
            self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
            with self.subTest(target=target):
                self.assert_source_refuses_at_both_launch_boundaries(record, "source contains symlinks")

    def test_shared_hard_link_cannot_alias_another_checkouts_source(self):
        source = self.repo / "source.py"
        source.write_text("VALUE = 'committed'\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.py"], check=True)
        self.commit("Regular source")
        self.admit()
        outside = self.root / "another-checkouts-source.py"
        os.link(source, outside)
        self.assertEqual(subprocess.check_output(["git", "-C", str(self.repo), "status", "--porcelain"]), b"")
        self.start(command=[sys.executable, "-c", "from pathlib import Path; Path('source.py').write_text('owned change\\n')"])
        self.assertNotEqual(source.stat().st_ino, outside.stat().st_ino)
        source.unlink()
        os.link(outside, source)  # Exercise the executable consumer boundary too.
        call = self.creation_calls()[0]
        result = subprocess.run(call[call.index("--") + 1:], cwd=self.repo,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(source.read_text(), "owned change\n")
        self.assertEqual(outside.read_text(), "VALUE = 'committed'\n")
        self.assertNotEqual(source.stat().st_ino, outside.stat().st_ino)

    def test_configured_worktree_cannot_hide_changes_in_the_actual_checkout(self):
        source = self.repo / "source.txt"
        source.write_text("committed\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Tracked source")
        record = self.admit()
        other = self.root / "repo "  # A real distinct path whose trailing space must survive config reads.
        subprocess.run(["git", "clone", "--quiet", str(self.repo), str(other)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "core.worktree", str(other)], check=True)
        source.write_text("not committed\n")
        before = self.path.read_bytes()
        self.assertEqual(factory.git_run(str(self.repo), "rev-parse", "--show-toplevel").stdout.strip(), str(self.repo.resolve()))
        with self.assertRaisesRegex(factory.FactoryError, "source bytes or modes differ"):
            self.start()
        result = subprocess.run([sys.executable, str(factory.ROOT / "checkout_exec.py"),
            "--identity", json.dumps(record["admission"]["repository_identity"]),
            "--git-dir", str(factory.git_dir(str(self.repo))),
            "--candidate", record["inputs"]["candidate"], "--", sys.executable,
            "-c", "print('UNAUTHORIZED')"], cwd=self.repo, capture_output=True, text=True, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("source bytes or modes differ", result.stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

        source.write_text("committed\n")
        with self.assertRaisesRegex(factory.FactoryError, "restore core.worktree"):
            self.start()

    def test_hidden_index_flags_refuse_even_from_a_checkout_subdirectory(self):
        source = self.repo / "source.txt"
        source.write_text("committed\n")
        (self.repo / "subdir").mkdir()
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Tracked source")
        self.admit()
        before = self.path.read_bytes()
        for flag in ("assume-unchanged", "skip-worktree"):
            subprocess.run(["git", "-C", str(self.repo), "update-index", "--" + flag, "source.txt"], check=True)
            source.write_text("hidden edit\n")
            with self.assertRaisesRegex(factory.FactoryError, "clear assume-unchanged/skip-worktree"):
                self.start(cwd=str(self.repo / "subdir"))
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])
            subprocess.run(["git", "-C", str(self.repo), "update-index", "--no-" + flag, "source.txt"], check=True)

    def test_submodules_refuse_even_when_ignored_content_is_hidden(self):
        module_source = self.root / "module-source"
        subprocess.run(["git", "clone", "--quiet", str(self.repo), str(module_source)], check=True)
        (module_source / "source.txt").write_text("committed\n")
        (module_source / ".gitignore").write_text("local_config.py\n")
        subprocess.run(["git", "-C", str(module_source), "add", "source.txt", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(module_source), "-c", "user.name=Fixture",
            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "Module source"],
            check=True, env={**os.environ, "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
                            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"})
        subprocess.run(["git", "-C", str(self.repo), "-c", "protocol.file.allow=always",
                         "submodule", "add", "--quiet", str(module_source), "module"], check=True)
        self.commit("Include local fixture submodule")
        self.admit()
        subprocess.run(["git", "-C", str(self.repo), "config", "submodule.module.ignore", "all"], check=True)
        before = self.path.read_bytes()
        for overlay in ("clean", "dirty", "ignored"):
            if overlay == "dirty":
                (self.repo / "module" / "source.txt").write_text("dirty module\n")
            elif overlay == "ignored":
                (self.repo / "module" / "source.txt").write_text("committed\n")
                (self.repo / "module" / "local_config.py").write_text("VALUE = 'ignored'\n")
            with self.subTest(overlay=overlay), self.assertRaisesRegex(factory.FactoryError, "checkout without submodules"):
                self.start()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_fsmonitor_cannot_hide_an_edited_tracked_file(self):
        source = self.repo / "source.txt"
        source.write_text("committed\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.commit("Tracked source")
        self.admit()
        helper = self.root / "fsmonitor-helper"
        helper.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'fixture-token\\0')\n")
        helper.chmod(0o700)
        subprocess.run(["git", "-C", str(self.repo), "config", "core.fsmonitor", str(helper)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--fsmonitor"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "update-index", "--fsmonitor-valid", "source.txt"], check=True)
        source.write_text("hidden edit\n")
        flags = subprocess.check_output(["git", "-C", str(self.repo), "ls-files", "-f"], text=True)
        self.assertTrue(flags.startswith("h "))
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "disable core.fsmonitor"):
            self.start()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_malformed_git_process_output_explains_encoding_recovery(self):
        self.admit()
        before = self.path.read_bytes()
        error = UnicodeDecodeError("utf-8", b"?? bad-\xff\n", 7, 8, "invalid start byte")
        with patch.object(factory.subprocess, "run", side_effect=error):
            with self.assertRaisesRegex(factory.FactoryError, "Cannot decode Git output; inspect Git/checkout filename encoding"):
                self.start()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_invalid_admission_and_changed_limits_cannot_reset_task(self):
        for changes in ({"goal": " "}, {"acceptance": []}, {"acceptance": [""]}, {"corrections": -1}):
            with self.subTest(changes=changes), self.assertRaises(factory.FactoryError):
                self.admit(**changes)
        self.assertFalse(self.path.exists())
        self.admit()
        self.start(purpose="correction")
        before = self.path.read_bytes()
        self.commit("Implementation advanced the head")
        with self.assertRaisesRegex(factory.FactoryError, "different admission inputs"):
            self.admit(corrections=10)
        self.admit()
        self.assertEqual(self.path.read_bytes(), before)

    def test_explicit_limits_work_without_defaults_and_bad_defaults_explain_recovery(self):
        config_root = self.root / "config-fixture"
        (config_root / "config").mkdir(parents=True)
        config = config_root / "config/coordination.json"
        for data in (None, b'{"broken":', b'\xff', b'[]', b'{}', b'{"policies": {}}',
                     b'{"policies": {"max_investigations": true}}'):
            self.path.unlink(missing_ok=True)
            if data is None:
                config.unlink(missing_ok=True)
            else:
                config.write_bytes(data)
            with patch.object(factory, "ROOT", config_root):
                with self.subTest(data=data), self.assertRaisesRegex(factory.FactoryError,
                        "repair its policies or supply both --corrections and --investigations"):
                    self.admit(corrections=1, investigations=None)
                self.assertFalse(self.path.exists())
                record = self.admit(corrections=1, investigations=2)
                self.assertEqual(record["admission"]["limits"], dict(correction=1, investigation=2))
        self.path.unlink()
        config.write_text('{"policies": {"max_investigations": 3}}')
        with patch.object(factory, "ROOT", config_root):
            record = self.admit(corrections=1, investigations=None)
        self.assertEqual(record["admission"]["limits"], dict(correction=1, investigation=3))

    def test_default_correction_limit_is_four(self):
        # Owner decision (#66): two corrections were too few before the architect weighs in.
        record = factory.admit(self.path, task="task", goal="Verify the example", repository=str(self.repo),
                               acceptance=["docs/example.md#acceptance"])
        self.assertEqual(factory.task_view(record)["allowances"]["correction"], dict(limit=4, used=0, remaining=4))

    def test_allowance_survives_new_worker_id_and_controller_restart(self):
        self.admit()
        self.start(purpose="correction")
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "exhausted; route to architecture"):
            self.start(assignment_id="security", role="security", purpose="correction")
        view = factory.task_view(factory.load_task(self.path))
        self.assertEqual(view["allowances"]["correction"], dict(limit=1, used=1, remaining=0))
        self.assertEqual(FakeRex.calls, [])

    def test_unknown_launch_reserves_once_and_reconnect_does_not_charge_again(self):
        self.admit()
        FakeRex.fail_after_create = True
        with self.assertRaisesRegex(factory.FactoryError, "outcome uncertain"):
            self.start(purpose="correction")
        view = factory.task_view(factory.load_task(self.path))
        self.assertEqual(view["allowances"]["correction"]["remaining"], 0)
        FakeRex.fail_after_create = False
        record, assignment = self.start(purpose="correction")
        self.assertEqual(assignment["block_id"], "block-1")
        self.assertEqual(factory.task_view(record)["allowances"]["correction"]["used"], 1)
        self.assertEqual(len(FakeRex.sessions[0]["windows"]), 1)

    def test_pause_blocks_new_effects_but_allows_reconciliation(self):
        self.admit()
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start(purpose="correction")
        factory.hold_task(self.path, "Operator hold")
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "Task is paused"):
            self.start(assignment_id="security", role="security")
        self.assertEqual(FakeRex.calls, [])
        FakeRex.fail_after_create = False
        _, assignment = self.start(purpose="correction")
        self.assertEqual(assignment["block_id"], "block-1")
        factory.hold_task(self.path, None)
        with self.assertRaisesRegex(factory.FactoryError, "allowance exhausted"):
            self.start(assignment_id="correction-two", purpose="correction")
        _, independent = self.start(assignment_id="security", role="security")
        self.assertEqual(independent["block_id"], "block-2")

    def test_investigation_is_bounded_and_requires_investigator(self):
        self.admit(corrections=0)
        with self.assertRaisesRegex(factory.FactoryError, "allowance exhausted"):
            self.start(purpose="correction")
        for changes in ({"purpose": None}, {"role": "investigator"}, {"purpose": "investigation"}):
            with self.subTest(changes=changes), self.assertRaises(factory.FactoryError):
                self.start(**changes)
        self.assertEqual(FakeRex.calls, [])
        self.start(role="investigator", purpose="investigation")
        with self.assertRaisesRegex(factory.FactoryError, "exhausted; route to judge"):
            self.start(assignment_id="another-investigator", role="investigator", purpose="investigation")

    def test_legacy_record_migrates_without_relaunch_or_inferred_allowances(self):
        _, original = self.start(purpose=None)
        record = json.loads(self.path.read_text())
        for key in ("schema_version", "admission", "hold", "inputs", "control_events", "allowance_events", "provisioning"):
            del record[key]
        for assignment in record["assignments"].values():
            del assignment["result"]
            del assignment["native_collected"]
            assignment.pop("rex_instance", None)
        self.path.write_text(json.dumps(record))
        migrated = factory.load_task(self.path)
        self.assertEqual(migrated["schema_version"], 11)
        self.assertIsNone(factory.task_view(migrated)["allowances"])
        self.assertEqual(migrated["assignments"],
                         {key: {**item, "result": None, "native_collected": False} for key, item in record["assignments"].items()})
        _, reconnected = self.start(purpose=None)
        self.assertEqual(reconnected["block_id"], original["block_id"])
        self.assertEqual(len(FakeRex.sessions[0]["windows"]), 1)
        with self.assertRaisesRegex(factory.FactoryError, "unclassified attempts"):
            self.admit()

    def test_unknown_or_damaged_schema_refuses_without_rex_or_state_changes(self):
        original = self.admit()
        variants = [{**original, "schema_version": 99},
                    {**original, "admission": {"limits": {"correction": -1, "investigation": 1}}},
                    {key: value for key, value in original.items() if key != "schema_version"}]
        for variant in variants:
            self.path.write_text(json.dumps(variant))
            before = self.path.read_bytes()
            with self.subTest(variant=variant), self.assertRaises(factory.FactoryError):
                self.start()
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def report(self, **changes):
        record = json.loads(self.path.read_text())
        arguments = dict(assignment_id="qa", candidate=record["admission"]["initial_candidate"],
                         requirements=record["admission"]["initial_candidate"], outcome="approved",
                         artifacts=["evidence/qa.txt"])
        return factory.record_result(self.path, **{**arguments, **changes})

    def test_result_records_exact_inputs_and_does_not_claim_task_acceptance(self):
        initial = self.admit()["inputs"]
        _, assignment = self.start()
        self.assertEqual(assignment["request"]["inputs"], initial)
        self.assertIn(initial["candidate"], Path(assignment["brief"]).read_text())
        FakeRex.calls.clear()
        record = self.report()
        self.assertEqual(record["assignments"]["qa"]["result"],
                         dict(inputs=initial, candidate=initial["candidate"], outcome="approved",
                              artifacts=["evidence/qa.txt"]))
        self.assertTrue(factory.task_view(record)["assignments"]["qa"]["result_current"])
        self.assertNotIn("accepted", factory.task_view(record))
        self.assertEqual(FakeRex.calls, [])

    def test_candidate_or_requirements_change_invalidates_result_without_erasing_it(self):
        initial = self.admit()["inputs"]
        self.start()
        self.report()
        self.commit("Changed candidate")
        changed = factory.set_inputs(self.path, candidate="HEAD", requirements=initial["requirements"])
        self.assertNotEqual(changed["inputs"]["candidate"], initial["candidate"])
        self.assertFalse(factory.task_view(changed)["assignments"]["qa"]["result_current"])
        self.assertEqual(changed["assignments"]["qa"]["result"]["inputs"], initial)
        # Reconnecting preserves the original assignment and brief, even after inputs advance.
        _, reconnected = self.start()
        self.assertEqual(reconnected["request"]["inputs"], initial)
        requirements_changed = factory.set_inputs(self.path, candidate=initial["candidate"],
                                                   requirements="requirements-v2")
        self.assertFalse(factory.task_view(requirements_changed)["assignments"]["qa"]["result_current"])

    def test_late_result_stays_historical_and_new_assignment_binds_current_inputs(self):
        initial = self.admit()["inputs"]
        self.start()
        factory.set_inputs(self.path, candidate="HEAD", requirements="requirements-v2")
        late = self.report()
        self.assertFalse(factory.task_view(late)["assignments"]["qa"]["result_current"])
        self.assertEqual(late["assignments"]["qa"]["result"]["inputs"], initial)
        _, current = self.start(assignment_id="qa-v2")
        self.assertEqual(current["request"]["inputs"]["requirements"], "requirements-v2")
        completed = self.report(assignment_id="qa-v2", requirements="requirements-v2")
        self.assertTrue(factory.task_view(completed)["assignments"]["qa-v2"]["result_current"])

    def test_mismatched_or_empty_result_is_refused_without_changing_state(self):
        self.admit()
        self.start()
        self.commit("Different candidate")
        before = self.path.read_bytes()
        for changes in ({"candidate": "HEAD"}, {"requirements": "different"},
                        {"candidate": "not-a-commit"}, {"artifacts": []},
                        {"artifacts": [" "]}, {"outcome": "looks-fine"}):
            with self.subTest(changes=changes), self.assertRaises(factory.FactoryError):
                self.report(**changes)
            self.assertEqual(self.path.read_bytes(), before)

    def test_result_resubmission_is_idempotent_and_conflicting_report_is_refused(self):
        self.admit()
        self.start()
        first = self.report()
        self.assertEqual(self.report(), first)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "different result"):
            self.report(outcome="findings")
        self.assertEqual(self.path.read_bytes(), before)

    def test_uncertain_launch_cannot_gain_a_result_before_reconciliation(self):
        self.admit()
        FakeRex.fail_after_create = True
        with self.assertRaises(factory.FactoryError):
            self.start()
        with self.assertRaisesRegex(factory.FactoryError, "Reconcile the pending launch"):
            self.report()
        FakeRex.fail_after_create = False
        self.start()
        self.report()

    def test_version_one_upgrade_never_invents_assignment_revision_evidence(self):
        self.admit()
        self.start()
        record = json.loads(self.path.read_text())
        record["schema_version"] = 1
        record.pop("control_events", None)
        record.pop("provisioning", None)
        record.pop("allowance_events", None)
        del record["admission"]["repository_identity"]
        del record["inputs"]
        del record["assignments"]["qa"]["request"]["inputs"]
        del record["assignments"]["qa"]["result"]
        del record["assignments"]["qa"]["native_collected"]
        record["assignments"]["qa"].pop("rex_instance", None)
        self.path.write_text(json.dumps(record))
        upgraded = factory.load_task(self.path)
        self.assertEqual(upgraded["schema_version"], 11)
        self.assertIsNone(upgraded["assignments"]["qa"]["result"])
        self.assertNotIn("inputs", upgraded["assignments"]["qa"]["request"])
        with self.assertRaisesRegex(factory.FactoryError, "predates input binding"):
            self.report()

    def test_version_two_upgrade_preserves_history_without_inventing_repository_identity(self):
        self.admit()
        self.start(purpose="correction")
        self.report()
        factory.hold_task(self.path, "Operator hold")
        original = factory.load_task(self.path)
        legacy = copy.deepcopy(original)
        legacy["schema_version"] = 2
        for assignment in legacy["assignments"].values():
            del assignment["native_collected"]
            assignment.pop("rex_instance", None)
        legacy.pop("control_events", None)
        legacy.pop("provisioning", None)
        legacy.pop("allowance_events", None)
        del legacy["admission"]["repository_identity"]
        factory.save(self.path, legacy)
        with patch.object(factory, "repository_identity", side_effect=AssertionError("No historical pin can be inferred")):
            upgraded = factory.load_task(self.path)
        self.assertEqual(upgraded["schema_version"], 11)
        self.assertIsNone(upgraded["admission"]["repository_identity"])
        self.assertEqual(upgraded["assignments"], {key: {k: v for k, v in item.items() if k != "rex_instance"}
                                                   for key, item in original["assignments"].items()})
        self.assertEqual(upgraded["hold"], original["hold"])
        self.assertEqual(factory.task_view(upgraded)["allowances"]["correction"]["remaining"], 0)
        factory.hold_task(self.path, None)
        before = self.path.read_bytes()
        for action in (lambda: factory.set_inputs(self.path, candidate="HEAD", requirements="v2"),
                       lambda: self.report(),
                       lambda: self.start(assignment_id="security", role="security")):
            FakeRex.calls.clear()
            with self.assertRaisesRegex(factory.FactoryError, "operator authorize a new admission"):
                action()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_damaged_repository_identity_and_version_downgrade_refuse_without_rewriting(self):
        original = self.admit()
        missing = copy.deepcopy(original)
        del missing["admission"]["repository_identity"]
        mistyped = copy.deepcopy(original)
        mistyped["admission"]["repository_identity"]["repository_id"] = True
        downgraded = {**copy.deepcopy(original), "schema_version": 2}
        version_three = {**copy.deepcopy(original), "schema_version": 3}
        for record in (missing, mistyped, downgraded, version_three):
            factory.save(self.path, record)
            before = self.path.read_bytes()
            with self.assertRaises(factory.FactoryError):
                factory.load_task(self.path)
            self.assertEqual(self.path.read_bytes(), before)

    def test_version_three_filesystem_pin_is_preserved_only_for_inspection(self):
        self.admit()
        self.start(purpose="correction")
        self.report()
        factory.hold_task(self.path, "Keep original hold")
        legacy = factory.load_task(self.path)
        legacy["schema_version"] = 3
        for assignment in legacy["assignments"].values():
            del assignment["native_collected"]
            assignment.pop("rex_instance", None)
        legacy.pop("control_events", None)
        legacy.pop("provisioning", None)
        legacy.pop("allowance_events", None)
        pin = dict(common_dir=str(self.repo / ".git"), device=42, inode=17)
        legacy["admission"]["repository_identity"] = pin
        factory.save(self.path, legacy)
        with patch.object(factory, "repository_identity", side_effect=AssertionError("No inferred historical identity")):
            upgraded = factory.load_task(self.path)
        self.assertEqual(upgraded["schema_version"], 11)
        self.assertIsNone(upgraded["admission"]["repository_identity"])
        self.assertEqual(upgraded["admission"]["legacy_repository_identity"], pin)
        self.assertEqual(upgraded["assignments"],
                         {key: {**item, "native_collected": False} for key, item in legacy["assignments"].items()})
        self.assertEqual(upgraded["hold"], legacy["hold"])
        self.assertEqual(factory.task_view(upgraded)["allowances"]["correction"]["remaining"], 0)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "operator authorize a new admission"):
            factory.set_inputs(self.path, candidate="HEAD", requirements="v2")
        self.assertEqual(self.path.read_bytes(), before)

    def test_damaged_version_cannot_downgrade_or_erase_current_evidence(self):
        self.admit()
        self.start()
        self.report()
        factory.set_inputs(self.path, candidate="HEAD", requirements="changed-requirements")
        original = json.loads(self.path.read_text())
        for remove in ((), ("inputs",)):
            record = copy.deepcopy(original)
            record["schema_version"] = 1
            for key in remove:
                del record[key]
            self.path.write_text(json.dumps(record))
            before = self.path.read_bytes()
            result, output, errors = self.cli("show", "--task", "task")
            self.assertEqual((result, output), (1, ""))
            self.assertIn("restore its schema version", errors)
            self.assertEqual(self.path.read_bytes(), before)

    def test_damaged_request_or_result_cannot_authorize_downstream_launch(self):
        self.admit()
        self.start()
        self.report()
        original = json.loads(self.path.read_text())
        variants = []
        for field in ("role", "goal", "cwd", "command", "instructions_sha256"):
            record = copy.deepcopy(original)
            del record["assignments"]["qa"]["request"][field]
            variants.append(record)
        for refs in ([None], [""], [" "]):
            record = copy.deepcopy(original)
            record["assignments"]["qa"]["result"]["artifacts"] = refs
            variants.append(record)
        FakeRex.calls.clear()
        for record in variants:
            self.path.write_text(json.dumps(record))
            before = self.path.read_bytes()
            with self.subTest(record=record), self.assertRaises(factory.FactoryError):
                self.start(assignment_id="security", role="security", dependencies=["qa"])
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_cli_input_selection_and_result_submission(self):
        self.admit()
        result, output, errors = self.cli("inputs", "--task", "task", "--candidate", "HEAD",
                                          "--requirements", "requirements-v1")
        self.assertEqual((result, errors), (0, ""))
        candidate = json.loads(output)["inputs"]["candidate"]
        self.start()
        result, output, errors = self.cli("result", "--task", "task", "--id", "qa",
                                          "--candidate", candidate, "--requirements", "requirements-v1",
                                          "--outcome", "findings", "--artifact", "evidence/finding.md")
        self.assertEqual((result, errors), (0, ""))
        self.assertEqual(json.loads(output)["assignments"]["qa"]["result"]["outcome"], "findings")

    def test_dependency_requires_current_successful_result_before_any_external_call(self):
        self.admit()
        self.start()
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "successful result on current inputs"):
            self.start(assignment_id="security", role="security", dependencies=["qa"])
        self.assertEqual(FakeRex.calls, [])
        self.report()
        self.start(assignment_id="security", role="security", dependencies=["qa"])
        self.assertEqual(len(FakeRex.sessions[0]["windows"]), 2)
        factory.set_inputs(self.path, candidate="HEAD", requirements="requirements-v2")
        FakeRex.calls.clear()
        with self.assertRaises(factory.FactoryError):
            self.start(assignment_id="other", dependencies=["qa"])
        self.assertEqual(FakeRex.calls, [])

    def test_findings_and_unknown_dependencies_do_not_advance_work(self):
        self.admit()
        self.start()
        self.report(outcome="findings")
        FakeRex.calls.clear()
        for dependencies in (["qa"], ["missing"], ["security"]):
            with self.subTest(dependencies=dependencies), self.assertRaises(factory.FactoryError):
                self.start(assignment_id="security", role="security", dependencies=dependencies)
        self.assertEqual(FakeRex.calls, [])

    def test_completed_implementation_can_report_produced_candidate_for_downstream_review(self):
        initial = self.admit()["inputs"]
        self.start(assignment_id="backend", role="backend")
        self.commit("Produced implementation")
        completed = self.report(assignment_id="backend", candidate="HEAD", outcome="completed",
                                artifacts=["git:HEAD"])
        output = completed["assignments"]["backend"]["result"]["candidate"]
        self.assertNotEqual(output, initial["candidate"])
        self.assertFalse(factory.task_view(completed)["assignments"]["backend"]["result_current"])
        factory.set_inputs(self.path, candidate=output, requirements=initial["requirements"])
        _, reviewer = self.start(dependencies=["backend"])
        self.assertEqual(reviewer["request"]["inputs"]["candidate"], output)
        reviewed = self.report(candidate=output)
        self.assertTrue(factory.task_view(reviewed)["assignments"]["qa"]["result_current"])

    def test_cli_admit_pause_resume_and_missing_task(self):
        result, output, errors = self.cli("admit", "--task", "task", "--goal", "Inspect", "--line", "nanoclaw",
                                          "--repo", str(self.repo), "--acceptance", "criteria.md")
        self.assertEqual((result, errors), (0, ""))
        self.assertEqual(json.loads(output)["allowances"]["correction"]["limit"], 4)
        result, output, errors = self.cli("pause", "--task", "task", "--reason", "Operator hold")
        self.assertEqual((result, errors), (0, ""))
        self.assertEqual(json.loads(output)["hold"], "Operator hold")
        result, output, errors = self.cli("resume", "--task", "task")
        self.assertEqual((result, errors), (0, ""))
        self.assertIsNone(json.loads(output)["hold"])
        result, output, errors = self.cli("pause", "--task", "task", "--reason", " ")
        self.assertEqual((result, output), (1, ""))
        self.assertIn("nonempty pause reason", errors)
        result, output, errors = self.cli("show", "--task", "missing")
        self.assertEqual((result, output), (1, ""))
        self.assertIn("Unknown task 'missing'", errors)
        self.assertIn("create it with admit/start", errors)
        self.assertFalse((self.state / "missing.json").exists())
        self.assertEqual(FakeRex.calls, [])

    def test_damaged_admission_scope_cannot_launch_or_rewrite_state(self):
        original = self.admit()
        for key in ("goal", "repository", "acceptance", "initial_candidate"):
            admission = {name: value for name, value in original["admission"].items() if name != key}
            self.path.write_text(json.dumps({**original, "admission": admission}))
            before = self.path.read_bytes()
            with self.subTest(missing=key), self.assertRaisesRegex(factory.FactoryError, "Invalid task admission"):
                self.start()
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_replaced_checkout_refuses_before_reserving_an_attempt_or_contacting_rex(self):
        self.admit()
        before = self.path.read_bytes()
        self.repo.rename(self.root / "original-repository")
        subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(self.repo)], check=True)
        self.commit("Replacement checkout")
        with self.assertRaisesRegex(factory.FactoryError, "repository (pin|marker|identity)"):
            self.start(purpose="correction")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_unknown_result_assignment_explains_how_to_find_the_right_id(self):
        initial = self.admit()["inputs"]
        before = self.path.read_bytes()
        result, output, errors = self.cli("result", "--task", "task", "--id", "typo",
                                          "--candidate", initial["candidate"],
                                          "--requirements", initial["requirements"],
                                          "--outcome", "approved", "--artifact", "evidence.txt")
        self.assertEqual((result, output), (1, ""))
        self.assertIn("Unknown assignment 'typo'", errors)
        self.assertIn("show --task task", errors)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_unknown_status_or_capture_assignment_explains_recovery_without_rex(self):
        self.admit()
        before = self.path.read_bytes()
        for action in ("status", "capture"):
            result, output, errors = self.cli(action, "--task", "task", "--id", "typo")
            self.assertEqual((result, output), (1, ""))
            self.assertIn("Unknown assignment 'typo'", errors)
            self.assertIn("show --task task", errors)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_damaged_rex_pin_cannot_repin_a_launched_task(self):
        self.admit()
        self.start()
        original = json.loads(self.path.read_text())
        for connection in (None, {}, {**original["rex"], "host_id": ""},
                           {**original["rex"], "binary": "relative-rex"}):
            self.path.write_text(json.dumps({**original, "rex": connection}))
            before = self.path.read_bytes()
            FakeRex.calls.clear()
            with self.subTest(connection=connection), self.assertRaises(factory.FactoryError):
                self.start(assignment_id="other", binary=sys.executable, server="unix:///other.sock")
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_missing_assignment_history_cannot_reset_allowance(self):
        self.admit()
        self.start(purpose="correction")
        record = json.loads(self.path.read_text())
        record["assignments"] = {}
        self.path.write_text(json.dumps(record))
        before = self.path.read_bytes()
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "restore the original task record"):
            self.start(assignment_id="another-correction", purpose="correction")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_changed_live_session_identity_cannot_receive_more_work(self):
        self.admit()
        self.start()
        record = json.loads(self.path.read_text())
        FakeRex.sessions.append(dict(session_id="another-session", label="unrelated-session", windows=[]))
        record["session_id"] = "another-session"
        self.path.write_text(json.dumps(record))
        before = self.path.read_bytes()
        FakeRex.calls.clear()
        with self.assertRaisesRegex(factory.FactoryError, "session identity differs"):
            self.start(assignment_id="security", role="security")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(any(call[:2] == ("window", "new") for call in FakeRex.calls))

    def test_malformed_state_and_missing_repository_explain_recovery(self):
        self.path.write_text('{"truncated":')
        before = self.path.read_bytes()
        result, output, errors = self.cli("show", "--task", "task")
        self.assertEqual((result, output), (1, ""))
        self.assertIn("restore the original task record", errors)
        self.assertEqual(self.path.read_bytes(), before)
        result, output, errors = self.cli("admit", "--task", "new-task", "--goal", "Fixture", "--line", "nanoclaw",
            "--repo", str(self.root / "missing-checkout"), "--acceptance", "requirements.md")
        self.assertEqual((result, output), (1, ""))
        self.assertIn("--repo", errors)
        self.assertIn("existing accessible Git checkout", errors)
        self.assertFalse((self.state / "new-task.json").exists())
        self.assertEqual(FakeRex.calls, [])

    def test_other_checkout_and_uncommitted_inputs_refuse_before_rex(self):
        self.admit()
        other = self.root / "other"
        subprocess.run(["git", "clone", "--quiet", str(self.repo), str(other)], check=True)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(factory.FactoryError, "checkout differs"):
            self.start(cwd=str(other))
        with self.assertRaisesRegex(factory.FactoryError, "not a Git checkout"):
            self.start(cwd=str(self.state))
        (self.repo / "uncommitted.txt").write_text("Input outside the selected commit\n")
        with self.assertRaisesRegex(factory.FactoryError, "uncommitted inputs"):
            self.start()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(FakeRex.calls, [])

    def test_linked_worktree_must_match_the_selected_candidate(self):
        initial = self.admit()["inputs"]["candidate"]
        other = self.root / "worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--quiet", "--detach",
                        str(other), initial], check=True)
        self.addCleanup(subprocess.run, ["git", "-C", str(self.repo), "worktree", "remove", str(other)], check=True)
        self.commit("A newer selected candidate")
        factory.set_inputs(self.path, candidate="HEAD", requirements="requirements-v2")
        with self.assertRaisesRegex(factory.FactoryError, "checkout differs"):
            self.start(cwd=str(other))
        self.assertEqual(FakeRex.calls, [])
        factory.set_inputs(self.path, candidate=initial, requirements="requirements-v1")
        _, assignment = self.start(cwd=str(other))
        self.assertEqual(assignment["block_id"], "block-1")


    def test_inconsistent_admission_purpose_and_dependency_history_refuse(self):
        empty = self.admit()
        lost_scope = {**copy.deepcopy(empty), "admission": None}
        self.start(role="investigator", purpose="investigation")
        wrong_purpose = json.loads(self.path.read_text())
        wrong_purpose["assignments"]["qa"]["request"]["purpose"] = "work"
        lost_legacy_scope = copy.deepcopy(wrong_purpose)
        lost_legacy_scope.update(admission=None, inputs=None)
        del lost_legacy_scope["assignments"]["qa"]["request"]["inputs"]
        factory.save(self.path, empty)
        FakeRex.sessions.clear()
        self.start()
        self.report()
        self.start(assignment_id="security", role="security", dependencies=["qa"])
        self.report(assignment_id="security")
        cycle = json.loads(self.path.read_text())
        cycle["assignments"]["qa"]["request"]["dependencies"] = ["security"]
        for record, purpose, diagnostic in ((lost_scope, None, "Invalid task inputs"),
            (wrong_purpose, "work", "Invalid investigation purpose"),
            (lost_legacy_scope, None, "Invalid unadmitted assignment"),
            (cycle, "work", "Invalid assignment dependencies")):
            factory.save(self.path, record)
            before = self.path.read_bytes()
            FakeRex.calls.clear()
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(factory.FactoryError, diagnostic):
                self.start(assignment_id="next", role="backend", purpose=purpose)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(FakeRex.calls, [])

    def test_crossed_pane_ids_cannot_expose_another_assignments_output(self):
        self.admit()
        self.start()
        self.start(assignment_id="security", role="security")
        original = json.loads(self.path.read_text())
        for field in ("window_id", "block_id"):
            changed = copy.deepcopy(original)
            changed["assignments"]["qa"][field] = changed["assignments"]["security"][field]
            factory.save(self.path, changed)
            before = self.path.read_bytes()
            for action in ("status", "capture"):
                FakeRex.calls.clear()
                result, output, errors = self.cli(action, "--task", "task", "--id", "qa")
                self.assertEqual((result, output), (1, ""))
                self.assertIn("pane identity", errors)
                self.assertFalse(any(call[0] in ("block", "capture") for call in FakeRex.calls))
                self.assertEqual(self.path.read_bytes(), before)

    def test_brief_contains_admitted_scope_and_reconnect_keeps_frozen_instructions(self):
        self.admit()
        _, assignment = self.start()
        instructions = Path(assignment["brief"]).read_text()
        self.assertIn("Task goal: Verify the example", instructions)
        self.assertIn("Acceptance references:\n- docs/example.md#acceptance", instructions)
        self.assertIn("Inspect only", instructions)
        before = self.path.read_bytes()
        with patch.object(factory, "brief", side_effect=AssertionError("Do not rebuild existing instructions")):
            _, reconnected = self.start()
        self.assertEqual(reconnected["block_id"], assignment["block_id"])
        self.assertEqual(Path(assignment["brief"]).read_text(), instructions)
        self.assertEqual(self.path.read_bytes(), before)


class RexTransport(unittest.TestCase):
    def test_process_availability_failures_explain_recovery(self):
        rex = factory.Rex(sys.executable, "unix:///fixture")
        for error in (FileNotFoundError("fixture"), PermissionError("fixture"), subprocess.TimeoutExpired("fixture", 20)):
            with self.subTest(error=type(error).__name__), patch.object(factory.subprocess, "run", side_effect=error):
                with self.assertRaisesRegex(factory.FactoryError, "restore its availability and reconcile"):
                    rex.call("whoami", "--json")

    def test_malformed_process_bytes_report_compatibility_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "rex-fixture"
            for destination in ("stdout", "stderr"):
                binary.write_text(f"#!{sys.executable}\nimport sys\nsys.{destination}.buffer.write(bytes([255]))\n")
                binary.chmod(0o700)
                rex = factory.Rex(str(binary), "unix:///fixture")
                for raw in (False, True):
                    with self.assertRaisesRegex(factory.FactoryError, "inspect the pinned binary/server API compatibility"):
                        rex.call("whoami", "--json", raw=raw)

    def test_ambiguous_json_replies_report_compatibility_recovery(self):
        rex = factory.Rex(sys.executable, "unix:///fixture")
        for reply in ('{"host_id": "a", "host_id": "b"}', '{"exit_code": NaN}', "not json"):
            completed = subprocess.CompletedProcess([], 0, stdout=reply, stderr="")
            with self.subTest(reply=reply), patch.object(factory.subprocess, "run", return_value=completed):
                with self.assertRaisesRegex(factory.FactoryError, "inspect the pinned binary/server API compatibility"):
                    rex.call("whoami", "--json")


if __name__ == "__main__":
    unittest.main()
