"""Stop every process a finished Factory worker left behind, and record what was stopped.

argv: <wrapper-pid> <marker> <survivors-file> <pgid-file> <exit-file> <scratch-dir>. The worker's launcher starts this
watcher first. It leaves the launcher's terminal session at once, so closing the worker's window cannot stop
it, then waits for the launcher to exit for any reason. It then finds this user's processes that belong to the
worker:
those whose environment holds FACTORY_WORKER=<marker>, those still in the worker's process group
(read from the pgid file), and every descendant of either. macOS hides the environment of its own
/bin binaries, so the group catches those. Sends SIGTERM, waits, then SIGKILLs any still running. Writes the survivors file as
one JSON object: {"cleanup": "ran" | "failed", "processes": [{"pid", "age", "stopped_by", "command"}],
"error"?}, where stopped_by is TERM, KILL, or ALIVE for a process that outlived SIGKILL, and an empty
processes list means nothing was left. Then it deletes the attempt's scratch directory, the worker's TMPDIR, without
a backup (operator decision, 2026-12-17): only a real directory carrying Factory's schema-1 scratch marker. Each
linked worktree inside it is first removed through its repository, so no stale entry stays registered there. A deletion
that fails turns the survivors file to {"cleanup": "failed", "error": ...} with the reason, and the watcher exits 1;
if even that cannot be written, the reason goes to stderr, which the launcher appends to the worker's log. Last, it writes the exit file: the status the launcher staged
in <exit-file>.staged, or 129 when the launcher died first, as when the window was closed. Exits 0 once every
survivor is gone, 1 if one outlived SIGKILL, 2 on a usage error. Matches only the exact marker and group,
never a name or pattern.
"""

from contextlib import suppress
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

GRACE_SECONDS = 5


def processes():
    """Return this user's processes as (pid, ppid, pgid, running) rows from one listing; zombies are not running."""
    table = subprocess.run(["ps", "-U", str(os.getuid()), "-o", "pid=,ppid=,pgid=,stat="],
                           capture_output=True, text=True, check=True).stdout
    rows = (line.split() for line in table.splitlines())
    return [(int(pid), int(ppid), int(pgid), not stat.startswith("Z")) for pid, ppid, pgid, stat in
            (row for row in rows if len(row) == 4)]


def living():
    return {pid for pid, _, _, running in processes() if running}


def tagged(marker, group=None, known=()):
    """Return the running PIDs, other than this one, that carry the worker's marker or group or are already known,
    with all their descendants. One process listing serves every check, however many processes there are."""
    entry = f"FACTORY_WORKER={marker}"
    found = set(known)
    proc = Path("/proc")
    if (proc / "self/environ").exists():
        for path in proc.glob("[0-9]*/environ"):
            try:
                if entry.encode() in path.read_bytes().split(b"\0"):
                    found.add(int(path.parent.name))
            except OSError:
                continue
    else:
        # macOS ps -E appends each process's environment to its command column. Strip the plain command first, so
        # an argument that happens to read like the marker is never taken for it.
        def column(*flags):
            listing = subprocess.run(["/bin/ps", *flags, "-ww", "-U", str(os.getuid()), "-o", "pid=,command="],
                                     capture_output=True, text=True, check=True).stdout
            rows = (line.strip().partition(" ") for line in listing.splitlines())
            return {int(pid): rest for pid, _, rest in rows if pid.isdigit()}
        commands = column()
        for pid, rest in column("-E").items():
            command = commands.get(pid)
            if command is not None and rest.startswith(command) and f" {entry} " in f" {rest[len(command):]} ":
                found.add(pid)
    rows = processes()
    if group and group > 1:
        found |= {pid for pid, _, pgid, _ in rows if pgid == group}
    while True:
        more = {pid for pid, ppid, _, _ in rows if ppid in found and pid not in found}
        if not more:
            break
        found |= more
    running = {pid for pid, _, _, live in rows if live}
    return (found & running) - {os.getpid(), 1}


def describe(pids):
    """Return each PID's age and command before it is stopped."""
    if not pids:
        return {}
    listing = subprocess.run(["ps", "-o", "pid=,etime=,command=", "-p", ",".join(map(str, sorted(pids)))],
                             capture_output=True, text=True, check=False).stdout
    rows = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            rows[int(parts[0])] = (parts[1], parts[2])
    return rows


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers signal 0 until its parent reaps it, but it no longer runs.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return not state.stdout.strip().startswith("Z")


def stop(pids, sig):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def worker_group(pgid_file):
    """Return the worker's process group from the file its launcher wrote, if one exists."""
    try:
        return int(Path(pgid_file).read_text())
    except (OSError, ValueError):
        return None


