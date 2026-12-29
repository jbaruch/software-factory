from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import closeout


# A fixed sweep clock: fixtures are dated against it, never against the live clock.
NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                   check=True, capture_output=True)


class CloseoutTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        state = self.home / ".local/state/software-factory"
        roots = {"WORKTREES": self.home / ".worktrees", "STATE": state, "READERS": state / "readers",
                 "SCRATCH": state / "scratch", "BACKUPS": state / "backups",
                 "NEVER": (self.home / "Library/CloudStorage", self.home / "Library/Mobile Documents")}
        roots["HOME"] = self.home
        # No coding-policy beside Factory unless a test installs one.
        roots["HERE"] = self.home / "repo/skills/factory"
        for name, value in roots.items():
            self.enterContext(patch.object(closeout, name, value))
        (self.home / ".worktrees").mkdir()
        self.enterContext(patch.object(closeout, "busy", return_value=False))

    def run_main(self, *argv):
        with patch.object(sys, "stdout", new_callable=__import__("io").StringIO) as out:
            code = closeout.main(list(argv))
        return code, json.loads(out.getvalue())

    def reader(self, task="audit"):
        code, result = self.run_main("reader-dir", task)
        self.assertEqual(code, 0)
        path = Path(result["path"])
        (path / ".factory-input").mkdir()
        (path / ".factory-input" / "audit-1.log").write_text("evidence\n")
        return path

    def test_reader_directories_are_marked_private_unique_and_outside_the_worktree_root(self):
        with patch.object(closeout, "datetime", wraps=datetime) as clock, \
             patch.object(closeout.secrets, "token_hex", side_effect=["aaaaaa", "bbbbbb"]):
            clock.now.return_value = NOW
            path, again = self.reader(), self.reader()
        self.assertEqual(path.parent, closeout.READERS)
        self.assertEqual((path.name, again.name), ("audit-20261216T120000-aaaaaa", "audit-20261216T120000-bbbbbb"))
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual((closeout.read_marker(path) or {}).get("kind"), "reader")
        with patch.object(sys, "stderr", new_callable=__import__("io").StringIO):
            self.assertEqual(closeout.main(["reader-dir", "../escape"]), 2)

    def test_task_closeout_archives_first_and_restore_brings_it_back(self):
        path = self.reader()
        code, result = self.run_main("task", str(path))
        self.assertEqual(code, 0)
        self.assertFalse(path.exists())
        archive = Path(result["archive"])
        self.assertEqual(archive.parent.parent, closeout.BACKUPS)
        self.assertEqual(closeout.BACKUPS.stat().st_mode & 0o777, 0o700)
        manifest = json.loads(archive.with_suffix("").with_suffix(".json").read_text())
        self.assertEqual((manifest["schema_version"], manifest["sources"]), (1, [str(path)]))
        self.assertEqual(manifest["markers"][str(path)]["task"], "audit")
        self.assertEqual(self.run_main("backups")[1]["backups"][0]["archive"], str(archive))

        self.assertEqual(self.run_main("restore", str(archive))[0], 0)
        self.assertEqual((path / ".factory-input" / "audit-1.log").read_text(), "evidence\n")
        code, result = self.run_main("restore", str(archive))
        self.assertEqual(code, 1)
        self.assertIn("would overwrite", result["kept"])

    def test_an_unmarked_directory_needs_the_operator_to_name_it(self):
        legacy = self.home / ".worktrees" / "jev-audit"
        (legacy / ".factory-input").mkdir(parents=True)
        code, result = self.run_main("task", str(legacy))
        self.assertEqual(code, 1)
        self.assertIn("--adopt", result["kept"])
        self.assertTrue(legacy.exists())
        self.assertEqual(self.run_main("task", str(legacy), "--adopt")[0], 0)
        self.assertFalse(legacy.exists())

    def test_a_worktree_keeps_its_files_and_loses_only_factory_input_and_a_node_modules_link(self):
        worktree = self.linked_worktree()
        (worktree / "app.py").write_text("print()\n")
        closeout.mark(worktree / ".factory-input", "worker-input", "fix-1")
        shared = self.home / "Projects/app/node_modules"
        shared.mkdir(parents=True)
        (shared / "dep.js").write_text("x\n")
        (worktree / "node_modules").symlink_to(shared)

        code, result = self.run_main("task", str(worktree))

        self.assertEqual(code, 0)
        self.assertEqual(sorted(path.name for path in worktree.iterdir()), [".git", "app.py"])
        # The link went; what it pointed to did not.
        self.assertTrue((shared / "dep.js").exists())
        with tarfile.open(result["archive"]) as tar:
            link, = [member for member in tar.getmembers() if member.name.endswith("node_modules")]
        self.assertTrue(link.issym())

    def linked_worktree(self):
        """A linked worktree in the worktree root: its .git is a file pointing at the main repository."""
        main = self.home / "Projects/feature"
        main.mkdir(parents=True)
        git("init", "-q", cwd=main)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        worktree = self.home / ".worktrees" / "feature"
        git("worktree", "add", "-q", "-b", "feature", str(worktree), cwd=main)
        return worktree

    def clone_chain(self):
        """A GitHub-like repository, a local checkout cloned from it, and a standalone clone of that checkout in the
        worktree root, as a worker's `git clone --shared` leaves one."""
        github = self.home / "github/app"
        github.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=github)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=github)
        checkout = self.home / "Projects/app"
        git("clone", "-q", str(github), str(checkout), cwd=self.home)
        clone = self.home / ".worktrees" / "app-gates.abc123"
        git("clone", "-q", "--shared", str(checkout), str(clone), cwd=self.home)
        return github, checkout, clone

    def test_a_standalone_clone_its_upstream_holds_goes_whole(self):
        _, _, clone = self.clone_chain()
        (clone / "node_modules").symlink_to(self.home)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 0)
        self.assertFalse(clone.exists())
        with tarfile.open(result["archive"]) as tar:
            self.assertTrue(any(member.name.endswith("app-gates.abc123/.git/HEAD") for member in tar.getmembers()))

    def test_a_clone_branch_only_the_github_origin_holds_still_counts_as_held(self):
        github, _, clone = self.clone_chain()
        git("checkout", "-q", "-b", "fix/cards", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "pushed to GitHub, never to the local checkout", cwd=clone)
        git("push", "-q", str(github), "fix/cards", cwd=clone)
        self.assertEqual(self.run_main("task", str(clone), "--adopt")[0], 0)
        self.assertFalse(clone.exists())

    def test_a_clone_with_work_nothing_else_holds_is_kept_and_says_which(self):
        _, _, clone = self.clone_chain()
        git("checkout", "-q", "-b", "fix/cards", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "local only", cwd=clone)
        git("checkout", "-q", "-", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertRegex(result["kept"],
                         r"standalone clone and no upstream branch holds refs/heads/fix/cards \([0-9a-f]{8}\)$")
        self.assertTrue(clone.exists())
        self.assertFalse(closeout.BACKUPS.exists())

    def test_a_stash_or_tag_holding_unique_commits_keeps_the_clone(self):
        _, _, clone = self.clone_chain()
        (clone / "notes.md").write_text("stashed work\n")
        git("add", "notes.md", cwd=clone)
        git("stash", "-q", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("stash@{0}", result["kept"])
        git("stash", "drop", "-q", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "tagged only", cwd=clone)
        git("tag", "-a", "-m", "release", "v1", cwd=clone)
        git("reset", "-q", "--hard", "HEAD~1", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("refs/tags/v1 (", result["kept"])

    def test_notes_or_a_custom_ref_holding_unique_commits_keeps_the_clone(self):
        _, _, clone = self.clone_chain()
        git("notes", "add", "-m", "only here", "HEAD", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("refs/notes/commits (", result["kept"])
        git("update-ref", "-d", "refs/notes/commits", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "parked", cwd=clone)
        git("update-ref", "refs/factory/parked", "HEAD", cwd=clone)
        git("reset", "-q", "--hard", "HEAD~1", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("refs/factory/parked (", result["kept"])

    def test_a_stale_remote_tracking_ref_holding_the_only_copy_keeps_the_clone(self):
        _, checkout, clone = self.clone_chain()
        git("checkout", "-q", "-b", "gone", cwd=checkout)
        git("commit", "-q", "--allow-empty", "-m", "only on a deleted branch", cwd=checkout)
        git("fetch", "-q", "origin", cwd=clone)
        git("checkout", "-q", "main", cwd=checkout)
        git("branch", "-q", "-D", "gone", cwd=checkout)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("refs/remotes/origin/gone (", result["kept"])

    def test_a_broken_clone_is_told_to_repair_itself(self):
        _, _, clone = self.clone_chain()
        (clone / ".git" / "index").write_bytes(b"not an index")
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertRegex(result["kept"], r"git status exited \d+; repair the repository \(git fsck names the damage\)")

    def test_an_unreadable_upstream_is_named_without_its_url_or_output(self):
        _, checkout, clone = self.clone_chain()
        secret = "https://user:token@example.invalid/app.git"
        git("remote", "set-url", "origin", secret, cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertRegex(result["kept"], r"could not be compared with its upstream: git ls-remote exited \d+; "
                                         r"check the clone's origin, its network access and any credentials")
        self.assertNotIn("token", result["kept"])

    def test_an_origin_that_reads_like_an_option_never_runs(self):
        _, _, clone = self.clone_chain()
        marker = self.home / "ran"
        git("config", "remote.origin.url", f"--upload-pack=touch {marker}", cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("git ls-remote exited", result["kept"])
        self.assertFalse(marker.exists())

    def test_a_relative_local_origin_resolves_from_the_clone(self):
        github, checkout, clone = self.clone_chain()
        git("checkout", "-q", "-b", "fix/cards", cwd=clone)
        git("commit", "-q", "--allow-empty", "-m", "pushed to GitHub only", cwd=clone)
        git("push", "-q", str(github), "fix/cards", cwd=clone)
        git("remote", "set-url", "origin", os.path.relpath(checkout, clone), cwd=clone)
        self.assertEqual(self.run_main("task", str(clone), "--adopt")[0], 0)

    def test_a_broken_local_origin_is_reported_not_skipped(self):
        _, checkout, clone = self.clone_chain()
        (checkout / ".git" / "config").write_text("[broken\n")
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("could not be compared with its upstream: git remote exited", result["kept"])

    def test_a_clone_with_uncommitted_work_or_linked_worktrees_is_kept(self):
        _, _, clone = self.clone_chain()
        (clone / "notes.md").write_text("unsaved\n")
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("1 uncommitted change(s)", result["kept"])
        (clone / "notes.md").unlink()
        git("worktree", "add", "-q", str(self.home / "linked"), cwd=clone)
        code, result = self.run_main("task", str(clone), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("other worktrees are linked to it", result["kept"])

    def test_credential_names_go_to_review_without_an_archive(self):
        path = self.reader()
        (path / ".factory-input" / "prod.env").write_text("never read\n")
        (path / "deploy.p12").write_bytes(b"\0")
        (path / ".env.example").write_text("FOO=\n")
        code, result = self.run_main("task", str(path))
        self.assertEqual(code, 1)
        self.assertIn("deploy.p12", result["kept"])
        self.assertNotIn(".env.example", result["kept"])
        self.assertTrue(path.exists())
        self.assertFalse(closeout.BACKUPS.exists())

    def test_package_trees_and_setup_entries_are_not_mistaken_for_credentials_or_work(self):
        path = self.reader()
        certifi = path / "venv/lib/python3.11/site-packages/pip/_vendor/certifi"
        certifi.mkdir(parents=True)
        (certifi / "cacert.pem").write_text("public CA bundle\n")
        origin = self.home / "origin"
        origin.mkdir()
        git("init", "-q", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
        clone = path / ".factory-input" / "integration.abc123"
        git("clone", "-q", "--shared", str(origin), str(clone), cwd=path)
        (clone / ".tessl").mkdir()
        (clone / ".tessl" / "RULES.md").write_text("installed\n")
        (clone / "node_modules").symlink_to(origin)

        self.assertEqual(self.run_main("task", str(path))[0], 0)
        self.assertFalse(path.exists())

    def test_a_nested_clone_with_unsaved_work_keeps_its_directory(self):
        path = self.reader()
        origin = self.home / "origin"
        origin.mkdir()
        git("init", "-q", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
        clone = path / ".factory-input" / "integration.abc123"
        git("clone", "-q", "--shared", str(origin), str(clone), cwd=path)
        git("commit", "-q", "--allow-empty", "-m", "local only", cwd=clone)

        code, result = self.run_main("task", str(path))
        self.assertEqual(code, 1)
        self.assertIn("1 commit(s) its origin does not hold", result["kept"])

        git("push", "-q", "origin", "HEAD:refs/heads/saved", cwd=clone)
        git("fetch", "-q", cwd=clone)
        self.assertEqual(self.run_main("task", str(path))[0], 0)
        self.assertFalse(path.exists())

    def test_paths_outside_factory_roots_or_in_icloud_are_refused(self):
        for target in (self.home / "Projects/app", self.home / "Library/Mobile Documents/notes"):
            target.mkdir(parents=True)
            with self.subTest(target=target):
                code, result = self.run_main("task", str(target), "--adopt")
                self.assertEqual(code, 1)
                self.assertTrue(target.exists())
        cloud = self.home / "Library/CloudStorage/Drive"
        cloud.mkdir(parents=True)
        link = self.home / ".worktrees" / "drive"
        link.symlink_to(cloud)
        code, result = self.run_main("task", str(link), "--adopt")
        self.assertEqual(code, 1)
        self.assertIn("iCloud", result["kept"])
        self.assertTrue(cloud.exists())

    def test_worker_closeout_retires_the_attempt_and_its_scratch_after_it_settles(self):
        checkout = self.home / ".worktrees" / "feature"
        folder = checkout / ".factory-input"
        folder.mkdir(parents=True)
        for suffix in ("log", "brief", "survivors"):
            (folder / f"fix-1.{suffix}").write_text(suffix)
        (folder / "fix-2.log").write_text("another attempt")
        (folder / "fix-1.x-1.log").write_text("worker fix-1.x, whose ID starts the same")
        scratch = closeout.mark(closeout.scratch_dir(checkout, "fix-1"), "scratch", "fix")
        (scratch / "clone-notes.txt").write_text("tmp")

        code, result = self.run_main("worker", str(folder / "fix-1.exit"))
        self.assertEqual(code, 1)
        self.assertIn("has not settled", result["kept"])

        (folder / "fix-1.exit").write_text("0\n")
        with patch.object(closeout.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "", "")) as rex:
            code, result = self.run_main("worker", str(folder / "fix-1.exit"), "--session", "s", "--window", "w")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["fix-1.x-1.log", "fix-2.log"])
        self.assertFalse(scratch.exists())
        self.assertEqual(rex.call_args.args[0], ["rex", "window", "close", "-s", "s", "w"])

    def age(self, *paths, hours=closeout.IDLE_HOURS + 1):
        """Date every file under the paths this many hours before the sweep clock."""
        when = (NOW - timedelta(hours=hours)).timestamp()
        for path in paths:
            for entry in (path, *path.rglob("*")):
                os.utime(entry, (when, when), follow_symlinks=False)

    def test_a_window_that_will_not_close_is_reported_after_the_archive(self):
        folder = self.home / ".worktrees" / "feature" / ".factory-input"
        folder.mkdir(parents=True)
        (folder / "fix-1.exit").write_text("1\n")
        failed = subprocess.CompletedProcess([], 1, "", "server unavailable")
        with patch.object(closeout.subprocess, "run", return_value=failed):
            code, result = self.run_main("worker", str(folder / "fix-1.exit"), "--session", "s", "--window", "w")
        self.assertEqual(code, 1)
        self.assertTrue(Path(result["archive"]).exists())
        self.assertEqual(result["kept"], "Rex window w may still be open: server unavailable. Close it by hand")

    def test_notes_marks_a_task_worktree_input_for_the_sweep(self):
        main = self.home / "Projects/app"
        main.mkdir(parents=True)
        git("init", "-q", cwd=main)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        worktree = self.home / ".worktrees" / "app-fix"
        git("worktree", "add", "-q", "-b", "fix", str(worktree), cwd=main)
        code, result = self.run_main("notes", str(worktree))
        self.assertEqual((code, result["path"]), (0, str(worktree / ".factory-input")))
        self.assertEqual((closeout.read_marker(worktree / ".factory-input") or {}).get("kind"), "worker-input")
        (worktree / ".factory-input" / "plan.md").write_text("notes\n")
        status = subprocess.run(["git", "status", "--porcelain"], cwd=worktree, capture_output=True, text=True).stdout
        self.assertEqual(status, "")
        code, result = self.run_main("notes", str(self.home / ".worktrees"))
        self.assertEqual(code, 1)
        self.assertFalse((worktree / ".factory-input" / ".gitignore").exists())

    def test_notes_refuses_a_folder_that_links_outside(self):
        main = self.home / "Projects/app"
        main.mkdir(parents=True)
        git("init", "-q", cwd=main)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        worktree = self.home / ".worktrees" / "app-fix"
        git("worktree", "add", "-q", "-b", "fix", str(worktree), cwd=main)
        outside = self.home / "Projects/outside"
        outside.mkdir()
        (worktree / ".factory-input").symlink_to(outside)
        code, result = self.run_main("notes", str(worktree))
        self.assertEqual(code, 1)
        self.assertIn("is a link", result["kept"])
        self.assertEqual(list(outside.iterdir()), [])

    def test_notes_refuses_a_committed_file_named_like_the_folder(self):
        main = self.home / "Projects/app"
        main.mkdir(parents=True)
        git("init", "-q", cwd=main)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        worktree = self.home / ".worktrees" / "app-fix"
        git("worktree", "add", "-q", "-b", "fix", str(worktree), cwd=main)
        (worktree / ".factory-input").write_text("not a folder\n")
        code, result = self.run_main("notes", str(worktree))
        self.assertEqual(code, 1)
        self.assertIn("is a link or a file", result["kept"])
        exclude = main / ".git" / "info" / "exclude"
        self.assertNotIn("/.factory-input/", exclude.read_text() if exclude.exists() else "")

    def test_notes_on_a_broken_worktree_reports_instead_of_crashing(self):
        worktree = self.home / ".worktrees" / "stale"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: /nowhere/.git/worktrees/stale\n")
        code, result = self.run_main("notes", str(worktree))
        self.assertEqual(code, 1)
        self.assertIn("git metadata could not be read", result["kept"])

    def test_scratch_that_will_not_delete_leaves_the_closeout_retryable(self):
        folder = self.home / ".worktrees" / "feature" / ".factory-input"
        folder.mkdir(parents=True)
        (folder / "fix-1.exit").write_text("0\n")
        scratch = closeout.mark(closeout.scratch_dir(folder.parent, "fix-1"), "scratch", "fix")
        real = closeout.remove
        def stuck(path):
            if path == scratch:
                raise PermissionError(13, "Permission denied")
            return real(path)
        with patch.object(closeout, "remove", side_effect=stuck):
            code, result = self.run_main("worker", str(folder / "fix-1.exit"))
        self.assertEqual(code, 1)
        self.assertIn("could not be deleted (Permission denied)", result["kept"])
        self.assertTrue((folder / "fix-1.exit").exists())

    def test_notes_writes_nothing_through_a_planted_link(self):
        main = self.home / "Projects/app"
        main.mkdir(parents=True)
        git("init", "-q", cwd=main)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        worktree = self.home / ".worktrees" / "app-fix"
        git("worktree", "add", "-q", "-b", "fix", str(worktree), cwd=main)
        victim = self.home / "Projects/app/precious.txt"
        victim.write_text("unrelated work\n")
        (worktree / ".factory-input").mkdir()
        (worktree / ".factory-input" / ".factory-owner.json").symlink_to(victim)
        code, result = self.run_main("notes", str(worktree))
        self.assertEqual(code, 1)
        self.assertIn("is a link", result["kept"])
        self.assertEqual(victim.read_text(), "unrelated work\n")

    def test_two_checkouts_with_the_same_name_get_separate_scratch(self):
        first, second = self.home / ".worktrees" / "fix-2", self.home / "readers" / "fix-2"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        self.assertNotEqual(closeout.scratch_dir(first, "verify-1"), closeout.scratch_dir(second, "verify-1"))
        self.assertTrue(closeout.scratch_dir(first, "verify-1").parent.name.startswith("fix-2-"))

    def test_idle_scratch_reap_missed_is_deleted_without_backup_or_review_exceptions(self):
        scratch = closeout.mark(closeout.SCRATCH / "feature" / "fix-2", "scratch", "fix")
        (scratch / "check").mkdir()
        (scratch / "check" / ".npmrc").write_text("registry=https://example.invalid\n")
        origin = self.home / "origin"
        origin.mkdir()
        git("init", "-q", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
        git("clone", "-q", str(origin), str(scratch / "clone"), cwd=self.home)
        (scratch / "clone" / "edit.txt").write_text("uncommitted\n")
        self.age(scratch)
        report = closeout.sweep(NOW)
        self.assertEqual(report["retired"], [{"path": str(scratch), "archive": None}])
        self.assertFalse(scratch.exists())

    def test_scratch_holding_a_linked_worktree_leaves_no_entry_in_its_repository(self):
        scratch = closeout.mark(closeout.SCRATCH / "feature" / "fix-3", "scratch", "fix")
        origin = self.home / "origin"
        origin.mkdir()
        git("init", "-q", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
        git("worktree", "add", "-q", str(scratch / "worker"), cwd=origin)
        self.age(scratch)
        report = closeout.sweep(NOW)
        self.assertEqual(report["retired"], [{"path": str(scratch), "archive": None}])
        listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=origin, check=True,
                                 capture_output=True, text=True).stdout
        self.assertEqual(listing.count("worktree "), 1)
        self.assertNotIn("prunable", listing)

    def test_an_archived_source_keeps_the_registration_its_restore_needs(self):
        reader = closeout.mark(closeout.READERS / "fix-4", "reader", "fix")
        upstream = self.home / "upstream"
        upstream.mkdir()
        git("init", "-q", cwd=upstream)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=upstream)
        origin = self.home / "origin"
        git("clone", "-q", str(upstream), str(origin), cwd=self.home)
        git("worktree", "add", "-q", "--detach", str(reader / "checkout"), cwd=origin)
        closeout.retire([reader], "test")
        self.assertFalse(reader.exists())
        listing = subprocess.run(["git", "worktree", "list"], cwd=origin, check=True, capture_output=True,
                                 text=True).stdout
        self.assertIn(str(reader / "checkout"), listing)

    def test_a_concurrent_sweep_finishing_the_day_still_counts_and_a_half_done_day_does_not(self):
        stale = closeout.BACKUPS / "2026-11-15"
        stale.mkdir(parents=True)
        real = closeout.shutil.rmtree
        def raced(path, *args, **kwargs):
            real(path)
            raise FileNotFoundError(2, "gone")
        with patch.object(closeout.shutil, "rmtree", side_effect=raced):
            self.assertEqual(closeout.expire_backups(NOW), ([str(stale)], []))
        self.assertFalse(stale.exists())
        stale.mkdir(parents=True)
        with patch.object(closeout.shutil, "rmtree", side_effect=FileNotFoundError(2, "child gone")):
            expired, failures = closeout.expire_backups(NOW)
        self.assertTrue(stale.exists())
        self.assertEqual((expired, len(failures)), ([], 1))

    def test_an_expired_day_that_will_not_delete_is_reported_not_claimed(self):
        stale = closeout.BACKUPS / "2026-11-15"
        stale.mkdir(parents=True)
        with patch.object(closeout.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")):
            report = closeout.sweep(NOW)
        self.assertEqual(report["expired_backups"], [])
        self.assertEqual(report["kept"], [f"{stale}: expired backup not deleted (Permission denied); check its "
                                          "permissions"])

    def test_an_unreadable_manifest_is_reported_not_skipped(self):
        archive = Path(self.run_main("task", str(self.reader()))[1]["archive"])
        (archive.parent / "broken.json").write_text("{not json")
        (archive.parent / "partial.json").write_text('{"schema_version": 1, "reason": "x"}')
        code, result = self.run_main("backups")
        self.assertEqual(code, 1)
        self.assertEqual(len(result["backups"]), 1)
        self.assertEqual(len(result["invalid"]), 2)
        self.assertIn("broken.json", result["invalid"][0])
        self.assertIn("partial.json: missing created_at, reason or sources", result["invalid"][1])

    def test_sweep_retires_only_marked_finished_work_and_reports_the_rest(self):
        done, fresh = self.reader("done"), self.reader("fresh")
        worktree = self.linked_worktree()
        closeout.mark(worktree / ".factory-input", "worker-input", "fix-1")
        self.age(done, worktree / ".factory-input")
        self.age(fresh, hours=1)
        (self.home / ".worktrees" / "jev-audit").mkdir()
        stale = closeout.BACKUPS / "2026-11-15"
        kept = closeout.BACKUPS / "2026-11-17"
        stale.mkdir(parents=True)
        kept.mkdir()

        report = closeout.sweep(NOW)

        self.assertEqual([item["path"] for item in report["retired"]], [str(done)])
        self.assertFalse(done.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(report["kept"], [f"{worktree}: landing unconfirmed: no coding-policy beside Factory or "
                                          "under $HOME ships landed-proof.py; install or update it"])
        self.assertTrue((worktree / ".factory-input").exists())
        self.assertEqual(report["unmarked"], [str(self.home / ".worktrees" / "jev-audit")])
        self.assertEqual(report["expired_backups"], [str(stale)])
        self.assertTrue(kept.exists())

    def test_a_confirmed_landing_retires_the_worktree_factory_files(self):
        worktree = self.linked_worktree()
        closeout.mark(worktree / ".factory-input", "worker-input", "fix-1")
        self.age(worktree / ".factory-input")
        with patch.object(closeout, "landed", return_value=(True, "ancestor of origin/main")):
            report = closeout.sweep(NOW)
        self.assertEqual(len(report["retired"]), 1)
        self.assertFalse((worktree / ".factory-input").exists())
        self.assertTrue((worktree / ".git").exists())

    def test_a_landed_worktree_with_a_live_worker_keeps_its_inputs(self):
        worktree = self.linked_worktree()
        closeout.mark(worktree / ".factory-input", "worker-input", "review-1")
        self.age(worktree / ".factory-input")
        with patch.object(closeout, "landed", return_value=(True, "ancestor")) as landed, \
             patch.object(closeout, "busy", side_effect=lambda path: path == worktree):
            report = closeout.sweep(NOW)
        self.assertEqual(report["retired"], [])
        self.assertTrue((worktree / ".factory-input").exists())
        landed.assert_not_called()

    def install_proof(self, verdict, status=0):
        """Install a stand-in landed-proof.py under the fake $HOME that answers with this verdict."""
        script = self.home.joinpath(".claude", *closeout.LANDED_SCRIPT)
        script.parent.mkdir(parents=True)
        script.write_text(f"import json, sys\nprint(json.dumps({verdict!r}))\nsys.exit({status})\n")
        return script

    def test_only_a_complete_landed_proof_lets_a_worktree_go(self):
        worktree = self.linked_worktree()
        self.assertEqual(closeout.landed(worktree)[0], None)
        script = self.install_proof({"landed": True, "complete": False, "detail": "could not check: merged-pr"})
        self.assertEqual(closeout.landed(worktree), (None, "landed-proof.py could not finish: could not check: merged-pr"))
        script.write_text('import json\nprint(json.dumps({"landed": True, "complete": True, "detail": "ancestor"}))\n')
        self.assertEqual(closeout.landed(worktree), (True, "ancestor"))
        script.write_text('import sys\nprint("fetch origin", file=sys.stderr)\nsys.exit(1)\n')
        self.assertEqual(closeout.landed(worktree), (None, "landed-proof.py exited 1: fetch origin"))
        script.write_text('print("not json")\n')
        self.assertEqual(closeout.landed(worktree), (None, "landed-proof.py printed no JSON verdict"))
        script.write_text('import json\nprint(json.dumps({"landed": False, "complete": True, "detail": "no step"}))\n')
        self.assertEqual(closeout.landed(worktree), (False, "no step"))

    def test_landed_proof_is_found_beside_factory_skill_or_hook_before_home(self):
        home_copy = self.home.joinpath(".claude", *closeout.LANDED_SCRIPT)
        home_copy.parent.mkdir(parents=True)
        home_copy.write_text("")
        for layout in ("skills/acr__jbaruch__software-factory__factory",
                       "hooks/acr__jbaruch__software-factory__factory-session-end"):
            with self.subTest(layout=layout):
                host = self.home / "Projects/app/.claude"
                here = host / layout
                beside = host / "skills" / closeout.LANDED_SKILL / "landed-proof.py"
                beside.parent.mkdir(parents=True, exist_ok=True)
                beside.write_text("")
                with patch.object(closeout, "HERE", here):
                    self.assertEqual(closeout.landed_proof(), beside)
        with patch.object(closeout, "HERE", self.home / "elsewhere/factory"):
            self.assertEqual(closeout.landed_proof(), home_copy)

    def test_landed_proof_is_found_where_tessl_installed_the_projects_coding_policy(self):
        project = self.home / "Projects/nanoclaw"
        tessl = project.joinpath(*closeout.TESSL_RELEASE)
        tessl.parent.mkdir(parents=True)
        tessl.write_text("")
        # Tessl links each host's skill to its plugin folder; the lookup uses the real file.
        (project / ".claude/skills").mkdir(parents=True)
        (project / ".claude/skills/tessl__release").symlink_to(tessl.parent)
        for layout in ("skills/acr__jbaruch__software-factory__factory",
                       "hooks/acr__jbaruch__software-factory__factory-session-end"):
            with self.subTest(layout=layout), patch.object(closeout, "HERE", project / ".claude" / layout):
                self.assertEqual(closeout.landed_proof(), tessl)

    def test_a_linked_landed_proof_is_never_run(self):
        real = self.home / "elsewhere/landed-proof.py"
        real.parent.mkdir()
        real.write_text('import json\nprint(json.dumps({"landed": True, "complete": True}))\n')
        link = self.home.joinpath(".claude", *closeout.LANDED_SCRIPT)
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        self.assertIsNone(closeout.landed_proof())

    def test_the_hook_starts_one_detached_sweep_and_returns(self):
        with patch.object(closeout.subprocess, "Popen") as popen:
            code, result = self.run_main("hook")
        self.assertEqual((code, result), (0, {}))
        self.assertEqual(popen.call_args.args[0][-1], "sweep")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


if __name__ == "__main__":
    unittest.main()
