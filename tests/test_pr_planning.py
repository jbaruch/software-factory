"""Offline coverage for the whole-backlog read-only planning mode."""

from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import jev_fixture  # noqa: E402
from jev_fixture import ok  # noqa: E402

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import dispatch, pr_planning


def item(number, title, *, pull=False, draft=False, body=""):
    row = {"number": number, "title": title, "state": "open", "draft": draft, "body": body}
    if pull:
        row["pull_request"] = {}
    return row


def response(payload, choice, reason):
    chosen = {pr_planning.MATCH: choice, pr_planning.REASON: reason}
    return ok(json.dumps({
        "model": dispatch.JEV_MODEL,
        "answers": {
            name: {"type": "choice", "choice": selected, "confidence": 0.9,
                   "probabilities": {option: float(option == selected) for option in question["criteria"]}}
            for name, question in payload["questions"].items()
            for selected in (chosen[name],)
        },
    }).encode())


REAL_LOAD_JEV_CLIENT = dispatch.load_jev_client
_JEV_LOADER = patch.object(dispatch, "load_jev_client", return_value=jev_fixture.CLIENT)
_CASES_DIR = TemporaryDirectory()
_CASES = patch.object(dispatch, "CASES_DIR", Path(_CASES_DIR.name) / "jev-cases")


def setUpModule():
    _JEV_LOADER.start()
    # Never write replay cases into the real host state.
    _CASES.start()


def tearDownModule():
    _JEV_LOADER.stop()
    _CASES.stop()
    _CASES_DIR.cleanup()


