from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import rules


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.checkout = Path(self.enterContext(TemporaryDirectory()))
        (self.checkout / "agents.yaml").write_text("schemaVersion: 2\n")
        (self.checkout / "tessl.json").write_text("{}\n")
        self.ran = []
        self.envs = []

    def installers(self, fail=None):
        """Stand in for acr and tessl: record the order, append to the manifest as acr does, render AGENTS.md."""
        def run(command, cwd, **kwargs):
            self.ran.append(command[0])
            self.envs.append(kwargs["env"])
            if command[0] == "acr":
                with open(Path(cwd) / "agents.yaml", "a") as manifest:
                    manifest.write("freshness: install\n")
                (Path(cwd) / "AGENTS.md").write_text("rules\n")
            if command[0] == fail:
                raise subprocess.CalledProcessError(
                    1, command, "", f"{fail} install: cannot reach github.com\nReport persistent failures at x\n")
            return subprocess.CompletedProcess(command, 0, "", "")
        return patch.object(rules.subprocess, "run", side_effect=run)

    def test_every_declared_installer_runs_acr_first_and_the_manifest_is_restored(self):
        with self.installers():
            self.assertEqual(rules.ensure(self.checkout), ["agents.yaml", "tessl.json"])
        self.assertEqual(self.ran, ["acr", "tessl"])
        self.assertEqual((self.checkout / "agents.yaml").read_text(), "schemaVersion: 2\n")

    def test_a_rule_file_removed_since_the_last_install_is_rendered_again(self):
        with self.installers():
            rules.ensure(self.checkout)
        (self.checkout / "AGENTS.md").unlink()
        with self.installers():
            rules.ensure(self.checkout)
        self.assertTrue((self.checkout / "AGENTS.md").exists())

    def test_a_writers_own_manifest_edit_survives_and_gains_no_installer_line(self):
        (self.checkout / "agents.yaml").write_text("schemaVersion: 2\n# the writer's edit\n")
        with self.installers():
            rules.ensure(self.checkout)
        self.assertEqual((self.checkout / "agents.yaml").read_text(), "schemaVersion: 2\n# the writer's edit\n")

    def test_a_failed_install_refuses_the_worker_and_still_restores_the_manifest(self):
        with self.installers(fail="acr"), self.assertRaisesRegex(rules.RulesUnavailable, "cannot reach github.com"):
            rules.ensure(self.checkout)
        self.assertEqual((self.checkout / "agents.yaml").read_text(), "schemaVersion: 2\n")
        self.assertEqual(self.ran, ["acr"])

    def test_installers_run_without_the_route_the_launcher_names(self):
        route = {"TYPESAFE_API_KEY": "key", "HTTPS_PROXY": "route", "SSL_CERT_FILE": "route",
                 "FACTORY_SELECTOR_ROUTE": "TYPESAFE_API_KEY HTTPS_PROXY SSL_CERT_FILE"}
        with patch.dict(rules.os.environ, {**route, "HOME": "/home/x"}), self.installers():
            rules.ensure(self.checkout)
        for env in self.envs:
            self.assertEqual(set(route) & set(env), set())
            self.assertEqual(env["HOME"], "/home/x")

    def test_a_direct_launch_keeps_the_hosts_own_proxy(self):
        host = {"HTTPS_PROXY": "corp", "SSL_CERT_FILE": "/corp.pem"}
        with patch.dict(rules.os.environ, {**host, "TYPESAFE_API_KEY": "key"}), self.installers():
            rules.os.environ.pop("FACTORY_SELECTOR_ROUTE", None)
            rules.ensure(self.checkout)
        for env in self.envs:
            self.assertEqual({name: env.get(name) for name in host}, host)
            self.assertNotIn("TYPESAFE_API_KEY", env)

    def test_a_failure_names_the_cause_ahead_of_the_report_link(self):
        with self.installers(fail="acr"), self.assertRaises(rules.RulesUnavailable) as raised:
            rules.ensure(self.checkout)
        self.assertIn("acr install: cannot reach github.com / Report", str(raised.exception))

    def test_a_checkout_that_declares_no_rules_runs_no_installer(self):
        with TemporaryDirectory() as bare, self.installers():
            self.assertEqual(rules.ensure(bare), [])
        self.assertEqual(self.ran, [])


if __name__ == "__main__":
    unittest.main()
