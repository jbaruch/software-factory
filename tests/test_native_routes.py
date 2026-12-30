from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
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
        self.assertEqual([item["period_hours"] for item in reading.values()], [5, 168, 168])

    def test_claude_code_2_1_345_day_of_window_note_is_read(self):
        # The /usage panel from jbaruch/software-factory#375.
        reading = native.claude_reading(
            "  Current week (all models)\n"
            "  ███████████████████████████████████┃██████▌        85% used\n"
            "  Resets Dec 12 at 4pm (America/Chicago) · day 5 of 7\n\n"
            "  Current week (Fable)\n"
            "  █████                              ┃               10% used\n"
            "  Resets Dec 12 at 4pm (America/Chicago)\n",
            now=READ_AT,
        )
        assert reading is not None
        self.assertEqual(reading["Current week (all models)"]["remaining_pct"], 15)
        self.assertEqual(reading["Current week (Fable)"]["remaining_pct"], 90)

    def test_claude_code_2_1_352_reset_with_its_year_is_read(self):
        # The /usage panel from Claude Code 2.1.352, read late in December: no session window, a dated reset.
        screen = ("  Current week (all models)\n  ██████   40% used\n"
                  "  Resets Jan 2, {} at 4pm (America/Chicago) · day 4 of 7\n")
        now = datetime(2026, 12, 30, 10, tzinfo=CST)
        reading = native.claude_reading(screen.format(2027), now=now)
        assert reading is not None
        self.assertEqual(reading["Current week (all models)"]["remaining_pct"], 60)
        self.assertEqual(reading["Current week (all models)"]["reset_at"], "2027-01-02T16:00:00-06:00")
        # The printed year is used as given, so a stale year reads as a reset in the past.
        self.assertIsNone(native.claude_reading(screen.format(2026), now=now))

    def test_a_reset_further_than_one_period_away_is_unavailable(self):
        now = datetime(2024, 12, 7, 16, tzinfo=CST)
        pools = {"grok": {"windows": [native.window("weekly", 50, "2024-12-14T16:01:00-06:00", 168)]}}
        native.consistent(pools, now)
        pools["grok"]["windows"][0]["reset_at"] = "2024-12-14T16:02:00-06:00"
        with self.assertRaisesRegex(native.Unavailable, "weekly resets further away than its period"):
            native.consistent(pools, now)

    def test_tiers_follow_the_approved_cut_and_leave_legacy_models_untiered(self):
        self.assertEqual([native.model_tier(name) for name in
                          ("fable", "gpt-6.3-astra", "opus", "sonnet", "gemini-4-hydrogen-high", "haiku")],
                         [5, 5, 4, 3, 2, 1])
        self.assertIsNone(native.model_tier("gpt-6-sol"))

    def test_a_window_without_its_reset_is_unavailable(self):
        with self.assertRaisesRegex(native.Unavailable, "reset was not an ISO timestamp"):
            native.window("10080m", 50, native.unix_reset(None), 168)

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
        claude = "Current week (all models)\n7% used\nResets Dec 12 at 4pm (America/Chicago){}\n"
        self.assertIsNone(native.grok_reading(grok, now=READ_AT))
        for extra in (" unexpected", " · unavailable", " · day 5 of 7 extra"):
            with self.subTest(extra=extra):
                self.assertIsNone(native.claude_reading(claude.format(extra), now=READ_AT))

    @patch.object(native, "output")
    def test_probe_closes_its_pane_without_answering_a_trust_prompt(self, output):
        output.side_effect = [
            json.dumps({"window_id": "owned", "block_ids": ["block"]}),
            "Do you trust the contents of this directory?", "",
        ]
        with self.assertRaisesRegex(native.Unavailable, "^/wt is not trusted; run grok there once and trust the folder"):
            native.usage_panel("grok", "grok", "/wt", {}, "test", native.grok_reading)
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
        self.assertEqual(set(dict(native.profiles("agy", "agy"))), set(native.ACCESS_LEVELS))

    def test_every_provider_offers_every_access_level(self):
        for provider in native.PROVIDERS:
            with self.subTest(provider=provider):
                self.assertEqual([access for access, _ in native.profiles(provider, provider)],
                                 list(native.ACCESS_LEVELS))

    def test_file_only_profiles_confine_providers_without_a_tool_list(self):
        codex = dict(native.profiles("codex", "codex"))
        self.assertEqual(codex["read"][codex["read"].index("--sandbox") + 1], "read-only")
        write = codex["write"]
        self.assertEqual(write[write.index("--sandbox") + 1], "workspace-write")
        self.assertEqual([write[i + 1] for i, arg in enumerate(write) if arg == "--disable"],
                         ["shell_tool", "unified_exec"])
        grok = dict(native.profiles("grok", "grok"))["write"]
        self.assertEqual(grok[grok.index("--disallowed-tools") + 1],
                         "run_terminal_cmd,run_terminal_command,monitor,workflow")
        self.assertIn("Bash", [grok[i + 1] for i, arg in enumerate(grok) if arg == "--deny"])
        agy = dict(native.profiles("agy", "agy"))
        for access in ("read", "write"):
            self.assertIn("--sandbox", agy[access])
            self.assertNotIn("--dangerously-skip-permissions", agy[access])

    def test_every_claude_launch_turns_off_claude_in_chrome(self):
        for access, command in native.profiles("claude", "claude"):
            with self.subTest(access=access):
                self.assertIn("--no-chrome", command)

    @patch.object(native, "output")
    def test_quota_pane_passes_provider_flags_to_the_native_cli(self, output):
        output.side_effect = [json.dumps({"window_id": "owned", "block_ids": ["block"]}),
                              "Do you trust the contents of this directory?", ""]
        with self.assertRaises(native.Unavailable):
            native.usage_panel("claude", "claude", "/", {}, "test", native.claude_reading, native.NO_CHROME)
        self.assertEqual(output.call_args_list[0].args[0][-2:], ["claude", "--no-chrome"])

    def test_only_antigravity_puts_the_brief_on_the_command_line(self):
        for provider in native.PROVIDERS:
            for access, command in native.profiles(provider, provider):
                with self.subTest(provider=provider, access=access):
                    self.assertEqual("{brief}" in command, provider == "agy")
        codex = dict(native.profiles("codex", "codex"))["write-shell"]
        self.assertEqual(codex[-1], "-")

    def test_shell_reviewers_launch_like_shell_writers(self):
        for provider in native.PROVIDERS:
            profiles = dict(native.profiles(provider, provider))
            self.assertEqual(profiles["read-shell"], profiles["write-shell"])

    def test_shell_writers_run_without_sandbox_or_prompts(self):
        unconfined = {"codex": "--dangerously-bypass-approvals-and-sandbox", "claude": "--dangerously-skip-permissions",
                      "agy": "--dangerously-skip-permissions"}
        for provider, flag in unconfined.items():
            shell = dict(native.profiles(provider, provider))["write-shell"]
            self.assertIn(flag, shell)
            self.assertNotIn("--sandbox", shell)
            self.assertNotIn("--setting-sources", shell)
        grok = dict(native.profiles("grok", "grok"))["write-shell"]
        self.assertEqual(grok[grok.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(grok[grok.index("--sandbox") + 1], "disabled")

    def test_claude_file_profiles_load_project_rules_without_hooks_or_mcp(self):
        profiles = dict(native.profiles("claude", "claude"))
        self.assertIn("Read,Glob,Grep", profiles["read"])
        self.assertIn("Read,Glob,Grep,Edit,Write", profiles["write"])
        for access in ("read", "write"):
            command = profiles[access]
            self.assertIn("--strict-mcp-config", command)
            self.assertNotIn("--mcp-config", command)
            self.assertEqual(command[command.index("--setting-sources") + 1], "project")
            self.assertEqual(json.loads(command[command.index("--settings") + 1]), {"disableAllHooks": True})

    def test_an_unusable_quota_folder_makes_every_provider_unavailable_with_the_reason(self):
        with TemporaryDirectory() as home:
            blocker = Path(home, "quota")
            blocker.write_text("a file where the folder should be\n")
            with patch.object(native, "QUOTA_WORKSPACE", blocker):
                subscriptions, routes, unavailable = native.discover("test", {"read"}, {"PATH": "/bin"})
        self.assertEqual((subscriptions, routes), ({}, {}))
        self.assertEqual(set(unavailable), set(native.PROVIDERS))
        self.assertIn("cannot create the quota folder", unavailable["grok"])

    def test_grok_reader_denies_mcp_tools(self):
        read = dict(native.profiles("grok", "grok"))["read"]
        self.assertEqual(read[read.index("--deny") + 1], "mcp__*")

    @patch.object(native.shutil, "which", return_value="/bin/codex")
    def test_operator_fit_replaces_the_native_description(self, _which):
        def collect(*_):
            return {"codex": {"snapshot": "Codex", "windows": []}}, [
                ("gpt-6.3-astra", "high", "codex", "Our most capable model."),
                ("gpt-6.2-astra", "high", "codex", "Our most capable model."),
                ("gpt-7-unlisted", "high", "codex", "Native label kept."),
            ]
        def absent(*_):
            raise native.Unavailable("not in this test")
        seen = []
        def collect_where(binary, cwd, *rest):
            seen.append(cwd)
            return collect(binary, cwd, *rest)
        with TemporaryDirectory() as home, patch.object(native, "QUOTA_WORKSPACE", Path(home, "quota")), \
                patch.object(native, "codex", collect_where), patch.object(native, "claude", absent), \
                patch.object(native, "grok", absent), patch.object(native, "agy", absent):
            _, routes, _ = native.discover("test", {"write-shell"}, {"PATH": "/bin", "FACTORY_PROBE_CWD": "/elsewhere"})
            self.assertEqual(seen, [str(Path(home, "quota"))])
        self.assertEqual(routes["codex/gpt-6.3-astra/high/write-shell"]["fit"], native.FITS["gpt-6.3-astra"])
        self.assertTrue(routes["codex/gpt-6.3-astra/high/write-shell"]["fit"].startswith("Strongest overall"))
        self.assertIn("superseded by gpt-6.3-astra", routes["codex/gpt-6.2-astra/high/write-shell"]["fit"])
        self.assertEqual(routes["codex/gpt-7-unlisted/high/write-shell"]["fit"], "Native label kept.")

    def test_ledger_fit_covers_every_effort_of_an_antigravity_model(self):
        self.assertTrue(native.model_fit("fable", "For your toughest challenges").startswith("Close second"))
        for effort in ("low", "xhigh"):
            self.assertEqual(native.model_fit(f"gemini-4-hydrogen-{effort}", "native"), native.FITS["gemini-4-hydrogen"])

    def test_every_codex_launch_is_ephemeral(self):
        profiles = dict(native.profiles("codex", "codex"))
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
