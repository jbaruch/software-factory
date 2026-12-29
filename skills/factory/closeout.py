#!/usr/bin/env python3
"""Retire what Factory leaves on disk: back up first, then remove.

Commands, all results on stdout as one JSON object, diagnostics on stderr:

  reader-dir TASK            Create a marked reader directory outside ~/.worktrees and print its path.
  notes WORKTREE             Mark a task worktree's .factory-input for the foreman's own notes and print its path.
                             Appends `/.factory-input/` once to the repository's shared info/exclude so the notes
                             never reach a commit.
  worker EXIT_FILE           After the foreman saved a worker's result: archive and remove that attempt's files, and
                             remove any scratch directory reap.py did not delete at exit, without an archive.
  task DIR [--adopt]         Retire a task's Factory files. A linked git worktree keeps everything but its
                             .factory-input and a node_modules link. A standalone clone goes whole only when HEAD and
                             every local branch are held by a branch or pull-request head of its origin, or of the
                             origin's own origin when origin is a local repository; otherwise it is kept with the
                             branches nothing else holds. Any other directory goes whole. --adopt accepts a directory
                             from before owner markers, named explicitly by the operator.
  sweep                      Retire every marked directory whose work is done, expire backups past RETENTION_DAYS,
                             and report the rest. Never acts on an unmarked directory.
  hook                       Session-start and session-end hook: start one detached sweep and return at once, so
                             cleanup runs on its own whenever a session on the host starts or ends.
  backups                    List archives.
  restore ARCHIVE [--to DIR] Unpack an archive to its original paths, or under DIR. Refuses to overwrite.

Exit 0 when every requested action completed, 1 when something was kept for review or could not be done, 2 on a
usage error.

Every directory Factory creates holds `.factory-owner.json`, schema version 1:
`{"schema_version", "owner": "software-factory", "kind", "task", "created_at"}`, where kind is `reader`, `scratch`
or `worker-input`. This module and dispatch.py write it. This module reads it, and reap.py reads a scratch marker
to confirm a directory is Factory scratch before deleting it.

Archives live in BACKUPS/YYYY-MM-DD/, mode 0700: `NAME.tar.gz` beside `NAME.json`, the manifest, schema version 1:
`{"schema_version", "created_at", "reason", "sources": [absolute paths], "markers": {path: marker}}`. A target is
removed only after its archive reads back with every member. Links are archived and unlinked, never followed.

Nothing is touched outside ~/.worktrees and Factory's state directory, except the one `/.factory-input/` line `notes`
appends to the worktree repository's shared info/exclude, nor anything under iCloud's
~/Library/CloudStorage or ~/Library/Mobile Documents. A target holding a file whose name looks like a credential is
neither archived nor removed: only names are read, and the target is reported for the operator's review. So is a
nested clone with uncommitted work or commits its origin lacks, and a worktree whose landing is not confirmed.
Worker scratch is the exception: it is a worker's TMPDIR, deleted without a backup or these checks, by reap.py as
the worker exits and by the sweep for any it missed (operator decision, 2026-12-17). Before scratch is deleted, each
linked worktree inside it is removed through its own repository, so that repository keeps no stale entry.
"""

from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import time

HOME = Path.home()
WORKTREES = HOME / ".worktrees"
STATE = HOME / ".local/state/software-factory"
READERS = STATE / "readers"
SCRATCH = STATE / "scratch"
BACKUPS = STATE / "backups"
NEVER = (HOME / "Library/CloudStorage", HOME / "Library/Mobile Documents")
MARKER = ".factory-owner.json"
INPUT = ".factory-input"
# The files one worker attempt leaves in .factory-input: dispatch.py's log, brief, exit status, survivors and process
# group, and the exit status's staging files from its launcher and reap.py.
ATTEMPT_FILES = (".log", ".brief", ".exit", ".survivors", ".pgid", ".survivors.tmp", ".exit.tmp", ".exit.watching", ".exit.staged",
                 ".exit.staged.tmp")
