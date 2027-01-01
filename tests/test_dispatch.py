from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import types
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import jev_fixture  # noqa: E402
from jev_fixture import PATH as CLIENT_PATH, ok  # noqa: E402

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import dispatch


WORKDIR = TemporaryDirectory()
ROOT = WORKDIR.name




def window(remaining=50, hours=40.0, name="weekly", period=168, now=None):
    reset = (now or datetime.now(timezone.utc)) + timedelta(hours=hours)
    return {"name": name, "remaining_pct": remaining, "period_hours": period, "reset_at": reset.isoformat()}


def batch(count=1):
    """Two routes on equally spare pools: the cheaper `small` wins a tie, `review` needs a higher tier."""
    return {
        "subscriptions": {
            "included-a": {"snapshot": "Codex weekly quota", "windows": [window()]},
            "included-b": {"snapshot": "Grok weekly quota", "windows": [window()]},
        },
        "routes": {
            "small": {"provider": "codex", "pool": "included-a", "model": "gpt-6-luna",
                      "thinking": "low", "access": "read", "fit": "Bounded checks",
                      "argv": ["codex", "exec", "--ephemeral", "--model",
                                                  "{model}", "-c", "model_reasoning_effort={thinking}",
                                                  "{brief}"]},
            "review": {"provider": "grok", "pool": "included-b", "model": "grok-4.7",
                       "thinking": "high", "access": "read", "fit": "Independent review on long diffs",
                       "argv": ["grok", "--model", "{model}", "--effort",
                                                    "{thinking}", "-p", "{brief}"]},
        },
        "workers": [
            {"id": f"worker-{index}", "role": "QA reader", "description": "Check the pinned change",
             "brief": "Read /local/evidence and preserve $() literally.", "cwd": ROOT, "access": "read",
             "routes": ["small", "review"]}
            for index in range(count)
        ],
    }


def scored(pick, options, probability):
    return {option: probability if option == pick else (1 - probability) / (len(options) - 1) for option in options}


def answer(model_tier="tier-1", thinking="low", probability=0.8, jev_model=dispatch.JEV_MODEL, scores=None):
    """Jev's recorded answer to both tier questions. `scores` replaces the model-tier probabilities."""
    answers = {
        dispatch.MODEL_QUESTION: {"type": "choice", "choice": model_tier, "confidence": 0.9,
                                  "probabilities": scores or scored(model_tier, dispatch.MODEL_TIERS, probability)},
        dispatch.THINKING_QUESTION: {"type": "choice", "choice": thinking, "confidence": 0.9,
                                     "probabilities": scored(thinking, dispatch.THINKING_TIERS, probability)},
    }
    return ok(json.dumps({"model": jev_model, "answers": answers}).encode())


TIERS = {dispatch.MODEL_QUESTION, dispatch.THINKING_QUESTION}


def opened(command, **kwargs):
    return subprocess.CompletedProcess(command, 0, '{"block_ids":["worker"],"window_id":"window"}')


REAL_LOAD_JEV_CLIENT = dispatch.load_jev_client
_JEV_LOADER = patch.object(dispatch, "load_jev_client", return_value=jev_fixture.CLIENT)
_CASES_DIR = TemporaryDirectory()
_CASES = patch.object(dispatch, "CASES_DIR", Path(_CASES_DIR.name) / "jev-cases")
# Never create worker scratch directories in the real host state.
_SCRATCH = patch.object(sys.modules[dispatch.scratch_dir.__module__], "SCRATCH", Path(_CASES_DIR.name) / "scratch")
# Never mark a foreman session in the real host state.
_FOREMEN = patch.object(sys.modules[dispatch.note_foreman.__module__], "FOREMEN", Path(_CASES_DIR.name) / "foremen")


def setUpModule():
    _JEV_LOADER.start()
    # Never write replay cases into the real host state.
    _CASES.start()
    _SCRATCH.start()
    _FOREMEN.start()


# Wait until the backgrounded nohup has become sleep: until then a closing terminal's SIGHUP can still end it, which
# would leave nothing behind for the watcher to find.
LEAVE_SLEEP = ("nohup sleep 120 >/dev/null 2>&1 & leftover=$!; tries=0; "
               "while :; do "
               "if name=$(ps -o comm= -p \"$leftover\"); then [ \"$name\" = sleep ] && break; "
               "elif kill -0 \"$leftover\"; then echo \"ps could not read the leftover $leftover\" >&2; exit 96; "
               "else echo 'the leftover exited before it became sleep' >&2; exit 97; fi; "
               "tries=$((tries + 1)); "
               "[ \"$tries\" -lt 100 ] || { echo 'the leftover did not become sleep within 5 s' >&2; exit 98; }; "
               "sleep 0.05; done; ")


def tearDownModule():
    _JEV_LOADER.stop()
    _CASES.stop()
    _SCRATCH.stop()
    _FOREMEN.stop()
    _CASES_DIR.cleanup()
    WORKDIR.cleanup()


