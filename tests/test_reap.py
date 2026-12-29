import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

with patch.object(sys, "dont_write_bytecode", True):
    from skills.factory import reap

LEAVER = """
import subprocess, sys
folder = sys.argv[1]
detached = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
stubborn = subprocess.Popen([sys.executable, "-c",
    "import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path(sys.argv[1]).write_text('ready'); time.sleep(120)", folder + "/ready"])
pathlib = __import__("pathlib")
pathlib.Path(folder, "pids").write_text(f"{detached.pid} {stubborn.pid}")
"""


def alive(pid):
    return reap.alive(pid)


class ReapTest(unittest.TestCase):
    def leave(self, folder, marker):
        """Run a worker command that exits and leaves a setsid child and a SIGTERM-ignoring child behind."""
        env = {**os.environ, "FACTORY_WORKER": marker}
        subprocess.run([sys.executable, "-c", LEAVER, str(folder)], env=env, check=True)
        deadline = time.monotonic() + 10
        while not (folder / "ready").exists():
            self.assertLess(time.monotonic(), deadline, "stubborn child never installed SIG_IGN")
            time.sleep(0.05)
        return [int(pid) for pid in (folder / "pids").read_text().split()]

    def test_stops_detached_and_stubborn_descendants_and_names_them(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        detached, stubborn = self.leave(folder, "fix-1-1-aaaa")
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                     env={**os.environ, "FACTORY_WORKER": "fix-1-1-aaaab"})
        self.addCleanup(bystander.kill)

        code = reap.reap("fix-1-1-aaaa", folder / "survivors", grace=1)

        self.assertEqual(code, 0)
        self.assertFalse(alive(detached))
        self.assertFalse(alive(stubborn))
        self.assertIsNone(bystander.poll())
        report = json.loads((folder / "survivors").read_text())
        self.assertEqual(report["cleanup"], "ran")
        rows = {row["pid"]: row for row in report["processes"]}
        self.assertEqual(set(rows), {detached, stubborn})
        self.assertEqual(rows[detached]["stopped_by"], "TERM")
        self.assertEqual(rows[stubborn]["stopped_by"], "KILL")
        self.assertIn("time.sleep(120)", rows[stubborn]["command"])

    def test_clean_exit_leaves_an_empty_survivors_file(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.assertEqual(reap.reap("nothing-1-1-ffff", folder / "survivors", grace=1), 0)
        self.assertEqual(json.loads((folder / "survivors").read_text()), {"cleanup": "ran", "processes": []})

    def test_usage_error_needs_every_argument(self):
        self.assertEqual(reap.main(["reap.py", "1", "marker"]), 2)
        self.assertEqual(reap.main(["reap.py", "1", "marker", "s", "g", "e"]), 2)

    def watch(self, folder, marker, wrapper, staged=None):
        """Run the watcher as the launcher does and wait for it to publish the exit file."""
        exit_file = folder / "w.exit"
        if staged is not None:
            Path(f"{exit_file}.staged").write_text(staged)
        watcher = subprocess.Popen([sys.executable, "-I", str(Path(reap.__file__)), str(wrapper.pid), marker,
                                    str(folder / "survivors"), str(folder / "w.pgid"), str(exit_file),
                                    str(folder / "scratch")])
        self.addCleanup(watcher.kill)
        wrapper.wait()
        self.assertEqual(watcher.wait(timeout=30), 0)
        return exit_file.read_text()

    def test_launcher_killed_before_staging_status_records_129_and_still_reaps(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        detached, stubborn = self.leave(folder, "gone-1-1-bbbb")
        wrapper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
        self.assertEqual(self.watch(folder, "gone-1-1-bbbb", wrapper), "129\n")
        self.assertFalse(alive(detached))
        self.assertFalse(alive(stubborn))
        self.assertEqual(len(json.loads((folder / "survivors").read_text())["processes"]), 2)

    def test_status_is_published_even_when_reaping_fails(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        exit_file = folder / "w.exit"
        Path(f"{exit_file}.staged").write_text("0\n")
        with patch.object(reap, "tagged", side_effect=subprocess.CalledProcessError(1, "ps")):
            self.assertEqual(reap.settle("x-1-1-dddd", folder / "survivors", None, exit_file), 1)
        self.assertEqual(exit_file.read_text(), "0\n")
        report = json.loads((folder / "survivors").read_text())
        self.assertEqual(report["cleanup"], "failed")
        self.assertIn("CalledProcessError", report["error"])

    def test_a_child_started_during_teardown_is_stopped_too(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        spawner = ("import pathlib, signal, subprocess, sys, time\n"
                   "def respawn(*_):\n"
                   "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],"
                   " start_new_session=True)\n"
                   "    pathlib.Path(sys.argv[1], 'late').write_text(str(child.pid))\n"
                   "    sys.exit(0)\n"
                   "signal.signal(signal.SIGTERM, respawn)\n"
                   "pathlib.Path(sys.argv[1], 'ready').write_text('ready')\n"
                   "time.sleep(120)\n")
        parent = subprocess.Popen([sys.executable, "-c", spawner, str(folder)],
                                  env={**os.environ, "FACTORY_WORKER": "late-1-1-eeee"}, start_new_session=True)
        self.addCleanup(parent.kill)
        deadline = time.monotonic() + 10
        while not (folder / "ready").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertEqual(reap.reap("late-1-1-eeee", folder / "survivors", grace=2), 0)
        late = int((folder / "late").read_text())
        self.assertFalse(alive(late))
        self.assertIn(late, [row["pid"] for row in json.loads((folder / "survivors").read_text())["processes"]])

    def test_a_child_found_through_its_parent_keeps_the_full_grace_period(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        # The parent carries the marker; its detached child does not, and needs 1 s to stop after SIGTERM.
        child = ("import pathlib, signal, sys, time\n"
                 "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(1), pathlib.Path(sys.argv[1], 'clean')"
                 ".write_text('done'), sys.exit(0)))\n"
                 "pathlib.Path(sys.argv[1], 'ready').write_text('ready')\n"
                 "time.sleep(120)\n")
        parent = subprocess.Popen([sys.executable, "-c",
                                   "import subprocess, sys, time\n"
                                   "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], env={},"
                                   " start_new_session=True)\n"
                                   "time.sleep(120)\n", child, str(folder)],
                                  env={**os.environ, "FACTORY_WORKER": "grace-1-1-acac"})
        self.addCleanup(parent.kill)
        deadline = time.monotonic() + 10
        while not (folder / "ready").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertEqual(reap.reap("grace-1-1-acac", folder / "survivors", grace=4), 0)
        self.assertTrue((folder / "clean").exists(), "the child was killed before it finished stopping")
        self.assertEqual(len(json.loads((folder / "survivors").read_text())["processes"]), 2)

    def test_a_late_watcher_keeps_the_status_its_launcher_published(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        exit_file = folder / "w.exit"
        exit_file.write_text("0\n")
        reap.settle("late-2-1-baba", folder / "survivors", None, exit_file)
        self.assertEqual(exit_file.read_text(), "0\n")

    def test_a_process_that_outlives_sigkill_is_reported_alive(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(reap, "tagged", return_value={4242}), \
                patch.object(reap, "describe", return_value={4242: ("00:01", "stuck")}), \
                patch.object(reap, "living", return_value={4242}), patch.object(reap, "stop"):
            self.assertEqual(reap.reap("stuck-1-1-cdcd", folder / "survivors", grace=0), 1)
        self.assertEqual(json.loads((folder / "survivors").read_text()),
                         {"cleanup": "ran", "processes": [
                             {"pid": 4242, "age": "00:01", "stopped_by": "ALIVE", "command": "stuck"}]})

    def test_children_of_a_found_process_are_found_after_its_parent_exits(self):
        listing = "10 1 10 S\n11 10 11 S\n12 11 11 Z\n"
        with patch.object(reap.subprocess, "run") as run, patch.object(reap, "Path") as path:
            path.return_value.__truediv__.return_value.exists.return_value = False
            run.return_value = subprocess.CompletedProcess([], 0, listing)
            self.assertEqual(reap.tagged("none-1-1-0000", known={10}), {10, 11})

    def test_an_empty_staged_status_publishes_129(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        exit_file = folder / "w.exit"
        Path(f"{exit_file}.staged").write_text("")
        reap.settle("empty-1-1-ffff", folder / "survivors", None, exit_file)
        self.assertEqual(exit_file.read_text(), "129\n")

    def test_an_argument_that_reads_like_the_marker_is_not_a_marker(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                                      "FACTORY_WORKER=argv-1-1-abab"])
        self.addCleanup(bystander.kill)
        time.sleep(0.3)
        self.assertNotIn(bystander.pid, reap.tagged("argv-1-1-abab"))

    def test_watcher_publishes_the_staged_status_after_reaping(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        wrapper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
        scratch = folder / "scratch"
        (scratch / "clone").mkdir(parents=True)
        (scratch / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory", "kind": "scratch", "task": "t", "created_at": "x"}))
        (scratch / "clone" / ".npmrc").write_text("registry=https://example.invalid\n")
        self.assertEqual(self.watch(folder, "clean-1-1-cccc", wrapper, staged="3\n"), "3\n")
        self.assertFalse(scratch.exists())
        self.assertFalse(Path(f"{folder / 'w.exit'}.staged").exists())
        self.assertEqual(json.loads((folder / "survivors").read_text()), {"cleanup": "ran", "processes": []})


class DropScratchTest(unittest.TestCase):
    GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def repository(self, path):
        path.mkdir()
        subprocess.run([*self.GIT, "init", "-q"], cwd=path, check=True)
        subprocess.run([*self.GIT, "commit", "-q", "--allow-empty", "-m", "base"], cwd=path, check=True)
        return path

    def scratch(self, root):
        scratch = root / "scratch"
        scratch.mkdir()
        (scratch / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory",
                                                                 "kind": "scratch"}))
        return scratch

    def worktree(self, repo, path):
        subprocess.run([*self.GIT, "worktree", "add", "-q", "--detach", str(path)], cwd=repo, check=True)

    def assertNoEntries(self, repo):
        listing = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo, check=True,
                                 capture_output=True).stdout
        self.assertEqual(listing.count(b"worktree "), 1)
        self.assertNotIn(b"prunable", listing)

    def test_linked_worktrees_in_scratch_leave_no_entry_in_their_repositories(self):
        root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        repo, inner = self.repository(root / "repo"), self.repository(root / "inner")
        scratch = self.scratch(root)
        self.worktree(repo, scratch / "attempt" / "worker")
        (scratch / "attempt" / "worker" / "edit.txt").write_text("uncommitted\n")
        self.worktree(inner, scratch / "attempt" / "worker" / "nested")
        (scratch / "binary").mkdir()
        (scratch / "binary" / ".git").write_bytes(b"gitdir: \xff\0\n")
        (scratch / "garbled").mkdir()
        (scratch / "garbled" / ".git").write_bytes(b"\xff\xfe")
        (scratch / "pipe").mkdir()
        os.mkfifo(scratch / "pipe" / ".git")
        (scratch / "loop").mkdir()
        (scratch / "loop" / "loop").symlink_to("loop")
        (scratch / "loop" / ".git").write_text("gitdir: loop\n")
        self.assertIsNone(reap.drop_scratch(str(scratch)))
        self.assertFalse(scratch.exists())
        self.assertNoEntries(repo)
        self.assertNoEntries(inner)

    def test_an_orphaned_worktree_entry_is_left_to_the_delete(self):
        root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        repo = self.repository(root / "repo")
        scratch = self.scratch(root)
        self.worktree(repo, scratch / "orphan")
        gitdir = Path((scratch / "orphan" / ".git").read_text().removeprefix("gitdir: ").strip())
        subprocess.run(["rm", "-r", str(gitdir)], check=True)
        self.assertIsNone(reap.drop_scratch(str(scratch)))
        self.assertFalse(scratch.exists())

    def test_a_repository_path_that_is_not_utf8_is_still_unregistered(self):
        root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        try:
            repo = self.repository(Path(os.fsdecode(os.fsencode(root) + b"/repo\xff")))
        except OSError as exc:
            self.skipTest(f"this filesystem refuses non-UTF-8 names ({exc.strerror})")
        scratch = self.scratch(root)
        self.worktree(repo, scratch / "worker")
        self.assertIsNone(reap.drop_scratch(str(scratch)))
        self.assertNoEntries(repo)

    def test_a_locked_worktree_inside_another_keeps_its_files(self):
        root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        repo, inner = self.repository(root / "repo"), self.repository(root / "inner")
        scratch = self.scratch(root)
        self.worktree(repo, scratch / "outer")
        locked = scratch / "outer" / "locked"
        subprocess.run([*self.GIT, "worktree", "add", "-q", "--lock", "--detach", str(locked)], cwd=inner, check=True)
        (locked / "edit.txt").write_text("uncommitted\n")
        self.assertIn(str(locked), reap.drop_scratch(str(scratch)) or "")
        self.assertEqual((locked / "edit.txt").read_text(), "uncommitted\n")

    def test_a_locked_worktree_keeps_its_scratch_and_fails_the_cleanup(self):
        root = Path(os.path.realpath(self.enterContext(TemporaryDirectory())))
        repo = self.repository(root / "repo")
        scratch = self.scratch(root)
        subprocess.run([*self.GIT, "worktree", "add", "-q", "--lock", "--detach", str(scratch / "locked")], cwd=repo,
                       check=True)
        problem = reap.drop_scratch(str(scratch))
        self.assertIn(str(scratch / "locked"), problem or "")
        self.assertTrue((scratch / "locked").is_dir())
        self.assertIn(str(scratch / "locked"), subprocess.run(["git", "worktree", "list"], cwd=repo, check=True,
                                                              capture_output=True, text=True).stdout)

    def test_only_a_real_marked_scratch_directory_is_deleted(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        unmarked = root / "unmarked"
        unmarked.mkdir()
        (unmarked / "work.txt").write_text("keep\n")
        reap.drop_scratch(str(unmarked))
        self.assertTrue((unmarked / "work.txt").exists())
        other = root / "other-kind"
        other.mkdir()
        (other / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory",
                                                               "kind": "reader"}))
        reap.drop_scratch(str(other))
        bare = root / "bare-kind"
        bare.mkdir()
        (bare / ".factory-owner.json").write_text(json.dumps({"kind": "scratch"}))
        reap.drop_scratch(str(bare))
        self.assertTrue(bare.exists())
        self.assertTrue(other.exists())
        target = root / "target"
        target.mkdir()
        (target / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory", "kind": "scratch", "task": "t", "created_at": "x"}))
        link = root / "link"
        link.symlink_to(target)
        reap.drop_scratch(str(link))
        self.assertTrue(target.exists())
        self.assertIsNone(reap.drop_scratch(str(target)))
        self.assertFalse(target.exists())

    def test_a_scratch_that_will_not_delete_fails_the_cleanup_the_foreman_reads(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        scratch = root / "scratch"
        scratch.mkdir()
        (scratch / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory",
                                                                 "kind": "scratch"}))
        survivors, exit_file = root / "survivors", root / "w.exit"
        Path(f"{exit_file}.staged").write_text("0\n")
        with patch.object(reap, "reap", return_value=0), \
             patch.object(reap.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")):
            survivors.write_text(json.dumps({"cleanup": "ran", "processes": []}))
            self.assertEqual(reap.settle("m-1-1-aaaa", survivors, None, exit_file, str(scratch)), 1)
        record = json.loads(survivors.read_text())
        self.assertEqual(record["cleanup"], "failed")
        self.assertIn("was not deleted", record["error"])
        self.assertIn("closeout.py worker removes it", record["error"])
        self.assertEqual(exit_file.read_text(), "0\n")

    def test_a_scratch_failure_the_survivors_file_cannot_hold_still_reaches_the_log(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        scratch = root / "scratch"
        scratch.mkdir()
        (scratch / ".factory-owner.json").write_text(json.dumps({"schema_version": 1, "owner": "software-factory",
                                                                 "kind": "scratch"}))
        exit_file = root / "w.exit"
        Path(f"{exit_file}.staged").write_text("0\n")
        with patch.object(reap, "reap", return_value=0), \
             patch.object(reap.shutil, "rmtree", side_effect=PermissionError(13, "Permission denied")), \
             patch.object(reap, "report_scratch", side_effect=OSError(28, "No space left on device")), \
             patch.object(sys, "stderr", new_callable=__import__("io").StringIO) as err:
            self.assertEqual(reap.settle("m-1-1-aaaa", root / "survivors", None, exit_file, str(scratch)), 1)
        self.assertIn("Factory cleanup failed: scratch", err.getvalue())
        self.assertIn("No space left on device", err.getvalue())
        self.assertEqual(exit_file.read_text(), "0\n")


if __name__ == "__main__":
    unittest.main()