SCHEMA_VERSION = 1
# Operator decision, 2026-12-16: archives older than this are deleted by the sweep, which reports each one.
RETENTION_DAYS = 30
# A reader or scratch directory with no process inside and no change for this long has outlived its worker; the
# foreman has had a working day to save the result, and the archive keeps the evidence either way.
IDLE_HOURS = 24
# Names only; contents are never read. Matches go to the operator instead of an archive.
CREDENTIAL_NAMES = (".env", ".env.*", "*.p12", "*.pfx", "*.key", "*.pem", "id_rsa*", "id_ed25519*", "id_ecdsa*",
                    "*.keystore", "*.jks", "credentials*.json", "*service-account*.json", ".netrc", "*.kdbx",
                    "*.mobileprovision", ".npmrc", ".pypirc")
CREDENTIAL_EXEMPT = (".env.example", ".env.sample", ".env.template")
# Installed third-party package trees are reproducible from their manifests; names there are package data, such as
# pip's public certifi/cacert.pem, not the operator's credentials.
PACKAGE_TREES = ("site-packages", "node_modules")
# Untracked entries a clone gets from setup rather than work: a node_modules link and Tessl's installed context.
# They are not unsaved work.
SETUP_UNTRACKED = ("node_modules", ".tessl")
# coding-policy's landed check (jbaruch/coding-policy#970; contract in its docstring). Factory never decides landing
# itself. It is found in the project's own coding-policy, whichever installer put it there: ACR's release skill beside
# this copy of Factory, then Tessl's plugin folder in the same project, then a user-level install under $HOME. It is
# never taken from the worktree being judged, whose content may be an unreviewed PR. Without it, a worktree's Factory
# files are only reported.
LANDED_SKILL = "acr__jbaruch__coding-policy__release"
TESSL_RELEASE = (".tessl", "plugins", "jbaruch", "coding-policy", "skills", "release", "landed-proof.py")
LANDED_SCRIPT = ("skills", LANDED_SKILL, "landed-proof.py")
AGENT_DIRS = (".claude", ".codex", ".cursor", ".agents")
HERE = Path(__file__).resolve().parent


class Kept(Exception):
    """A target that must stay for the operator, with the reason."""


def marker(kind, task):
    return {"schema_version": SCHEMA_VERSION, "owner": "software-factory", "kind": kind, "task": task,
            "created_at": datetime.now(timezone.utc).isoformat()}


def scratch_dir(checkout, attempt):
    """An attempt's scratch directory: one per checkout and attempt. The checkout's name keeps it readable and a hash
    of its real path keeps two checkouts with the same name apart, so one worker never deletes another's TMPDIR."""
    real = os.path.realpath(checkout)
    return SCRATCH / f"{Path(real).name}-{hashlib.sha256(real.encode()).hexdigest()[:8]}" / attempt


def mark(directory: Path, kind, task):
    """Create a private directory carrying Factory's owner marker. An existing marker is left as it is."""
    if directory.is_symlink():
        raise Kept(f"{directory} is a link; Factory never writes into one")
    if directory.exists() and not directory.is_dir():
        raise Kept(f"{directory} is a file, not a folder; remove or rename it, then rerun")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / MARKER
    if target.is_symlink():
        raise Kept(f"{target} is a link; Factory never writes its marker through one")
    if not target.exists():
        target.write_text(json.dumps(marker(kind, task)) + "\n")
    return directory


