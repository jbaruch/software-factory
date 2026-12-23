"""Install a checkout's declared agent rules before a worker runs in it.

A repository declares its rules in tracked manifests, `agents.yaml` for ACR and `tessl.json` for Tessl, but the
installed rules (`AGENTS.md`, `CLAUDE.md`, `.agents/`, `.tessl/`, `.claude/skills/`) are git-ignored, so a new
worktree has none of them (#371). `ensure(checkout)` runs every declared installer, ACR first because a Tessl install
adds its section to the `AGENTS.md` ACR renders. The installers are idempotent and take seconds, and running them
each time also restores a rule file removed since the last install, which no lock file would show. Each manifest's
bytes are put back afterwards, even when an installer fails, because ACR adds a `freshness` line to `agents.yaml`
that must not reach a writer's commit. `ensure` returns the manifests whose installers ran, or raises
RulesUnavailable when one fails: a worker never runs without the rules its repository declares (operator decision,
2026-12-17, with no fallback: the installers read from GitHub, and without GitHub no work proceeds anyway).
"""

import os
from pathlib import Path
import subprocess

# (manifest, installer command run in the checkout), in the order they must run
INSTALLERS = (
    ("agents.yaml", ["acr", "install", "--project", ".", "--non-interactive"]),
    ("tessl.json", ["tessl", "install"]),
)


# The Mini launcher exports its Jev-only route and names those variables in this one. The route's proxy refuses GitHub
# API requests, so installers run without them (#383); a host's own proxy settings, never named there, stay.
SELECTOR_ROUTE = "FACTORY_SELECTOR_ROUTE"


class RulesUnavailable(Exception):
    pass


def run(command, checkout):
    route = {"TYPESAFE_API_KEY", SELECTOR_ROUTE, *os.environ.get(SELECTOR_ROUTE, "").split()}
    env = {name: value for name, value in os.environ.items() if name not in route}
    try:
        subprocess.run(command, cwd=checkout, capture_output=True, text=True, check=True, timeout=300, env=env)
    except subprocess.CalledProcessError as exc:
        # The cause comes first; ACR ends with a generic report link.
        detail = " / ".join(line.strip() for line in (exc.stderr or exc.stdout or "").splitlines() if line.strip())
        raise RulesUnavailable(f"{' '.join(command[:2])} exited {exc.returncode} in {checkout}: "
                               f"{detail[:300] or 'no output'}. "
                               "Install the repository's rules there, then resubmit this worker.") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise RulesUnavailable(f"{command[0]} could not run in {checkout} ({type(exc).__name__}); install it, "
                               "then resubmit this worker.") from None


def ensure(checkout):
    path = Path(checkout)
    declared = [(manifest, command) for manifest, command in INSTALLERS if (path / manifest).is_file()]
    saved = {manifest: (path / manifest).read_bytes() for manifest, _ in declared}
    try:
        for _, command in declared:
            run(command, checkout)
    finally:
        for manifest, data in saved.items():
            if (path / manifest).read_bytes() != data:
                (path / manifest).write_bytes(data)
    return [manifest for manifest, _ in declared]
