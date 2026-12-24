#!/usr/bin/env python3
"""Report a foreman's busy and idle seats, and hold a turn that would end with seats idle.

`seats.py report` prints one JSON object for the foreman's Rex session:
`{"seats": N, "busy": [labels], "idle": N}`. It exits 1 with a diagnostic when Rex cannot be read or the project's
seat setting is unusable, and 2 outside a Rex session.

`seats.py hook` is the Factory's stop hook. It reads the canonical stop payload on stdin. It stays silent for a worker,
for a repeated stop, outside a Rex session, and in a Rex session where dispatch.py never opened a worker.
The foreman's session comes from rex_session: REX_SESSION, or the session of the pane's REX_BLOCK. Otherwise,
with fewer busy seats than the project's count, it blocks the stop once, naming the idle seats. An unusable seat
setting blocks once with its repair. It never blocks because it could not read Rex; it says so on stderr.

A busy seat is a window in the session titled `<provider>/<model> <effort> · <role> · <id>`, the title dispatch.py
gives each worker, whose block still runs a process. The seat count is `seats` in the project's `.factory.json`,
default DEFAULT_SEATS.

Foreman record: this module owns `~/.local/state/software-factory/foremen/<session>.json`. dispatch.py writes it
through note_foreman when it opens a worker pane; the hook reads it. Schema version 1:
`{"schema_version": 1, "owner": "software-factory", "kind": "foreman", "session": <Rex session ID>,
"marked_at": <ISO 8601 UTC>}`. Every field is always present. A missing, unreadable or other-version record means
"not a foreman", so the hook stays silent; the next dispatch rewrites it at the current version.
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

# Operator decision, 2026-12-20 (#378): six seats unless the project's .factory.json sets another count.
DEFAULT_SEATS = 6
SETTINGS = ".factory.json"
# ACR installs this hook as a lone file, so it names closeout.py's state folder itself instead of importing it.
FOREMEN = Path.home() / ".local/state/software-factory/foremen"
SCHEMA_VERSION = 1
TITLE = re.compile(r"[^/\s]+/\S+ \S+ · [^·]+ · .+")


class Unreadable(Exception):
    """Rex or the seat setting could not be read."""


def foreman_mark(session):
    """The record that dispatch.py opened a worker in this Rex session."""
    return FOREMEN / f"{session.rpartition(':')[2]}.json"


def note_foreman(session):
    FOREMEN.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"schema_version": SCHEMA_VERSION, "owner": "software-factory", "kind": "foreman", "session": session,
              "marked_at": datetime.now(timezone.utc).isoformat()}
    target = foreman_mark(session)
    staged = target.with_suffix(".tmp")
    staged.write_text(json.dumps(record) + "\n")
    staged.replace(target)


def is_foreman(session):
    try:
        record = json.loads(foreman_mark(session).read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict) and record.get("schema_version") == SCHEMA_VERSION
            and record.get("kind") == "foreman" and record.get("session") == session)


def seat_count(project):
    path = Path(project) / SETTINGS
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return DEFAULT_SEATS
    except (OSError, ValueError) as exc:
        raise Unreadable(f"Repair {path}: {exc}") from exc
    seats = settings.get("seats", DEFAULT_SEATS) if isinstance(settings, dict) else None
    if type(seats) is not int or seats < 1:
        raise Unreadable(f'Repair {path}: set "seats" to a whole number of at least 1')
    return seats


def rex(*argv):
    env = {name: value for name, value in os.environ.items() if name != "TYPESAFE_API_KEY"}
    try:
        output = subprocess.run(["rex", *argv], capture_output=True, encoding="utf-8", check=True, timeout=10, env=env)
        return json.loads(output.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise Unreadable(f"Rex could not be read ({exc}); check the Rex server, then run seats.py report") from exc


def rex_session(environ):
    """The Rex session this pane runs in, or None outside Rex. Raises Unreadable when Rex cannot name it.

    Rex 1.0.1 panes export REX_BLOCK but no REX_SESSION, so the session is read from that block.
    """
    if environ.get("REX_SESSION"):
        return environ["REX_SESSION"]
    block = environ.get("REX_BLOCK")
    if not block:
        return None
    session = rex("block", "inspect", block, "--json")
    session = session.get("session_id") if isinstance(session, dict) else None
    if not (isinstance(session, str) and session.startswith("session:")):
        raise Unreadable(f"Rex named no session for {block}; check the Rex server, then retry")
    return session


def busy_seats(session):
    windows = rex("window", "ls", "-s", session, "--json")
    busy = []
    for window in windows.get("windows", []) if isinstance(windows, dict) else []:
        label = window.get("label")
        if not isinstance(label, str) or not TITLE.fullmatch(label):
            continue
        blocks = [block.get("block_id") for layer in window.get("layers", []) for block in layer.get("blocks", [])]
        for block in blocks:
            view = rex("block", "call", "process", "-s", session, "-b", block)
            # Rex reports a running process as its child, its foreground process or both, as dispatch.py reads it.
            processes = (view.get("child"), view.get("foreground")) if isinstance(view, dict) else ()
            if any(isinstance(process, dict) and type(process.get("pid")) is int and process["pid"] > 0
                   for process in processes):
                busy.append(label)
                break
    return busy


def report(session, project):
    seats = seat_count(project)
    busy = busy_seats(session)
    return {"seats": seats, "busy": busy, "idle": max(seats - len(busy), 0)}


def hook(payload, environ):
    """Return the stop reply: {} to let the turn end, or a block naming the idle seats."""
    if payload.get("stop_hook_active") or environ.get("FACTORY_WORKER"):
        return {}
    try:
        session = rex_session(environ)
    except Unreadable as exc:
        print(f"Factory seats unchecked: {exc}", file=sys.stderr)
        return {}
    if not session or not is_foreman(session):
        return {}
    project = environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
    try:
        count = seat_count(project)
    except Unreadable as exc:
        return {"decision": "block", "reason": f"Factory seats unchecked: {exc}."}
    try:
        busy_list = busy_seats(session)
    except Unreadable as exc:
        print(f"Factory seats unchecked: {exc}", file=sys.stderr)
        return {}
    seats = {"seats": count, "busy": busy_list, "idle": max(count - len(busy_list), 0)}
    if not seats["idle"]:
        return {}
    busy = ", ".join(seats["busy"]) or "none"
    return {"decision": "block", "reason": (
        f"Factory seats: {len(seats['busy'])} of {seats['seats']} busy ({busy}); {seats['idle']} idle. "
        "Fill each idle seat with ready work now, or name one concrete blocker per idle seat. Waiting on review "
        "bots, CI or the operator is not a blocker while other ready work exists.")}


def main(argv):
    if argv == ["hook"]:
        print(json.dumps(hook(json.load(sys.stdin), os.environ)))
        return 0
    if argv != ["report"]:
        print("Usage: seats.py report|hook", file=sys.stderr)
        return 2
    try:
        session = rex_session(os.environ)
        if not session:
            print("Run from the foreman's Rex session", file=sys.stderr)
            return 2
        print(json.dumps(report(session, os.getcwd())))
    except Unreadable as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
