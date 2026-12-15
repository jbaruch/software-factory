from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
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




def batch(count=1):
    return {
        "subscriptions": {
            "included-a": "5h usage 35%, up 10 points in an hour, resets in 3h",
            "included-b": "weekly usage 12%, up 1 point in an hour, resets in 3d",
        },
        "routes": {
            "small": {"provider": "codex", "pool": "included-a", "model": "sample-small",
                      "thinking": "low", "access": "read", "fit": "Bounded checks",
                      "argv": ["codex", "exec", "--ephemeral", "--model",
                                                  "{model}", "-c", "model_reasoning_effort={thinking}",
                                                  "{brief}"]},
            "review": {"provider": "grok", "pool": "included-b", "model": "sample-review",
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


def answer(choice, probability=0.8, model=dispatch.JEV_MODEL,
           candidates=("small", "review"), scores=None):
    keys = (*candidates, "not_sure")
    if scores is None:
        scores = {route: probability if route == choice else (1 - probability) / (len(keys) - 1)
                  for route in keys}
    answers = {dispatch.QUESTION: {
        "type": "choice", "choice": choice, "probabilities": {"not_sure": 0, **scores}, "confidence": 0.9,
    }}
    return ok(json.dumps({"model": model, "answers": answers}).encode())


def opened(command, **kwargs):
    return subprocess.CompletedProcess(command, 0, '{"block_ids":["worker"],"window_id":"window"}')


REAL_LOAD_JEV_CLIENT = dispatch.load_jev_client
_JEV_LOADER = patch.object(dispatch, "load_jev_client", return_value=jev_fixture.CLIENT)
_CASES_DIR = TemporaryDirectory()
_CASES = patch.object(dispatch, "CASES_DIR", Path(_CASES_DIR.name) / "jev-cases")


def setUpModule():
    _JEV_LOADER.start()
    # Never write replay cases into the real host state.
    _CASES.start()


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
    _CASES_DIR.cleanup()
    WORKDIR.cleanup()


class ReplayCaseTest(unittest.TestCase):
    def setUp(self):
        self.cases = Path(self.enterContext(TemporaryDirectory())) / "jev-cases"
        self.enterContext(patch.object(dispatch, "CASES_DIR", self.cases))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_each_selector_call_is_recorded_as_a_replay_case_without_the_brief(self, rex, opener):
        opener.return_value = answer("review")

        result, = dispatch.dispatch(batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        lines = (self.cases / f"{dispatch.QUESTION}.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        case = json.loads(lines[0])
        sent = json.loads(opener.call_args.args[1])
        self.assertEqual(case["state"], sent["state"])
        self.assertEqual(case["question"], sent["questions"][dispatch.QUESTION])
        self.assertEqual((case["schema_version"], case["model"], case["question_id"]),
                         (dispatch.CASE_SCHEMA_VERSION, dispatch.JEV_MODEL, dispatch.QUESTION))
        self.assertEqual(case["answer"]["choice"], "review")
        self.assertNotIn("/local/evidence", lines[0])
        self.assertNotIn(ROOT, lines[0])
        self.assertEqual(self.cases.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.cases / f"{dispatch.QUESTION}.jsonl").stat().st_mode & 0o777, 0o600)

    def test_each_file_keeps_only_its_newest_cases(self):
        with patch.object(dispatch, "CASE_LIMIT", 3):
            for number in range(5):
                dispatch.record_cases({"n": number}, {"q": {"type": "choice"}}, {"q": {"choice": "a"}})

        kept = [json.loads(line)["state"]["n"] for line in (self.cases / "q.jsonl").read_text().splitlines()]
        self.assertEqual(kept, [2, 3, 4])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_a_recording_failure_warns_and_still_dispatches(self, rex, opener):
        self.cases.write_text("not a directory")
        opener.return_value = answer("review")

        with patch.object(sys, "stderr", new_callable=StringIO) as stderr:
            result, = dispatch.dispatch(batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        self.assertIn("did not record this Jev call for replay", stderr.getvalue())


class DispatchTest(unittest.TestCase):
    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_measured_burn_reaches_jev_without_turning_a_forecast_into_a_quota_limit(self, rex, opener, clock):
        first = datetime(2024, 12, 5, 12, tzinfo=timezone.utc)
        reset = (first + timedelta(hours=10)).isoformat()
        workers = batch()
        opener.side_effect = [answer("review"), answer("review")]
        path = Path(self.enterContext(TemporaryDirectory())) / "quota.sqlite3"

        inputs = []
        for at, remaining in ((first, 34), (first + timedelta(hours=1), 30)):
            clock.now.return_value = at
            workers["subscriptions"]["included-b"] = {
                "snapshot": "Current included allowance", "observed_at": at.timestamp(),
                "windows": [{"name": "weekly", "remaining_pct": remaining, "reset_at": reset}],
            }
            result, = dispatch.dispatch(workers, "test-session", path)
            self.assertEqual(result["status"], "pane_opened")
            state = json.loads(opener.call_args.args[1])["state"]
            inputs.append(state["subscriptions"]["included-b"]["windows"][0])

        self.assertNotIn("burn_pph", inputs[0])
        self.assertEqual(inputs[1]["burn_pph"], 4)
        self.assertEqual(inputs[1]["hours_to_empty"], 7.5)
        self.assertEqual(inputs[1]["projected_remaining_pct_at_reset"], -6)
        self.assertEqual(rex.call_count, 2)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_public_work_offers_only_the_strongest_models_at_medium_effort_or_higher(self, rex, opener):
        opener.return_value = answer("fable-high", candidates=("astra-medium", "fable-high"))

        result, = dispatch.dispatch(self.public_batch(), "test-session")

        self.assertEqual(result["status"], "pane_opened")
        self.assertEqual((result["model"], result["thinking"]), ("fable", "high"))
        self.assertEqual(result["eligible_routes"], ["astra-medium", "fable-high"])
        offered = json.loads(opener.call_args.args[1])["state"]["routes"]
        self.assertEqual(sorted(offered), ["astra-medium", "fable-high"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_repeated_dispatch_applies_each_choice_and_supplies_projected_pool_use(self, rex, opener):
        requests = []

        def respond(url, body, headers, timeout):
            request_data = json.loads(body)
            requests.append(request_data)
            launch_count = request_data["state"]["subscriptions"]["included-a"]["new_launches"]
            return answer("small" if launch_count == 0 else "review")

        opener.side_effect = respond
        results = list(dispatch.dispatch(batch(10), "test-session"))

        self.assertEqual([item["route"] for item in results], ["small", *(["review"] * 9)])
        self.assertEqual({item["status"] for item in results}, {"pane_opened"})
        self.assertEqual(rex.call_count, 10)
        self.assertEqual(requests[-1]["state"]["subscriptions"]["included-b"]["new_launches"], 8)
        self.assertEqual(requests[0]["state"]["role"], "QA reader")
        self.assertEqual(requests[0]["state"]["task"], "Check the pinned change")
        self.assertEqual(set(requests[0]["questions"]), {dispatch.QUESTION})
        self.assertEqual(set(requests[0]["questions"][dispatch.QUESTION]["criteria"]),
                         {"small", "review", "not_sure"})
        self.assertIn("up 10 points", requests[0]["state"]["subscriptions"]["included-a"]["snapshot"])
        for request_data in requests:
            serialized = json.dumps(request_data)
            self.assertNotIn("/local/evidence", serialized)
            self.assertNotIn(ROOT, serialized)
            self.assertNotIn("argv", serialized)
            self.assertNotIn("fixture-only", serialized)
        first = rex.call_args_list[0]
        self.assertEqual(first.args[0][:8], ["rex", "window", "new", "-s", "test-session", "-c", ROOT, "--shell=none"])
        self.assertEqual(first.args[0][8:16], [
            "--focus=false", "--json", "codex/sample-small low · QA reader · worker-0", "--",
            "/bin/sh", "-c", dispatch.RECORD, "factory-worker",
        ])
        self.assertEqual(first.args[0][16:18], [results[0]["log"], results[0]["exit_file"]])
        # These fixture routes pass {brief} as an argument, so stdin is left alone.
        self.assertEqual(first.args[0][18], "")
        brief_file = Path(results[0]["log"]).with_suffix(".brief")
        self.assertTrue(brief_file.read_text().startswith("Role: QA reader"))
        self.assertEqual(Path(results[0]["log"]).parent, Path(ROOT, ".factory-input"))
        self.assertEqual(first.args[0][-6:], [
            "--ephemeral", "--model", "sample-small", "-c", "model_reasoning_effort=low",
            "Role: QA reader\n\nRead /local/evidence and preserve $() literally.\n\n"
            "Use only the native file-reading tools. Do not use Bash, shell, or Git. "
            "If a required tool is denied, report the blocker and any changes already made.",
        ])
        self.assertNotIn("TYPESAFE_API_KEY", first.kwargs["env"])
        self.assertEqual(rex.call_args_list[1].args[0][-7:-1],
                         ["grok", "--model", "sample-review", "--effort", "high", "-p"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_role_loads_its_own_instructions_into_the_exact_native_prompt(self, rex, opener):
        data = batch()
        data["workers"][0].update(
            role="code-review",
            description="Review the pinned patch for a one-line input-contract regression.",
            brief="Candidate abc123, read /local/exact.patch. Keep $(literal) as data.",
        )
        opener.return_value = answer("small")

        result, = dispatch.dispatch(data, "test-session")

        self.assertEqual(result["role"], "code-review")
        command = rex.call_args.args[0]
        self.assertIn("codex/sample-small low · code-review · worker-0", command)
        self.assertEqual(command.count("--ephemeral"), 1)
        prompt = command[-1]
        self.assertIn("If the exact diff is missing, report that gap", prompt)
        self.assertIn("Do not implement fixes.", prompt)
        self.assertIn("Candidate abc123, read /local/exact.patch. Keep $(literal) as data.", prompt)
        self.assertIn("Do not use Bash, shell, or Git.", prompt)
        self.assertNotIn(dispatch.ROLE_BRIEFS["judge"], prompt)
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(request["state"]["role"], "code-review")
        self.assertEqual(request["state"]["task"], data["workers"][0]["description"])
        self.assertNotIn("/local/exact.patch", json.dumps(request))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_missing_role_uses_the_same_request_to_select_and_preload(self, rex, opener):
        fixture = batch()
        del fixture["workers"][0]["role"]
        fixture["workers"][0]["description"] = "Independently check the exact diff for a regression."

        def respond(url, body, headers, timeout):
            document = json.loads(body)
            questions = document["questions"]
            self.assertEqual(set(questions), {dispatch.QUESTION, dispatch.ROLE_QUESTION})
            choices = questions[dispatch.ROLE_QUESTION]["criteria"]
            self.assertIn("code-review", choices)
            self.assertIn("not_sure", choices)
            self.assertFalse({"judge", "release", "foreman", "standby-reasoner", "backend"} & choices.keys())
            self.assertNotIn("/local/evidence", json.dumps(document))
            response = json.loads(answer("review")[1])
            response["answers"][dispatch.ROLE_QUESTION] = {
                "type": "choice", "choice": "code-review", "confidence": 0.9,
                "probabilities": {role: 0.4 if role == "code-review" else 0 for role in choices},
            }
            return ok(json.dumps(response).encode())

        opener.side_effect = respond
        result, = dispatch.dispatch(fixture, "test-session")

        opener.assert_called_once()
        self.assertEqual((result["role"], result["route"]), ("code-review", "review"))
        command = rex.call_args.args[0]
        self.assertIn("grok/sample-review high · code-review · worker-0", command)
        self.assertIn(dispatch.ROLE_BRIEFS["code-review"], command[-1])
        self.assertIn("Read /local/evidence", command[-1])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_uncertain_invalid_or_disallowed_role_cannot_launch(self, rex, opener):
        cases = (
            ("not_sure", {"not_sure": 1}),
            ("judge", {"judge": 1}),
            ("qa", {"qa": 0}),
            ("qa", {"qa": 0.2, "code-review": 0.8}),
        )
        for selected, scores in cases:
            with self.subTest(selected=selected, scores=scores):
                fixture = batch()
                del fixture["workers"][0]["role"]
                response = json.loads(answer("review")[1])
                candidates = dispatch.role_choices("read")
                response["answers"][dispatch.ROLE_QUESTION] = {
                    "type": "choice", "choice": selected, "confidence": 0.9,
                    "probabilities": {**dict.fromkeys(candidates, 0), **scores},
                }
                opener.return_value = ok(json.dumps(response).encode())

                result, = dispatch.dispatch(fixture, "test-session")
                self.assertEqual(result["status"], "not_sure")
                if selected == "not_sure":
                    self.assertIn("Name the role", result["reason"])
        rex.assert_not_called()

    def test_writer_roles_do_not_offer_read_only_review_or_adjudication(self):
        options = dispatch.role_choices("write-shell")
        self.assertIn("test-automation", options)
        self.assertIn("backend", options)
        self.assertNotIn("code-review", options)
        self.assertNotIn("qa", options)
        self.assertNotIn("judge", options)
        self.assertNotIn("cost", options)

    def test_readers_can_be_assigned_operating_cost_review(self):
        for access in ("read", "read-shell"):
            with self.subTest(access=access):
                self.assertIn("cost", dispatch.role_choices(access))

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

    @unittest.skipUnless(sys.platform == "darwin", "the recorder uses macOS script(1)")
    def test_launcher_publishes_its_own_status_when_no_watcher_starts(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        exit_file = root / "w.exit"
        done = subprocess.run(["/bin/sh", "-c", dispatch.RECORD, "factory-worker", str(root / "w.log"), str(exit_file),
                               "", "w-3-abcd", str(root / "w.survivors"), sys.executable, str(root / "missing.py"),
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    def test_request_carries_the_key_and_approved_model_through_the_standard_client(self, network):
        network.return_value = answer("small")
        pools, _, routes, workers = dispatch.prepare(batch())
        dispatch.select(jev_fixture.CLIENT, workers[0], pools, routes, dispatch.Counter())
        url, body, headers, timeout = network.call_args.args
        self.assertEqual(json.loads(body)["model"], dispatch.JEV_MODEL)
        self.assertEqual(headers["Authorization"], "Bearer fixture-only")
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
        tail = [str(survivors), sys.executable, str(dispatch.REAPER)]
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
                                     "w-2-abcd", *tail, "/bin/sh", "-c", "echo from-argv; exit 4"],
                                    stdin=subprocess.DEVNULL, capture_output=True, check=False)
        self.assertEqual(argv_route.returncode, 4)
        self.assertEqual(self.published(exit_file), "4\n")
        self.assertIn("from-argv", log.read_text())

    def test_each_role_receives_its_own_instructions_without_other_roles(self):
        self.assertEqual(len(dispatch.ROLE_BRIEFS), 25)
        self.assertEqual(len(set(dispatch.ROLE_BRIEFS.values())), 25)
        for role, instructions in dispatch.ROLE_BRIEFS.items():
            with self.subTest(role=role):
                prompt = dispatch.worker_brief({
                    "role": role, "description": "One specific result.", "access": "write-shell",
                })
                self.assertEqual(prompt, f"Role: {role}\n\n{instructions}\n\nOne specific result.\n\n"
                                         f"{dispatch.ONE_SUITE}\n\n{dispatch.STOP_BY_PID}")

    def test_shell_reviewer_may_run_checks_but_not_change_state(self):
        prompt = dispatch.worker_brief({"role": "code-review", "description": "Review the diff.", "access": "read-shell"})
        self.assertTrue(prompt.endswith(
            "Review the diff.\n\nYou may run shell commands and checks. Do not edit tracked files, commit, push, "
            f"or change GitHub state. Report findings only.\n\n{dispatch.ONE_SUITE}\n\n{dispatch.STOP_BY_PID}"))
        self.assertIn("Never start a second full suite", dispatch.ONE_SUITE)
        self.assertIn("Never use pkill, killall", dispatch.STOP_BY_PID)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_copied_id_does_not_reach_jev_or_block_the_other_worker(self, rex, opener):
        input_batch = batch(2)
        input_batch["workers"][0]["description"] = " WORKER-0 "
        opener.return_value = answer("review")

        rejected, launched = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual((rejected["id"], rejected["status"]), ("worker-0", "invalid_input"))
        self.assertEqual((launched["id"], launched["status"]), ("worker-1", "pane_opened"))
        opener.assert_called_once()
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_elapsed_reset_removes_only_the_affected_route(self, rex, opener, clock):
        clock.now.return_value = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
        input_batch = batch(2)
        input_batch["workers"][0]["routes"] = ["small"]
        input_batch["subscriptions"] = {
            "included-a": {"snapshot": "Previously had room", "reset_at": "2026-12-05T16:00:00-06:00"},
            "included-b": {"snapshot": "Verified current headroom", "reset_at": "2026-12-06T16:00:00-06:00"},
        }
        opener.return_value = answer("not_sure", candidates=("review",))

        expired, undecided = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual(expired["eligible_routes"], [])
        self.assertIn("Refresh", expired["reason"])
        self.assertEqual(undecided["eligible_routes"], ["review"])
        opener.assert_called_once()
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(set(request["state"]["subscriptions"]), {"included-b"})
        self.assertIn("2026-12-06T16:00:00-06:00", request["state"]["subscriptions"]["included-b"]["snapshot"])
        self.assertEqual(set(request["questions"]), {dispatch.QUESTION})
        self.assertEqual(set(request["state"]["routes"]), {"review"})
        rex.assert_not_called()

    def test_reject_quota_reset_without_offset(self):
        input_batch = batch()
        input_batch["subscriptions"]["included-a"] = {
            "snapshot": "Verified headroom", "reset_at": "2026-12-05T16:00:00",
        }
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            list(dispatch.dispatch(input_batch, "test-session"))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_reset_crossed_during_jev_call_prevents_launch(self, rex, opener, clock):
        clock.now.side_effect = [
            datetime(2026, 12, 5, 21, 59, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 5, 21, 59, 59, tzinfo=timezone.utc),
            datetime(2026, 12, 5, 22, 0, 0, tzinfo=timezone.utc),
        ]
        input_batch = batch()
        input_batch["subscriptions"]["included-a"] = {
            "snapshot": "Verified before the reset", "reset_at": "2026-12-05T16:00:00-06:00",
        }
        opener.return_value = answer("small")

        result, = dispatch.dispatch(input_batch, "test-session")

        self.assertEqual(result["status"], "not_sure")
        self.assertEqual(result["eligible_routes"], ["review"])
        self.assertIn("reset before launch", result["reason"])
        opener.assert_called_once()
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_incompatible_profiles_never_reach_jev_and_other_workers_still_launch(self, rex, opener):
        workers = batch(3)
        workers["workers"][0]["access"] = "write"
        workers["routes"]["review"]["access"] = "write-shell"
        opener.side_effect = [answer("small", candidates=("small",)) for _ in range(2)]
        results = list(dispatch.dispatch(workers, "test-session"))

        self.assertEqual([item["status"] for item in results], ["not_sure", "pane_opened", "pane_opened"])
        self.assertEqual(results[0]["eligible_routes"], [])
        self.assertIn("No verified write launch profile", results[0]["reason"])
        self.assertEqual(results[0]["reason"], "No verified write launch profile for this assignment. "
                                               "No write profile exists for codex, grok.")
        self.assertEqual(rex.call_count, 2)
        self.assertEqual(opener.call_count, 2)
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(set(request["state"]["routes"]), {"small"})

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_plurality_can_launch_among_three_compatible_routes(self, rex, opener):
        workers = batch()
        alternate = {**workers["routes"]["review"], "model": "sample-alternate"}
        workers["routes"]["alternate"] = alternate
        workers["workers"][0]["routes"].append("alternate")
        opener.return_value = answer(
            "review", candidates=("small", "review", "alternate"),
            scores={"small": 0.35, "review": 0.4, "alternate": 0.25},
        )

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual(result["status"], "pane_opened")
        self.assertEqual(result["route"], "review")
        self.assertEqual(result["probability"], 0.4)
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_one_route_still_has_explicit_uncertainty(self, rex, opener):
        workers = batch()
        workers["workers"][0]["routes"] = ["review"]
        opener.return_value = answer("review", candidates=("review",))

        result, = dispatch.dispatch(workers, "test-session")

        self.assertEqual(result["route"], "review")
        self.assertEqual(result["status"], "pane_opened")
        self.assertEqual(result["probability"], 0.8)
        request = json.loads(opener.call_args.args[1])
        self.assertEqual(set(request["questions"]), {dispatch.QUESTION})
        opener.assert_called_once()
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_explicit_uncertainty_hands_back_without_trying_other_routes(self, rex, opener):
        opener.return_value = answer(
            "not_sure", scores={"small": 0.25, "review": 0.2, "not_sure": 0.55},
        )

        result, = dispatch.dispatch(batch(), "test-session")

        self.assertEqual(result["status"], "not_sure")
        self.assertEqual(result["reason"], "Jev answered not_sure")
        self.assertEqual(result["eligible_routes"], ["small", "review"])
        opener.assert_called_once()
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_unlisted_choice_or_wrong_model_never_launches(self, rex, opener):
        opener.side_effect = [answer("unlisted"), answer("small", model="unapproved-model")]
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "not_sure")
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_nonfinite_preference_never_launches(self, rex, opener):
        opener.return_value = answer("small", probability=float("nan"))
        result, = dispatch.dispatch(batch(), "test-session")
        self.assertEqual(result["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_inconsistent_preference_answer_never_launches(self, rex, opener):
        opener.return_value = answer("small", scores={"small": 0.4, "review": 0.6})
        result, = dispatch.dispatch(batch(), "test-session")
        self.assertEqual(result["status"], "not_sure")
        rex.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(dispatch, "datetime", wraps=datetime)
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run", side_effect=opened)
    def test_structured_quota_blocks_exhausted_window_and_supplies_runway(self, rex, opener, clock):
        clock.now.return_value = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
        workers = batch(2)
        workers["workers"][0]["routes"] = ["small"]
        workers["subscriptions"] = {
            "included-a": {"snapshot": "The 5h window is spent.", "windows": [
                {"name": "5h", "remaining_pct": 0}, {"name": "weekly", "remaining_pct": 90},
            ]},
            "included-b": {"snapshot": "Two known windows.", "active_workers": 1, "windows": [
                {"name": "5h", "remaining_pct": 80, "burn_pph": 10, "reset_at": "2026-12-06T00:00:00Z"},
                {"name": "weekly", "remaining_pct": 95},
            ]},
        }
        workers["unavailable"] = {"claude": "native /usage did not return a recognized reading"}
        opener.return_value = answer("review", candidates=("review",))

        blocked, launched = dispatch.dispatch(workers, "test-session")

        self.assertEqual(blocked["eligible_routes"], [])
        self.assertTrue(blocked["reason"].startswith("Native quota is exhausted"))
        self.assertIn("No read profile exists for codex.", blocked["reason"])
        self.assertTrue(blocked["reason"].endswith(
            " Unavailable now: claude: native /usage did not return a recognized reading."))
        self.assertEqual(launched["route"], "review")
        self.assertEqual(launched["eligible_routes"], ["review"])
        opener.assert_called_once()
        request = json.loads(opener.call_args.args[1])
        subscriptions = request["state"]["subscriptions"]
        self.assertEqual(set(subscriptions), {"included-b"})
        usage = subscriptions["included-b"]
        self.assertEqual((usage["active_workers"], usage["new_launches"]), (1, 0))
        short, weekly = usage["windows"]
        self.assertEqual(short["hours_to_reset"], 2)
        self.assertEqual(short["projected_remaining_pct_at_reset"], 60)
        self.assertNotIn("burn_pph", weekly)
        self.assertNotIn("projected_remaining_pct_at_reset", weekly)
        rex.assert_called_once()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": ""})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_missing_credential_hands_back_without_contacting_any_service(self, rex, opener):
        self.assertEqual(list(dispatch.dispatch(batch(), "test-session"))[0]["status"], "not_sure")
        rex.assert_not_called()
        opener.assert_not_called()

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
            ("gateway", "Mini Jev gateway did not respond through its SSH tunnel"),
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

    @patch.dict("os.environ", {"REX_SESSION": "test-session", "TYPESAFE_API_KEY": ""})
    @patch.object(dispatch, "discover")
    def test_host_outage_does_not_return_receipts_for_an_invalid_batch(self, discover):
        worker = {key: val for key, val in batch()["workers"][0].items() if key != "routes"}
        for bad_worker, reason in (
            (worker, "Use a unique ID"),
            ({**worker, "id": "../escape"}, "Use only letters, digits"),
            ({**worker, "id": "copy", "description": "COPY"}, "not the assignment ID"),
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

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(dispatch.subprocess, "run")
    def test_ambiguous_rex_response_is_not_retried(self, rex, opener):
        opener.return_value = answer("small")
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