def read_marker(directory: Path):
    """Return the directory's owner marker, or None when it has none Factory wrote in a version it accepts."""
    try:
        data = json.loads((directory / MARKER).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("owner") != "software-factory" or data.get("schema_version") != 1:
        return None
    return data


def allowed(path: Path):
    """Refuse any path outside Factory's roots, under iCloud, or reached through a link."""
    real = Path(os.path.realpath(path))
    if any(real == root or root in real.parents for root in (*NEVER, *(Path(os.path.realpath(r)) for r in NEVER))):
        raise Kept(f"{path} is under iCloud storage, which Factory never touches")
    roots = [Path(os.path.realpath(root)) for root in (WORKTREES, STATE)]
    if not any(root in real.parents for root in roots):
        raise Kept(f"{path} is outside ~/.worktrees and Factory's state directory")
    if real != Path(os.path.abspath(path)):
        raise Kept(f"{path} is reached through a link")
    return real


def credential_names(path: Path):
    """Return the relative names under path that look like credentials, reading names only and following no link."""
    found = []
    entries = [(path.parent, [], [path.name])] if path.is_file() or path.is_symlink() else os.walk(path)
    for root, dirs, files in entries:
        dirs[:] = [name for name in dirs if name not in PACKAGE_TREES]
        for name in files:
            if name not in CREDENTIAL_EXEMPT and any(fnmatch.fnmatch(name, pattern) for pattern in CREDENTIAL_NAMES):
                found.append(str((Path(root) / name).relative_to(path.parent)))
    return found


def nested_clones(path: Path):
    """Return the repositories below path, skipping a top-level .git, so each can be checked before removal."""
    clones = []
    for root, dirs, files in os.walk(path):
        if ".git" in dirs or ".git" in files:
            if Path(root) != path:
                clones.append(Path(root))
        dirs[:] = [name for name in dirs if name != ".git"]
    return clones


def unregister_worktrees(path: Path):
    """Remove each linked worktree below path through its repository, deepest first, so deleting path leaves no stale
    entry there.
    A linked worktree's `.git` is a regular file `gitdir: <repository>/worktrees/<name>`. Anything else
    named `.git`, such as a submodule pointer, a malformed file or an entry already pruned, registers nothing and is
    left to the delete. Raise OSError naming the worktree when git refuses one, as for a locked worktree."""
    found = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name != ".git"]
        pointer = Path(root) / ".git"
        # Only a regular file: a link or a named pipe registers nothing, and a pipe would block the read.
        if ".git" not in files or not stat.S_ISREG(pointer.lstat().st_mode):
            continue
        content = pointer.read_bytes().strip()
        if not content.startswith(b"gitdir: ") or b"\0" in content:
            continue
        try:
            gitdir = (Path(root) / os.fsdecode(content.removeprefix(b"gitdir: "))).resolve()
        except RuntimeError:
            continue  # A symlink loop, which Python before 3.13 raises on, names no repository.
        if gitdir.parent.name == "worktrees" and gitdir.is_dir():
            found.append((Path(root), gitdir.parent.parent))
    # Deepest first: git removing an outer worktree deletes the files of any worktree inside it, locked or not.
    for worktree, repository in sorted(found, key=lambda pair: len(pair[0].parts), reverse=True):
        # One --force deletes a dirty worktree, which is still scratch; a lock is its holder's to release.
        removed = subprocess.run(["git", "--git-dir", str(repository), "worktree", "remove", "--force",
                                  str(worktree)], capture_output=True)
        if removed.returncode:
            raise OSError(f"git could not remove the worktree {worktree}: "
                          f"{os.fsdecode(removed.stderr).strip()}")


