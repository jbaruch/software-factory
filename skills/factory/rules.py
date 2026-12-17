"""Install a checkout's declared agent rules before a worker runs in it.

A repository declares its rules in tracked manifests, `agents.yaml` for ACR and `tessl.json` for Tessl, but the
installed rules (`AGENTS.md`, `CLAUDE.md`, `.agents/`, `.tessl/`, `.claude/skills/`) are git-ignored, so a new
worktree has none of them (#371). `ensure(checkout)` runs each declared installer whose output is missing, puts back
any tracked file the installer rewrote (ACR adds a `freshness` line to `agents.yaml`), and returns the manifests whose
rules are installed. It raises RulesUnavailable when an installer fails or leaves its rules missing: a worker never
runs without the rules its repository declares (operator decision, 2026-12-17, with no fallback: the installers
read from GitHub, and without GitHub no work proceeds anyway).
"""

from pathlib import Path
import subprocess

# (manifest, the file a finished install leaves, installer command run in the checkout)
INSTALLERS = (
    ("agents.yaml", ".agents/registry.lock", ["acr", "install", "--project", ".", "--non-interactive"]),
    ("tessl.json", ".tessl/RULES.md", ["tessl", "install"]),
)


class RulesUnavailable(Exception):
    pass


def run(command, checkout):
    try:
        return subprocess.run(command, cwd=checkout, capture_output=True, text=True, check=True, timeout=300).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise RulesUnavailable(f"{' '.join(command[:2])} exited {exc.returncode} in {checkout}: {detail[0][:300]}. "
                               "Install the repository's rules there, then resubmit this worker.") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise RulesUnavailable(f"{command[0]} could not run in {checkout} ({type(exc).__name__}); install it, "
                               "then resubmit this worker.") from None


def modified(checkout):
    return set(run(["git", "diff", "--name-only"], checkout).split())


def ensure(checkout):
    path = Path(checkout)
    loaded = []
    for manifest, installed, command in INSTALLERS:
        if not (path / manifest).is_file():
            continue
        if not (path / installed).exists():
            before = modified(checkout)
            run(command, checkout)
            if rewritten := sorted(modified(checkout) - before):
                run(["git", "checkout", "--", *rewritten], checkout)
            if not (path / installed).exists():
                raise RulesUnavailable(f"{command[0]} install left no {installed} in {checkout}; install the "
                                       "repository's rules there, then resubmit this worker.")
        loaded.append(manifest)
    return loaded