def reap(marker, survivors_file, pgid_file=None, grace=GRACE_SECONDS):
    group = worker_group(pgid_file) if pgid_file else None
    seen = {}
    deadline = time.monotonic() + grace
    # Rescan through the grace period: a survivor may start another marked process while it stops.
    while True:
        # Keep counting processes already found: one found through a parent drops out of the scan once it exits.
        current = tagged(marker, group, seen)
        new = current - set(seen)
        if new:
            seen.update({pid: ("?", "?") for pid in new})
            seen.update(describe(new))
            stop(new, signal.SIGTERM)
        if not current or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    remaining = tagged(marker, group, seen)
    late = remaining - set(seen)
    seen.update({pid: ("?", "?") for pid in late})
    seen.update(describe(late))
    stop(remaining, signal.SIGKILL)
    time.sleep(0.2)
    # ALIVE marks a process that outlived SIGKILL, so the foreman sees that cleanup failed.
    unstoppable = remaining & living()
    outcome = {pid: "ALIVE" if pid in unstoppable else "KILL" if pid in remaining else "TERM" for pid in seen}
    publish(survivors_file, json.dumps({"cleanup": "ran", "processes": [
        {"pid": pid, "age": seen[pid][0], "stopped_by": outcome[pid], "command": seen[pid][1]} for pid in sorted(seen)
    ]}) + "\n")
    return int(bool(unstoppable))


def publish(path, text):
    """Write a file so that a reader never sees it half written."""
    staging = Path(f"{path}.tmp")
    staging.write_text(text)
    os.replace(staging, path)


def closeout():
    """closeout.py beside this file, loaded by path: the launcher runs this watcher with `python3 -I`. No bytecode
    is written into the installed skill."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("factory_closeout", Path(__file__).with_name("closeout.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"closeout.py is missing beside {__file__}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def drop_scratch(scratch):
    """Delete the attempt's scratch directory if it is a real directory carrying Factory's schema-1 scratch marker
    (closeout.py documents the marker). Return why it could not be deleted, or None."""
    path = Path(scratch)
    try:
        marker = json.loads((path / ".factory-owner.json").read_text())
    except (OSError, ValueError):
        return
    if (path.is_symlink() or not path.is_dir() or not isinstance(marker, dict) or marker.get("schema_version") != 1
            or marker.get("owner") != "software-factory" or marker.get("kind") != "scratch"):
        return
    try:
        closeout().unregister_worktrees(path)
        shutil.rmtree(path)
    except (OSError, ImportError) as exc:
        return f"scratch {path} was not deleted ({exc}); closeout.py worker removes it"
    return None


def report_scratch(survivors_file, problem):
    """Fold a scratch failure into the survivors file the foreman reads: cleanup failed, with the reason."""
    try:
        record = json.loads(Path(survivors_file).read_text())
    except (OSError, ValueError):
        record = {"processes": []}
    if not isinstance(record, dict):
        record = {"processes": []}
    record["cleanup"] = "failed"
    record["error"] = "; ".join(part for part in (record.get("error"), problem) if part)
    publish(survivors_file, json.dumps(record) + "\n")


def settle(marker, survivors_file, pgid_file, exit_file, scratch=""):
    """Stop what the worker left, drop its scratch, then publish its exit status even if either failed."""
    code = 1
    try:
        code = reap(marker, survivors_file, pgid_file)
    except (OSError, subprocess.SubprocessError, ValueError) as failure:
        with suppress(OSError):
            publish(survivors_file, json.dumps({"cleanup": "failed", "processes": [],
                                                "error": f"{type(failure).__name__}: {failure}"}) + "\n")
    finally:
        if scratch and (problem := drop_scratch(scratch)):
            code = 1
            try:
                report_scratch(survivors_file, problem)
            except OSError as exc:
                # The launcher sends this stderr to the worker's log, which the foreman reads.
                print(f"Factory cleanup failed: {problem}; the survivors file could not record it ({exc})",
                      file=sys.stderr)
        staged = Path(f"{exit_file}.staged")
        try:
            status = staged.read_text()
            staged.unlink()
        except OSError:
            status = ""
        if not status.strip().isdigit():
            status = "129\n"
        # A launcher that found no ready watcher published its own status before exiting, and this runs only after
        # it exited, so keep that status.
        if not Path(exit_file).exists():
            publish(exit_file, status)
        with suppress(OSError):
            Path(f"{exit_file}.watching").unlink()
    return code


def watch(wrapper, marker, survivors_file, pgid_file, exit_file, scratch=""):
    """Detach from the window, tell the launcher it is safe to start, then settle once the launcher exits."""
    os.setsid()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    Path(f"{exit_file}.watching").touch()
    while alive(wrapper):
        time.sleep(0.2)
    return settle(marker, survivors_file, pgid_file, exit_file, scratch)


def main(argv):
    if len(argv) != 7 or not argv[1].isdigit() or not argv[2]:
        print("usage: reap.py <wrapper-pid> <marker> <survivors-file> <pgid-file> <exit-file> <scratch-dir>",
              file=sys.stderr)
        return 2
    return watch(int(argv[1]), *argv[2:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
