"""Factory-owned writer commits, independent of which agent edited the worktree.

Git, configured hooks and signing run inside a local sandbox profile so they cannot
reach the network or write outside the assignment checkout. The sandbox binary is
the native Codex CLI's `sandbox` command: a local OS sandbox wrapper that makes no
model call and uses no subscription allowance. It is not the writing agent.
"""
from contextlib import contextmanager, ExitStack, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True

import factory


# What every writer is told, whichever harness carries it.
WRITER_CONTRACT = ("Factory commit mode: edit and test only; do not stage or commit Git changes. "
                   "The factory commits after a completed report and only then: report completed once your change "
                   "is in place, listing residual findings in your artifacts; findings or blocked leave your edits "
                   "uncommitted. Report only when you are done: blocked is for a blocker you hit, and progress notes "
                   "belong in your work, never in the report. Keep temporary outputs outside this checkout. "
                   "The factory stages every nonignored file in this checkout, whatever your report excludes: put "
                   "build outputs in scratch or under the repository's existing ignores. A new executable binary "
                   "blocks the commit. Inspect staged additions to locate the output. "
                   "Do not use git stash: every worktree of this repository shares one stash, so another writer "
                   "could pop your changes; to see old code, read it with git show HEAD:<path>. "
                   "Before committing, the factory scans the lines you add with Gitleaks default rules and ignores "
                   "gitleaks:allow comments, so a match fails your work: keep test fixtures and examples from "
                   "looking like credentials.")


SANDBOX_HINT = "; inspect native Git sandbox support and offline hook/signing access before another attempt; no host fallback was used"


def git_said(result, limit=2000):
    """Git's exit status and the end of what it or a hook printed, so a failed commit names its cause:
    the receipt of a writer that finished during a laptop's dark wake could not tell a timeout,
    a hook and a signing refusal apart."""
    said = (result.stderr.strip() or result.stdout.strip())[-limit:]
    return f" (git exited {result.returncode}" + (": " + said if said else "") + ")"


class Refusal(factory.FactoryError):
    """A factory decision about the writer's own work, not a Git sandbox failure."""


def tool_environment():
    """Minimal environment for local scanner identity checks."""
    allowed = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
               "TMPDIR", "TMP", "TEMP", "TERM", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
               "XDG_RUNTIME_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    return {**{key: value for key, value in os.environ.items() if key in allowed},
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_NO_REPLACE_OBJECTS": "1"}


GIT_ENV_LAUNCHER = """import hashlib,json,os,sys
environment = {key: os.environ[key] for key in json.loads(sys.argv[2]) if key in os.environ}
environment.update(json.loads(sys.argv[1]))
if hashlib.sha256(json.dumps(environment, sort_keys=True).encode()).hexdigest() != sys.argv[3]:
    raise SystemExit(125)
os.execve(sys.argv[4], sys.argv[4:], environment)
"""



# The signing key outlives the longest factory Git step that can sign (#175).
SIGNING_SECONDS = 2 * factory.GIT_SECONDS