class PlanningTest(unittest.TestCase):
    def invoke(self, *, request=None, outage=None):
        if request is None:
            request = {"plan_pr": {"repo": "example/consumer", "number": 201}}
        with patch.object(sys, "stdin", StringIO(json.dumps(request))), \
             patch.object(sys, "stdout", StringIO()) as output, \
             patch.object(sys, "stderr", StringIO()) as error:
            status = dispatch.main(outage)
        return status, json.loads(output.getvalue()) if output.getvalue() else None, error.getvalue()

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only", "HTTPS_PROXY": "fixture-proxy",
                             "SSL_CERT_FILE": "fixture-ca", "REX_SESSION": ""})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning.subprocess, "run")
    def test_reads_every_page_and_selects_the_shared_delivery_boundary(self, run, opener):
        issues = [
            [item(101, "Move always-loaded API contract rules into their skills"),
             {"number": 203, "pull_request": {}}],
            [item(102, "Fix unrelated runner crash")],
        ]
        pulls = [
            [item(201, "Accept running-late contract references",
                  body="Refs https://github.com/example/Consumer/pull/202\nPart of #101")],
            [item(202, "Accept calendar-charge contract references",
                  body="<!--\nDO-NOT-SEND-TEMPLATE #999\n\n-->\n"
                       "## Summary\nAccept the exact charge reference without the old rule.\n\n"
                       "Part of #101\nDO-NOT-SEND-RAW-BODY"),
             item(203, "Accept Host authority references", draft=True, body="Part of #101"),
             item(204, "Accept Admin heartbeat references", draft=True)],
        ]
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=json.dumps(pages)) for pages in (issues, pulls)]

        def choose(url, body, headers, timeout):
            payload = json.loads(body)
            self.assertNotIn("DO-NOT-SEND-RAW-BODY", json.dumps(payload))
            self.assertNotIn("DO-NOT-SEND-TEMPLATE", json.dumps(payload))
            self.assertEqual(payload["state"]["current"]["links"][0], {
                "repo": "example/consumer", "number": 101, "parent": True,
            })
            linked = payload["state"]["linked_work"]
            self.assertEqual([card["number"] for card in linked], [101, 202])
            self.assertTrue(all(card["candidate"] for card in linked))
            backlog = {row["number"]: row for row in payload["state"]["open_backlog"]}
            self.assertEqual(set(backlog), {102, 203, 204})
            self.assertEqual(list(payload["questions"][pr_planning.MATCH]["criteria"])[:3],
                             ["101", "202", "102"])
            self.assertEqual(backlog[203]["status"], "draft")
            self.assertEqual(linked[1]["summary"], "Accept the exact charge reference without the old rule.")
            self.assertEqual([link["number"] for link in linked[1]["links"]], [101])
            return response(payload, "202", "compatibility")

        opener.side_effect = choose
        status, result, err = self.invoke()
        assert result is not None
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(result["status"], "recommend")
        self.assertEqual(result["candidate"]["url"], "https://github.com/example/consumer/pull/202")
        self.assertIn("compatibility", result["reason"])
        opener.assert_called_once()
        self.assertEqual(run.call_count, 2)
        for call, collection in zip(run.call_args_list, ("issues", "pulls")):
            self.assertEqual(call.args[0], [
                "gh", "api", "--hostname", "github.com",
                f"/repos/example/consumer/{collection}?state=open&per_page=100", "--paginate", "--slurp",
            ])
            for name in ("TYPESAFE_API_KEY", "HTTPS_PROXY", "SSL_CERT_FILE"):
                self.assertNotIn(name, call.kwargs["env"])

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_unfiled_work_can_stay_separate_or_hand_back_uncertainty(self, github, opener):
        github.return_value = [[item(202, "A separate release boundary", pull=True)]]
        request = {"plan_pr": {"repo": "example/consumer", "scope": "Fix the build error"}}
        for choice in ("keep_separate", "not_sure"):
            with self.subTest(choice=choice):
                opener.side_effect = lambda url, body, headers, timeout: response(
                    json.loads(body), choice, "not_sure"
                )
                status, result, err = self.invoke(request=request)
                assert result is not None
                self.assertEqual((status, result["status"], err), (0, choice, ""))
                self.assertNotIn("candidate", result)

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_delivery_evidence_reaches_jev_for_ordered_changes(self, github, opener):
        github.side_effect = [
            [[item(101, "Give the host safe browser ownership")]],
            [[item(202, "Switch the standing inbox consumers", body=(
                "## Summary\nReuse a host-held inventory.\n\nPart of #101\n\n"
                "```text\n## Rollout\nDO-NOT-SEND-FENCED-EXAMPLE\n```\n"
                "~~~~markdown\n## Rollout\nDO-NOT-SEND-TILDE-EXAMPLE\n~~~\n"
                "## Rollout\nDO-NOT-SEND-AFTER-SHORT-FENCE\n````\n"
                "## Verification\nDO-NOT-SEND-AFTER-WRONG-CHARACTER\n  ~~~~~ \n"
                "## Verification\nVerify the new standing bindings and paired consumer.\n\n"
                "## Rollout\nCut over only after the host and runner task-tab path has been verified live.\n"
                "## Notes\nDO-NOT-SEND-LATER-NOTES"
            ))]],
        ]
        scope = (
            "Part of #101. Ship task-owned browser tabs first. Verify the matching host and runner live "
            "before switching standing inbox consumers."
        )

        def choose(url, body, headers, timeout):
            payload = json.loads(body)
            self.assertEqual(payload["state"]["current"]["scope"], scope)
            candidate = payload["state"]["open_backlog"][0]
            self.assertIn("Cut over only after", candidate["delivery"])
            self.assertIn("paired consumer", candidate["delivery"])
            self.assertNotIn("DO-NOT-SEND", json.dumps(payload))
            instructions = payload["questions"][pr_planning.MATCH]["instructions"]
            self.assertIn("A prerequisite is not a reason to combine", instructions)
            return response(payload, "keep_separate", "not_sure")

        opener.side_effect = choose
        status, result, err = self.invoke(request={"plan_pr": {"repo": "example/consumer", "scope": scope}})
        assert result is not None
        self.assertEqual((status, result["status"], err), (0, "keep_separate", ""))
        opener.assert_called_once()

    def test_unclosed_fence_cannot_supply_summary_links_or_delivery_evidence(self):
        record = pr_planning.card(
            item(202, "Example", body="~~~markdown\n## Rollout\nExample prose.\nRefs #101\n"),
            repo="example/consumer", pull=True,
        )
        self.assertEqual((record["summary"], record["delivery"], record["links"]), ("", "", []))

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_rejects_an_unlisted_item_without_retry(self, github, opener):
        github.side_effect = [[[item(201, "Current task"), item(202, "Adjacent task")]], [[]]]
        opener.side_effect = lambda url, body, headers, timeout: response(
            json.loads(body), "9999", "compatibility"
        )
        status, result, err = self.invoke()
        assert result is not None
        self.assertEqual((status, result["status"]), (1, "unavailable"))
        self.assertIn("Continue PR planning", err)
        opener.assert_called_once()

    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_host_outage_keeps_its_original_reason_without_reads(self, github, opener):
        status, result, err = self.invoke(outage="tunnel")
        assert result is not None
        self.assertEqual((status, result["status"]), (1, "unavailable"))
        self.assertIn("SSH tunnel", result["reason"])
        self.assertEqual(len(err.splitlines()), 1)
        github.assert_not_called()
        opener.assert_not_called()

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_no_shortlist_when_the_full_open_backlog_exceeds_the_jev_limit(self, github, opener):
        github.side_effect = [[[item(number, f"Open work {number}")
                                for number in range(1, pr_planning.MAX_CANDIDATES + 2)]], [[]]]
        status, result, _ = self.invoke(request={"plan_pr": {"repo": "example/repo", "scope": "A correction"}})
        assert result is not None
        self.assertEqual((status, result["status"]), (1, "unavailable"))
        self.assertIn("full open backlog", result["reason"])
        opener.assert_not_called()

    @patch.object(pr_planning, "github")
    def test_invalid_repo_is_rejected_before_any_read(self, github):
        status, result, error = self.invoke(request={"plan_pr": {"repo": "other/../path", "number": 201}})
        self.assertEqual((status, result), (2, None))
        self.assertIn("owner/repository", error)
        github.assert_not_called()

    @patch.dict(os.environ, {"TYPESAFE_API_KEY": "fixture-only"})
    @patch.object(jev_fixture, "NETWORK")
    @patch.object(pr_planning, "github")
    def test_parent_links_add_exact_cross_repo_context_without_neighbor_scanning(self, github, opener):
        github.side_effect = [
            [[item(101, "One compatibility migration", body=(
                "Depends on https://github.com/Example/Provider/pull/202\n"
                "Refs example/provider#202\nRefs #99"
            )), item(105, "Unrelated backlog task")]],
            [[item(201, "Accept migrated references", body="Part of #101")]],
            item(202, "Remove the old requirement after consumer upgrade", pull=True),
            item(202, "Remove the old requirement after consumer upgrade",
                 body="Part of https://github.com/other/repo/issues/303"),
            {**item(99, "Earlier compatible release"), "state": "closed"},
        ]

        def choose(url, body, headers, timeout):
            payload = json.loads(body)
            linked = payload["state"]["linked_work"]
            self.assertEqual([(row["repo"], row["number"], row["candidate"]) for row in linked], [
                ("example/consumer", 101, True), ("example/provider", 202, False),
                ("example/consumer", 99, False),
            ])
            self.assertEqual(set(payload["questions"][pr_planning.MATCH]["criteria"]),
                             {"101", "105", "keep_separate", "not_sure"})
            return response(payload, "keep_separate", "not_sure")

        opener.side_effect = choose
        status, result, err = self.invoke(request={"plan_pr": {"repo": "example/consumer", "number": 201}})
        assert result is not None
        self.assertEqual((status, result["status"], err), (0, "keep_separate", ""))
        self.assertEqual([call.args[0] for call in github.call_args_list], [
            "/repos/example/consumer/issues?state=open&per_page=100",
            "/repos/example/consumer/pulls?state=open&per_page=100",
            "/repos/example/provider/issues/202", "/repos/example/provider/pulls/202",
            "/repos/example/consumer/issues/99",
        ])


if __name__ == "__main__":
    unittest.main()