class ReplayCaseTest(unittest.TestCase):
    def setUp(self):
        self.cases = Path(self.enterContext(TemporaryDirectory())) / "jev-cases"
        self.enterContext(patch.object(dispatch, "CASES_DIR", self.cases))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_each_selector_call_is_recorded_as_a_replay_case_with_what_jev_read(self, rex, opener):
        opener.return_value = answer("tier-2")

        result, = dispatch.dispatch(batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        sent = json.loads(opener.call_args.args[1])
        for question, choice in ((dispatch.MODEL_QUESTION, "tier-2"), (dispatch.THINKING_QUESTION, "low")):
            lines = (self.cases / f"{question}.jsonl").read_text().splitlines()
            self.assertEqual(len(lines), 1)
            case = json.loads(lines[0])
            self.assertEqual(case["state"], sent["state"])
            self.assertEqual(case["question"], sent["questions"][question])
            self.assertEqual((case["schema_version"], case["model"], case["question_id"]),
                             (dispatch.CASE_SCHEMA_VERSION, dispatch.JEV_MODEL, question))
            self.assertEqual(case["answer"]["choice"], choice)
            self.assertIn("/local/evidence", lines[0])
            self.assertNotIn(ROOT, lines[0])
            self.assertEqual((self.cases / f"{question}.jsonl").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cases.stat().st_mode & 0o777, 0o700)

    def test_each_file_keeps_only_its_newest_cases(self):
        with patch.object(dispatch, "CASE_LIMIT", 3):
            for number in range(5):
                dispatch.record_cases({"n": number}, {"q": {"type": "choice"}}, {"q": {"choice": "a"}})

        kept = [json.loads(line)["state"]["n"] for line in (self.cases / "q.jsonl").read_text().splitlines()]
        self.assertEqual(kept, [2, 3, 4])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_recording_failure_warns_and_still_dispatches(self, rex, opener):
        self.cases.write_text("not a directory")
        opener.return_value = answer()

        with patch.object(sys, "stderr", new_callable=StringIO) as stderr:
            result, = dispatch.dispatch(batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        self.assertIn("did not record this Jev call for replay", stderr.getvalue())


def refused(worker):
    """The refusal reason for an assignment, or "" when it is accepted."""
    return dispatch.assignment_error(worker) or ""


class DispatchTest(unittest.TestCase):
    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_jev_judges_only_the_task_and_quota_about_to_expire_wins(self, rex, opener, clock):
        now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        clock.now.return_value = now
        workers = batch()
        # Codex keeps 10% that resets in two hours; Claude-like pool b keeps 50% but is burning it faster than it lasts.
        workers["subscriptions"]["included-a"]["windows"] = [window(10, 2, now=now)]
        workers["subscriptions"]["included-b"]["windows"] = [window(50, 120, now=now)]
        opener.return_value = answer()

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual((result["status"], result["route"]), ("pane_opened", "small"))
        # 10 points over two hours less the 0.54 average burn: about 4.5 spare points per hour would expire.
        self.assertEqual(result["spare_pph"], 4.46)
        self.assertEqual(result["adequate_routes"], ["small", "review"])
        self.assertEqual(result["needs"], {"model_tier": "tier-1", "thinking": "low",
                                           "probabilities": {"model_tier": 0.8, "thinking": 0.8}})
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(request["state"], {"role": "QA reader", "role_instructions": None,
                                            "task": "Check the pinned change",
                                            "brief": "Read /local/evidence and preserve $() literally.",
                                            "access": "read", "public": False})
        self.assertEqual(set(request["questions"]), TIERS)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_stronger_route_on_a_spare_pool_beats_a_cheaper_one_on_a_short_pool(self, rex, opener, clock):
        now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        clock.now.return_value = now
        workers = batch()
        workers["subscriptions"]["included-a"]["windows"] = [window(20, 100, now=now)]
        workers["subscriptions"]["included-b"]["windows"] = [window(90, 100, now=now)]
        opener.return_value = answer()

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual(result["route"], "review")
        self.assertGreater(result["spare_pph"], 0)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_recent_burst_moves_work_off_the_pool_that_is_draining(self, rex, opener, clock):
        history = Path(self.enterContext(TemporaryDirectory())) / "state" / "quota-history-v1.sqlite3"
        start = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        opener.return_value = answer()
        routes = []
        for hours, remaining in ((0, 50), (2, 40)):
            clock.now.return_value = start + timedelta(hours=hours)
            workers = batch()
            workers["subscriptions"]["included-a"]["windows"] = [window(remaining, 40 - hours, now=clock.now())]
            workers["subscriptions"]["included-b"]["windows"] = [window(50, 40 - hours, now=clock.now())]
            result, = dispatch.dispatch(workers, "test-session", history=history)
            routes.append(result["route"])

        # Equal pools tie and the cheaper route wins; then ten points in two hours on pool a sends work to pool b.
        self.assertEqual(routes, ["small", "review"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_each_launch_in_a_batch_spends_its_pool_before_the_next_pick(self, rex, opener):
        opener.return_value = answer()
        with patch.object(dispatch, "LAUNCH_POINTS", 20):
            results = list(dispatch.dispatch(batch(2), "test-session"))
        self.assertEqual([item["route"] for item in results], ["small", "review"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_only_a_confirmed_pane_enters_the_launch_history(self, rex, opener):
        history = Path(self.enterContext(TemporaryDirectory())) / "quota-history-v1.sqlite3"
        opener.return_value = answer()
        rex.side_effect = [OSError("rex is not installed"), opened([])]
        failed, = dispatch.dispatch(batch(), "test-session", history=history)
        launched, = dispatch.dispatch(batch(), "test-session", history=history)
        self.assertEqual((failed["status"], launched["status"]), ("launch_unverified", "pane_opened"))
        with sqlite3.connect(history) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM launches").fetchone()[0], 1)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_only_a_confirmed_pane_marks_the_session_as_a_foremans(self, rex, opener):
        seats = sys.modules[dispatch.note_foreman.__module__]
        opener.return_value = answer()
        rex.side_effect = [OSError("rex is not installed"), opened([])]
        list(dispatch.dispatch(batch(), "session:failed-launch"))
        self.assertFalse(seats.foreman_mark("session:failed-launch").exists())
        list(dispatch.dispatch(batch(), "session:opened-pane"))
        self.assertTrue(seats.foreman_mark("session:opened-pane").exists())

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_jev_reads_the_brief_without_the_home_path_and_never_a_long_one(self, rex, opener):
        workers = batch(2)
        workers["workers"][0]["brief"] = f"Review {Path.home()}/Projects/app/patch.diff for a race."
        workers["workers"][1]["brief"] = "x" * (dispatch.MAX_BRIEF + 1)
        opener.return_value = answer("not_sure")
        short, long = dispatch.dispatch(workers, "test-session")
        self.assertEqual(json.loads(opener.call_args.args[1])["state"]["brief"],
                         "Review ~/Projects/app/patch.diff for a race.")
        self.assertEqual(long["reason"], "The brief is longer than the 8000 characters Jev reads. Choose the route by hand.")
        opener.assert_called_once()
        rex.assert_not_called()

    def test_an_overlong_description_is_refused_before_jev(self):
        workers = batch()
        workers["workers"][0]["description"] = "x" * (dispatch.MAX_DESCRIPTION + 1)
        result, = dispatch.dispatch(workers, "test-session")
        self.assertEqual(result["status"], "invalid_input")
        self.assertIn("within 2000 characters", result["reason"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_unusable_history_warns_and_still_launches(self, rex, opener):
        history = Path(self.enterContext(TemporaryDirectory())) / "quota-history-v1.sqlite3"
        history.mkdir()
        opener.return_value = answer()

        with patch.object(sys, "stderr", new_callable=StringIO) as stderr:
            result, = dispatch.dispatch(batch(), "test-session", history=history)

        self.assertEqual(result["status"], "pane_opened")
        self.assertIn("Quota history unavailable", stderr.getvalue())
        self.assertIn("Quota history did not record this launch", stderr.getvalue())

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch.subprocess, "run")
    def test_process_readback_distinguishes_live_terminal_and_unverified(self, rex):
        for view, expected in (
            ({"foreground": {"pid": 31}, "last_exit": None}, {"state": "running", "pid": 31}),
            ({"last_exit": {"exit_code": 0}}, {"state": "terminal", "exit_code": 0}),
            ({}, {"state": "unverified"}),
        ):
            with self.subTest(view=view):
                rex.return_value = subprocess.CompletedProcess(["rex"], 0, json.dumps(view))
                self.assertEqual(dispatch.observe_worker("session", "block"), expected)
                self.assertNotIn("TYPESAFE_API_KEY", rex.call_args.kwargs["env"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "discover")
    def test_launcher_supplies_the_ballot_and_never_passes_jev_key_to_probes(self, discover):
        fixture = batch()
        worker = {k: v for k, v in fixture["workers"][0].items() if k != "routes"}
        discover.return_value = fixture["subscriptions"], fixture["routes"], {"grok": "not a Grok subscription login"}

        prepared = dispatch.host_batch({"workers": [worker]}, "test-session")

        self.assertEqual(prepared["workers"][0]["routes"], ["small", "review"])
        self.assertEqual(prepared["unavailable"], {"grok": "not a Grok subscription login"})
        self.assertEqual(discover.call_args.args[:2], ("test-session", {"read"}))
        self.assertNotIn("TYPESAFE_API_KEY", discover.call_args.args[2])
        discover.assert_called_once()

    @patch.object(dispatch, "discover")
    def test_caller_cannot_replace_native_discovery_with_a_handwritten_ballot(self, discover):
        with self.assertRaisesRegex(ValueError, "Factory discovers"):
            dispatch.host_batch(batch(), "test-session")
        with self.assertRaisesRegex(ValueError, "not a provider or route list"):
            dispatch.host_batch({"workers": batch()["workers"]}, "test-session")
        discover.assert_not_called()

    @staticmethod
    def public_batch():
        fixture = batch()
        small = fixture["routes"]["small"]
        fixture["routes"].update({
            "astra-low": {**small, "model": "gpt-6.3-astra", "thinking": "low"},
            "astra-medium": {**small, "model": "gpt-6.3-astra", "thinking": "medium"},
            "fable-high": {**small, "provider": "claude", "model": "fable", "thinking": "high",
                           "argv": ["claude", "--model", "{model}", "--effort", "{thinking}", "-p", "{brief}"]},
        })
        fixture["workers"][0].update(public=True, routes=list(fixture["routes"]))
        return fixture

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_public_work_offers_only_the_strongest_models_at_medium_effort_or_higher(self, rex, opener):
        opener.return_value = answer()

        result, = dispatch.dispatch(self.public_batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        self.assertEqual(result["adequate_routes"], ["astra-medium", "fable-high"])
        # Both share one pool, so the cheaper thinking level wins.
        self.assertEqual((result["model"], result["thinking"]), ("gpt-6.3-astra", "medium"))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_public_work_without_a_strongest_route_is_not_sure_and_never_asks_jev(self, rex, opener):
        fixture = self.public_batch()
        fixture["workers"][0]["routes"] = ["small", "review", "astra-low"]

        result, = dispatch.dispatch(fixture, "test-session")

        self.assertEqual(result["status"], "not_sure")
        self.assertIn("medium effort or higher for this public assignment", result["reason"])
        opener.assert_not_called()
        rex.assert_not_called()

    def test_public_flag_must_be_a_boolean(self):
        fixture = batch()
        fixture["workers"][0]["public"] = "yes"
        with self.assertRaisesRegex(ValueError, "Mark public work"):
            dispatch.prepare(fixture)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_repeated_dispatch_launches_each_worker_without_sending_local_details(self, rex, opener):
        requests = []

        def respond(url, body, headers, timeout):
            requests.append(json.loads(body))
            return answer() if len(requests) == 1 else answer("tier-2")

        opener.side_effect = respond
        results = list(dispatch.dispatch(batch(10), "test-session"))

        self.assertEqual([item["route"] for item in results], ["small", *(["review"] * 9)])
        self.assertEqual({item["status"] for item in results}, {"pane_opened"})
        self.assertEqual(rex.call_count, 10)
        self.assertEqual(requests[0]["state"]["role"], "QA reader")
        self.assertEqual(requests[0]["state"]["task"], "Check the pinned change")
        self.assertEqual(set(requests[0]["questions"]), TIERS)
        self.assertEqual(set(requests[0]["questions"][dispatch.MODEL_QUESTION]["criteria"]), set(dispatch.MODEL_TIERS))
        for request_data in requests:
            serialized = json.dumps(request_data)
            self.assertNotIn(ROOT, serialized)
            self.assertNotIn("argv", serialized)
            self.assertNotIn("fixture-only", serialized)
            self.assertEqual(set(request_data["state"]),
                             {"role", "role_instructions", "task", "brief", "access", "public"})
        first = rex.call_args_list[0]
        self.assertEqual(first.args[0][:8], ["rex", "window", "new", "-s", "test-session", "-c", ROOT, "--shell=none"])
        self.assertEqual(first.args[0][8:16], [
            "--focus=false", "--json", "codex/gpt-6-luna low · QA reader · worker-0", "--",
            "/bin/sh", "-c", dispatch.RECORD, "factory-worker",
        ])
        self.assertEqual(first.args[0][16:18], [results[0]["log"], results[0]["exit_file"]])
        # These fixture routes pass {brief} as an argument, so stdin is left alone.
        self.assertEqual(first.args[0][18], "")
        brief_file = Path(results[0]["log"]).with_suffix(".brief")
        self.assertTrue(brief_file.read_text().startswith("Role: QA reader"))
        self.assertEqual(Path(results[0]["log"]).parent, Path(ROOT, ".factory-input"))
        self.assertEqual(first.args[0][-6:], [
            "--ephemeral", "--model", "gpt-6-luna", "-c", "model_reasoning_effort=low",
            "Role: QA reader\n\nRead /local/evidence and preserve $() literally.\n\n"
            "This checkout declares no repository rules.\n\n"
            "Use only the native file-reading tools. Do not use Bash, shell, or Git. "
            "If a required tool is denied, report the blocker and any changes already made.",
        ])
        self.assertNotIn("TYPESAFE_API_KEY", first.kwargs["env"])
        self.assertEqual(rex.call_args_list[1].args[0][-7:-1],
                         ["grok", "--model", "grok-4.7", "--effort", "high", "-p"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_role_loads_its_own_instructions_into_the_exact_native_prompt(self, rex, opener):
        data = batch()
        data["workers"][0].update(
            role="code-review",
            description="Review the pinned patch for a one-line input-contract regression.",
            brief="Candidate abc123, read /local/exact.patch. Keep $(literal) as data.",
        )
        opener.return_value = answer()

        result, = dispatch.dispatch(data, "test-session")

        self.assertEqual(result["role"], "code-review")
        command = rex.call_args.args[0]
        self.assertIn("codex/gpt-6-luna low · code-review · worker-0", command)
        self.assertEqual(command.count("--ephemeral"), 1)
        prompt = command[-1]
        self.assertIn("If the exact diff is missing, report that gap", prompt)
        self.assertIn("Do not implement fixes.", prompt)
        self.assertIn("Candidate abc123, read /local/exact.patch. Keep $(literal) as data.", prompt)
        self.assertIn("Do not use Bash, shell, or Git.", prompt)
        self.assertNotIn(dispatch.ROLE_BRIEFS["backend"], prompt)
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(request["state"]["role"], "code-review")
        self.assertEqual(request["state"]["role_instructions"], dispatch.ROLE_BRIEFS["code-review"])
        self.assertEqual(request["state"]["task"], data["workers"][0]["description"])
        self.assertIn("/local/exact.patch", request["state"]["brief"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_worker_whose_rules_cannot_be_installed_is_refused_before_jev(self, rex, opener):
        with patch.object(dispatch, "ensure_rules",
                          side_effect=dispatch.RulesUnavailable("acr install exited 1")) as installer:
            data = batch(2)
            data["workers"][1]["cwd"] = data["workers"][0]["cwd"] + "/."
            results = list(dispatch.dispatch(data, "test-session"))
        self.assertEqual([(r["status"], r["reason"]) for r in results], [("invalid_input", "acr install exited 1")] * 2)
        installer.assert_called_once()
        opener.assert_not_called()
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_judge_gets_the_top_tier_and_thinking_without_asking_jev(self, rex, opener):
        data = batch()
        data["workers"][0]["role"] = "judge"
        data["routes"]["top"] = {**data["routes"]["small"], "model": "gpt-6.3-astra", "thinking": "xhigh"}
        data["routes"]["strong"] = {**data["routes"]["small"], "model": "gpt-6.2-astra", "thinking": "xhigh"}
        data["workers"][0]["routes"] += ["top", "strong"]

        result, = dispatch.dispatch(data, "test-session")

        opener.assert_not_called()
        self.assertEqual((result["status"], result["route"]), ("pane_opened", "top"))
        self.assertEqual((result["needs"]["model_tier"], result["needs"]["thinking"]), ("tier-5", "xhigh"))
        self.assertIn("Do not investigate", rex.call_args.args[0][-1])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_judges_quota_counts_its_own_launch(self, rex, opener):
        data = batch()
        data["workers"][0]["role"] = "judge"
        data["routes"]["top"] = {**data["routes"]["small"], "model": "gpt-6.3-astra", "thinking": "xhigh"}
        data["workers"][0]["routes"] += ["top"]
        for cost, line in ((0, dispatch.QUOTA_SPARE), (10_000, dispatch.QUOTA_SHORT)):
            with self.subTest(cost=cost), patch.object(dispatch, "LAUNCH_POINTS", cost):
                dispatch.dispatch(data, "test-session").__next__()
                self.assertIn(line, rex.call_args.args[0][-1])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_judge_is_routed_past_jevs_brief_limit(self, rex, opener):
        data = batch()
        data["workers"][0].update(role="judge", brief="evidence " * dispatch.MAX_BRIEF)
        data["routes"]["top"] = {**data["routes"]["small"], "model": "gpt-6.3-astra", "thinking": "xhigh"}
        data["workers"][0]["routes"] += ["top"]
        result, = dispatch.dispatch(data, "test-session")
        opener.assert_not_called()
        self.assertEqual((result["status"], result["route"]), ("pane_opened", "top"))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_unnamed_role_asks_only_for_a_route_and_adds_no_role_brief(self, rex, opener):
        fixture = batch()
        del fixture["workers"][0]["role"]
        opener.return_value = answer("tier-2")

        result, = dispatch.dispatch(fixture, "test-session")

        self.assertEqual((result["status"], result["role"], result["route"]), ("pane_opened", None, "review"))
        self.assertEqual(set(json.loads(opener.call_args.args[1])["questions"]), TIERS)
        command = rex.call_args.args[0]
        self.assertIn("grok/grok-4.7 high · worker · worker-0", command)
        self.assertTrue(command[-1].startswith("Read /local/evidence"))
        for instructions in dispatch.ROLE_BRIEFS.values():
            self.assertNotIn(instructions, command[-1])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_linked_input_folder_refuses_one_worker_and_the_batch_continues(self, rex, opener):
        linked = Path(self.enterContext(TemporaryDirectory()))
        outside = Path(self.enterContext(TemporaryDirectory()))
        (linked / ".factory-input").symlink_to(outside)
        workers = batch(2)
        workers["workers"][0]["cwd"] = str(linked)
        opener.return_value = answer()
        refused, launched = dispatch.dispatch(workers, "test-session")
        self.assertEqual((refused["status"], launched["status"]), ("invalid_input", "pane_opened"))
        self.assertIn("is a link", refused["reason"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_each_attempt_gets_its_own_log_in_a_folder_git_ignores(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        log, exit_file, brief, survivors = dispatch.worker_record(root, "fix-1")
        self.assertEqual((log.name, exit_file.name, brief.name, survivors.name),
                         ("fix-1-1.log", "fix-1-1.exit", "fix-1-1.brief", "fix-1-1.survivors"))
        self.assertEqual((root / ".factory-input" / ".gitignore").read_text(), "*\n")
        self.assertTrue(log.exists())
        self.assertEqual(dispatch.worker_record(root, "fix-1")[0].name, "fix-1-2.log")
        (root / ".factory-input" / "fix-1-3.exit").write_text("0\n")
        self.assertEqual(dispatch.worker_record(root, "fix-1")[0].name, "fix-1-4.log")

    def test_saved_exit_status_answers_without_asking_rex(self):
        exit_file = Path(self.enterContext(TemporaryDirectory())) / "worker.exit"
        exit_file.write_text("3\n")
        with patch.object(dispatch.subprocess, "run") as rex:
            self.assertEqual(dispatch.observe_worker("session", "block", exit_file),
                             {"state": "terminal", "exit_code": 3})
        rex.assert_not_called()

    def test_the_watchers_diagnostics_reach_the_worker_log(self):
        # Runs the launcher's exact watcher-start fragment with plain sh, so it runs on every CI platform.
        root = Path(self.enterContext(TemporaryDirectory()))
        log = root / "w.log"
        log.write_text("worker-output\n")
        watcher = root / "watcher.py"
        watcher.write_text("import sys\nprint('Factory cleanup failed: watcher-diagnostic', file=sys.stderr)\n")
        done = subprocess.run(["/bin/sh", "-c", 'log=$1; python=$2; reaper=$3; marker=m; survivors=s; group=g; '
                               'exit_file=e; scratch=x; ' + dispatch.START_WATCHER + 'wait',
                               "watch", str(log), sys.executable, str(watcher)],
                              stdin=subprocess.DEVNULL, capture_output=True, check=False)
        self.assertEqual(done.returncode, 0)
        self.assertEqual(log.read_text(), "worker-output\nFactory cleanup failed: watcher-diagnostic\n")
        self.assertIn(dispatch.START_WATCHER, dispatch.RECORD)

    @unittest.skipUnless(sys.platform == "darwin", "the recorder uses macOS script(1)")
    def test_launcher_publishes_its_own_status_when_no_watcher_starts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        exit_file = root / "w.exit"
        done = subprocess.run(["/bin/sh", "-c", dispatch.RECORD, "factory-worker", str(root / "w.log"), str(exit_file),
                               "", "w-3-abcd", str(root / "w.survivors"), sys.executable, str(root / "missing.py"),
                               str(root),
                               "/bin/sh", "-c", "exit 5"], stdin=subprocess.DEVNULL, capture_output=True, check=False)
        self.assertEqual(done.returncode, 5)
        self.assertEqual(exit_file.read_text(), "5\n")
        self.assertEqual(json.loads((root / "w.survivors").read_text()), {"cleanup": "unavailable", "processes": []})

    @patch.object(dispatch.subprocess, "run")
    def test_pending_exit_file_outranks_the_rex_exit_status(self, rex):
        rex.return_value = subprocess.CompletedProcess(["rex"], 0, json.dumps({"last_exit": {"exit_code": 0}}))
        pending = Path(self.enterContext(TemporaryDirectory())) / "w.exit"
        self.assertEqual(dispatch.observe_worker("session", "block", pending), {"state": "unverified"})
        self.assertEqual(dispatch.observe_worker("session", "block"), {"state": "terminal", "exit_code": 0})

    def install_client(self, root):
        """Place a copy of the real client where an ACR jev skill would render it under root."""
        target = root / ".claude/skills" / dispatch.JEV_SKILL / "jev-client.py"
        target.parent.mkdir(parents=True)
        target.write_bytes(CLIENT_PATH.read_bytes())
        return target

    def test_launcher_pinned_client_is_the_only_one_loaded(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pinned = self.install_client(root)
        client = REAL_LOAD_JEV_CLIENT(str(pinned))
        self.assertTrue(callable(client.ask))
        link = root / "linked-client.py"
        link.symlink_to(pinned)
        for bad, reason in ((str(link), "not installed"), (str(root / "missing.py"), "not installed"),
                            ("relative/jev-client.py", "absolute path"), ("", "absolute path")):
            with self.subTest(path=bad), self.assertRaisesRegex(dispatch.SelectorUnavailable, reason):
                REAL_LOAD_JEV_CLIENT(bad)

    def test_a_client_that_cannot_reach_the_gateway_takes_the_unavailable_route(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pinned = self.install_client(root)
        pinned.write_text(pinned.read_text().replace('ENDPOINT_ENV = "JEV_ENDPOINT"', ""))
        with self.assertRaisesRegex(dispatch.SelectorUnavailable, "0.10.145 or later"):
            REAL_LOAD_JEV_CLIENT(str(pinned))

    def test_an_endpoint_naming_typesafe_itself_is_refused(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pinned = self.install_client(root)
        for endpoint in (jev_fixture.JEV.ENDPOINT, jev_fixture.JEV.ENDPOINT.replace(".ai/", ".ai./")):
            with self.subTest(endpoint=endpoint), \
                    patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": endpoint}), \
                    self.assertRaisesRegex(dispatch.SelectorUnavailable, "names TypeSafe itself"):
                REAL_LOAD_JEV_CLIENT(str(pinned))

    def test_unreadable_pinned_client_takes_the_unavailable_route(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pinned = self.install_client(root)
        pinned.chmod(0)
        self.addCleanup(pinned.chmod, 0o600)
        with self.assertRaisesRegex(dispatch.SelectorUnavailable, "could not load"):
            REAL_LOAD_JEV_CLIENT(str(pinned))

    def test_a_client_that_refuses_the_request_takes_the_unavailable_route(self):
        older = types.SimpleNamespace(JevUnavailable=type("JevUnavailable", (Exception,), {}),
                                      ask=lambda *_, **__: (_ for _ in ()).throw(ValueError("object criteria")))
        with self.assertRaisesRegex(dispatch.SelectorUnavailable, "0.10.87 or later"):
            dispatch.choose(older, {}, {"q": {"type": "choice", "instructions": "x", "criteria": {"a": {}}}})

    def test_unpinned_lookup_searches_home_and_never_the_working_directory(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        checkout = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.install_client(checkout)
        with patch.object(dispatch.Path, "home", return_value=home), patch.object(dispatch.os, "getcwd",
                                                                                return_value=str(checkout)):
            with self.assertRaisesRegex(dispatch.SelectorUnavailable, "not installed"):
                REAL_LOAD_JEV_CLIENT()
            self.install_client(home)
            self.assertTrue(callable(REAL_LOAD_JEV_CLIENT().ask))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_missing_client_takes_the_unavailable_route_without_a_request(self, rex, network):
        with patch.object(dispatch, "load_jev_client",
                          side_effect=dispatch.SelectorUnavailable("The standard Jev client is not installed")):
            results = list(dispatch.dispatch(batch(2), "test-session"))
        self.assertEqual([item["status"] for item in results], ["not_sure", "not_sure"])
        self.assertIn("not installed", results[0]["reason"])
        network.assert_not_called()
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    def test_request_goes_to_the_gateway_without_the_key_through_the_standard_client(self, network):
        network.return_value = answer()
        _, _, _, workers = dispatch.prepare(batch())
        dispatch.ask_tiers(jev_fixture.CLIENT, workers[0])
        url, body, headers, timeout = network.call_args.args
        self.assertEqual(url, "http://127.0.0.1:21057/v1/systemone")
        self.assertEqual(json.loads(body)["model"], dispatch.JEV_MODEL)
        self.assertNotIn("Authorization", headers)
        self.assertEqual(timeout, dispatch.JEV_TIMEOUT_SECONDS)

    def published(self, exit_file, after=None):
        """Wait for the detached watcher to reap and publish the exit status."""
        deadline = time.monotonic() + 30
        while not exit_file.exists() or (after is not None and exit_file.read_text() == after):
            self.assertLess(time.monotonic(), deadline, "the watcher never published the exit status")
            time.sleep(0.1)
        status = exit_file.read_text()
        exit_file.unlink()
        return status

    @unittest.skipUnless(sys.platform == "darwin", "the recorder uses macOS script(1)")
    def test_recorder_keeps_output_and_exit_status_after_the_command_ends(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        log, exit_file, brief, survivors = root / "w.log", root / "w.exit", root / "w.brief", root / "w.survivors"
        brief.write_text("worker-result\n")
        tail = [str(survivors), sys.executable, str(dispatch.REAPER), str(root)]
        done = subprocess.run(["/bin/sh", "-c", dispatch.RECORD, "factory-worker", str(log), str(exit_file),
                               str(brief), "w-1-abcd", *tail,
                               "/bin/sh", "-c", LEAVE_SLEEP + "cat; exit 3"], stdin=subprocess.DEVNULL,
                              capture_output=True, check=False)
        self.assertEqual(done.returncode, 3)
        self.assertEqual(self.published(exit_file), "3\n")
        self.assertIn("worker-result", log.read_text())
        # The backgrounded sleep outlived its worker, so the wrapper stopped it and named it.
        leftover = json.loads(survivors.read_text())["processes"]
        self.assertEqual(len(leftover), 1)
        self.assertEqual((leftover[0]["stopped_by"], leftover[0]["command"]), ("TERM", "sleep 120"))
        argv_route = subprocess.run(["/bin/sh", "-c", dispatch.RECORD, "factory-worker", str(log), str(exit_file), "",
                                     "w-2-abcd", *tail, "/bin/sh", "-c",
                                     'echo "from-argv $TMPDIR $FACTORY_SCRATCH"; exit 4'],
                                    stdin=subprocess.DEVNULL, capture_output=True, check=False)
        self.assertEqual(argv_route.returncode, 4)
        self.assertEqual(self.published(exit_file), "4\n")
        # The worker's temporary files land in its scratch directory.
        self.assertIn(f"from-argv {root} {root}", log.read_text())

    def test_each_role_receives_its_own_instructions_without_other_roles(self):
        self.assertEqual(len(set(dispatch.ROLE_BRIEFS.values())), len(dispatch.ROLE_BRIEFS))
        for role, instructions in dispatch.ROLE_BRIEFS.items():
            with self.subTest(role=role):
                prompt = dispatch.worker_brief({
                    "role": role, "description": "One specific result.", "access": "read-shell",
                    "problem": {"quote": "q", "source": "s"}, "ledger": [], "flow": "f", "sample": "x",
                }, ["agents.yaml", "tessl.json"])
                design = dispatch.design_sections({"role": role, "access": "read-shell", "flow": "f", "sample": "x",
                                                   "problem": {"quote": "q", "source": "s"}, "ledger": []})
                self.assertEqual(prompt, f"Role: {role}\n\n{instructions}\n\n"
                                         + "".join(section + "\n\n" for section in design) + "One specific result.\n\n"
                                         "Follow the repository rules installed in this checkout from agents.yaml "
                                         "and tessl.json.\n\nYou may run shell commands and checks. Do not edit tracked "
                                         "files, commit, push, or change GitHub state. Report findings only.\n\n"
                                         f"{dispatch.ONE_SUITE}\n\n{dispatch.SCRATCH_ONLY}\n\n{dispatch.STOP_BY_PID}")

    def test_planners_and_writers_need_the_owners_problem_and_every_paid_call_and_stored_record(self):
        problem = {"quote": "X discovery spends the whole cap.", "source": "nanoclaw-admin#1518"}
        ledger = [{"item": "X API post read", "kind": "paid_call", "purpose": "fetch a post Grok did not return"}]
        base = {"id": "w-1", "description": "Cut X reads.", "cwd": ROOT}
        for worker in ({**base, "access": "write"}, {**base, "access": "write-shell"},
                       {**base, "access": "read", "role": "architecture"}):
            with self.subTest(access=worker["access"], role=worker.get("role")):
                self.assertIn("Quote the owner's problem", refused(worker))
                self.assertIn("List each paid or metered call",
                              refused({**worker, "problem": problem}))
                for entry in ({**ledger[0], "purpose": " "}, {**ledger[0], "kind": "cache"},
                              {"item": "X API post read", "kind": "paid_call"}):
                    self.assertIn("List each paid or metered call",
                                  refused({**worker, "problem": problem, "ledger": [entry]}))
                self.assertIsNone(dispatch.assignment_error({**worker, "problem": problem, "ledger": ledger}))
                self.assertIsNone(dispatch.assignment_error({**worker, "problem": problem, "ledger": []}))
        self.assertIsNone(dispatch.assignment_error({**base, "access": "read-shell", "role": "qa"}))
        brief = dispatch.worker_brief({**base, "access": "write", "problem": problem, "ledger": ledger,
                                       "brief": "Pace X by billed post reads."}, [])
        self.assertIn("The owner's problem, from nanoclaw-admin#1518:\n> X discovery spends the whole cap.\n"
                      "Solve this problem.", brief)
        self.assertIn("- X API post read (paid call): fetch a post Grok did not return", brief)
        self.assertLess(brief.index("The owner's problem"), brief.index("Pace X by billed post reads."))
        self.assertIn("- none", dispatch.worker_brief({**base, "access": "write", "problem": problem, "ledger": []}, []))

    def test_design_reviewers_need_the_outcome_they_judge_not_only_the_diff(self):
        base = {"id": "rv-1", "description": "Review the PR.", "cwd": ROOT, "access": "read-shell"}
        for role in ("simplicity", "cost"):
            with self.subTest(role=role):
                self.assertIn("end-to-end data flow", refused({**base, "role": role}))
                flow = "Grok search -> X API read per post -> judge -> card"
                self.assertIsNone(dispatch.assignment_error({**base, "role": role, "flow": flow}))
                self.assertIn(f"End-to-end data flow of the affected feature:\n{flow}",
                              dispatch.worker_brief({**base, "role": role, "flow": flow}, []))
        self.assertIn("rendered, realistic sample", refused({**base, "role": "ux"}))
        sample = "Missed tap at Front Door, 14:02. Open the camera clip?"
        self.assertIn(f"Rendered sample of what the owner sees:\n{sample}",
                      dispatch.worker_brief({**base, "role": "ux", "sample": sample}, []))
        self.assertIsNone(dispatch.assignment_error({**base, "role": "code-review"}))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_writer_without_the_owners_problem_never_reaches_jev_or_a_pane(self, rex, opener):
        workers = batch(2)
        workers["routes"]["small"]["access"] = "write"
        workers["workers"][0]["access"] = "write"
        opener.side_effect = [answer()]
        results = list(dispatch.dispatch(workers, "test-session"))
        self.assertEqual([item["status"] for item in results], ["invalid_input", "pane_opened"])
        self.assertIn("Quote the owner's problem", results[0]["reason"])
        self.assertEqual(opener.call_count, 1)

    def test_a_judge_on_short_quota_may_not_order_another_redesign(self):
        judge = {"role": "judge", "description": "Rule on the blocked redesign.", "access": "read"}
        self.assertIn(dispatch.QUOTA_SHORT, dispatch.worker_brief(judge, [], -0.5))
        self.assertIn(dispatch.QUOTA_SHORT, dispatch.worker_brief(judge, [], 0.0))
        self.assertIn(dispatch.QUOTA_SPARE, dispatch.worker_brief(judge, [], 0.01))
        self.assertNotIn("Subscription quota", dispatch.worker_brief({**judge, "role": "qa"}, [], -0.5))

    def test_shell_reviewer_may_run_checks_but_not_change_state(self):
        prompt = dispatch.worker_brief({"role": "code-review", "description": "Review the diff.", "access": "read-shell"},
                                       [])
        self.assertTrue(prompt.endswith(
            "Review the diff.\n\nThis checkout declares no repository rules.\n\nYou may run shell commands and checks. Do not edit tracked files, commit, push, "
            f"or change GitHub state. Report findings only.\n\n{dispatch.ONE_SUITE}\n\n{dispatch.SCRATCH_ONLY}\n\n"
            f"{dispatch.STOP_BY_PID}"))
        self.assertIn("Never start a second full suite", dispatch.ONE_SUITE)
        self.assertIn("Never use pkill, killall", dispatch.STOP_BY_PID)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_copied_id_does_not_reach_jev_or_block_the_other_worker(self, rex, opener):
        input_batch = batch(2)
        input_batch["workers"][0]["description"] = " WORKER-0 "
        opener.return_value = answer("tier-2")

        rejected, launched = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual((rejected["id"], rejected["status"]), ("worker-0", "invalid_input"))
        self.assertEqual((launched["id"], launched["status"]), ("worker-1", "pane_opened"))
        opener.assert_called_once()
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_elapsed_reset_removes_only_the_affected_route(self, rex, opener, clock):
        now = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
        clock.now.return_value = now
        input_batch = batch(2)
        input_batch["workers"][0]["routes"] = ["small"]
        input_batch["subscriptions"]["included-a"]["windows"] = [window(hours=0, now=now)]
        input_batch["subscriptions"]["included-b"]["windows"] = [window(hours=18, now=now)]
        opener.return_value = answer("not_sure")

        expired, undecided = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual(expired["eligible_routes"], [])
        self.assertIn("Refresh", expired["reason"])
        self.assertEqual(undecided["eligible_routes"], ["review"])
        self.assertEqual(undecided["reason"], "Jev answered not_sure on the model tier")
        opener.assert_called_once()
        rex.assert_not_called()

    def test_reject_quota_reset_without_offset(self):
        input_batch = batch()
        input_batch["subscriptions"]["included-a"]["windows"][0]["reset_at"] = "2026-12-05T16:00:00"
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            list(dispatch.dispatch(input_batch, "test-session"))

    def test_reject_a_subscription_without_measured_windows(self):
        input_batch = batch()
        input_batch["subscriptions"]["included-a"] = {"snapshot": "Verified headroom"}
        with self.assertRaisesRegex(ValueError, "measured quota windows"):
            list(dispatch.dispatch(input_batch, "test-session"))
        input_batch["subscriptions"]["included-a"] = {"snapshot": "No period", "windows": [window()]}
        del input_batch["subscriptions"]["included-a"]["windows"][0]["period_hours"]
        with self.assertRaises(KeyError):
            list(dispatch.dispatch(input_batch, "test-session"))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_reset_crossed_during_jev_call_picks_among_the_remaining_routes(self, rex, opener, clock):
        before, after = (datetime(2026, 12, 5, 21, 59, 59, tzinfo=timezone.utc),
                         datetime(2026, 12, 5, 22, 0, 0, tzinfo=timezone.utc))
        clock.now.side_effect = [before, after, after, after]
        input_batch = batch()
        input_batch["subscriptions"]["included-a"]["windows"] = [window(hours=1 / 3600, now=before)]
        input_batch["subscriptions"]["included-b"]["windows"] = [window(now=before)]
        opener.return_value = answer()

        result, = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual((result["status"], result["route"]), ("pane_opened", "review"))
        self.assertEqual(result["adequate_routes"], ["review"])
        opener.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_incompatible_profiles_never_reach_jev_and_other_workers_still_launch(self, rex, opener):
        workers = batch(3)
        workers["workers"][0].update(access="write", problem={"quote": "Fix it", "source": "#1"}, ledger=[])
        workers["routes"]["review"]["access"] = "write-shell"
        opener.side_effect = [answer() for _ in range(2)]
        results = list(dispatch.dispatch(workers, "test-session"))

        self.assertEqual([item["status"] for item in results], ["not_sure", "pane_opened", "pane_opened"])
        self.assertEqual(results[0]["eligible_routes"], [])
        self.assertEqual(results[0]["reason"], "No verified write launch profile for this assignment.")
        self.assertEqual([item.get("route") for item in results[1:]], ["small", "small"])
        self.assertEqual(rex.call_count, 2)
        self.assertEqual(opener.call_count, 2)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_on_one_pool_the_least_thinking_that_is_adequate_wins(self, rex, opener):
        workers = batch()
        workers["routes"]["review-low"] = {**workers["routes"]["review"], "thinking": "low"}
        workers["workers"][0]["routes"].append("review-low")
        opener.return_value = answer("tier-2")

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual(result["adequate_routes"], ["review", "review-low"])
        self.assertEqual(result["route"], "review-low")

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_untiered_or_too_weak_routes_are_never_adequate(self, rex, opener):
        workers = batch()
        workers["routes"]["legacy"] = {**workers["routes"]["small"], "model": "gpt-6-sol", "thinking": "xhigh"}
        workers["workers"][0]["routes"].append("legacy")
        opener.return_value = answer("tier-3", "medium")

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual(result["status"], "not_sure")
        self.assertEqual(result["reason"], "No available route offers model tier-3 or higher with medium thinking or more.")
        self.assertEqual(result["needs"]["model_tier"], "tier-3")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_one_eligible_route_still_asks_jev_what_the_task_needs(self, rex, opener):
        workers = batch()
        workers["workers"][0]["routes"] = ["review"]
        opener.return_value = answer("tier-2")

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual((result["status"], result["route"]), ("pane_opened", "review"))
        self.assertEqual(result["needs"]["probabilities"], {"model_tier": 0.8, "thinking": 0.8})
        opener.assert_called_once()
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_explicit_uncertainty_hands_back_without_trying_other_routes(self, rex, opener):
        for model_tier, thinking, named in (("not_sure", "low", "model tier"), ("tier-2", "not_sure", "thinking")):
            with self.subTest(named=named):
                opener.return_value = answer(model_tier, thinking, probability=0.55)
                result, = dispatch.dispatch(batch(), "test-session")
                self.assertEqual(result["status"], "not_sure")
                self.assertEqual(result["reason"], f"Jev answered not_sure on the {named}")
                self.assertEqual(result["eligible_routes"], ["small", "review"])
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_a_split_answer_below_the_floor_goes_to_the_foreman(self, rex, opener):
        opener.return_value = answer("tier-2", probability=0.39)
        result, = dispatch.dispatch(batch(), "test-session")
        self.assertEqual(result["status"], "not_sure")
        self.assertEqual(result["reason"], "Jev's model tier answer was below the 0.4 probability floor")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_unlisted_choice_or_wrong_model_never_launches(self, rex, opener):
        unlisted = {**scored("tier-1", dispatch.MODEL_TIERS, 0.8), "tier-6": 0.0}
        opener.side_effect = [answer("tier-6", scores=unlisted), answer(jev_model="unapproved-model")]
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "not_sure")
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_nonfinite_preference_never_launches(self, rex, opener):
        opener.return_value = answer(probability=float("nan"))
        result, = dispatch.dispatch(batch(), "test-session")
        self.assertEqual(result["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_inconsistent_preference_answer_never_launches(self, rex, opener):
        opener.return_value = answer(scores={**scored("tier-2", dispatch.MODEL_TIERS, 0.6), "tier-1": 0.3,
                                             "tier-2": 0.6, "tier-3": 0.1, "tier-4": 0, "tier-5": 0, "not_sure": 0})
        result, = dispatch.dispatch(batch(), "test-session")
        self.assertEqual(result["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_an_exhausted_window_blocks_its_pool_and_the_tightest_window_scores_it(self, rex, opener, clock):
        now = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
        clock.now.return_value = now
        workers = batch(2)
        workers["workers"][0]["routes"] = ["small"]
        workers["subscriptions"]["included-a"]["windows"] = [window(0, 2, "5h", 5, now), window(90, 98, now=now)]
        workers["subscriptions"]["included-b"]["windows"] = [window(80, 2, "5h", 5, now), window(95, 98, now=now)]
        workers["unavailable"] = {"claude": "native /usage did not return a recognized reading"}
        opener.return_value = answer()

        blocked, launched = dispatch.dispatch(workers, "test-session")

        self.assertEqual(blocked["eligible_routes"], [])
        self.assertTrue(blocked["reason"].startswith("Native quota is exhausted"))
        self.assertTrue(blocked["reason"].endswith(
            " Unavailable now: claude: native /usage did not return a recognized reading."))
        self.assertEqual(launched["route"], "review")
        # The weekly window is tighter: 95 points over 98 hours less its 0.06 average burn.
        self.assertEqual(launched["spare_pph"], 0.91)
        opener.assert_called_once()
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_unavailable_jev_hands_back_batch_without_retry_or_leaking_error(self, rex, opener):
        opener.return_value = (429, b"private provider response")
        results = list(dispatch.dispatch(batch(2), "test-session"))
        self.assertEqual(opener.call_count, 1)
        self.assertEqual([item["status"] for item in results], ["not_sure", "not_sure"])
        self.assertIn("429", results[0]["reason"])
        self.assertNotIn("private provider", json.dumps(results))
        rex.assert_not_called()

    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_a_key_without_the_gateway_never_calls_typesafe(self, rex, opener):
        for endpoint in ("", "api.typesafe.ai", "http://127.0.0.1:21057/v1/systemone\n", "http://[::1/v1"):
            with self.subTest(endpoint=endpoint), patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only",
                                                                            "JEV_ENDPOINT": endpoint}):
                result = list(dispatch.dispatch(batch(), "test-session"))[0]
                self.assertEqual(result["status"], "not_sure")
                self.assertIn("JEV_ENDPOINT", result["reason"])
        rex.assert_not_called()
        opener.assert_not_called()

    def test_a_pane_rex_cannot_place_is_refused_before_any_work(self):
        stderr = StringIO()
        with patch.dict("os.environ", {"REX_BLOCK": "block:gone", "TYPESAFE_API_KEY": ""}, clear=True), \
                patch.object(dispatch, "rex_session", side_effect=dispatch.Unreadable("Rex named no session")), \
                patch.object(dispatch, "host_batch") as host, \
                patch.object(sys, "stdin", StringIO('{"workers": []}')), patch.object(sys, "stderr", stderr):
            self.assertEqual(dispatch.main(), 2)
        host.assert_not_called()
        self.assertIn("Rex named no session", stderr.getvalue())

    @patch.dict("os.environ", {"REX_SESSION": "test-session", "TYPESAFE_API_KEY": ""})
    @patch.object(dispatch, "discover")
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_host_outage_reports_each_assignment_once_without_a_key_or_probes(self, rex, opener, discover):
        workers = batch(3)["workers"]
        for worker in workers:
            del worker["routes"]
        request = json.dumps({"workers": workers})
        for outage, reason in (
            ("route", "Mini Jev route is not provisioned"),
            ("tunnel", "Mini Jev SSH tunnel is unavailable"),
            ("gateway", "Mini Jev gateway did not respond"),
        ):
            with self.subTest(outage=outage):
                with patch.object(sys, "stdin", StringIO(request)), \
                     patch.object(sys, "stdout", StringIO()) as out, \
                     patch.object(sys, "stderr", StringIO()) as err:
                    self.assertEqual(dispatch.main(outage), 1)
                self.assertEqual([json.loads(line) for line in out.getvalue().splitlines()], [
                    {"id": worker["id"], "status": "not_sure", "reason": reason, "eligible_routes": []}
                    for worker in workers
                ])
                self.assertEqual(err.getvalue().splitlines(), [
                    f"{reason}. No workers launched. Use foreman judgment."
                ])
        discover.assert_not_called()
        opener.assert_not_called()
        rex.assert_not_called()

    @patch.dict("os.environ", {"REX_SESSION": "test-session", "TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": ""})
    @patch.object(dispatch, "discover")
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_the_command_without_the_gateway_reports_each_assignment_without_probes(self, rex, opener, discover):
        workers = batch(2)["workers"]
        for worker in workers:
            del worker["routes"]
        with patch.object(sys, "stdin", StringIO(json.dumps({"workers": workers}))), \
             patch.object(sys, "stdout", StringIO()) as out, patch.object(sys, "stderr", StringIO()):
            self.assertEqual(dispatch.main(), 1)
        reason = "Set JEV_ENDPOINT to the host's Jev gateway in the dispatch launcher"
        self.assertEqual([json.loads(line) for line in out.getvalue().splitlines()], [
            {"id": worker["id"], "status": "not_sure", "reason": reason, "eligible_routes": []} for worker in workers
        ])
        discover.assert_not_called()
        opener.assert_not_called()
        rex.assert_not_called()

    @patch.dict("os.environ", {"REX_SESSION": "test-session", "TYPESAFE_API_KEY": ""})
    @patch.object(dispatch, "discover")
    def test_host_outage_does_not_return_receipts_for_an_invalid_batch(self, discover):
        worker = {key: val for key, val in batch()["workers"][0].items() if key != "routes"}
        for bad_worker, reason in (
            (worker, "Use a unique ID"),
            ({**worker, "id": "../escape"}, "Use only letters, digits"),
            ({**worker, "id": "bad-brief", "brief": []}, "Supply a readable worker brief"),
            ({**worker, "id": "bad-role", "role": None}, "Supply a readable role"),
        ):
            with self.subTest(reason=reason):
                with patch.object(sys, "stdin", StringIO(json.dumps({"workers": [worker, bad_worker]}))), \
                     patch.object(sys, "stdout", StringIO()) as out, \
                     patch.object(sys, "stderr", StringIO()) as err:
                    self.assertEqual(dispatch.main("tunnel"), 2)
                self.assertEqual(out.getvalue(), "")
                self.assertIn(reason, err.getvalue())
        discover.assert_not_called()

    @patch.dict("os.environ", {"REX_SESSION": "test-session", "TYPESAFE_API_KEY": ""})
    @patch.object(dispatch, "discover")
    def test_host_outage_refuses_an_incomplete_assignment_and_still_reports_the_rest(self, discover):
        worker = {key: val for key, val in batch()["workers"][0].items() if key != "routes"}
        workers = [worker, {**worker, "id": "copy", "description": "COPY"},
                   {**worker, "id": "writer", "access": "write"}]
        with patch.object(sys, "stdin", StringIO(json.dumps({"workers": workers}))), \
             patch.object(sys, "stdout", StringIO()) as out, patch.object(sys, "stderr", StringIO()):
            self.assertEqual(dispatch.main("tunnel"), 2)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([(row["id"], row["status"]) for row in rows],
                         [("worker-0", "not_sure"), ("copy", "invalid_input"), ("writer", "invalid_input")])
        self.assertIn("not the assignment ID", rows[1]["reason"])
        self.assertIn("Quote the owner's problem", rows[2]["reason"])
        discover.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_ambiguous_rex_response_is_not_retried(self, rex, opener):
        opener.return_value = answer()
        rex.return_value = subprocess.CompletedProcess(["rex"], 0, "{}")
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "launch_unverified")
        self.assertEqual(rex.call_count, 1)

    def test_reject_codex_route_without_ephemeral_flag(self):
        workers = batch()
        workers["routes"]["small"]["argv"].remove("--ephemeral")
        with self.assertRaisesRegex(ValueError, "--ephemeral"):
            list(dispatch.dispatch(workers, "test-session"))
        workers["routes"]["small"]["argv"].extend(["--", "--ephemeral"])
        with self.assertRaisesRegex(ValueError, "--ephemeral"):
            list(dispatch.dispatch(workers, "test-session"))


if __name__ == "__main__":
    unittest.main()
