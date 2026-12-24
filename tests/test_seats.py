import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import seats

SESSION = "session:01a2018c-6793-7776-8d78-c16a18e518b8"


def rex_view(windows):
    """A fake `rex` that lists `windows` ({label: how Rex shows its process}) and answers each block's readback."""
    def run(argv, **kwargs):
        if argv[1:3] == ["window", "ls"]:
            body = {"windows": [{"label": label, "layers": [{"blocks": [{"block_id": f"block:{index}"}]}]}
                                for index, label in enumerate(windows)]}
        else:
            running = list(windows.values())[int(argv[-1].split(":")[1])]
            body = ({"child": {"pid": 4242}, "last_exit": None} if running == "child"
                    else {"foreground": {"pid": 4243}, "last_exit": None} if running == "foreground"
                    else {"child": {"pid": 0}, "last_exit": {"exit_code": 0}})
        return subprocess.CompletedProcess(argv, 0, json.dumps(body), "")
    return run


WORKERS = {
    "foreman": "child",
    "codex/gpt-6.2-sol medium · writer · w-1998": "child",
    "claude/opus-5.5 high · code-review · rv-12": "foreground",
    "codex/gpt-6.2-astra high · writer · w-done": "exited",
    "zsh": "child",
}


class SeatsTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(seats, "FOREMEN", self.state / "foremen"))
        self.project = Path(self.enterContext(TemporaryDirectory()))
        self.env = {"REX_SESSION": SESSION, "CLAUDE_PROJECT_DIR": str(self.project)}
        seats.note_foreman(SESSION)

    def stop(self, windows=WORKERS, payload=None, env=None):
        with patch.object(seats.subprocess, "run", side_effect=rex_view(windows)) as rex:
            reply = seats.hook(payload or {"stop_hook_active": False}, env or self.env)
        return reply, rex

    def test_idle_seats_block_the_stop_and_name_the_busy_workers(self):
        reply, _ = self.stop()
        self.assertEqual(reply["decision"], "block")
        self.assertIn("2 of 6 busy (codex/gpt-6.2-sol medium · writer · w-1998, "
                      "claude/opus-5.5 high · code-review · rv-12); 4 idle", reply["reason"])

    def test_only_running_factory_titled_windows_fill_seats(self):
        (self.project / ".factory.json").write_text('{"seats": 2}')
        reply, _ = self.stop()
        self.assertEqual(reply, {})
        (self.project / ".factory.json").write_text('{"seats": 3}')
        reply, _ = self.stop()
        self.assertIn("2 of 3 busy", reply["reason"])

    def test_a_repeated_stop_a_worker_and_a_non_foreman_session_end_the_turn_without_reading_rex(self):
        for payload, env in (({"stop_hook_active": True}, self.env),
                             (None, {**self.env, "FACTORY_WORKER": "w-1-abcd"}),
                             (None, {**self.env, "REX_SESSION": "session:never-dispatched"}),
                             (None, {"CLAUDE_PROJECT_DIR": str(self.project)})):
            reply, rex = self.stop(payload=payload, env=env)
            self.assertEqual(reply, {})
            rex.assert_not_called()

    def test_an_unreadable_or_other_version_foreman_record_keeps_the_hook_silent(self):
        mark = seats.foreman_mark(SESSION)
        record = json.loads(mark.read_text())
        self.assertEqual({key: record[key] for key in ("schema_version", "owner", "kind", "session")},
                         {"schema_version": 1, "owner": "software-factory", "kind": "foreman", "session": SESSION})
        for text in ("", "{", json.dumps({**record, "schema_version": 2}),
                     json.dumps({**record, "session": "session:another"})):
            mark.write_text(text)
            reply, rex = self.stop()
            self.assertEqual(reply, {})
            rex.assert_not_called()
        seats.note_foreman(SESSION)
        self.assertEqual(self.stop()[0]["decision"], "block")

    def test_an_unusable_seat_setting_blocks_with_its_repair(self):
        for text in ("{", '{"seats": 0}', '{"seats": "6"}', "[6]"):
            (self.project / ".factory.json").write_text(text)
            reply, _ = self.stop()
            self.assertEqual(reply["decision"], "block")
            self.assertIn(f"Repair {self.project / '.factory.json'}", reply["reason"])

    def test_an_unreadable_rex_lets_the_turn_end_and_says_why(self):
        stderr = io.StringIO()
        with patch.object(seats.subprocess, "run", side_effect=OSError("rex is not installed")), \
                patch.object(sys, "stderr", stderr):
            reply = seats.hook({"stop_hook_active": False}, self.env)
        self.assertEqual(reply, {})
        self.assertIn("Factory seats unchecked: Rex could not be read (rex is not installed)", stderr.getvalue())

    def test_a_rex_1_pane_finds_its_session_from_its_block(self):
        def run(argv, **kwargs):
            if argv[1:3] == ["block", "inspect"]:
                self.assertEqual(argv[3], "block:pane")
                return subprocess.CompletedProcess(argv, 0, json.dumps({"session_id": SESSION}), "")
            return rex_view(WORKERS)(argv, **kwargs)
        env = {"REX_BLOCK": "block:pane", "CLAUDE_PROJECT_DIR": str(self.project)}
        with patch.object(seats.subprocess, "run", side_effect=run):
            self.assertEqual(seats.rex_session(env), SESSION)
            self.assertIn("4 idle", seats.hook({"stop_hook_active": False}, env)["reason"])
        self.assertIsNone(seats.rex_session({}))

    def test_a_block_rex_cannot_place_is_refused_not_guessed(self):
        for answer in (subprocess.CalledProcessError(3, "rex", "", "block not found"),
                       subprocess.CompletedProcess("rex", 0, json.dumps({"session_id": None}), "")):
            with self.subTest(answer=answer), patch.object(seats.subprocess, "run", side_effect=[answer]):
                with self.assertRaises(seats.Unreadable):
                    seats.rex_session({"REX_BLOCK": "block:gone"})

    def test_report_prints_busy_and_idle_seats(self):
        stdout = io.StringIO()
        with patch.object(seats.subprocess, "run", side_effect=rex_view(WORKERS)), \
                patch.dict("os.environ", {"REX_SESSION": SESSION}), patch.object(sys, "stdout", stdout), \
                patch.object(seats.os, "getcwd", return_value=str(self.project)):
            self.assertEqual(seats.main(["report"]), 0)
        self.assertEqual(json.loads(stdout.getvalue()), {
            "seats": 6, "idle": 4,
            "busy": ["codex/gpt-6.2-sol medium · writer · w-1998", "claude/opus-5.5 high · code-review · rv-12"]})


if __name__ == "__main__":
    unittest.main()