@contextmanager
def private_signer(key, python):
    """Own one short-lived signing agent; never change the user's agent."""
    agent = shutil.which("ssh-agent", path=os.defpath)
    add = shutil.which("ssh-add", path=os.defpath)
    if not agent or not add:
        raise factory.FactoryError("Install OpenSSH agent tools for isolated SSH-signed commits")
    with tempfile.TemporaryDirectory(prefix="sf-sign-") as directory:
        socket = str(Path(directory).resolve() / "s")
        environment = {"PATH": os.defpath, "HOME": str(Path.home()), "SSH_AUTH_SOCK": socket,
                       "SSH_ASKPASS_REQUIRE": "never"}
        # Command mode ties agent lifetime to this pipe, including owner crashes.
        # No PKCS#11/FIDO libraries may be loaded through the callback socket.
        try:
            process = subprocess.Popen([agent, "-a", socket, "-P", "", "-t", str(SIGNING_SECONDS), python,
                "-I", "-S", "-c", "import sys; sys.stdin.buffer.read()"], cwd=directory,
                env=environment, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise factory.FactoryError("Cannot start the private SSH signer; restore local OpenSSH and socket access before another attempt") from None
        try:
            deadline = time.monotonic() + factory.GIT_SECONDS  # Load stretches every local step (#175).
            while not Path(socket).exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            if not Path(socket).exists() or process.poll() is not None:
                raise factory.FactoryError("Private SSH signing agent did not start; restore local OpenSSH/socket access before another attempt")
            try:
                loaded = subprocess.run([add, "-q", "-k", "-t", str(SIGNING_SECONDS), str(key)], env=environment,
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=factory.GIT_SECONDS, check=False, start_new_session=True)
            except (OSError, subprocess.TimeoutExpired):
                raise factory.FactoryError("Private SSH key loading failed or timed out; restore noninteractive local signing access before another attempt") from None
            if loaded.returncode:
                raise factory.FactoryError("Cannot load the configured SSH signing key without interaction; choose an approved noninteractive signing setup before another attempt")
            yield socket
        finally:
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        raise factory.FactoryError(f"Private signing helper process {process.pid} did not stop; inspect that owned process and retained Git intent before another attempt") from None


UNSUPPORTED_PRECOMMIT = "Unsupported pre-commit installation: use a dedicated virtual environment or the factory Python installation"


def callback_path(path, protected):
    path = path.resolve()
    if (any(value.is_relative_to(path) for value in protected)
            or any(path.is_relative_to(value) for value in protected[1:4])):
        raise factory.FactoryError("Unsupported pre-commit access: use dedicated tool/cache paths outside broad host roots, source and Git metadata")
    return path


def precommit_cache(environment):
    default = Path(environment.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "pre-commit"
    return Path(environment.get("PRE_COMMIT_HOME", default)).resolve()


def local_precommit_hook(args, environment, protected):
    hooks = factory.git_run(".", "rev-parse", "--path-format=absolute", "--git-path", "hooks", environment=environment)
    if hooks.returncode:
        raise factory.FactoryError("Cannot locate configured Git hooks before checking pre-commit")
    directory = Path(hooks.stdout.removesuffix("\n")).resolve()
    hook = directory / "pre-commit"
    if (directory not in {protected[2] / "hooks", args.worktree_git_dir / "hooks"}
            or not hook.is_file() or not os.access(hook, os.X_OK)):
        return None
    return hook


STOCK_HOOK_HEADER = b"#!/usr/bin/env bash\n# File generated by pre-commit: https://pre-commit.com\n"


def precommit_selection(hook, content):
    """Return the installed Python literal, the direct PATH command, or no selection."""
    if content.startswith(STOCK_HOOK_HEADER):
        # pre-commit install writes one shlex.quote(sys.executable) literal.
        match = re.search(rb"^# start templated\nINSTALL_PYTHON=(.+)\nARGS=\(hook-impl[ )]", content, re.M)
        literal = os.fsdecode(match[1]) if match else ""
        try:
            words = shlex.split(literal)
        except ValueError:
            words = []
        if len(words) != 1 or shlex.quote(words[0]) != literal or not Path(words[0]).is_absolute():
            raise factory.FactoryError("Unsupported pre-commit installation: reinstall the standard hook from its dedicated Python environment")
        return words[0]
    header, _, body = content.partition(b"\n")
    if header == b"#!/bin/sh" and not hook.is_symlink():
        set_eu = False
        for line in body.split(b"\n"):
            line = line.strip(b" \t")
            if not line or line.startswith(b"#"):
                continue
            if line == b"set -eu" and not set_eu:
                set_eu = True
                continue
            if re.fullmatch(rb"(?:exec[ \t]+)?pre-commit(?:[ \t]+[A-Za-z0-9_./=-]+)*", line):
                return "pre-commit"
            break
    return None


def precommit_paths(hook, selection, environment, protected):
    """Validate the installation and cache granted to the configured local hook."""
    if hook is None:
        return None, (), None
    anchor = Path(selection) if selection and selection != "pre-commit" else None
    interpreter = anchor if anchor and os.access(anchor, os.X_OK) else None
    if interpreter is not None:
        probe = [str(interpreter), "-mpre_commit"]
        installation = interpreter.parent.parent
    else:
        found = shutil.which("pre-commit", path=environment.get("PATH", os.defpath))
        if not found:
            if anchor:
                raise factory.FactoryError("Unsupported pre-commit installation: restore the installed hook's Python or its PATH entry point")
            if selection:
                raise factory.FactoryError("Unsupported pre-commit installation: restore its admitted entry point on PATH")
            return None, (), None  # A standalone Git hook can run without the Python tool.
        probe = [found]  # Use the PATH spelling the hook executes, including any symlink.
        installation = Path(found).resolve().parent.parent
    if hook.is_symlink():
        raise factory.FactoryError("Unsupported pre-commit installation: restore a regular installed hook before selecting its runtime")
    tool = callback_path(installation, protected)
    base = Path(sys.base_prefix).resolve()
    if tool != base and not (tool / "pyvenv.cfg").is_file():
        raise factory.FactoryError(UNSUPPORTED_PRECOMMIT)
    if interpreter is None:
        try:
            with Path(probe[0]).open("rb") as stream:
                first = stream.readline(4096).rstrip()
        except FileNotFoundError:
            raise factory.FactoryError("Unsupported pre-commit installation: restore its admitted entry point on PATH") from None
        if not first.startswith(b"#!"):
            raise factory.FactoryError("Unsupported pre-commit installation: use the entry point from its dedicated Python environment")
        interpreter = Path(os.fsdecode(first[2:]))
    if (not interpreter.is_absolute() or interpreter.parent.resolve() != tool / "bin"
            or not re.fullmatch(r"python(?:[23](?:\.\d+)?)?", interpreter.name)):
        raise factory.FactoryError("Unsupported pre-commit installation: use the entry point from its dedicated Python environment")
    if not interpreter.is_file() or not os.access(interpreter, os.X_OK):
        raise factory.FactoryError("Unsupported pre-commit installation: restore the executable's Python interpreter")
    executable = callback_path(interpreter, protected)
    runtime = callback_path(executable.parent.parent, protected)
    paths = [tool, executable]
    if runtime != base:
        libraries = [path.parent for path in (runtime / "lib").glob("python*/os.py")]
        if not libraries or any(not (path / "os.py").resolve().is_relative_to(runtime) for path in libraries):
            raise factory.FactoryError("Unsupported pre-commit Python runtime; restore a dedicated Python installation")
        for path in [*libraries, *(runtime / "lib").glob("libpython*")]:
            if not path.resolve().is_relative_to(runtime):
                raise factory.FactoryError("Unsupported pre-commit runtime library outside its Python installation")
            paths.append(callback_path(path, protected))
    cache = callback_path(precommit_cache(environment), protected)
    if cache.name != "pre-commit":
        raise factory.FactoryError("Unsupported pre-commit cache: use a dedicated directory named pre-commit")
    return probe if selection else None, paths, cache


def commit_roots(args):
    return (Path.home().resolve(), Path(factory.git_worktree(".")), factory.git_common_dir("."),
            args.worktree_git_dir, Path(tempfile.gettempdir()).resolve())


@contextmanager
def isolated_git(args, identity, *, signing=False, read_only=False, config_paths=(), probe_grants=None, staged_tree=None, evidence_only=False):
    """Run Git and all its callbacks with local writes and no network access."""
    if factory.repository_identity(".") != identity or factory.git_dir(".") != args.worktree_git_dir:
        raise factory.FactoryError("Writer checkout changed; restore its original repository before local Git execution")
    protected = commit_roots(args)
    home, root, common = protected[:3]
    python = str(getattr(args, "_git_python", None) or trusted_git_runtime(args))
    inherited = factory.command_environment()
    environment = {key: value for key, value in inherited.items()
                   if key in {"PATH", "HOME", "LANG"}
                   or key.startswith("LC_") or key.startswith("GIT_CONFIG")
                   or key in factory.GIT_IDENTITY_VARIABLES}
    if signing and read_only:
        raise factory.FactoryError("A callback scope cannot expose the signing agent")
    environment.update(PYTHONDONTWRITEBYTECODE="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0",
                       GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    if read_only:
        environment = {key: value for key, value in environment.items() if not key.startswith("GIT_CONFIG")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    metadata_access = "deny" if read_only else "read" if evidence_only else "write"
    files = {":root": "deny", ":minimal": "read", str(root): "read" if probe_grants is not None or evidence_only else "write",
             str(common): metadata_access, str(args.worktree_git_dir): metadata_access}
    if read_only:
        files[str(common / "objects")] = "read"
    if (root / ".git").is_file() or (root / ".git").is_symlink():
        files[str(root / ".git")] = "read"
    base = callback_path(Path(sys.base_prefix), protected)
    files.setdefault(str(base), "read")
    native = args.sandbox.resolve()
    files.setdefault(str(native), "read")
    # The Git the factory runs, with its helpers and system config. Command Line Tools sit outside the minimal
    # system paths, so once xcode-select named them every writer commit failed (acr-230 writer-5).
    files.setdefault(str(Path(factory.git_binary()).resolve().parents[1]), "read")
    if not evidence_only and getattr(args, "_gitleaks", None) is not None:
        files[str(args._gitleaks)] = "read"
    package = native.parent.parent / "package.json"
    if native.parent.name == "bin" and package.is_file():
        try:
            if json.loads(package.read_text()).get("name") == "@openai/codex":
                if any((package.parent / "vendor").resolve().is_relative_to(path)
                       for path in (root, common, args.worktree_git_dir)):
                    raise factory.FactoryError("Keep the selected Codex runtime outside writer-writable paths")
                files.setdefault(str(package.parent / "vendor"), "read")
        except (OSError, ValueError, AttributeError):
            raise factory.FactoryError("Cannot inspect selected Codex package; restore its installation before local Git execution") from None
    for directory in {common, args.worktree_git_dir}:
        for name in ("config", "config.worktree", "commondir", "hooks", "info", factory.REPOSITORY_MARKER):
            files[str(directory / name)] = "deny" if read_only and name != "hooks" else "read"
    files[str(root / ".codex")] = "read"
    for name in ("bin", "Cellar", "opt", "lib"):
        runtime = Path("/opt/homebrew") / name
        if runtime.is_dir():
            files[str(callback_path(runtime, protected))] = "read"
    for path in [home / ".gitconfig", *(home / ".config/git" / name for name in ("config", "ignore", "attributes")),
                 *(Path(inherited[key]) for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM") if key in inherited)]:
        files[str(path.resolve())] = "deny" if read_only else "read"
    if read_only:
        for path in config_paths:
            files[str(path)] = "deny"
        files[os.devnull] = "read"
    if not evidence_only:
        # The configured local hook tool may use its already-installed offline cache.
        if probe_grants is None:
            hook = local_precommit_hook(args, inherited, protected)
            selection = precommit_selection(hook, factory.read_record_bytes(hook.resolve(strict=True))) if hook else None
            _, paths, cache = precommit_paths(hook, selection, inherited, protected)
        else:
            paths, cache = probe_grants
        for path in paths:
            files.setdefault(str(path), "read")
        if cache is not None:
            files[str(cache)] = "read"
            environment["PRE_COMMIT_HOME"] = str(cache)
    selected = factory.git_run(".", "config", "--get", "user.signingkey", environment=inherited)
    enabled = factory.git_run(".", "config", "--bool", "--get", "commit.gpgsign", environment=inherited)
    method = factory.git_run(".", "config", "--get", "gpg.format", environment=inherited)
    if any(result.returncode not in (0, 1) for result in (selected, enabled, method)):
        raise factory.FactoryError("Cannot inspect local signing configuration; restore Git config access before committing")
    agent = None
    def command_prefix():
        # Config tables merge. A fresh command-local name prevents earlier
        # callbacks or loaded project profiles from adding grants to this one.
        name = "factory-git-" + uuid.uuid4().hex
        profile = '{extends=":read-only",network={enabled=false},filesystem={' + ",".join(
            json.dumps(path, ensure_ascii=False) + "=" + json.dumps(mode) for path, mode in files.items()) + "}}"
        prefix = [str(args.sandbox), "sandbox", "--permission-profile", name,
                  "-c", "permissions={" + name + "=" + profile + "}", "--cd", str(root)]
        if agent and sys.platform == "darwin":
            prefix.extend(["--allow-unix-socket", agent])
        # A nested raw Git read keeps this sandbox and further restricts its environment.
        effective = factory.GIT_EXECUTION.get()[1]
        digest = hashlib.sha256(json.dumps(effective, sort_keys=True).encode()).hexdigest()
        runtime = json.dumps({key: effective[key] for key in ("PATH", "TMPDIR") if key in effective})
        return [*prefix, "--", python, "-I", "-S", "-c", GIT_ENV_LAUNCHER,
                runtime, json.dumps(sorted(effective)), digest]
    if evidence_only and any(protected[-1].is_relative_to(path) for path in (root, common, args.worktree_git_dir)):
        raise factory.FactoryError("Use private temporary storage outside the retained checkout and Git metadata")
    with tempfile.TemporaryDirectory(prefix="factory-git-", dir=None if evidence_only else args.worktree_git_dir) as temporary, ExitStack() as stack:
        environment["TMPDIR"] = temporary
        files[temporary] = "write"
        if read_only:
            private_git = Path(temporary) / "git"
            (private_git / "objects/info").mkdir(parents=True)
            (private_git / "objects/info/alternates").write_text(str(common / "objects") + "\n")
            hooks = factory.git_run(".", "rev-parse", "--path-format=absolute", "--git-path", "hooks", environment=inherited)
            if hooks.returncode:
                raise factory.FactoryError("Cannot prepare the private pre-commit view; restore hook configuration")
            config = ("[core]\nrepositoryformatversion = " + ("1" if len(args.candidate) == 64 else "0")
                + "\nbare = false\nworktree = " + json.dumps(str(root), ensure_ascii=False)
                + "\nhooksPath = " + json.dumps(hooks.stdout.removesuffix("\n"), ensure_ascii=False)
                + "\nfsmonitor = false\nsplitIndex = false\n")
            if len(args.candidate) == 64:
                config += "[extensions]\nobjectFormat = sha256\n"
            (private_git / "config").write_text(config)
            (private_git / "HEAD").write_text(args.candidate + "\n")
            head = (args.worktree_git_dir / "HEAD").read_text().removesuffix("\n")
            if head.startswith("ref: refs/heads/"):
                reference = private_git / head[5:]
                if not reference.resolve().is_relative_to(private_git):
                    raise factory.FactoryError("Invalid assignment branch; inspect HEAD before another attempt")
                reference.parent.mkdir(parents=True, exist_ok=True)
                reference.write_text(args.candidate + "\n")
                (private_git / "HEAD").write_text(head + "\n")
            environment.update(GIT_INDEX_FILE=str(private_git / "index"), GIT_DIR=str(private_git), GIT_WORK_TREE=str(root))
        elif staged_tree is not None:
            # A retry signs from the checked private index even if the real index
            # is replaced between the comparison and Git consuming it.
            environment["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
        if "GIT_INDEX_FILE" in environment:
            index = args.worktree_git_dir / "index"
            if index.exists():
                if index.is_symlink() or not index.is_file():
                    raise factory.FactoryError("Restore a regular assignment index before invoking pre-commit")
                shutil.copyfile(index, environment["GIT_INDEX_FILE"])
        if signing and enabled.stdout.strip() == "true" and method.stdout.strip() == "ssh":
            public_key = Path(selected.stdout.strip()).expanduser()
            if public_key.suffix != ".pub" or not public_key.is_file():
                raise factory.FactoryError("Configure an SSH public-key file with its unlocked private companion for isolated signed commits")
            try:
                with public_key.open(encoding="utf-8") as stream:
                    public = stream.read(16385)
            except (OSError, UnicodeError):
                raise factory.FactoryError("Cannot read the configured SSH public key as UTF-8; restore a readable, valid SSH public-key file before another attempt") from None
            if len(public) > 16384 or not public.startswith(("ssh-", "ecdsa-", "sk-")):
                raise factory.FactoryError("The configured signing file must contain an SSH public key; keep private keys outside callback access")
            private_key = public_key.with_suffix("").resolve()
            if any(private_key.is_relative_to(path) for path in (root, common, args.worktree_git_dir)):
                raise factory.FactoryError("Keep private signing keys outside the writer checkout and Git metadata")
            agent = stack.enter_context(private_signer(private_key, python))
            environment["SSH_AUTH_SOCK"] = agent
            files[str(public_key.resolve())] = "read"
            files[str(private_key)] = "deny"
            files[agent] = "read"
        try:
            with factory.git_execution(command_prefix, environment):
                if staged_tree is not None:
                    check_cached_tree(root, staged_tree)
                yield
        except Refusal:
            raise
        except factory.FactoryError as exc:
            if SANDBOX_HINT in str(exc):
                raise  # An inner scope already explained it.
            raise factory.FactoryError(str(exc) + SANDBOX_HINT) from None


def trusted_git_runtime(args):
    """Require native launchers and a runtime outside writer-controlled paths."""
    roots = (Path(factory.git_worktree(".")), factory.git_common_dir("."), args.worktree_git_dir)
    python = Path(sys.executable).resolve()
    runtime = (python, args.sandbox.resolve(), Path(sys.prefix).absolute(), Path(sys.base_prefix).resolve())
    if any(path.is_relative_to(root) for path in runtime for root in roots):
        raise factory.FactoryError("Use a Python runtime outside the writer checkout and Git metadata before execution")
    for binary in (python, args.sandbox):
        with binary.open("rb") as stream:
            if stream.read(2) == b"#!":
                raise factory.FactoryError("Script-form launchers are unsupported for writer Git mode; select the installed native Codex binary and Python runtime")
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        path = Path(entry or ".").absolute()
        if any(value.is_relative_to(root) for value in (path.resolve(), *(parent.resolve() for parent in path.parents)) for root in roots):
            raise factory.FactoryError("Remove writer-controlled PATH entries before execution; keep Git runtime lookup outside the checkout and metadata")
    return python


def generated_hooks(directory, names, root, environment):
    """Whether every active hook sits inside the checkout and Git ignores it: the writer generated them."""
    resolved = directory.resolve()
    if not resolved.is_relative_to(root.resolve()):
        return False
    paths = [str((resolved / name).relative_to(root.resolve())) for name in names]
    if any("\n" in path for path in paths):
        return False  # check-ignore's -z needs --stdin; one path per line.
    ignored = factory.git_run(".", "check-ignore", "--", *paths, environment=environment)
    return ignored.returncode == 0 and set(ignored.stdout.splitlines()) == set(paths)


def git_policy_config(environment):
    observed = factory.git_run(".", "config", "--null", "--list", "--show-origin", "--includes", environment=environment)
    fields = observed.stdout.split("\0")
    if observed.returncode or fields[-1] or len(fields) % 2 != 1:
        raise factory.FactoryError("Cannot inspect configured hooks/signing; restore Git configuration before another attempt")
    # Every worktree shares one config file, so a push -u or a merged-branch prune in another worktree rewrites
    # branch.* sections mid-commit; they name upstreams and never change how a commit is made.
    guarded = "\0".join(origin + "\0" + row for origin, row in zip(fields[0:-1:2], fields[1:-1:2])
                        if not row.partition("\n")[0].lower().startswith("branch."))
    return fields, hashlib.sha256(guarded.encode()).hexdigest()


def commit_policy(args, environment):
    """Keep executable callbacks out of metadata-writing and signing phases."""
    fields, fingerprint = git_policy_config(environment)
    root, common = Path(factory.git_worktree(".")), factory.git_common_dir(".")
    allowed = {common / "config", common / "config.worktree", args.worktree_git_dir / "config.worktree"}
    values, drivers, filter_flags, config_paths = {}, set(), [], set()
    for origin, row in zip(fields[0:-1:2], fields[1:-1:2]):
        key, _, value = row.partition("\n")
        values[key.lower()] = value
        if origin.startswith("file:"):
            path = (root / Path(origin[5:])).resolve()
            config_paths.add(path)
            if path.is_relative_to(root) and path not in allowed:
                raise factory.FactoryError("Unsupported configured hooks/signing: keep Git configuration outside writer-controlled source")
            if key.lower() == "include.path" or key.lower().startswith("includeif.") and key.lower().endswith(".path"):
                target = (path.parent / Path(value).expanduser()).resolve()
                config_paths.add(target)
                if "%" in value or target.is_relative_to(root) and target not in allowed:
                    raise factory.FactoryError("Unsupported configured hooks/signing: includes cannot load writer-controlled configuration")
        if (key.lower().startswith("filter.") and key.lower().endswith((".clean", ".smudge", ".process")) and value.strip()):
            drivers.add(key.rsplit(".", 1)[0][7:])
            filter_flags.extend(["-c", key + "="])
        if (key.lower() == "core.alternaterefscommand" and value.strip()
                or key.lower() == "extensions.partialclone" and value.strip()
                or key.lower().startswith("remote.") and key.lower().endswith(".promisor") and value.lower() in {"true", "yes", "on", "1"}):
            raise factory.FactoryError("Unsupported configured hooks/signing: use complete local objects without executable alternate-ref helpers")
    hooks = factory.git_run(".", "rev-parse", "--path-format=absolute", "--git-path", "hooks", environment=environment)
    if hooks.returncode:
        raise factory.FactoryError("Cannot inspect configured hooks/signing; restore hook configuration before another attempt")
    directory = Path(hooks.stdout.removesuffix("\n"))
    active = sorted(path.name for path in directory.iterdir() if path.is_file() and os.access(path, os.X_OK)
                    and not path.name.endswith(".sample")) if directory.is_dir() else []
    if active and directory.resolve() not in {common / "hooks", args.worktree_git_dir / "hooks"}:
        if not generated_hooks(directory, active, root, environment):
            raise factory.FactoryError("Unsupported configured hooks/signing: external hook paths require an inspected explicit local commit")
        # The writer's own install produced them, like husky's `.husky/_` from npm install (#138): ignored output,
        # discarded before the commit and listed in the receipt's `discarded`, never run on the host.
        active = []
    if any(name != "pre-commit" for name in active):
        raise factory.FactoryError("Unsupported configured hooks/signing: only the separately confined pre-commit hook is supported")
    enabled = factory.git_run(".", "config", "--bool", "--get", "commit.gpgsign", environment=environment)
    if enabled.returncode not in (0, 1):
        raise factory.FactoryError("Cannot inspect configured hooks/signing; repair commit.gpgsign before another attempt")
    flags = ["-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
             "-c", "core.splitIndex=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
             "-c", "i18n.commitEncoding=UTF-8", *filter_flags]
    if enabled.stdout.strip() == "true":
        keygen = shutil.which("ssh-keygen", path=os.defpath)
        program = values.get("gpg.ssh.program", "ssh-keygen")
        selected = shutil.which(program, path=os.defpath)
        if (values.get("gpg.format") != "ssh" or not keygen or not selected
                or Path(selected).resolve() != Path(keygen).resolve()):
            raise factory.FactoryError("Unsupported configured hooks/signing: signed factory commits require the operating system's SSH signer")
        flags.extend(["-c", "gpg.format=ssh", "-c", "commit.gpgsign=true",
                      "-c", "gpg.ssh.program=" + keygen])
        if values.get("user.signingkey"):
            flags.extend(["-c", "user.signingkey=" + values["user.signingkey"]])
    else:
        flags.extend(["-c", "commit.gpgsign=false"])
    return dict(fingerprint=fingerprint,
                precommit=directory.resolve() / "pre-commit" if "pre-commit" in active else None, flags=flags, drivers=drivers, config_paths=config_paths)


def probe_precommit(args, config_paths, command, grants):
    """Exercise only the selected version command in the actual callback profile."""
    with isolated_git(args, factory.repository_identity("."), read_only=True, config_paths=config_paths, probe_grants=grants):
        prefix, environment = factory.GIT_EXECUTION.get()
        try:
            version = subprocess.run([*prefix(), *command, "--version"], env=environment,
                stdin=subprocess.DEVNULL, capture_output=True, timeout=factory.GIT_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise factory.FactoryError("Unsupported pre-commit installation: cannot start its runtime in the restricted Git profile") from exc
        if version.returncode or not version.stdout.startswith(b"pre-commit "):
            raise factory.FactoryError(f"Unsupported pre-commit installation: repair {shlex.join(command)} --version "
                                       "so it runs in the restricted Git profile")


def recovery_policy(fingerprint, hook, admitted=None):
    if hook is None:
        return dict(git=fingerprint), None
    # A standalone hook may be a link. Bind its actual target, mode and bytes.
    target = hook.resolve(strict=True)
    content = factory.read_record_bytes(target)
    policy: dict = dict(git=fingerprint, hook=str(target), mode=stat.S_IMODE(target.lstat().st_mode),
                        cache=str(precommit_cache(os.environ)), hook_sha256=hashlib.sha256(content).hexdigest())
    selection = precommit_selection(hook, content)
    # A legacy digest (including null) binds the config independently of tool selection.
    if selection or admitted is not None and "config_sha256" in admitted:
        config = Path(factory.git_worktree(".")) / ".pre-commit-config.yaml"
        policy["config_sha256"] = hashlib.sha256(factory.read_record_bytes(config)).hexdigest() if os.path.lexists(config) else None
    return policy, selection


def matches_hook_policy(policy, admitted):
    observed, _ = recovery_policy(policy["fingerprint"], policy["precommit"], admitted)
    return observed == admitted


def checked_precommit(args, admitted=None, *, required=False):
    environment = factory.command_environment()
    roots = commit_roots(args)
    hook = local_precommit_hook(args, environment, roots)
    _, fingerprint = git_policy_config(environment)
    policy, selection = recovery_policy(fingerprint, hook, admitted)
    if admitted is not None and policy != admitted:
        raise factory.FactoryError("Admitted writer hook or Git signing policy changed before staging; inspect the original configuration")
    if required and selection is None:
        raise factory.FactoryError("Original hook does not select a supported pre-commit runtime; preserve the retained evidence for inspection")
    command, paths, cache = precommit_paths(hook, selection, environment, roots)
    if command:
        probe_precommit(args, commit_policy(args, environment)["config_paths"], command, (paths, cache))
        return policy, True
    return policy, False


def scanner_binary(args):
    roots = (Path(factory.git_worktree(".")), factory.git_common_dir("."), args.worktree_git_dir,
             Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve())
    def tool(name):
        selected = shutil.which(name)
        if not selected:
            raise factory.FactoryError("Install a native Gitleaks release, or Go for an unstamped Go build, before automatic writer commits")
        path = Path(selected).resolve()
        if not path.is_file() or any(path.is_relative_to(root) for root in roots):
            raise factory.FactoryError("Install scanner tools outside writer-controlled and temporary paths before automatic commits")
        with path.open("rb") as stream:
            if stream.read(2) == b"#!":
                raise factory.FactoryError("Use native scanner tools rather than script wrappers for automatic commits")
        return path
    binary = tool("gitleaks")
    try:
        scanner = factory.decode_json((factory.ROOT / "config/scanner.json").read_text())
        pinned = scanner.get("gitleaks") if isinstance(scanner, dict) else None
        pin = re.fullmatch(r"([0-9]+\.[0-9]+\.[0-9]+)", pinned) if isinstance(pinned, str) else None
        if pin is None:
            raise factory.FactoryError("Restore the pinned Gitleaks version in the runtime's config/scanner.json before automatic commits")
        version = subprocess.run([str(binary), "version"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=10, check=False, env=tool_environment())
        verified = not version.returncode and not version.stderr and version.stdout.strip() == pin[1]
        if not version.returncode and not version.stderr and version.stdout.strip() == "version is set by build process":
            metadata = subprocess.run([str(tool("go")), "version", "-m", str(binary)], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=10, check=False, env=tool_environment())
            module = "\tmod\tgithub.com/zricethezav/gitleaks/v8\tv" + pin[1] + "\t"
            verified = not metadata.returncode and not metadata.stderr and any(
                line.startswith(module) for line in metadata.stdout.splitlines())
        if not verified:
            raise factory.FactoryError("Scanner identity/version does not match the Gitleaks pin; install the pinned native release before starting a writer")
    except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired):
        raise factory.FactoryError("Cannot verify the pinned scanner; restore its native installation and manifest before starting a writer") from None
    return binary


def added_lines(patch):
    """The lines a unified diff adds, each with the path it belongs to (labels are best effort)."""
    path, in_hunk = None, False
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            path, in_hunk = None, False
        elif not in_hunk and line.startswith(b"+++ "):
            label = line[4:].decode("utf-8", "replace").strip('"')
            path = label[2:] if label.startswith("b/") else label
        elif line.startswith(b"@@"):
            in_hunk = True
        elif in_hunk and line.startswith(b"+"):
            yield path, line[1:]


def scan_staged(args, receipt, *, git_scope=isolated_git):
    """Scan what the writer adds, and the commit metadata, without a signer.

    Only the writer's additions are its responsibility: a repository whose existing tree
    holds test fixtures or documentation examples that match default rules must still
    accept commits. The writer cannot exempt its additions: allow comments and ignore
    files are disabled.
    """
    if getattr(args, "_gitleaks", None) is None:
        args._gitleaks = scanner_binary(args)
    # Resolve identities against the same original config/environment used by
    # the final commit; the private scanner view omits that configuration.
    with git_scope(args, receipt["repository_identity"]):
        identities = [factory.git_run(".", "var", name) for name in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT")]
        if any(value.returncode for value in identities):
            raise factory.FactoryError("Cannot resolve commit identities for secret scanning; configure valid Git author/committer identities before another attempt")
        identity_text = "\n".join(value.stdout for value in identities)
    with git_scope(args, receipt["repository_identity"], read_only=True):
        scope = factory.GIT_EXECUTION.get()
        if scope is None:
            raise factory.FactoryError("Secret scanning requires the isolated Git profile; no host fallback is allowed")
        prefix, environment = scope
        environment["PATH"] = os.defpath
        config = Path(environment["TMPDIR"]) / "scanner.toml"
        config.write_text("[extend]\nuseDefault = true\n")
        staged, parent = receipt["commit"]["staged_tree"], args.candidate
        paths = factory.git_run(".", "diff", "--name-only", "-z", "--no-renames", parent, staged)
        if paths.returncode or paths.stdout and not paths.stdout.endswith("\0"):
            raise factory.FactoryError("Cannot read changed filenames for secret scanning; inspect the retained tree before another attempt")
        report = Path(environment["TMPDIR"]) / "scan-report.json"
        try:
            # Build the additions ourselves rather than use the scanner's Git-diff parser:
            # some versions report success after Git stderr errors without scanning them.
            patch = subprocess.run([*prefix(), factory.git_binary(), "--no-replace-objects", "diff", "--no-ext-diff",
                "--no-textconv", "--text", "--unified=0", "--no-renames", "--no-color", parent, staged],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment, timeout=factory.GIT_SECONDS, check=False)
            if patch.returncode:
                raise factory.FactoryError("Cannot read the writer's changes for secret scanning; inspect the retained tree before another attempt")
            header = (identity_text + "\n" + args.commit_message + "\n" + paths.stdout.replace("\0", "\n")).encode()
            sources, chunks = [], [header]
            line_number = header.count(b"\n") + 1
            for path, line in added_lines(patch.stdout):
                sources.append((line_number, path))
                chunks.append(line + b"\n")
                line_number += 1
            with tempfile.TemporaryFile(dir=environment["TMPDIR"]) as stream:
                stream.write(b"".join(chunks))
                stream.flush()
                stream.seek(0)
                result = subprocess.run([*prefix(), str(args._gitleaks), "stdin",
                    "--config", str(config), "--gitleaks-ignore-path", os.devnull, "--ignore-gitleaks-allow",
                    "--redact=100", "--no-banner", "--log-level", "error", "--timeout", str(factory.GIT_SECONDS),
                    "--report-format", "json", "--report-path", str(report)],
                    stdin=stream, env=environment, capture_output=True, timeout=factory.GIT_SECONDS + 5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise factory.FactoryError(factory.SCANNER_UNAVAILABLE) from None
        if result.returncode or result.stderr:
            raise Refusal("Secret scan refused the writer's additions" + scan_findings(report, sources)
                          + "; inspect them before another attempt. No commit was retried")


def scan_findings(report, sources):
    """Redacted rule and path for each finding, when the scanner wrote its report."""
    try:
        findings = json.loads(report.read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(findings, list) or not findings:
        return ""
    def where(line):
        if not isinstance(line, int):
            return "commit metadata"
        found = [path for start, path in sources if start <= line]
        return found[-1] if found and found[-1] else "commit metadata"
    labels = sorted({f'{item.get("RuleID", "unknown rule")} in {where(item.get("StartLine"))}'
                     for item in findings if isinstance(item, dict)})
    return ": " + ", ".join(labels[:20]) + (f" and {len(labels) - 20} more" if len(labels) > 20 else "")


def check_git_operation(args):
    markers = ("CHERRY_PICK_HEAD", "MERGE_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "BISECT_START")
    if any(os.path.lexists(args.worktree_git_dir / name) for name in markers):
        raise factory.FactoryError("In-progress Git operation; finish or abort it in the assigned worktree before a factory commit")


def discard(root, entries):
    """Remove the writer's ignored outputs without running Git on the host.

    The sandboxed git clean cannot write the directories Codex's sandbox protects (.codex/, .agents/), where
    an acr realize left output. The paths come from the sandboxed status; a link goes, its target stays.
    """
    for entry in entries:
        target = root / entry.rstrip("/")
        if (".." in Path(entry).parts or Path(entry).is_absolute()
                or any(parent.is_symlink() for parent in target.parents if parent != root and root in parent.parents)):
            raise factory.FactoryError("A writer's ignored output sits under a link or outside its checkout; inspect it before another attempt")
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
        except OSError as exc:
            # A read-only tree (a node_modules with 0555 directories) must name itself, not pass as I/O trouble.
            raise factory.FactoryError(f"Cannot discard the writer's ignored output {entry!r} ({exc.strerror}); "
                                       "inspect it before another attempt") from None


def writer_paths(root):
    paths = factory.git_run(root, "-c", "core.fsmonitor=false", "ls-files", "--cached", "--others",
                            "--exclude-standard", "-z", environment=factory.command_environment())
    if paths.returncode:
        raise factory.FactoryError("Cannot inspect writer source paths; restore Git access before staging changes")
    return [name for name in paths.stdout.split("\0") if name]


def retained_files_digest(root, paths, *, expected=None):
    """Bind effective Git source classification to the retained filesystem evidence."""
    digest = hashlib.sha256()
    source = set(paths)
    extra = None
    for name in sorted(paths):
        digest.update(os.fsencode(name) + b"\0")
    digest.update(b"\0")
    device = root.stat().st_dev
    def unreadable(error):
        raise error
    for directory, dirs, files in os.walk(root, onerror=unreadable):
        current = Path(directory)
        if current == root and ".git" in dirs:
            dirs.remove(".git")
        if current != root and not dirs and not files:
            extra = current
        dirs.sort()
        for name in ([""] if current == root else []) + sorted(files) + dirs:
            path = current / name
            info = path.lstat()
            relative = path.relative_to(root)
            digest.update(os.fsencode(relative) + b"\0")
            digest.update(f"{info.st_dev}:{info.st_ino}:{info.st_mode}:{info.st_ctime_ns}\0".encode())
            if info.st_dev != device:
                raise factory.FactoryError("Retained writer files include a mount; inspect the original edits")
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                included = relative.as_posix() in source
                if path != root / ".git" and not included:
                    extra = path
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    if not os.path.samestat(info, os.fstat(fd)):
                        raise factory.FactoryError("Retained writer file changed during inspection")
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
            elif not stat.S_ISDIR(info.st_mode):
                raise factory.FactoryError("Retained writer files are shared, linked or mounted; inspect the original edits")
    result = digest.hexdigest()
    if extra is not None:
        raise factory.FactoryError(f"Commit-only recovery preserves ignored output and empty directories ({extra!s}); "
                                   "inspect the retained checkout and Git ignore scope for an explicit local commit")
    if expected is not None and result != expected:
        raise factory.FactoryError("Retained writer files changed or Git ignore scope differs; inspect the original edits and exclusion rules")
    return result


def check_filters(git, names, drivers):
    for start in range(0, len(names), 100):
        attributes = git("check-attr", "-z", "filter", "--", *names[start:start + 100])
        fields = attributes.stdout.split("\0")
        if attributes.returncode or fields[-1] or len(fields) % 3 != 1:
            raise factory.FactoryError("Cannot inspect configured hooks/signing; repair Git attribute access before another attempt")
        if any(value in drivers for value in fields[2:-1:3]):
            raise factory.FactoryError("Unsupported configured hooks/signing: active Git filters require an inspected explicit local commit")


def stage_writer(git, environment):
    staged = git("add", "--all", "--", ".", environment=environment)
    if staged.returncode:
        raise factory.FactoryError("Cannot stage writer changes; inspect the retained commit intent, index and worktree before correcting it")
    if git("update-index", "--no-split-index", environment=environment).returncode:
        raise factory.FactoryError("Cannot prepare the assignment index; inspect its retained staged work before another attempt")


def check_cached_tree(root, tree):
    checked = factory.git_run(root, "-c", "core.fsmonitor=false", "diff-index", "--cached",
        "--quiet", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none", tree, "--")
    if checked.returncode:
        raise factory.FactoryError("Staged source differs from the retained writer tree; inspect the index")


def staged_tree(git, environment):
    tree = git("write-tree", environment=environment)
    if tree.returncode:
        raise factory.FactoryError("Cannot record the staged writer tree; inspect the retained index and commit intent")
    return tree.stdout.strip()


def commit_changes(args, receipt, *, git_scope=isolated_git, scan=scan_staged):
    """Commit an opted-in writer's finished work in the factory Git sandbox."""
    check_git_operation(args)
    if factory.git_commit(".", "HEAD") != args.candidate:
        raise factory.FactoryError("Writer changed Git HEAD before the factory commit; inspect the original candidate and retained work without retrying")
    if factory.repository_identity(".") != receipt["repository_identity"] or factory.git_dir(".") != args.worktree_git_dir:
        raise factory.FactoryError("Writer repository/worktree changed; restore the original checkout before inspecting its commit")
    root = Path(factory.git_worktree("."))
    environment = factory.command_environment()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    policy = commit_policy(args, environment)
    retry = "before_commit_retry" in receipt
    evidence = receipt["commit_retry_evidence"] if retry else args._commit_policy
    admitted = evidence["hook_policy"]
    if not matches_hook_policy(policy, admitted):
        raise factory.FactoryError("Admitted writer hook or Git policy changed before staging")
    def git(*command, **options):
        return factory.git_run(".", *policy["flags"], *command, **options)
    # Even status can execute configured clean filters; retain intent first.
    if retry:
        # Reading a split index can freshen its real base. Recheck before any
        # writable Git command opens the index bound by the failed receipt.
        with git_scope(args, receipt["repository_identity"], evidence_only=True):
            if index_witness(root, Path(receipt["repository_identity"]["common_dir"]), args.worktree_git_dir) != evidence["index"]:
                raise factory.FactoryError("Retained writer index changed after commit intent; inspect the original staging state")
    paths = writer_paths(root)
    check_filters(git, paths, policy["drivers"])
    pending = {}
    for name in paths:
        source = root / name
        if any(parent.is_symlink() for parent in source.parents if parent != root and root in parent.parents):
            raise factory.FactoryError("Writer contains a symlinked source directory; restore independent source paths inside its assigned worktree")
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue  # Tracked deletions are part of the writer's change.
        if not stat.S_ISREG(info.st_mode):
            raise factory.FactoryError("Writer contains linked or non-regular source; inspect the retained changes and use independent regular files")
        if info.st_nlink > 1:
            # Materialize finished output without changing its other hard links.
            pending[source] = (info.st_dev, info.st_ino)
    if pending:
        if retry:
            raise factory.FactoryError("Retained writer files are shared; inspect the original edits")
        factory.remember_writer_links(args, pending)
    def ignored():
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored", environment=environment)
        if status.returncode:
            raise factory.FactoryError("Cannot read writer Git status; restore Git access before staging changes")
        return [entry[3:] for entry in status.stdout.split("\0") if entry.startswith("!! ")]
    expected_tree = None
    if retry:
        expected_tree = evidence["expected_tree"]
        retained_files_digest(root, paths, expected=evidence["files"])
    else:
        # A provisioned worktree starts with no ignored files, so these are the writer's disposable
        # outputs (test caches, bytecode, installs). The factory discards them and records the paths.
        discarded = ignored()
        discard(root, discarded)
        if discarded and ignored():
            raise factory.FactoryError("Cannot discard the writer's ignored outputs; inspect them before another attempt")
        # Git cannot track empty directories (test suites leave them), so they are disposable too.
        for current, _, _ in os.walk(root, topdown=False):
            directory = Path(current)
            if directory != root and ".git" not in directory.relative_to(root).parts and not any(directory.iterdir()):
                directory.rmdir()
                discarded.append(directory.relative_to(root).as_posix() + "/")
        if discarded:
            receipt["commit"]["discarded"] = discarded
            factory.save(args.receipt, receipt)
    stage_writer(git, environment)
    entries = git("ls-files", "--stage", "-z")
    if entries.returncode:
        raise factory.FactoryError("Cannot inspect staged writer paths; restore Git access and inspect the retained attempt")
    added = git("diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=A",
                "--no-ext-diff", "--no-textconv", args.candidate)
    if added.returncode:
        raise factory.FactoryError("Cannot inspect staged writer files; restore Git access and inspect the retained attempt")
    additions = set(added.stdout.split("\0"))
    try:
        for entry in entries.stdout.split("\0"):
            if not entry:
                continue
            metadata, name = entry.split("\t", 1)
            mode, _, stage = metadata.split()
            source = root / name
            if any(parent.is_symlink() for parent in source.parents if parent != root and root in parent.parents):
                raise factory.FactoryError("Writer staged a symlinked source directory; inspect its retained changes before committing")
            info = source.lstat()
            if mode not in {"100644", "100755"} or stage != "0" or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise factory.FactoryError("Writer staged linked or non-regular source; inspect the retained changes and use independent regular files")
            if name in additions and (mode == "100755" or info.st_mode & stat.S_IXUSR):
                # #269: check the first 8 KiB for NUL, independently of Git diff attributes.
                try:
                    with source.open("rb") as stream:
                        binary = b"\0" in stream.read(8192)
                except OSError:
                    raise factory.FactoryError("Cannot read a staged executable addition; inspect the retained worktree and restore read access") from None
                if binary:
                    raise Refusal("Writer left new executable binary output. Inspect staged additions and move build "
                                  "outputs to scratch outside the checkout or under the repository's existing ignores "
                                  "before correcting the attempt. Nothing was committed")
    except ValueError:
        raise factory.FactoryError("Cannot decode the writer index; inspect Git compatibility and the retained changes before committing") from None
    tree = staged_tree(git, environment)
    if retry and tree != expected_tree:
        raise factory.FactoryError("Staged source differs from the retained writer tree; inspect the index and original edits before committing")
    receipt["commit"].update(state="committing", staged_tree=tree)
    factory.save(args.receipt, receipt)
    unchanged = git("diff", "--cached", "--quiet", "--exit-code", "--no-ext-diff", "--no-textconv", args.candidate)
    if unchanged.returncode == 0:
        receipt["commit"].update(state="unchanged", candidate=args.candidate)
        factory.save(args.receipt, receipt)
        return
    if unchanged.returncode != 1:
        raise factory.FactoryError("Cannot compare staged writer changes; inspect the retained index before another action")
    scan(args, receipt, git_scope=git_scope)
    retry_scope = {"staged_tree": expected_tree} if retry else {}
    hooked = None
    if policy["precommit"]:
        if not matches_hook_policy(policy, admitted):
            raise factory.FactoryError("Admitted writer hook changed before execution")
        with git_scope(args, receipt["repository_identity"], read_only=True, config_paths=policy["config_paths"],
                       **retry_scope):
            hooked = factory.git_run(".", "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
                "-c", "maintenance.auto=false", "-c", "core.splitIndex=false",
                "hook", "run", "pre-commit", environment=environment)
            checked = factory.git_run(".", "-c", "core.fsmonitor=false", "diff-index", "--cached", "--quiet",
                "--no-ext-diff", "--no-textconv", receipt["commit"]["staged_tree"])
            if checked.returncode:
                raise factory.FactoryError(factory.HOOK_CHANGED_INDEX)
        if hooked.returncode:
            raise factory.FactoryError("Writer commit failed: pre-commit refused" + git_said(hooked)
                                       + "; inspect the retained commit intent, Git HEAD and configured hooks/signing. No commit was retried")
    if commit_policy(args, environment) != policy or not matches_hook_policy(policy, admitted):
        raise factory.FactoryError("Git configuration changed during pre-commit; inspect the retained work before another attempt")
    try:
        with git_scope(args, receipt["repository_identity"], signing=True, **retry_scope):
            committed = git("commit", "--message", args.commit_message, environment=environment)
    except factory.FactoryError as exc:
        # The cause is kept: nanoclaw's bug-reminder-precheck correction-7 lost it and was blamed on husky hooks,
        # which this commit never runs.
        raise factory.FactoryError(f"Writer commit outcome is uncertain ({exc}); inspect the retained commit intent, "
                                   "Git HEAD and hooks before another action. No commit was retried") from None
    if committed.returncode:
        raise factory.FactoryError("Writer commit failed" + git_said(committed) + "; inspect the retained commit intent, "
                                   "Git HEAD and configured hooks/signing before authorizing a correction. No commit was retried")
    with factory.local_git_reads():
        candidate = factory.git_commit(".", "HEAD")
        check_commit_headers(".", candidate, args.candidate, receipt["commit"]["staged_tree"])
    receipt["commit"].update(state="created", candidate=candidate)
    factory.save(args.receipt, receipt)
    if retry:
        # A tracked deletion drops out of ls-files after add. The raw witness
        # retains the whole pre-add classification, including those absent paths.
        check_cached_tree(root, expected_tree)
        if set(writer_paths(root)) != {name for name in paths if (root / name).is_file()}:
            raise factory.FactoryError("Settled writer paths differ from the original staging inputs")
        retained_files_digest(root, paths, expected=evidence["files"])
    return hooked


def check_commit_receipt(receipt, args, repository, *, historical=False):
    """Check commit evidence, including Codex receipts that predate factory commits."""
    if factory.repository_identity(repository) != receipt["repository_identity"]:
        raise factory.FactoryError("Admitted repository identity changed; restore its original repository marker before validating provenance")
    if not historical and (factory.repository_identity(str(args.cwd)) != receipt["repository_identity"]
            or factory.git_dir(str(args.cwd)) != args.worktree_git_dir):
        raise factory.FactoryError("Assignment worktree binding differs at collection; restore its original repository and Git directory")
    if args.write and not historical and factory.git_commit(str(args.cwd), "HEAD") != receipt["candidate"]:
        raise factory.FactoryError("Writer candidate differs from the assigned worktree HEAD; inspect its retained checkout before collection")
    if factory.git_commit(repository, receipt["candidate"]) != receipt["candidate"]:
        raise factory.FactoryError("Restore the original writer candidate objects before validating historical provenance")
    if factory.git_commit(repository, receipt["inputs"]["candidate"]) != receipt["inputs"]["candidate"]:
        raise factory.FactoryError("Restore the original assignment parent objects before validating provenance")
    tree_object = factory.git_run(repository, "cat-file", "-e", receipt["candidate"] + "^{tree}")
    if tree_object.returncode:
        raise factory.FactoryError("Restore the original candidate tree objects before validating provenance")
    commit = receipt.get("commit")
    if receipt["kind"] == "codex-execution" and receipt["schema_version"] == 4:
        if "commit" in receipt or args.commit_message is not None:
            raise factory.FactoryError("Legacy receipt cannot supply a factory commit; inspect the original attempt without rewriting or relaunching it")
        return
    expected = args.commit_message is not None and receipt["report"]["outcome"] == "completed"
    if "commit" not in receipt or (commit is None and expected):
        raise factory.FactoryError("Factory commit evidence is missing; inspect the original receipt and Git HEAD before collection")
    if commit is None:
        return
    if (not expected or not args.write or not isinstance(commit, dict)
            or set(commit) - {"discarded"} != {"state", "parent", "message", "staged_tree", "candidate"}
            or "discarded" in commit and (not isinstance(commit["discarded"], list) or not commit["discarded"]
                                          or any(not isinstance(name, str) or not name for name in commit["discarded"]))
            or commit.get("state") not in {"created", "unchanged"}
            or commit.get("parent") != receipt["inputs"]["candidate"]
            or commit.get("candidate") != receipt["candidate"]
            or commit.get("message") != args.commit_message
            or not isinstance(commit.get("staged_tree"), str)
            or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit["staged_tree"])
            or (commit["state"] == "unchanged") != (commit["candidate"] == commit["parent"])):
        raise factory.FactoryError("Factory commit evidence differs from this assignment; inspect its original intent and Git history")
    check_commit_headers(repository, commit["candidate"], commit["parent"] if commit["state"] == "created" else None,
                         commit["staged_tree"])


def check_commit_headers(repository, candidate, parent, tree):
    raw = factory.git_run_bytes(repository, "cat-file", "commit", candidate)
    end = raw.stdout.find(b"\n\n")
    if raw.returncode or end < 0:
        raise factory.FactoryError("Restore the original commit headers before validating provenance")
    headers = raw.stdout[:end].split(b"\n")
    if parent is not None:
        parents = [line[7:] for line in headers if line.startswith(b"parent ")]
        if parents != [parent.encode()]:
            raise factory.FactoryError("Factory commit parent differs from the assignment; inspect its original Git history before collection")
    if [line[5:] for line in headers if line.startswith(b"tree ")] != [tree.encode()]:
        raise factory.FactoryError("Factory commit staged tree differs from the candidate; inspect the original receipt and Git tree before collection")


def prepare_writer(args, sandbox, roots):
    """Pre-launch checks for an opted-in writer; raises before any native effect."""
    if any(sandbox.is_relative_to(root) for root in roots):
        raise factory.FactoryError("Use a trusted Codex installation outside the writer checkout and Git metadata")
    args.sandbox = sandbox
    args._git_python = trusted_git_runtime(args)
    args._checkout_inodes = [factory.interpreter_identity(path) for path in roots]


def prepare_commit(args, *, scan=scan_staged):
    """Pre-launch checks for a factory commit: clean Git state and the pinned scanner."""
    check_git_operation(args)
    try:
        policy, args._precommit_selected = checked_precommit(args)
    except (factory.FactoryError, OSError, ValueError) as exc:
        key = args.job.rsplit("/", 1)[-1]
        raise factory.FactoryError(f"{exc}. Repair the installed hook's selected Python, or for a PATH tool run "
            'export PATH="/path/to/pre-commit-venv/bin:$PATH". Repeat the original '
            f'Factory launch with a fresh assignment ID (such as --id {key[:56]}-repair) if {key} was retained') from None
    admission: dict = {"hook_policy": policy}
    if args._precommit_selected and getattr(args, "codex", None):
        admission["scanner_sha256"] = hashlib.sha256((factory.ROOT / "config/scanner.json").read_bytes()).hexdigest()
    args._commit_policy = admission
    if scan is scan_staged:
        args._gitleaks = scanner_binary(args)


def index_witness(root, common, admin, private=None):
    """Bind the on-disk index and its referenced base. Git resolves the base in the read-only scope."""
    directories = [factory.interpreter_identity(path) for path in (root, common, admin)]
    digest = hashlib.sha256(json.dumps(directories, sort_keys=True).encode())
    def observe(path, copy=None):
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or identity(info) != identity(path.lstat()):
                raise factory.FactoryError("Restore an independent regular writer index and split-index base")
            data = stream.read()
            if (len(data) != info.st_size or identity(info) != identity(os.fstat(fd))
                    or identity(info) != identity(path.lstat())):
                raise factory.FactoryError("Retained writer index changed during inspection")
        digest.update(json.dumps([path.name, identity(info)]).encode())
        digest.update(hashlib.sha256(data).digest())
        if copy is not None:
            copy.write_bytes(data)
            os.utime(copy, ns=(info.st_atime_ns, info.st_mtime_ns))
            if copy.stat().st_mtime_ns != info.st_mtime_ns or copy.read_bytes() != data:
                raise factory.FactoryError("Cannot reproduce the original writer index bytes and timestamp")
    observe(admin / "index", private)
    shared = factory.git_run(root, "-c", "core.fsmonitor=false", "rev-parse", "--path-format=absolute", "--shared-index-path")
    name = shared.stdout.removesuffix("\n")
    base = Path(name)
    if shared.returncode or name and (
            base.parent != admin or not re.fullmatch(r"sharedindex\.(?:[a-f0-9]{40}|[a-f0-9]{64})", base.name)):
        raise factory.FactoryError("Cannot identify the original split-index base")
    if name:
        observe(base)
    return digest.hexdigest()


def capture_retry_evidence(args, identity, admitted, git_scope):
    """Run ordinary staging on an exact private index while the real inputs stay read-only."""
    root = Path(factory.git_worktree("."))
    admin = args.worktree_git_dir
    common = Path(identity["common_dir"])
    def check_location():
        if (factory.git_dir(".") != admin or factory.repository_identity(".") != identity
                or Path(factory.git_worktree(args.cwd)) != root or Path.cwd() != Path(args.cwd).resolve()
                or [factory.interpreter_identity(p) for p in (root, common, admin)] != args._checkout_inodes
                or factory.git_commit(".", "HEAD") != args.candidate or os.path.lexists(admin / "index.lock")):
            raise factory.FactoryError("Retained checkout, HEAD or index lock differs from the original writer")
        check_git_operation(args)
    with git_scope(args, identity, evidence_only=True):
        scope = factory.GIT_EXECUTION.get()
        environment = scope[1] if scope else factory.command_environment()
        check_location()
        policy = commit_policy(args, environment)
        if not matches_hook_policy(policy, admitted):
            raise factory.FactoryError("Admitted writer hook or Git policy changed before recording retry evidence")
        with tempfile.TemporaryDirectory(prefix="retry-tree-", dir=environment.get("TMPDIR")) as temporary:
            index = Path(temporary) / "index"
            original = index_witness(root, common, admin, index)
            factory.check_parent_index(root, args.candidate)
            paths = writer_paths(root)
            files = retained_files_digest(root, paths)
            objects = Path(temporary) / "objects"
            (objects / "info").mkdir(parents=True)
            (objects / "info/alternates").write_text(str(common / "objects") + "\n")
            private = {**environment, "GIT_INDEX_FILE": str(index), "GIT_OBJECT_DIRECTORY": str(objects)}
            with factory.git_execution(scope[0] if scope else lambda: [], private):
                def git(*command, **options):
                    result = factory.git_run(root, *policy["flags"], *command, **options)
                    if command[0] == "check-attr" and result.stderr:
                        raise factory.FactoryError("Cannot read original Git attributes; inspect the retained checkout")
                    return result
                check_filters(git, paths, policy["drivers"])
                stage_writer(git, private)
                tree = staged_tree(git, private)
            retained_files_digest(root, writer_paths(root), expected=files)
            if index_witness(root, common, admin) != original:
                raise factory.FactoryError("Retained writer index changed during evidence staging")
            check_location()
            if commit_policy(args, environment) != policy or not matches_hook_policy(policy, admitted):
                raise factory.FactoryError("Admitted writer hook or Git policy changed during evidence staging")
            return dict(index=original, files=files, expected_tree=tree)


def commit_completed(args, receipt, identity, *, git_scope=isolated_git, scan=scan_staged):
    """Record commit intent for a completed report, commit it, and return the resulting HEAD."""
    committing = args.commit_message is not None and receipt["report"]["outcome"] == "completed"
    if committing:
        receipt["commit"] = dict(state="preparing", parent=args.candidate, message=args.commit_message,
                                 staged_tree=None, candidate=None)
        factory.save(args.receipt, receipt)
        try:
            retry = "before_commit_retry" in receipt
            evidence = receipt["commit_retry_evidence"] if retry else args._commit_policy
            checked_precommit(args, evidence["hook_policy"], required=retry or args._precommit_selected)
        except factory.FactoryError as exc:
            if ("before_commit_retry" not in receipt and receipt.get("kind") == "codex-execution"
                    and receipt.get("schema_version") == factory.CODEX_COMMIT_RECEIPT_VERSION
                    and "scanner_sha256" in args._commit_policy and str(exc).startswith("Unsupported pre-commit")):
                try:
                    proof = capture_retry_evidence(args, identity, evidence["hook_policy"], git_scope)
                    receipt["commit_retry_evidence"] = {**evidence, **proof, "refusal": str(exc)}
                except (factory.FactoryError, OSError) as proof_error:
                    raise factory.FactoryError(f"{exc}. Writer completed. Cannot prove the original normalized tree for retry: {proof_error}. "
                        "Preserve the original checkout, index, receipt and events for inspection.") from None
            raise
    with git_scope(args, identity) if args.commit_message is not None else nullcontext():
        if committing:
            commit_changes(args, receipt, git_scope=git_scope, scan=scan)
            if receipt["commit"]["state"] == "unchanged":
                # A writer removed two tracked files and reported completed, but they were back on disk when the
                # factory staged, so a verification round re-checked the old candidate (#166).
                raise Refusal("The writer reported completed, but its checkout ends identical to the candidate, so "
                              "there is nothing to commit or verify. If it changed files, something outside it restored "
                              "them; inspect its report and the worktree. A writer with nothing to change reports "
                              "blocked with its reasons")
        candidate = factory.git_commit(".", "HEAD")
        if committing and "before_commit_retry" in receipt:
            if (candidate != receipt["commit"]["candidate"] or factory.git_dir(".") != args.worktree_git_dir
                    or factory.repository_identity(".") != identity):
                raise factory.FactoryError("Settled writer HEAD or checkout differs from the proved commit")
            return candidate
        try:
            factory.check_checkout(".", ".", candidate, expected_identity=identity,
                                   expected_git_dir=args.worktree_git_dir)
        except factory.FactoryError as exc:
            outcome = receipt["report"]["outcome"]
            if args.commit_message is not None and outcome != "completed":
                # Two writers reported findings after a green gate and lost their commits to a misleading error.
                raise Refusal(f"The writer reported {outcome}, so the factory committed nothing and its edits remain "
                              "in the checkout; save them with factory.py reset and have a new writer finish with "
                              "outcome completed, listing residual findings in its artifacts") from None
            raise Refusal("The checkout is not clean after the run (" + str(exc) + ")") from None
    return candidate