def unsaved_work(clone: Path):
    """Describe work in a clone that exists nowhere else, or return None when it has none."""
    try:
        uncommitted = unsaved_work_in_tree(clone)
        unpushed = subprocess.run(["git", "-C", str(clone), "rev-list", "--count", "--all", "--not", "--remotes"],
                                  capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "its state could not be read"
    if uncommitted:
        return uncommitted
    if unpushed != "0":
        return f"{unpushed} commit(s) its origin does not hold"
    return None


def check(path: Path):
    """Raise Kept when a target must go to the operator instead of an archive."""
    if names := credential_names(path):
        raise Kept(f"{path} holds credential-named files, kept for review: {', '.join(sorted(names))}")
    if path.is_dir() and not path.is_symlink():
        for clone in nested_clones(path):
            if why := unsaved_work(clone):
                raise Kept(f"{path} holds the clone {clone} with {why}")


def members(source: Path):
    """How many archive members a source adds: itself, and for a real directory every entry below it."""
    if source.is_symlink() or not source.is_dir():
        return 1
    return 1 + sum(len(dirs) + len(files) for _, dirs, files in os.walk(source))


def archive(sources, reason):
    """Write one archive of the sources and read it back. Return its path."""
    now = datetime.now(timezone.utc)
    day = BACKUPS / now.strftime("%Y-%m-%d")
    day.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(BACKUPS, 0o700)
    name = f"{sources[0].name.lstrip('.') or 'factory'}-{now.strftime('%H%M%S')}-{secrets.token_hex(3)}"
    target = day / f"{name}.tar.gz"
    expected = sum(members(source) for source in sources)
    with tarfile.open(target, "w:gz") as tar:
        for source in sources:
            tar.add(source, arcname=str(source).lstrip("/"))
    os.chmod(target, 0o600)
    with tarfile.open(target, "r:gz") as tar:
        if len(tar.getmembers()) != expected:
            target.unlink()
            raise Kept(f"The archive of {sources[0]} did not read back whole; nothing was removed")
    markers = {str(source): read_marker(source) for source in sources if source.is_dir() and read_marker(source)}
    manifest = {"schema_version": SCHEMA_VERSION, "created_at": now.isoformat(), "reason": reason,
                "sources": [str(source) for source in sources], "markers": markers}
    target.with_suffix("").with_suffix(".json").write_text(json.dumps(manifest, indent=1) + "\n")
    return target


def remove(path: Path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    else:
        shutil.rmtree(path)


def retire(sources, reason, disposable=()):
    """Check every path, archive the sources, then remove them and the disposable paths. A worker's scratch directory
    is disposable: it is the worker's TMPDIR, and its brief puts anything worth keeping in the result. Return the
    archive path, or None when there was nothing to archive."""
    for source in [*sources, *disposable]:
        allowed(source.parent if source.is_symlink() else source)
    # Scratch is deleted without the review exceptions (operator decision, 2026-12-17): its credential-named files
    # and clones are a worker's temporary copies, so only real evidence is checked.
    for source in sources:
        check(source)
    target = archive(sources, reason) if sources else None
    # Disposable paths go first: if one will not delete, the archived sources, such as a worker's exit file, are
    # still in place and the closeout can be rerun.
    for source in disposable:
        try:
            if source.is_dir() and not source.is_symlink():
                unregister_worktrees(source)
            remove(source)
        except OSError as exc:
            raise Kept(f"{source} could not be deleted ({exc.strerror or exc}); fix that, then rerun "
                       "the closeout") from None
    for source in sources:
        remove(source)
    return target


def busy(path: Path):
    """True when a process of this user works inside path, or when that cannot be told."""
    try:
        listing = subprocess.run(["lsof", "-a", "-d", "cwd", "-u", str(os.getuid()), "-F", "n"],
                                 capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    if listing.returncode not in (0, 1):
        return True
    prefix = str(path) + "/"
    return any(line[1:] == str(path) or line[1:].startswith(prefix)
               for line in listing.stdout.splitlines() if line.startswith("n"))


def idle(path: Path, now):
    newest = max((entry.stat(follow_symlinks=False).st_mtime for entry in [path, *path.rglob("*")]), default=0)
    return now - newest >= IDLE_HOURS * 3600 and not busy(path)


def landed_proof():
    """The installed landed-proof.py, or None when no install ships it. ACR realizes skills in
    <project>/<host>/skills/<skill>/ and copies hooks to <project>/<host>/hooks/<hook>/; Tessl installs plugins in
    <project>/.tessl/plugins/<owner>/<name>/ and links each host's skills there."""
    project = []
    if HERE.parent.name in ("skills", "hooks"):
        host = HERE.parent.parent
        project = [host / "skills" / LANDED_SKILL / LANDED_SCRIPT[-1], host.parent.joinpath(*TESSL_RELEASE)]
    candidates = [*project, *(HOME / agent / Path(*LANDED_SCRIPT) for agent in AGENT_DIRS)]
    for path in candidates:
        if path.is_file() and os.path.realpath(path) == str(path):
            return path
    return None


def landed(worktree: Path):
    """Ask coding-policy whether the worktree's HEAD landed. Return (verdict, reason): True or False only on a
    complete judgment; None when the check is missing, its preconditions failed (exit 1, such as origin's tip not
    fetched), its answer is unreadable, or a step that could have proved it errored. None keeps the worktree's files,
    and the reason says why."""
    script = landed_proof()
    if script is None:
        return None, "no coding-policy beside Factory or under $HOME ships landed-proof.py; install or update it"
    try:
        result = subprocess.run([sys.executable, "-I", str(script), str(worktree), "--head", "HEAD"],
                                capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"landed-proof.py could not run: {exc}"
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        return None, f"landed-proof.py exited {result.returncode}: {lines[-1] if lines else 'no diagnostic'}"
    try:
        verdict = json.loads(result.stdout)
    except ValueError:
        return None, "landed-proof.py printed no JSON verdict"
    if not isinstance(verdict, dict) or not isinstance(verdict.get("landed"), bool):
        return None, "landed-proof.py printed no landed verdict"
    if verdict.get("complete") is not True:
        return None, f"landed-proof.py could not finish: {verdict.get('detail')}"
    return verdict["landed"], verdict.get("detail")


def git_out(repo, *args):
    # A remote needing credentials must fail, not prompt: the sweep runs detached with no terminal.
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, timeout=60,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout


def upstreams(clone: Path):
    """The clone's origin, and when origin is a local repository, that repository's own origin, such as the
    GitHub remote a worktree was made from."""
    urls = [git_out(clone, "remote", "get-url", "origin").strip()]
    # Git reads a relative local origin from the clone, not from the sweep's working directory.
    local = clone / Path(urls[0]).expanduser()
    # A local origin without its own origin has no second upstream; any other failure reading it propagates.
    if local.is_dir() and "origin" in git_out(local, "remote").split():
        urls.append(git_out(local, "remote", "get-url", "origin").strip())
    return urls


def git_failure(exc):
    """Name a failed git step without its stderr or command line, either of which can carry a credential-bearing
    remote URL."""
    remote = ("check the clone's origin, its network access and any credentials it needs, then run closeout again; "
              "the clone stays until then")
    local = "repair the repository (git fsck names the damage), then run closeout again; the clone stays until then"
    command = getattr(exc, "cmd", None)
    step = command[3] if isinstance(command, list) and len(command) > 3 else None
    remedy = remote if step == "ls-remote" else local
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"git {step} timed out; {remedy}" if step else f"git timed out; {remedy}"
    if isinstance(exc, subprocess.CalledProcessError) and step:
        return f"git {step} exited {exc.returncode}; {remedy}"
    return f"git could not run ({type(exc).__name__}); install git or repair the repository, then run closeout again"


def unheld(clone: Path):
    """Return why a standalone clone holds work nothing else has, or None when HEAD and every local branch are
    held by a branch or pull-request head its upstreams hold right now."""
    try:
        if len(git_out(clone, "worktree", "list", "--porcelain").split("\nworktree ")) > 1:
            return "other worktrees are linked to it"
        if why := unsaved_work_in_tree(clone):
            return why
        # Every local ref that can hold commits, in any namespace (branches, tags, notes, custom refs and
        # remote-tracking refs, which go stale once their upstream branch is deleted), peeled past annotated tags,
        # and each stash entry.
        tips = {"HEAD": git_out(clone, "rev-parse", "HEAD").strip()}
        refs = git_out(clone, "for-each-ref",
                       "--format=%(refname) %(objecttype) %(objectname) %(*objecttype) %(*objectname)")
        for line in refs.splitlines():
            name, kind, sha, *peeled = line.split()
            kind, sha = (peeled[0], peeled[1]) if peeled else (kind, sha)
            if kind == "commit":
                tips[name] = sha
        for number, sha in enumerate(git_out(clone, "stash", "list", "--format=%H").split()):
            tips[f"stash@{{{number}}}"] = sha
        held = set()
        for url in upstreams(clone):
            # "--" ends options: an origin URL such as --upload-pack=<command> would otherwise run that command.
            listed = git_out(clone, "ls-remote", "--", url, "refs/heads/*", "refs/pull/*/head")
            held.update(line.split()[0] for line in listed.splitlines())
    except (OSError, subprocess.SubprocessError) as exc:
        return f"its branches could not be compared with its upstream: {git_failure(exc)}"
    try:
        # Only upstream tips whose commits are here can prove anything; a tip never fetched holds nothing provable.
        checked = subprocess.run(["git", "-C", str(clone), "cat-file", "--batch-check"], input="".join(
            f"{sha}\n" for sha in sorted(held)), capture_output=True, text=True, check=True, timeout=60).stdout
        present = [line.split()[0] for line in checked.splitlines() if line.split()[1:2] == ["commit"]]
        missing = []
        for name, sha in tips.items():
            # Empty output: every commit reachable from the tip is reachable from some upstream tip.
            beyond = subprocess.run(["git", "-C", str(clone), "rev-list", "--max-count=1", "--stdin"],
                                    input="".join([f"{sha}\n", *(f"^{tip}\n" for tip in present)]),
                                    capture_output=True, text=True, check=True, timeout=60).stdout
            if beyond.strip():
                missing.append(f"{name} ({sha[:8]})")
    except (OSError, subprocess.SubprocessError) as exc:
        return f"its branches could not be compared with its upstream: {git_failure(exc)}"
    if missing:
        return f"no upstream branch holds {', '.join(missing)}"
    return None


def unsaved_work_in_tree(repo: Path):
    """Describe uncommitted work in a repository's own tree, ignoring setup entries, or return None."""
    status = git_out(repo, "status", "--porcelain", "--untracked-files=all")
    changes = [line for line in status.splitlines()
               if not line.startswith("??") or line[3:].split("/")[0] not in SETUP_UNTRACKED]
    return f"{len(changes)} uncommitted change(s)" if changes else None


def task_sources(directory: Path):
    """What retiring a task removes: a linked worktree's Factory files, a whole standalone clone whose work its
    upstream holds, or a whole reader or scratch directory."""
    if (directory / ".git").is_dir():
        if why := unheld(directory):
            raise Kept(f"{directory} is a standalone clone and {why}")
        return [directory]
    if (directory / ".git").exists():
        sources = [directory / INPUT] if (directory / INPUT).is_dir() else []
        if (directory / "node_modules").is_symlink():
            sources.append(directory / "node_modules")
        return sources
    return [directory]


def notes(worktree: Path):
    """Mark a task worktree's .factory-input for the foreman's own notes, so closeout retires them with the task."""
    worktree = Path(os.path.abspath(worktree))
    allowed(worktree)
    if not (worktree / ".git").is_file():
        raise Kept(f"{worktree} is not a linked git worktree; keep notes in the task's worktree")
    folder = worktree / INPUT
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise Kept(f"{folder} is a link or a file, not a folder; remove or rename it, then rerun")
    # Exclude the folder through the repository's info/exclude before anything is written, as worktree isolation
    # requires, so the notes never reach a commit and nothing is written into the checkout's own files.
    try:
        exclude = Path(git_out(worktree, "rev-parse", "--git-path", "info/exclude").strip())
    except (OSError, subprocess.SubprocessError) as exc:
        raise Kept(f"{worktree}'s git metadata could not be read: {git_failure(exc)}") from None
    exclude = exclude if exclude.is_absolute() else worktree / exclude
    entry = f"/{INPUT}/"
    if entry not in (exclude.read_text().splitlines() if exclude.is_file() else []):
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a") as handle:
            handle.write(f"{entry}\n")
    return mark(worktree / INPUT, "worker-input", worktree.name)


def retire_task(directory: Path, adopt=False):
    directory = Path(os.path.abspath(directory))
    allowed(directory)
    if not adopt and read_marker(directory) is None and read_marker(directory / INPUT) is None:
        raise Kept(f"{directory} carries no Factory owner marker; name it with --adopt to retire it")
    sources = task_sources(directory)
    if not sources:
        return None
    return retire(sources, f"task closeout of {directory}")


def retire_worker(exit_file: Path, session=None, window=None):
    exit_file = Path(os.path.abspath(exit_file))
    if not exit_file.is_file():
        raise Kept(f"{exit_file} does not exist yet: the worker has not settled")
    stem = exit_file.stem
    # Exactly the files dispatch.py and reap.py write for this attempt: worker IDs may contain dots, so a prefix
    # match could take another worker's files.
    names = {f"{stem}{suffix}" for suffix in ATTEMPT_FILES}
    files = [path for path in exit_file.parent.iterdir() if path.name in names]
    scratch = scratch_dir(exit_file.parent.parent, stem)
    archived = retire(sorted(files), f"worker closeout of {exit_file}", [scratch] if scratch.is_dir() else [])
    if session and window and (left := close_window(session, window)):
        return archived, left
    return archived, None


def close_window(session, window):
    """Close a window a failed exit left open. Return why it may still be open, or None."""
    try:
        done = subprocess.run(["rex", "window", "close", "-s", session, window], capture_output=True, text=True,
                              timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Rex window {window} may still be open: {exc}. Close it by hand"
    if done.returncode != 0 and "not found" not in done.stderr.lower():
        return f"Rex window {window} may still be open: {done.stderr.strip() or done.returncode}. Close it by hand"
    return None


def candidates():
    """Every marked directory a sweep may retire, with its kind."""
    found = []
    for root, kind in ((READERS, "reader"), (SCRATCH, "scratch")):
        for path in sorted(root.glob("*" if kind == "reader" else "*/*")):
            if path.is_dir() and not path.is_symlink() and read_marker(path):
                found.append((path, kind))
    for path in sorted(WORKTREES.glob(f"*/{INPUT}")):
        if read_marker(path):
            found.append((path.parent, "worktree"))
    return found


def unmarked():
    """Directories in the worktree root that are neither git worktrees nor marked: reported, never touched."""
    return [str(path) for path in sorted(WORKTREES.iterdir())
            if path.is_dir() and not (path / ".git").exists() and not read_marker(path)
            and not read_marker(path / INPUT)] if WORKTREES.is_dir() else []


def expire_backups(now):
    """Delete backup days past RETENTION_DAYS. Return (expired, failures); a failure names the day and the cause."""
    expired, failures = [], []
    cutoff = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    for day in sorted(BACKUPS.glob("????-??-??")) if BACKUPS.is_dir() else []:
        if day.name < cutoff:
            try:
                shutil.rmtree(day)
            except FileNotFoundError:
                # Another sweep started at the same time removed some or all of it; done only if it is gone.
                if day.exists():
                    failures.append(f"{day}: expired backup partly deleted by a concurrent sweep; the next sweep "
                                    "finishes it")
                    continue
            except OSError as exc:
                failures.append(f"{day}: expired backup not deleted ({exc.strerror or exc}); check its permissions")
                continue
            expired.append(str(day))
    return expired, failures


def sweep(now=None):
    now = now or datetime.now(timezone.utc)
    expired, failures = expire_backups(now)
    report = {"retired": [], "kept": failures, "unmarked": unmarked(), "expired_backups": expired}
    for path, kind in candidates():
        try:
            # A worker may still be writing its log, survivors and exit files; landing says nothing about that.
            # A worktree's worker runs from the worktree root, so no process may work anywhere inside it.
            if not idle(path / INPUT if kind == "worktree" else path, now.timestamp()) or busy(path):
                continue
            if kind == "worktree":
                verdict, why = landed(path)
                if verdict is not True:
                    raise Kept(f"{path}: {'landing unconfirmed' if verdict is None else 'not landed'}: {why}")
            # reap.py deletes each attempt's scratch as its worker exits; this removes what that missed.
            archived = retire([], f"scratch of {path.name}", [path]) if kind == "scratch" else retire_task(path)
            report["retired"].append({"path": str(path), "archive": str(archived) if archived else None})
        except Kept as exc:
            report["kept"].append(str(exc))
        except OSError as exc:
            report["kept"].append(f"{path}: {exc.strerror or exc}")
    return report


def hook():
    """Start one detached sweep and return before the session-end budget runs out."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = open(STATE / "closeout-sweep.log", "a")
    subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "sweep"],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return {}


def backups():
    listed, invalid = [], []
    for manifest in sorted(BACKUPS.glob("*/*.json")) if BACKUPS.is_dir() else []:
        try:
            data = json.loads(manifest.read_text())
        except (OSError, ValueError) as exc:
            invalid.append(f"{manifest}: {exc}")
            continue
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            invalid.append(f"{manifest}: not a version {SCHEMA_VERSION} manifest")
            continue
        if not (isinstance(data.get("created_at"), str) and isinstance(data.get("reason"), str)
                and isinstance(data.get("sources"), list) and data["sources"]
                and all(isinstance(source, str) for source in data["sources"])):
            invalid.append(f"{manifest}: missing created_at, reason or sources")
            continue
        listed.append({"archive": str(manifest.with_suffix(".tar.gz")), "created_at": data.get("created_at"),
                       "reason": data.get("reason"), "sources": data.get("sources")})
    if invalid:
        return {"backups": listed, "kept": f"{len(invalid)} manifest(s) could not be read; their archives are "
                                           f"listed by file only", "invalid": invalid}
    return {"backups": listed}


def restore(archive_path: Path, to=None):
    archive_path = Path(os.path.abspath(archive_path))
    if BACKUPS.resolve() not in archive_path.resolve().parents:
        raise Kept(f"{archive_path} is not a Factory backup")
    base = Path(to) if to else Path("/")
    with tarfile.open(archive_path, "r:gz") as tar:
        clashes = [member.name for member in tar.getmembers() if (base / member.name).exists()
                   or (base / member.name).is_symlink()]
        if clashes:
            raise Kept(f"Restoring would overwrite {len(clashes)} path(s), first {base / clashes[0]}; nothing restored")
        tar.extractall(base, filter="tar")
    return {"restored": str(archive_path), "to": str(base)}


def main(argv=None):
    parser = ArgumentParser(description="Retire Factory's on-disk leftovers: back up first, then remove.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("reader-dir").add_argument("task")
    commands.add_parser("notes").add_argument("worktree")
    worker = commands.add_parser("worker")
    worker.add_argument("exit_file")
    worker.add_argument("--session", help="the worker's Rex session, to close a window left open")
    worker.add_argument("--window", help="the worker's Rex window ID from its pane_opened result")
    task = commands.add_parser("task")
    task.add_argument("directory")
    task.add_argument("--adopt", action="store_true")
    commands.add_parser("sweep")
    commands.add_parser("hook")
    commands.add_parser("backups")
    restore_args = commands.add_parser("restore")
    restore_args.add_argument("archive")
    restore_args.add_argument("--to")
    args = parser.parse_args(argv)
    try:
        if args.command == "reader-dir":
            if not args.task.replace("-", "").replace("_", "").replace(".", "").isalnum():
                print("Use letters, digits, dots, hyphens and underscores in the task name", file=sys.stderr)
                return 2
            unique = f"{args.task}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"
            result = {"path": str(mark(READERS / unique, "reader", args.task))}
        elif args.command == "notes":
            result = {"path": str(notes(Path(args.worktree)))}
        elif args.command == "worker":
            archived, left = retire_worker(Path(args.exit_file), args.session, args.window)
            result = {"archive": str(archived) if archived else None, **({"kept": left} if left else {})}
        elif args.command == "task":
            archived = retire_task(Path(args.directory), args.adopt)
            result = {"archive": str(archived) if archived else None}
        elif args.command == "sweep":
            STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(STATE / ".closeout.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print(json.dumps({"skipped": "another sweep is running"}))
                    return 0
                result = sweep()
                result["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        elif args.command == "hook":
            result = hook()
        elif args.command == "backups":
            result = backups()
        else:
            result = restore(Path(args.archive), args.to)
    except Kept as exc:
        print(json.dumps({"kept": str(exc)}))
        return 1
    print(json.dumps(result))
    return 1 if result.get("kept") else 0


if __name__ == "__main__":
    raise SystemExit(main())
