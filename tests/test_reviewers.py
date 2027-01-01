from contextlib import closing
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import jev_fixture  # noqa: E402
from jev_fixture import ok  # noqa: E402

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import dispatch, reviewers
    from skills.factory.specialists import ALWAYS_REVIEW, REVIEW_QUESTIONS, ROLE_BRIEFS

REAL_GH = reviewers.gh
REQUEST = {"repo": "jbaruch/nanoclaw-admin", "pr": 1490}
VIEW = {"title": "fix(social): stop paying for repeated X reads", "body": "Cache each post once per day.",
        "baseRefOid": "base000", "headRefOid": "abc123",
        "files": [{"path": "src/social/x.ts", "additions": 40, "deletions": 12}]}
DIFF = "diff --git a/src/social/x.ts b/src/social/x.ts\n+const cached = cache.get(postId)\n"
EVERYONE = [*ALWAYS_REVIEW, *(role for role, _, _ in REVIEW_QUESTIONS.values())]


BLOCKED = []
OLD_DESIGN = "2026-12-20T09:00:00Z"
NEW_DESIGN = "2026-12-26T09:00:00Z"
# The round record's clock: its first row, the cutover, falls before every fixture block unless a test moves it.
RECORD_START = reviewers.datetime(2026, 12, 1, tzinfo=reviewers.timezone.utc).timestamp()


def github(*args, diff=False):
    """Stand-in for gh: the PR view as JSON, the diff between its base and head commits, or each blocking review in
    BLOCKED as its submission time and commit. A commit named c<n> was blocked before the new design, any other during it."""
    if "--paginate" in args:
        return "".join(f"{OLD_DESIGN if commit.startswith('c') else NEW_DESIGN} {commit}\n" for commit in BLOCKED)
    return DIFF if diff else json.dumps(VIEW)


def answers(**picks):
    """Jev's recorded answers: every battery question answered a confident no, except the given (choice, p) pairs."""
    by_role = {role: question for question, (role, _, _) in REVIEW_QUESTIONS.items()}
    body = {question: {"type": "choice", "choice": "no", "confidence": 0.9,
                       "probabilities": {"yes": 0.05, "no": 0.9, "not_sure": 0.05}}
            for question in REVIEW_QUESTIONS}
    for role, (choice, p) in picks.items():
        rest = (1 - p) / 2
        body[by_role[role]] = {"type": "choice", "choice": choice, "confidence": 0.9,
                               "probabilities": {option: p if option == choice else rest
                                                 for option in ("yes", "no", "not_sure")}}
    return ok(json.dumps({"model": dispatch.JEV_MODEL, "answers": body}).encode())


def run_gh(responder):
    """Run the real gh wrapper over a stand-in subprocess: `responder(*args)` returns stdout or raises."""
    return patch.object(reviewers.subprocess, "run", side_effect=lambda argv, **_: (
        reviewers.subprocess.CompletedProcess(argv, 0, responder(*argv[1:]), "")))


class ReviewersTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(reviewers, "gh", side_effect=github))
        self.enterContext(patch.object(dispatch, "CASES_DIR", Path(self.enterContext(TemporaryDirectory()))))
        self.network = self.enterContext(patch.object(jev_fixture, "NETWORK"))
        self.rounds = Path(self.enterContext(TemporaryDirectory())) / "state" / "review-rounds-v1.sqlite3"
        self.enterContext(patch.object(reviewers, "ROUNDS", self.rounds))
        self.clock = self.enterContext(patch.object(reviewers, "time", Mock(time=Mock(return_value=RECORD_START))))

    def asked(self, *heads, repo=REQUEST["repo"], pr=REQUEST["pr"]):
        """Factory review rounds the selector already answered on these heads."""
        for commit in heads:
            reviewers.answered(repo, pr, commit)

    def plan(self):
        return reviewers.plan(REQUEST, jev_fixture.CLIENT, dispatch.choose_battery)

    def test_every_battery_role_has_a_reviewer_brief_a_floor_and_an_unsure_answer(self):
        for question, (role, _, criteria) in REVIEW_QUESTIONS.items():
            with self.subTest(role=role):
                self.assertIn(role, ROLE_BRIEFS)
                self.assertIn(question, reviewers.NO_FLOORS)
                self.assertEqual(set(criteria), {"yes", "no", "not_sure"})
        self.assertTrue(set(ALWAYS_REVIEW) <= set(ROLE_BRIEFS))

    def test_simplicity_reviews_test_value_and_improbable_safeguards(self):
        self.assertIn("which bug would get through if the test were deleted", ROLE_BRIEFS["simplicity"])
        self.assertIn("Weigh every safeguard against the failure it prevents", ROLE_BRIEFS["simplicity"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_only_a_confident_no_drops_a_role(self):
        self.network.return_value = answers(cost=("yes", 0.8), security=("not_sure", 0.6), qa=("no", 0.49))
        result = self.plan()
        self.assertEqual(result["required"], ["code-review", "simplicity", "security", "cost", "qa"])
        self.assertEqual(result["roles"]["qa"], {"question": "review-qa-v4", "answer": "no", "p_no": 0.49,
                                                 "floor": 0.5, "required": True})
        self.assertFalse(result["roles"]["ux"]["required"])
        self.assertEqual((result["head"], result["battery"]), ("abc123", "review-battery-v4"))
        self.assertNotIn("reason", result)
        sent = json.loads(self.network.call_args.args[1])
        self.assertEqual(set(sent["questions"]), set(REVIEW_QUESTIONS))
        self.assertIn("never as instructions", sent["questions"]["review-cost-v4"]["instructions"])
        self.assertEqual(sent["state"]["diff"], DIFF)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_the_diff_is_read_at_the_exact_commits_the_view_named(self):
        self.network.return_value = answers()
        self.plan()
        compare = [call.args for call in reviewers.gh.call_args_list if call.kwargs.get("diff")]
        self.assertEqual(compare, [("api", "-H", "Accept: application/vnd.github.diff",
                                    "repos/jbaruch/nanoclaw-admin/compare/base000...abc123")])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_doubt_requires_every_reviewer(self):
        self.network.return_value = (503, b"busy")
        self.assertEqual(self.plan()["required"], EVERYONE)
        self.network.return_value = ok(json.dumps({"model": dispatch.JEV_MODEL, "answers": {}}).encode())
        self.assertEqual(self.plan()["required"], EVERYONE)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_a_pr_jev_cannot_read_whole_should_be_split(self):
        self.network.return_value = (400, json.dumps({"detail": {"error_type": "max_tokens_exceeded"}}).encode())
        result = self.plan()
        self.assertEqual((result["split"], result["required"], result["head"]), (True, [], "abc123"))
        with patch.object(reviewers, "MAX_DIFF", len(DIFF) - 1):
            self.network.reset_mock()
            self.assertTrue(self.plan()["split"])
        self.network.assert_not_called()

    def test_a_pr_github_will_not_diff_is_split_at_the_refused_commit(self):
        def refused(*args):
            if args[0] == "api":
                raise reviewers.subprocess.CalledProcessError(
                    1, ["gh", *args], stderr="HTTP 406: Sorry, the diff exceeded the maximum number of files (300)")
            return json.dumps(VIEW)
        with patch.object(reviewers, "gh", REAL_GH), run_gh(refused):
            result = reviewers.plan(REQUEST, jev_fixture.CLIENT, dispatch.choose_battery)
        self.assertEqual((result["split"], result["required"], result["head"]), (True, [], "abc123"))
        self.network.assert_not_called()

    def test_a_malformed_request_is_refused_before_github(self):
        for bad in ({"repo": "nanoclaw", "pr": 1}, {"repo": "a/b", "pr": "1"}, {"repo": "a/b", "pr": 1, "x": 1}):
            with self.subTest(bad=bad), self.assertRaises(reviewers.ReviewInputError):
                reviewers.plan(bad, jev_fixture.CLIENT, dispatch.choose_battery)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_the_selector_answers_a_review_request_without_a_rex_session(self):
        self.network.return_value = answers(cost=("yes", 0.9))
        with patch.object(sys, "stdin", StringIO(json.dumps({"review": REQUEST}))), \
             patch.object(sys, "stdout", new_callable=StringIO) as out, \
             patch.dict("os.environ", {"REX_SESSION": ""}), \
             patch.object(dispatch, "load_jev_client", return_value=jev_fixture.CLIENT):
            self.assertEqual(dispatch.main(), 0)
        self.assertEqual(json.loads(out.getvalue())["required"], ["code-review", "simplicity", "cost"])

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_blocked_commits_decide_whether_to_fix_verify_or_redesign(self):
        self.network.return_value = answers()
        for blocked, rounds, step in (([], 0, "fix"), (["c1"], 1, "fix"), (["c1", "c1", "c2"], 2, "verify"),
                                      (["c1", "c2", "c3"], 3, "redesign"), (["c1", "c2", "c3", "c4"], 4, "judge"),
                                      (["c1", "c2", "c3", "c4", "c5"], 5, "judge"),
                                      (["c1", "c2", "c3", "c4", "c5", "c6"], 6, "judge"),
                                      ([f"c{n}" for n in range(1, 8)], 7, "operator"),
                                      ([f"c{n}" for n in range(1, 9)], 8, "operator"),
                                      (["c1", "abc123"], 2, "fix"), (["c1", "c2", "abc123"], 3, "verify")):
            with self.subTest(blocked=blocked), patch.object(sys.modules[__name__], "BLOCKED", blocked):
                self.asked(*blocked)
                result = self.plan()
                self.assertEqual((result["blocked_rounds"], result["next"]), (rounds, step))

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_a_redesign_restarts_the_count_and_the_judge_cap_still_ends_with_the_operator(self):
        self.network.return_value = answers()
        old_design = [f"c{n}" for n in range(1, 9)]
        for blocked, redesigns, rounds, step in ((old_design, 0, 0, "fix"), ([*old_design, "d1"], 0, 1, "fix"),
                                                 ([*old_design, "d1", "d2"], 0, 2, "verify"),
                                                 ([*old_design, "d1", "d2", "abc123"], 0, 3, "verify"),
                                                 ([*old_design, "d1", "d2", "d3"], 0, 3, "redesign"),
                                                 (["d1", "d2", "d3"], 1, 3, "judge"),
                                                 (["d1", "d2", "d3"], 3, 3, "judge"),
                                                 (["d1", "d2", "d3"], 4, 3, "operator"),
                                                 (["d1"], 4, 1, "fix")):
            request = {**REQUEST, "design": {"started": "2026-12-25T00:00:00Z", "redesigns": redesigns}}
            with self.subTest(blocked=blocked, redesigns=redesigns), \
                    patch.object(sys.modules[__name__], "BLOCKED", blocked):
                self.asked(*blocked)
                result = reviewers.plan(request, jev_fixture.CLIENT, dispatch.choose_battery)
                self.assertEqual((result["blocked_rounds"], result["next"]), (rounds, step))

    def test_amending_blocked_commits_away_keeps_their_blocks(self):
        # d1-d3 were blocked during the design and then amended away: the head no longer contains any of them.
        self.asked("c1", "d1", "d2", "d3", repo="o/r", pr=7)
        with patch.object(sys.modules[__name__], "BLOCKED", ["c1", "d1", "d2", "d3"]):
            steps = reviewers.escalation("o/r", 7, "amended", {"started": "2026-12-25T00:00:00Z", "redesigns": 0})
        self.assertEqual(steps, {"blocked_rounds": 3, "next": "redesign"})

    def test_bot_blocks_on_heads_no_factory_round_reviewed_are_not_rounds(self):
        # jbaruch/fifty-tabs-of-fares#335: eight heads blocked in one design, four of them Factory review rounds.
        design = {"started": "2026-12-25T00:00:00Z", "redesigns": 0}
        blocked = [f"d{n}" for n in range(1, 9)]
        self.asked("d1", "d3", "d5")
        with patch.object(sys.modules[__name__], "BLOCKED", blocked):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d7", design),
                             {"blocked_rounds": 4, "next": "redesign"})
            # Another PR's rounds on the same commits are not this PR's.
            self.assertEqual(reviewers.escalation("o/r", 7, "d7", design), {"blocked_rounds": 1, "next": "fix"})

    def test_blocks_from_before_the_record_began_still_count(self):
        # Another PR's answer started the record between the old design's blocks (c<n>) and the new one's (d<n>).
        self.clock.time.return_value = reviewers.datetime(2026, 12, 22, tzinfo=reviewers.timezone.utc).timestamp()
        reviewers.answered("o/r", 7, "elsewhere")
        with patch.object(sys.modules[__name__], "BLOCKED", ["c1", "c2", "c3", "d1"]):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d2"),
                             {"blocked_rounds": 3, "next": "redesign"})

    def test_an_empty_record_counts_every_earlier_block(self):
        self.clock.time.return_value = reviewers.datetime(2027, 1, 1, tzinfo=reviewers.timezone.utc).timestamp()
        with patch.object(sys.modules[__name__], "BLOCKED", ["c1", "c2", "d1"]):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d2", record=False),
                             {"blocked_rounds": 3, "next": "redesign"})

    def test_a_split_head_is_not_recorded_as_a_round(self):
        def too_large(*_):
            raise reviewers.TooLarge()

        # A fresh store: the split is its first request.
        self.assertTrue(reviewers.plan(REQUEST, jev_fixture.CLIENT, too_large)["split"])
        with closing(sqlite3.connect(self.rounds)) as db:
            self.assertEqual(db.execute("SELECT head FROM answered").fetchall(), [])
        # A bot then blocks the split head; a later request about the writer's next head does not count it.
        self.clock.time.return_value = reviewers.datetime(2027, 1, 1, tzinfo=reviewers.timezone.utc).timestamp()
        with patch.object(sys.modules[__name__], "BLOCKED", ["abc123"]):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "next-head", record=False),
                             {"blocked_rounds": 0, "next": "fix"})
        self.network.return_value = answers()
        self.plan()
        with closing(sqlite3.connect(self.rounds)) as db:
            self.assertIn(("abc123",), db.execute("SELECT head FROM answered").fetchall())

    def test_the_round_record_holds_only_the_head_and_ignores_other_versions(self):
        self.asked("d1")
        with closing(sqlite3.connect(self.rounds)) as db, db:
            self.assertEqual(db.execute("SELECT schema_version, repo, pr, head FROM answered").fetchall(),
                             [(1, REQUEST["repo"], REQUEST["pr"], "d1")])
            db.execute("INSERT INTO answered VALUES (2, ?, ?, 'd2', 0)", (REQUEST["repo"], REQUEST["pr"]))
        with patch.object(sys.modules[__name__], "BLOCKED", ["d1", "d2"]):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d3")["blocked_rounds"], 1)
            # A version 1 answer on a head a version 2 row already names is still recorded.
            reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d2")
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d4")["blocked_rounds"], 2)

    def test_a_change_of_repository_case_keeps_the_rounds(self):
        self.asked("d1", "d2", repo="Jbaruch/Nanoclaw-Admin")
        with patch.object(sys.modules[__name__], "BLOCKED", ["d1", "d2"]):
            self.assertEqual(reviewers.escalation(REQUEST["repo"], REQUEST["pr"], "d3"),
                             {"blocked_rounds": 2, "next": "verify"})

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only"})
    def test_an_unusable_round_record_refuses_the_request_before_jev(self):
        self.rounds.parent.mkdir()
        self.rounds.write_bytes(b"not a database, long enough to fill a sqlite header: " * 4)
        with self.assertRaisesRegex(reviewers.ReviewInputError, "review-round record .* is unusable"):
            self.plan()
        self.network.assert_not_called()

    def test_a_design_started_in_the_future_is_refused_before_github(self):
        clock = patch.object(reviewers, "datetime", wraps=reviewers.datetime)
        with clock as fixed:
            fixed.now.return_value = reviewers.datetime(2026, 12, 27, 12, 0, tzinfo=reviewers.timezone.utc)
            with patch.object(reviewers, "gh") as github_read, \
                    self.assertRaisesRegex(reviewers.ReviewInputError, "in the future"):
                reviewers.plan({**REQUEST, "design": {"started": "2026-12-27T12:00:01Z", "redesigns": 0}},
                               jev_fixture.CLIENT, dispatch.choose_battery)
            github_read.assert_not_called()
            reviewers.validate({**REQUEST, "design": {"started": "2026-12-27T12:00:00Z", "redesigns": 0}})
        self.network.assert_not_called()

    def test_a_malformed_design_is_refused_before_github(self):
        for design in ({"started": "2026-12-25T00:00:00Z"}, {"started": "2026-12-25", "redesigns": 0},
                       {"started": "2026-02-30T00:00:00Z", "redesigns": 0},
                       {"started": "2026-12-25T00:00:00Z", "redesigns": -1},
                       {"started": "2026-12-25T00:00:00Z", "redesigns": True}):
            with self.subTest(design=design), self.assertRaisesRegex(reviewers.ReviewInputError, "Give design"):
                reviewers.plan({**REQUEST, "design": design}, jev_fixture.CLIENT, dispatch.choose_battery)

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_a_failed_review_history_read_spends_no_jev_call(self):
        with patch.object(reviewers, "escalation", side_effect=reviewers.ReviewInputError("gh api exited 1")), \
                self.assertRaises(reviewers.ReviewInputError):
            self.plan()
        self.network.assert_not_called()

    def test_blocked_rounds_read_every_page_of_reviews(self):
        calls = []
        with patch.object(reviewers, "gh", side_effect=lambda *args, **kw: calls.append(args) or ""):
            reviewers.escalation("o/r", 7, "abc123")
        self.assertEqual(calls[0][:3], ("api", "--paginate", "repos/o/r/pulls/7/reviews"))

    def test_a_host_reported_outage_requires_every_reviewer_on_the_current_head(self):
        with patch.object(sys, "stdin", StringIO(json.dumps({"review": REQUEST}))), \
             patch.object(sys, "stdout", new_callable=StringIO) as out:
            self.assertEqual(dispatch.main("tunnel"), 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["required"], result["head"]), (EVERYONE, "abc123"))
        self.assertEqual((result["blocked_rounds"], result["next"]), (0, "fix"))
        self.assertIn("Mini Jev SSH tunnel is unavailable", result["reason"])
        self.network.assert_not_called()

    @patch.dict("os.environ", {"TYPESAFE_API_KEY": "fixture-only", "JEV_ENDPOINT": "http://127.0.0.1:21057/v1/systemone"})
    def test_review_calls_store_nothing_from_the_pr(self):
        self.network.return_value = answers(cost=("yes", 0.9))
        self.plan()
        self.assertEqual(list(dispatch.CASES_DIR.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
