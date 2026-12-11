from datetime import datetime
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from skills.factory import native_routes as native


CST = ZoneInfo("America/Chicago")
READ_AT = datetime(2024, 12, 7, 10, tzinfo=CST)


class NativeRouteTest(unittest.TestCase):
    def test_claude_windows_stay_distinct(self):
        reading = native.claude_reading(
            "Current session\n████   73% used\nResets Dec 7 at 1:30pm (America/Chicago)\n\n"
            "Current week (all models)\n░   7% used\nResets Dec 12 at 4pm (America/Chicago)\n\n"
            "Current week (Fable)\n░   0% used\nResets Dec 12 at 4pm (America/Chicago)\n",
            now=READ_AT,
        )
        assert reading is not None
        self.assertEqual(reading["Current session"]["remaining_pct"], 27)
        self.assertEqual(reading["Current week (all models)"]["remaining_pct"], 93)
        self.assertEqual(reading["Current week (Fable)"]["remaining_pct"], 100)

    def test_grok_reads_the_included_weekly_allowance_not_session_tokens(self):
        screen = ("Context usage 13%\n│ Weekly limit (SuperGrok) │\n│   │\n│ ███  21.5% │\n"
                  "│ Resets: December 9, 10:40 │\nSession usage: no model calls yet")
        reading = native.grok_reading(screen, now=READ_AT)
        assert reading is not None
        self.assertEqual(reading["windows"][0]["remaining_pct"], 78.5)
        self.assertEqual(reading["windows"][0]["reset_at"], "2024-12-09T10:40:00-06:00")

    def test_native_date_uses_the_host_year_and_handles_new_year_without_guessing(self):
        at = datetime(2024, 12, 31, 13, tzinfo=CST)
        row = "│ Weekly limit (SuperGrok) │\n│ ███ 21% │\n│ Resets: {} │\n"
        reading = native.grok_reading(row.format("January 2, 10:40"), now=at)
        assert reading is not None
        self.assertEqual(reading["windows"][0]["reset_at"], "2025-01-02T10:40:00-06:00")
        self.assertIsNone(native.grok_reading(row.format("February 1, 10:40"), now=at))
        self.assertIsNone(native.grok_reading(row.format("in three days"), now=at))

    def test_native_reset_rejects_extra_content_on_the_same_row(self):
        grok = "Weekly limit (SuperGrok)\n21%\nResets: December 9, 10:40 unexpected\n"
        claude = "Current week (all models)\n7% used\nResets Dec 12 at 4pm (America/Chicago) unexpected\n"
        self.assertIsNone(native.grok_reading(grok, now=READ_AT))
        self.assertIsNone(native.claude_reading(claude, now=READ_AT))

    @patch.object(native, "output")
    def test_probe_closes_its_pane_without_answering_a_trust_prompt(self, output):
        output.side_effect = [
            json.dumps({"window_id": "owned", "block_ids": ["block"]}),
            "Do you trust the contents of this directory?", "",
        ]
        with self.assertRaisesRegex(native.Unavailable, "existing trusted"):
            native.usage_panel("grok", "grok", "/", {}, "test", native.grok_reading)
        self.assertEqual(
            [call.args[0][:3] for call in output.call_args_list],
            [["rex", "window", "new"], ["rex", "capture", "-s"], ["rex", "window", "close"]],
        )
        self.assertEqual(output.call_args.args[0][-1], "owned")

    @patch.object(native, "output")
    def test_quota_pane_with_a_malformed_block_list_is_still_closed(self, output):
        output.side_effect = [json.dumps({"window_id": "owned", "block_ids": []}), ""]
        with self.assertRaises(ValueError):
            native.usage_panel("grok", "grok", "/", {}, "test", native.grok_reading)
        self.assertEqual(output.call_args.args[0], ["rex", "window", "close", "-s", "test", "owned"])

    @patch.object(native, "output")
    def test_agy_efforts_use_the_single_native_gemini_pool(self, output):
        output.side_effect = [
            "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
            "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n",
            json.dumps({"status": "SUCCESS", "num_turns": 0,
                        "response": "Gemini Models\tWeekly Limit Remaining\t97.28%\t2024-12-13T01:29:40Z\n"}),
        ]
        pools, models = native.agy("agy", "/", {}, "test")
        self.assertEqual([model[1:3] for model in models], [("low", "gemini"), ("medium", "gemini")])
        self.assertEqual(pools["gemini"]["windows"][0]["remaining_pct"], 97.28)
        self.assertEqual(set(dict(native.profiles("agy", "agy"))), {"read", "write"})

    def test_every_editing_provider_offers_a_writer(self):
        writers = {provider: {access for access, _ in native.profiles(provider, provider)} & {"write", "write-shell"}
                   for provider in native.PROVIDERS}
        self.assertEqual(writers, {"codex": {"write-shell"}, "claude": {"write", "write-shell"},
                                   "grok": {"write"}, "agy": {"write"}})

    def test_claude_shell_writer_runs_in_the_closed_sandbox(self):
        profiles = dict(native.profiles("claude", "claude"))
        self.assertIn("Read,Glob,Grep", profiles["read"])
        for command in profiles.values():
            self.assertIn("--strict-mcp-config", command)
            self.assertNotIn("--mcp-config", command)
            self.assertEqual(command[command.index("--setting-sources") + 1], "")
        self.assertIn("Read,Glob,Grep,Edit,Write", profiles["write"])
        self.assertNotIn("--settings", profiles["write"])
        shell = profiles["write-shell"]
        self.assertIn("Read,Glob,Grep,Edit,Write,Bash", shell)
        self.assertEqual(json.loads(shell[shell.index("--settings") + 1]),
                         {"sandbox": {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True,
                                      "allowUnsandboxedCommands": False}})

    def test_grok_file_writer_denies_the_shell(self):
        write = dict(native.profiles("grok", "grok"))["write"]
        self.assertEqual(write[write.index("--sandbox") + 1], "workspace")
        self.assertEqual(write[write.index("--deny") + 1], "Bash")

    def test_providers_without_names_only_those_missing_the_access(self):
        self.assertEqual(native.providers_without("write-shell"), ["grok", "agy"])
        self.assertEqual(native.providers_without("write"), ["codex"])

    def test_codex_offers_its_actual_shell_based_profiles(self):
        profiles = dict(native.profiles("codex", "codex"))
        self.assertEqual(set(profiles), {"read-shell", "write-shell"})
        self.assertIn("read-only", profiles["read-shell"])
        self.assertIn("workspace-write", profiles["write-shell"])
        self.assertTrue(all("--ephemeral" in command for command in profiles.values()))

    @patch.object(native, "output")
    def test_agy_rejects_a_placeholder_reset_in_the_provider_probe(self, output):
        output.side_effect = [
            "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n",
            json.dumps({"status": "SUCCESS", "num_turns": 0,
                        "response": "Gemini Models\tWeekly Limit Remaining\t100%\tNot available\n"}),
        ]
        with self.assertRaisesRegex(native.Unavailable, "not an ISO timestamp"):
            native.agy("agy", "/", {}, "test")
