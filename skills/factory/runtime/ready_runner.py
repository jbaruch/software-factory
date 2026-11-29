"""Run an explicit native assignment plan and report current native quota."""
import argparse
import asyncio
import contextlib
from functools import cache
import importlib
import io
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

sys.dont_write_bytecode = True  # Installed copies stay free of generated files.
import time
from typing import Any


def terminate(signum, _frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    controller_fd = sys._xoptions.get("factory-controller-fd")
    if isinstance(controller_fd, str):
        # Acknowledge entry and close before relocation or worker subprocesses.
        with os.fdopen(int(controller_fd), "wb") as startup:
            startup.write(b"1")
    from runtime_entry import locked_main
    sys.exit(locked_main("ready_runner"))


import codex_capacity
import factory
from factory import RuntimeObservationError
import native_antigravity
import native_claude
import native_codex
import native_grok

POLL_SECONDS = 5
CAPACITY_MAX_AGE = 60
PROBE_TIMEOUT = 30
# A coordinator's show or status holds a task lock briefly; a busy scan waits that out instead of idling the line (#203).
LOCK_PATIENCE = 30
FAILED_NEXT = ("The worker failed and its receipt can't be collected; inspect capture and the retained receipt. "
               "Reconcile any unknown effects before deciding whether to launch a replacement under a new ID.")
RESERVED_ROLES = {"qa", "code-review", "investigator", "judge", "standby-reasoner"}
JOB_FIELDS = {"task", "id", "role", "goal", "cwd", "candidate", "requirements",
              "model", "effort", "seconds", "purpose", "write", "commit_message", "after"}
LIMIT_FIELDS = {"workers", "tasks", "reserve_workers", "minimum_remaining_percent"}
HARNESSES = factory.NATIVE_HARNESSES  # A job's optional "harness"; Codex when omitted.
# Optional per job: the harness, a turn budget (Claude/Grok) and a review base (not Codex).
OPTIONAL_FIELDS = {"harness", "turns", "base"}
SLUG = r"[a-z0-9][a-z0-9-]{0,63}"
# Process states that will never change again; `lost` is terminal without an exit status.
TERMINAL = {"exited", "failed", "lost"}


def validate_plan(value):
    """Schema 1 is operator input, never a second launch/result ledger."""
    if (not isinstance(value, dict) or set(value) != {"schema_version", "limits", "jobs"}
            or type(value.get("schema_version")) is not int or value["schema_version"] != 1):
        raise factory.FactoryError("Use ready-plan schema 1 with limits and jobs; update the runner for other formats")
    limits, jobs = value["limits"], value["jobs"]
    if (not isinstance(limits, dict) or set(limits) != LIMIT_FIELDS
            or any(type(limits[k]) is not int or not 1 <= limits[k] <= 1000 for k in ("workers", "tasks"))
            or type(limits["reserve_workers"]) is not int
            or not 0 <= limits["reserve_workers"] < limits["workers"]
            or type(limits["minimum_remaining_percent"]) not in (int, float)
            or not math.isfinite(limits["minimum_remaining_percent"])
            or not 0 < limits["minimum_remaining_percent"] < 100):
        raise factory.FactoryError("Set positive worker/task limits, a smaller verification reserve and headroom strictly between 0 and 100")
    if not isinstance(jobs, list) or len(jobs) > 1000:
        raise factory.FactoryError("Supply at most 1000 explicit assignment jobs")
    roles = {item["id"] for item in factory.decode_json(factory.ROLES_PATH.read_text())["roles"]}
    planned = {(row["task"], row["id"]) for row in jobs if isinstance(row, dict)
               and isinstance(row.get("task"), str) and isinstance(row.get("id"), str)}
    seen, inputs = set(), {}
    for job in jobs:
        if not isinstance(job, dict):
            raise factory.FactoryError("Each job must be an object of the documented ready-plan assignment fields")
        try:
            check_job(job, roles=roles, planned=planned, seen=seen, inputs=inputs)
        except factory.FactoryError as exc:
            # In a many-job plan the operator needs to know which job to repair.
            raise factory.FactoryError(f"Job {job.get('task')}/{job.get('id')}: {exc}") from None
    return {**value, "limits": dict(limits),
            "jobs": [{**job, "harness": job.get("harness", "codex"), "cwd": str(Path(job["cwd"]).resolve())} for job in jobs]}


def check_job(job, *, roles, planned, seen, inputs):
    """Validate one plan job against the earlier jobs; records it in seen and inputs."""
    missing, unexpected = sorted(JOB_FIELDS - set(job)), sorted(set(job) - JOB_FIELDS - OPTIONAL_FIELDS)
    problems = ([f"missing {', '.join(missing)}"] if missing else []) + (
        [f"unexpected {', '.join(unexpected)}"] if unexpected else []) + (
        [] if job.get("harness", "codex") in HARNESSES else ["harness must be one of " + ", ".join(HARNESSES)])
    if problems:
        raise factory.FactoryError("; ".join(problems) + ". Read-only jobs still set commit_message to null.")
    # An Antigravity job's null effort runs the model without --effort; some of its models refuse the flag.
    optional = {"effort"} if job.get("harness") == "antigravity" and job.get("effort") is None else set()
    if any(not isinstance(job[k], str) or not job[k].strip()
           for k in JOB_FIELDS - {"seconds", "write", "commit_message", "after"} - optional):
        raise factory.FactoryError("Supply nonempty assignment strings; credentials never belong in a plan")
    key = (job["task"], job["id"])
    for field in ("task", "id"):
        if not re.fullmatch(SLUG, job[field]):
            raise factory.FactoryError(f"{field} {job[field]!r} must be a lowercase slug: a letter or digit, "
                                       "then up to 63 letters, digits or hyphens")
    if key in seen:
        raise factory.FactoryError("this task and id appear earlier in the plan; give each job its own id")
    if job["role"] not in roles:
        raise factory.FactoryError(f"role {job['role']!r} is not in roles.json")
    if not Path(job["cwd"]).is_absolute():
        raise factory.FactoryError(f"cwd {job['cwd']!r} must be an absolute path")
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", job["candidate"]):
        raise factory.FactoryError(f"candidate {job['candidate']!r} must be a full lowercase commit id")
    if type(job["seconds"]) is not int or not 1 <= job["seconds"] <= factory.MAX_NATIVE_SECONDS:
        raise factory.FactoryError(f"seconds {job['seconds']!r} must be a whole number from 1 to {factory.MAX_NATIVE_SECONDS}")
    if type(job["write"]) is not bool:
        raise factory.FactoryError(f"write {job['write']!r} must be true or false")
    if job["purpose"] not in {"work", "correction", "investigation"}:
        raise factory.FactoryError(f"purpose {job['purpose']!r} must be work, correction or investigation")
    if job["role"] == "investigator" and job["purpose"] != "investigation":
        raise factory.FactoryError(f"purpose {job['purpose']!r} is not valid for role investigator "
                                   "(expected \"investigation\")")
    if job["role"] != "investigator" and job["purpose"] == "investigation":
        raise factory.FactoryError(f"purpose \"investigation\" goes only with role investigator, not {job['role']!r}")
    factory.check_commit_message(job["commit_message"], write=job["write"])
    if job.get("harness") == "claude":
        import native_claude
        if job["effort"] not in native_claude.EFFORTS or (job["write"] and job["commit_message"] is None):
            raise factory.FactoryError("Claude jobs need a supported effort, and Claude writers need a commit message")
    if job.get("harness") == "antigravity":
        import native_antigravity
        if job["effort"] is not None and job["effort"] not in native_antigravity.EFFORTS:
            raise factory.FactoryError("Antigravity jobs need a supported effort, or null for a model that refuses one")
    if job.get("harness") in ("grok", "antigravity") and job["write"] and job["commit_message"] is None:
        raise factory.FactoryError("Grok and Antigravity writers need a commit message")
    if "turns" in job and (job.get("harness") not in ("claude", "grok")
                           or type(job["turns"]) is not int or not 1 <= job["turns"] <= 1000):
        raise factory.FactoryError("Only Claude and Grok jobs take turns, from 1 to 1000")
    if job.get("harness", "codex") == "codex":
        if "base" in job:
            raise factory.FactoryError("Codex jobs take no base; review a range on Claude, Grok or Antigravity")
    else:
        from review_evidence import valid_base
        if job["write"] and job.get("base") is not None:
            raise factory.FactoryError("Writers implement from the selected candidate; base is for code review")
        valid_base(job.get("base"), job["role"])
    after = job["after"]
    if (not isinstance(after, list) or any(not isinstance(item, str) or not re.fullmatch(SLUG, item) for item in after)
            or len(set(after)) != len(after)
            or any((job["task"], item) in planned and (job["task"], item) not in seen for item in after)):
        raise factory.FactoryError("Dependencies must name distinct earlier plan jobs or existing assignments in the same task")
    selected = dict(candidate=job["candidate"], requirements=job["requirements"])
    if job["task"] in inputs and inputs[job["task"]] != selected:
        raise factory.FactoryError("One plan must use one candidate/requirements pair per task; select a new phase explicitly after implementation")
    inputs[job["task"]] = selected
    seen.add(key)


def writer(assignment, measure_runtime=None):
    if assignment.get("closed") and assignment.get("native_collected") and factory.native_harness(assignment["request"]["command"]):
        return factory.native_write_option(assignment["request"]["command"])
    # Other command adapters have no verified read-only contract here.
    return factory.local_launch_harness(assignment, measure_runtime=measure_runtime) is None or factory.native_write_option(assignment["request"]["command"])


def alternate_worker(command):
    """Recognize a saved prefix without checking or running its interpreter."""
    interpreter = command[0]
    if (interpreter == sys.executable or not interpreter.isprintable() or not Path(interpreter).is_absolute()
            or any("\0" in arg for arg in command)):
        return None
    for harness in HARNESSES:
        worker = str(factory.ROOT / (harness + "_worker.py"))
        if command[1:4] == ["-E", "-s", worker]:
            offset = 4
        elif harness == "codex" and command[1:2] == [worker]:
            offset = 2
        else:
            continue
        arguments = command[offset:]
        flags = [arg for arg in arguments if arg.startswith("--")]
        if ("--help" in flags or "-h" in arguments or len(flags) != len(set(flags))
                or any(not re.fullmatch(r"--[a-z][a-z0-9-]*", arg) for arg in flags)):
            return None
        return harness, offset
    return None


def protected_worker(assignment, measure_runtime=None):
    if (assignment["state"] not in {"launching", "launched"} or assignment.get("closed") is not None
            or assignment.get("native_collected") is True):
        return False
    command = assignment["request"]["command"]
    if "native_launch" in assignment:
        return factory.local_launch_harness(assignment, measure_runtime=measure_runtime) is None
    return factory.managed_worker_command(command)


def interpreter_refusal(identity, interpreter):
    return (f"Python interpreter mismatch for {identity!r}. The saved worker command records {ascii(interpreter)}. "
            "Confirm the original installation, then retry the original plan with that exact interpreter and "
            "the same installed runner and arguments. If you cannot confirm it, stop and reconcile the launcher provenance.")


def replay_fields_match(request, job, planned):
    return (request.get("inputs") == planned
            and all(request[key] == job[key] for key in ("role", "goal", "cwd", "purpose"))
            and request.get("dependencies", []) == sorted(job["after"]))


def settled_current(record, assignment, measure_runtime=None):
    """Whether a collected result still answers the task's selected inputs.

    A completed writer's commit becomes the selection only when its --from-writer verification
    plan runs, so until then it answers the inputs it launched on. Reported stale, every
    completed writer plan settled needs_action with nothing to act on (#123).
    """
    result = assignment["result"]
    return factory.result_current(record, result) or (
        result["outcome"] == "completed" and writer(assignment, measure_runtime)
        and assignment["request"].get("inputs") == record["inputs"])


def reserved(assignment, measure_runtime=None):
    request = assignment["request"]
    return (request.get("purpose") in {"correction", "investigation"}
            or (request["role"] in RESERVED_ROLES and not writer(assignment, measure_runtime)))


def capacity_reason(snapshot, binary, now, minimum, job):
    """Gate selected requests; metadata never selects a model or accepts work."""
    reason = pool_reason(snapshot, binary, now, minimum)
    if reason is not None:
        return reason
    models = snapshot.get("models") or []
    if not any(model["model"] == job["model"] and job["effort"] in (model.get("effort_ids") or []) for model in models):
        return "Selected model/effort is not in the fresh native catalog; repair the explicit plan"
    return None


def pool_reason(snapshot, binary, now, minimum):
    """Why the Codex route can't take work now, or None: the gates every Codex launch passes."""
    if (type(snapshot.get("schema_version")) is not int or snapshot["schema_version"] != 1 or snapshot.get("binary") != str(binary)
            or snapshot.get("route") != "codex-native"
            or snapshot.get("account", {}).get("type") != "chatgpt"
            or snapshot.get("ordinaryUsageAllowed") is not True):
        return "Native subscription/ordinary-usage evidence is unavailable; refresh the selected route"
    at = snapshot.get("observed_at")
    if type(at) not in (int, float) or not math.isfinite(at) or not 0 <= now - at <= CAPACITY_MAX_AGE:
        return "Capacity observation is stale or future-dated; refresh before launching"
    pools = snapshot.get("pools")
    if not pools or any(not pool.get("limit_id") for pool in pools):
        return "Native pool identity/capacity is unknown; inspect metadata before launching"
    for pool in pools:
        if pool.get("rate_limit_reached_type") is not None or pool.get("spend_control_reached") is not False:
            return "A native pool is blocked or its spend-control state is unknown; refresh after recovery"
        primary = pool.get("primary")
        if primary is None or primary.get("remaining_percent") is None:
            return "Primary quota is unknown; refresh before launching"
        for window in (primary, pool.get("secondary")):
            if window is not None and (window.get("remaining_percent") is None or window["remaining_percent"] <= minimum):
                return "Observed quota is at the configured reserve; wait for fresh recovered capacity"
    return None


class Runner:
    def __init__(self, directory, plan, *, codex, rex, server, claude=None, grok=None, antigravity=None,
                 probe=codex_capacity.snapshot,
                 clock=time.time, from_writer=None, claude_usage_cwd=None):
        self.plan = validate_plan(plan)
        self.supplied_plan, self.from_writer = self.plan, from_writer
        if from_writer is not None:
            jobs = self.plan["jobs"]
            if (not isinstance(from_writer, str) or not re.fullmatch(SLUG, from_writer) or not jobs
                    or any(job["role"] not in factory.VERIFIER_ROLES
                           or job["write"] or job["commit_message"] is not None
                           or job["id"] == from_writer or from_writer not in job["after"] for job in jobs)):
                raise factory.FactoryError("--from-writer requires read-only verification jobs (" + ", ".join(sorted(factory.VERIFIER_ROLES))
                                           + "), IDs distinct from the writer and an explicit dependency on it in every job")
        self.directory, self.binary = Path(directory).resolve(), Path(codex).resolve()
        # A runner serves one factory line: its lock, its occupancy, its tidying and its blocking issues.
        # A task not created yet has no line and waits for its admission.
        lines = {line for task in {job["task"] for job in self.plan["jobs"]}
                 if (line := factory.peek_line(self.directory / (task + ".json"))) is not None}
        if len(lines) > 1:
            raise factory.FactoryError("A plan serves one factory line; this one mixes " + ", ".join(sorted(lines)))
        self.line = lines.pop() if lines else factory.DEFAULT_LINE
        # The quota report can probe supplied harnesses even when the plan has no jobs for them.
        for flag, binary in (("--claude", claude), ("--grok", grok), ("--antigravity", antigravity)):
            if binary is not None and not Path(binary).is_absolute():
                raise factory.FactoryError(f"Supply an absolute path for {flag}")
        self.claude = Path(claude).resolve() if claude is not None else None
        self.claude_usage_cwd = Path("/tmp").resolve()
        if claude_usage_cwd is not None:
            try:
                self.claude_usage_cwd = native_claude.selected_path(claude_usage_cwd, directory=True)
            except native_claude.ClaudeProbeError:
                raise factory.FactoryError("Supply an absolute, existing, accessible directory for --claude-usage-cwd") from None
        self.grok = Path(grok).resolve() if grok is not None else None
        self.antigravity = Path(antigravity).resolve() if antigravity is not None else None
        if not Path(codex).is_absolute() or not Path(rex).is_absolute() or not server.startswith("unix://"):
            raise factory.FactoryError("Supply absolute Codex/Rex paths and an explicit unix:// Rex endpoint")
        if claude is None and any(job["harness"] == "claude" for job in self.plan["jobs"]):
            raise factory.FactoryError("Supply the absolute --claude executable for the plan's Claude jobs")
        if grok is None and any(job["harness"] == "grok" for job in self.plan["jobs"]):
            raise factory.FactoryError("Supply the absolute --grok executable for the plan's Grok jobs")
        if antigravity is None and any(job["harness"] == "antigravity" for job in self.plan["jobs"]):
            raise factory.FactoryError("Supply the absolute --antigravity executable for the plan's Antigravity jobs")
        self.rex, self.server, self.probe, self.clock = str(rex), server, probe, clock
        self.capacity, self.capacity_error, self.probed_at = None, None, None
        policy = factory.decode_json((factory.ROOT / "config/coordination.json").read_text())
        retries = policy.get("policies", {}).get("max_operational_retries")
        if type(retries) is not int or not 0 <= retries <= 1000:
            raise factory.FactoryError("Repair max_operational_retries in the coordination policy before running")
        self.probe_limit, self.probe_failures = 1 + retries, 0
        self.launch_errors = {}
        self.metrics = dict(polls=0, quota_probes=0, launched=0, collected=0, tabs_closed=0)
        self.tidy_issues = []

    def command(self, path, job, *, compare_interpreter=None):
        """Build the command. In diagnostics, compare the saved prefix without using it in argv."""
        # Absent turns keep each builder's default, so older plans freeze the same commands.
        optional = {key: job[key] for key in ("turns", "base") if key in job}
        if job["harness"] == "claude":
            return factory.claude_command(path, task=job["task"], assignment_id=job["id"], claude=str(self.claude),
                model=job["model"], effort=job["effort"], cwd=job["cwd"], role=job["role"], seconds=job["seconds"],
                write=job["write"], commit_message=job["commit_message"], sandbox=str(self.binary) if job["write"] else None,
                compare_interpreter=compare_interpreter, **optional)
        if job["harness"] == "grok":
            return factory.grok_command(path, task=job["task"], assignment_id=job["id"], grok=str(self.grok),
                model=job["model"], effort=job["effort"], cwd=job["cwd"], role=job["role"], seconds=job["seconds"],
                write=job["write"], commit_message=job["commit_message"], sandbox=str(self.binary) if job["write"] else None,
                compare_interpreter=compare_interpreter, **optional)
        if job["harness"] == "antigravity":
            return factory.antigravity_command(path, task=job["task"], assignment_id=job["id"], agy=str(self.antigravity),
                model=job["model"], effort=job["effort"], cwd=job["cwd"], role=job["role"], seconds=job["seconds"],
                write=job["write"], commit_message=job["commit_message"], sandbox=str(self.binary) if job["write"] else None,
                compare_interpreter=compare_interpreter, **optional)
        return factory.codex_command(path, task=job["task"], assignment_id=job["id"], codex=str(self.binary),
            model=job["model"], effort=job["effort"], cwd=job["cwd"], write=job["write"], seconds=job["seconds"],
            commit_message=job["commit_message"], role=job["role"], compare_interpreter=compare_interpreter)

    def select_writer_candidate(self):
        """Called under the execution lock; derive each task's continuity from original evidence.

        Every task is checked before any task's inputs move, so one refused task leaves them all unchanged.
        """
        if self.from_writer is None:
            return
        jobs = self.supplied_plan["jobs"]
        originals = {job["task"]: dict(candidate=job["candidate"], requirements=job["requirements"]) for job in jobs}
        with contextlib.ExitStack() as locks:
            selected = {task: self.writer_target(locks.enter_context(factory.task_lock(self.directory, task)), original)
                        for task, original in sorted(originals.items())}
            for path, current, target in selected.values():
                if current != target:
                    factory.set_inputs(path, **target)
        self.plan = {**self.supplied_plan, "jobs": [{**job, **selected[job["task"]][2]} for job in jobs]}

    def writer_target(self, path, original):
        """Check one task's writer evidence; returns its path, current inputs and the writer's target pair."""
        record = factory.load_task(path, persist_migration=False)
        source = record["assignments"].get(self.from_writer)
        if record["admission"] is None or source is None:
            raise factory.FactoryError("--from-writer needs an admitted task and an existing writer assignment")
        harness = factory.local_launch_harness(source)
        if (harness is None and "commit_retry" in source and source.get("native_collected") is True
                and factory.launch_runtime(source) and factory.worker_hint(source["request"]["command"]) == "codex"):
            harness = "codex"  # codex_evidence revalidates the recovered receipt and original exit below.
        if (source["state"] != "launched" or harness is None
                or not factory.native_write_option(source["request"]["command"]) or source["result"] is None
                or source["result"]["outcome"] != "completed"):
            request = source["request"]
            command = request["command"]
            if (harness is None and source["state"] == "launched" and source["native_collected"] is True
                    and source["result"]["outcome"] == "completed" and request.get("inputs") == original
                    and source["result"]["inputs"] == original and "--write" in command
                    and (prefix := alternate_worker(command)) is not None):
                # Parse only the arguments of the installed worker for the hint. Evidence validation stays below.
                worker, offset = prefix
                parser = importlib.import_module(worker + "_worker").parser()
                parser.allow_abbrev = False
                try:
                    with contextlib.redirect_stderr(io.StringIO()):
                        saved_args = parser.parse_args(command[offset:])
                except SystemExit:
                    saved_args = None  # Malformed arguments retain the ordinary refusal.
                identity = record["task"] + "/" + str(self.from_writer)
                if (saved_args is not None and saved_args.write and saved_args.commit_message
                        and saved_args.job == identity and saved_args.role in (None, request["role"])
                        and (worker == "codex" or (saved_args.sandbox is not None and saved_args.sandbox.is_absolute()))):
                    raise factory.FactoryError(interpreter_refusal(identity, command[0]))
            raise factory.FactoryError("--from-writer needs a collected, completed native writer")
        if source["request"].get("inputs") != original:
            raise factory.FactoryError("Verification plan inputs differ from the writer's frozen original pair")
        if any(job["task"] == record["task"] and job["id"] not in record["assignments"] for job in self.supplied_plan["jobs"]):
            factory.check_native_history(record)
        factory.check_repository(record["admission"])
        rex = factory.connect(record, self.rex, self.server)
        # Only a run that moves the inputs checks the writer's live worktree. Once an earlier run selected
        # its commit, the task may move on (a correction edits that worktree) while the plan still serves
        # its other tasks, and each verifier's launch checks its own checkout (#130).
        selected = record["inputs"] == dict(candidate=source["result"]["candidate"], requirements=original["requirements"])
        args, receipt, native = factory.evidence_reader(harness)(self.from_writer, record, source,
            observe=lambda: factory.status(rex, record, source), collected=selected)
        target = factory.settled_writer_target(record, source, args, receipt, native)
        if record["inputs"] != target:
            if record["hold"] is not None:
                raise factory.FactoryError("Task is paused: " + record["hold"])
            for identity, assignment in record["assignments"].items():
                if identity == self.from_writer or assignment["state"] == "abandoned":
                    continue
                protected = protected_worker(assignment)
                # Even a saved result is no substitute for observing its process.
                if not protected and assignment["state"] == "launching":
                    factory.reconcile(rex, record, assignment)
                if protected or factory.status(rex, record, assignment)["state"] not in TERMINAL:
                    raise factory.FactoryError("Another assignment is active or unknown; inspect its process before candidate selection: " + identity)
        return path, record["inputs"], target

    def observe(self, measure_runtime):
        records, phases, active, issues = {}, {}, [], []
        self.tidy_issues = []
        jobs = [(job["task"], job["id"]) for job in self.plan["jobs"]]
        paths = sorted(p for p in self.directory.glob("*.json") if re.fullmatch(SLUG, p.stem))
        for source in paths:
            line = factory.peek_line(source)
            if line is not None and line != self.line:
                continue  # Another line's task: its own runner observes, collects and tidies it.
            try:
                with factory.task_lock(self.directory, source.stem, patience=LOCK_PATIENCE) as path:
                    record = factory.load_task(path, persist_migration=False)
                    pending = [key for key in jobs if key[0] == source.stem and key[1] not in record["assignments"]]
                    records[source.stem] = record
                    # A released first collection must stay available to the original CLI.
                    # A tick with no new jobs would otherwise tidy the pane after refusal.
                    released_collection = any("native_launch" not in item and item["result"] is None
                        and factory.managed_worker_command(item["request"]["command"]) for item in record["assignments"].values())
                    if pending or released_collection:
                        try:
                            factory.check_native_history(record, measure_runtime=measure_runtime)
                        except RuntimeObservationError as exc:
                            for key in pending:
                                phases[key] = dict(state="unknown", reason=str(exc))
                        except factory.FactoryError as exc:
                            for key in pending:
                                self.launch_errors[key] = str(exc)
                            # Preserve this task's panes, captures and results on refusal.
                            for identity, assignment in record["assignments"].items():
                                phases[(source.stem, identity)] = dict(state="unknown", reason=str(exc))
                                if assignment["state"] != "abandoned" and assignment.get("closed") is None:
                                    active.append((source.stem, identity, assignment, "unknown"))
                            continue
                    protected = set()
                    for identity, assignment in record["assignments"].items():
                        key = (source.stem, identity)
                        try:
                            if not protected_worker(assignment, measure_runtime):
                                continue
                            reason = "Restore the launch interpreter and Factory package before collection"
                        except RuntimeObservationError as exc:
                            reason = str(exc)
                        protected.add(identity)
                        active.append((source.stem, identity, assignment, "unknown"))
                        phases[key] = dict(state="unknown", reason=reason)
                    observable = {identity: assignment for identity, assignment in record["assignments"].items()
                                  if identity not in protected}
                    if not observable:
                        continue
                    try:
                        rex = factory.connect(record)
                    except factory.FactoryError as exc:
                        self.tidy_issues.append(dict(task=source.stem, reason=str(exc)))
                        for identity, assignment in observable.items():
                            key = (source.stem, identity)
                            if assignment["state"] == "abandoned":
                                phases.setdefault(key, dict(state="abandoned", reason=assignment["abandoned"]["reason"]))
                                continue
                            phases.setdefault(key, dict(state="unknown", reason=str(exc)))
                            if assignment.get("closed") is None:
                                active.append((source.stem, identity, assignment, "unknown"))
                        continue
                    for identity, assignment in observable.items():
                        key = (source.stem, identity)
                        terminal = False
                        try:
                            if assignment["state"] == "launching":
                                factory.reconcile(rex, record, assignment)
                                factory.save(path, record)
                            observed = factory.status(rex, record, assignment)
                            terminal = observed["state"] in TERMINAL
                            phase = dict(state=observed["state"])
                            if observed["state"] in {"running", "unknown"}:
                                active.append((source.stem, identity, assignment, observed["state"]))
                            if observed["state"] == "lost":
                                phase["reason"] = observed["reason"]
                            if observed["state"] == "failed" and assignment["result"] is None:
                                # Eight nanoclaw tasks idled for hours on failed assignments that read as launched.
                                phase["reason"] = FAILED_NEXT
                            if observed["state"] in {"exited", "lost"} or (
                                    observed["state"] == "failed" and assignment.get("native_collected") is True):
                                # A lost pane defers to the worker's own completed receipt.
                                harness = None if assignment.get("native_collected") else factory.local_launch_harness(
                                    assignment, measure_runtime=measure_runtime)
                                if harness is not None and assignment["result"] is None:
                                    record = factory.collector(harness)(path, identity, rex, record, assignment)
                                    self.metrics["collected"] += 1
                                    assignment = record["assignments"][identity]
                                result = assignment["result"]
                                if result is not None:
                                    phase["state"] = result["outcome"] if settled_current(record, assignment, measure_runtime) else "stale"
                            phases.setdefault(key, phase)
                        except RuntimeObservationError as exc:
                            protected.add(identity)  # Leave the original pane for the next collection.
                            phases.setdefault(key, dict(state="unknown", reason=f"Will retry runtime observation on the next tick: {exc}"))
                        except factory.FactoryError as exc:
                            phases.setdefault(key, dict(state="blocked" if terminal else "unknown", reason=str(exc)))
                            if not terminal and not any(task == source.stem and item is assignment for task, _, item, _ in active):
                                active.append((source.stem, identity, assignment, "unknown"))
                    try:
                        # Finished tabs close after collection; their final status and output stay in the task.
                        self.metrics["tabs_closed"] += len(factory.tidy(
                            path, rex, record, only=record["assignments"].keys() - protected)["closed"])
                    except (factory.FactoryError, OSError) as exc:
                        # Tidying never blocks work; it is reported and retried on the next tick.
                        self.tidy_issues.append(dict(task=source.stem, reason=str(exc)))
                    records[source.stem] = record
            except (factory.FactoryError, OSError, ValueError) as exc:
                # An unreadable record names no line, so it is reported without blocking this line.
                issues.append(dict(task=source.stem, reason=str(exc), line=line))
        return records, phases, active, issues

    def refresh_capacity(self):
        now = self.clock()
        if self.probe_failures >= self.probe_limit:
            return
        if self.probed_at is not None and 0 <= now - self.probed_at < CAPACITY_MAX_AGE:
            return
        self.metrics["quota_probes"] += 1
        self.probed_at = now
        try:
            self.capacity = asyncio.run(asyncio.wait_for(self.probe(self.binary), PROBE_TIMEOUT))
            self.capacity_error = None
            self.probe_failures = 0
        except codex_capacity.CapacityError as exc:
            self.capacity, self.capacity_error = None, str(exc)
            self.probe_failures = self.probe_limit
        except (native_codex.CodexProbeError, OSError, TimeoutError) as exc:
            self.capacity = None
            self.capacity_error = ("Timed out waiting for native Codex quota and model metadata. "
                                   "Check the Codex connection and sign-in before refreshing."
                                   if isinstance(exc, TimeoutError) else str(exc))
            self.probe_failures += 1
            if self.probe_failures == self.probe_limit:
                self.capacity_error += "; metadata retry allowance exhausted: restore the service before restarting this controller"

    def harnesses(self):
        """Observe included quota for planning, independent of explicit job execution."""
        minimum = self.plan["limits"]["minimum_remaining_percent"]
        report: dict[str, Any] = {}
        for harness, binary, probe, error in (
            ("claude", self.claude, native_claude.probe_usage, native_claude.ClaudeProbeError),
            ("grok", self.grok, native_grok.probe_usage, native_grok.GrokProbeError),
        ):
            if binary is None:
                continue
            self.metrics["quota_probes"] += 1
            try:
                cwd = self.claude_usage_cwd if harness == "claude" else Path.home()
                windows = probe(binary, cwd)
            except error as exc:
                report[harness] = dict(available=False, reason=str(exc), windows=[])
                continue
            # Model-specific Claude windows cannot establish a model-to-pool binding.
            limiting = next((window for window in windows if
                (harness == "grok" or window["pool"] in {"Current session", "Current week (all models)"})
                and window["remaining_percent"] <= minimum), None)
            if limiting is not None:
                report[harness] = dict(available=False, reason=f'{limiting["pool"]} is at or below the quota reserve. '
                    f'Observe again after the native reset ({limiting["resets_at"]}).', windows=windows)
            else:
                report[harness] = dict(available=None, reason="Included quota is above reserve. Verify model eligibility "
                    "and subscription-only billing before selecting an assignment.", windows=windows)

        if self.antigravity is not None:
            self.metrics["quota_probes"] += 1
            try:
                usage: dict[str, Any] = native_antigravity.probe(str(self.antigravity), str(self.directory))
                groups: list[Any] = usage["groups"]
                windows = [dict(pool=group["group"], remaining_percent=group["percent_remaining"],
                                resets_at=group["resets_at"]) for group in groups]
                if all(window["remaining_percent"] <= minimum for window in windows):
                    report["antigravity"] = dict(available=False, reason="All observed quota groups are at or below "
                        "reserve. Observe again after a native reset.", windows=windows)
                else:
                    report["antigravity"] = dict(available=None, reason="Quota groups observed. Model eligibility and "
                        "model-to-group binding are unverified. Select a route with supported headroom.", windows=windows)
            except (native_antigravity.UsageError, OSError, subprocess.TimeoutExpired) as exc:
                report["antigravity"] = dict(available=False, reason=str(exc), windows=[])

        self.refresh_capacity()
        snapshot: dict[str, Any] = self.capacity if isinstance(self.capacity, dict) else {}
        pools: list[Any] = snapshot.get("pools") or []
        reason = self.capacity_error or (pool_reason(snapshot, self.binary, self.clock(), minimum)
                                         if self.capacity is not None else "Capacity is unavailable")
        if reason is None and not any(model.get("effort_ids") for model in snapshot.get("models") or []):
            reason = "The fresh native catalog has no model with a supported effort; refresh it before planning Codex work"
        report["codex"] = dict(available=reason is None, reason=reason, windows=[
            dict(pool=pool.get("limit_id"), remaining_percent=window.get("remaining_percent"), resets_at=window.get("resets_at"))
            for pool in pools for window in (pool.get("primary"), pool.get("secondary")) if window])
        return report

    def tick(self) -> dict:
        self.metrics["polls"] += 1
        # The controller holds VERSION during the tick. Share only the observer's
        # measurement; launch, worker startup and first collection verify afresh.
        @cache
        def observation():
            try:
                return factory.local_runtime_digest(), None
            except RuntimeObservationError as exc:
                return None, str(exc)

        def measure_runtime():
            runtime, error = observation()
            if error is not None:
                raise RuntimeObservationError(error)
            return runtime

        def occupancy_runtime():
            # Without a match, writer() counts the unresolved owner as a possible writer.
            return observation()[0]

        records, phases, active, issues = self.observe(measure_runtime)
        limits = self.plan["limits"]
        jobs = self.plan["jobs"]
        # Starts already in the owner store break ties without a fairness ledger.
        remaining = list(range(len(jobs)))
        while remaining:
            index = min(remaining, key=lambda item: len(records.get(jobs[item]["task"], {}).get("assignments", {})))
            remaining.remove(index)
            job = jobs[index]
            key = (job["task"], job["id"])
            phase = phases.get(key)
            record = records.get(job["task"])
            moved = factory.peek_line(self.directory / (job["task"] + ".json")) if record is None else None
            if moved is not None and moved != self.line:
                phases[key] = dict(state="blocked", reason=f"Task belongs to line {moved!r}; run it with that line's plans")
                continue
            if record is None or record["admission"] is None:
                reason = next((issue["reason"] for issue in issues if issue["task"] == job["task"]),
                              "Admit this task before executing its plan")
                phases.setdefault(key, dict(state="waiting", reason=reason))
                continue
            planned, saved = dict(candidate=job["candidate"], requirements=job["requirements"]), record["assignments"].get(job["id"])
            # A writer whose own commit became the selection is current, not stale (#139).
            try:
                if record["inputs"] != planned and not (saved is not None and writer(saved, measure_runtime)
                                                        and saved["request"].get("inputs") == planned
                                                        and factory.result_current(record, saved["result"])):
                    phases[key] = dict(state="stale", reason="Selected task inputs differ from the plan; replan explicitly")
                    continue
                if key in self.launch_errors:
                    phases[key] = dict(state="blocked", reason=self.launch_errors[key])
                    continue
                if phase is not None:
                    if saved is None:  # History preflight deferred this new launch.
                        continue
                    request = saved["request"]
                    command = request["command"]
                    alternate = command[0] != sys.executable
                    path = self.directory / (job["task"] + ".json")
                    reason = "Plan differs from the saved immutable assignment; use a new explicit ID"
                    if replay_fields_match(request, job, planned):
                        expected = self.command(path, job, compare_interpreter=command[0] if alternate else None)
                        if expected == command:
                            continue
                        if alternate and expected == [sys.executable, *command[1:]]:
                            if factory.local_launch_harness(saved, measure_runtime=measure_runtime):
                                continue
                            prefix = alternate_worker(command)
                            if prefix and prefix[0] == job["harness"]:
                                reason = interpreter_refusal("/".join(key), command[0])
                    phases[key] = dict(state="conflict", reason=reason)
                    continue
            except RuntimeObservationError as exc:
                phases[key] = dict(state="unknown", reason=str(exc))
                continue
            except (factory.FactoryError, OSError) as exc:
                phases[key] = dict(state="conflict", reason=str(exc))
                continue
            reason = None
            blocking_workers = []
            capacity_limit = None
            active_tasks = {task for task, _, _, _ in active}
            if record["hold"] is not None:
                reason = "Task is paused: " + record["hold"]
            elif any(dependency not in record["assignments"] and not any(
                    row["task"] == job["task"] and row["id"] == dependency for row in jobs) for dependency in job["after"]):
                phases[key] = dict(state="blocked", reason="Dependency is absent from both the plan and task history; repair the explicit plan")
                continue
            elif any(phases.get((job["task"], dependency), {}).get("state") in
                     {"findings", "blocked", "failed", "lost", "abandoned", "stale", "conflict"} for dependency in job["after"]):
                phases[key] = dict(state="blocked", reason="A dependency needs explicit correction, investigation or replanning; no automatic retry")
                continue
            elif any(phases.get((job["task"], dependency), {}).get("state") not in {"completed", "approved"} for dependency in job["after"]):
                reason = "Waiting for successful, current dependency reports and terminal processes"
            elif any(issue["line"] == self.line for issue in issues):
                reason = "Task-store occupancy is unavailable; repair the listed state before launching"
            elif len(active) >= limits["workers"]:
                reason = "Worker limit is occupied, including unknown processes"
                blocking_workers = active
                capacity_limit = dict(name="workers", used=len(active), limit=limits["workers"])
            elif job["task"] not in active_tasks and len(active_tasks) >= limits["tasks"]:
                reason = "Active task limit is occupied"
                blocking_workers = active
                capacity_limit = dict(name="tasks", used=len(active_tasks), limit=limits["tasks"])
            else:
                request = dict(role=job["role"], purpose=job["purpose"], cwd=job["cwd"],
                    command=[sys.executable, "-E", "-s", str(factory.ROOT / (job["harness"] + "_worker.py"))]
                            + (["--write"] if job["write"] else []))
                ordinary_limit = limits["workers"] - limits["reserve_workers"]
                ordinary = ([] if reserved({"request": request}) else
                            [entry for entry in active if not reserved(entry[2], occupancy_runtime)])
                if len(ordinary) >= ordinary_limit:
                    reason = "Ordinary worker slots are occupied; verification/recovery reserve remains available"
                    blocking_workers = ordinary
                    capacity_limit = dict(name="ordinary_workers", used=len(ordinary), limit=ordinary_limit)
                else:
                    try:
                        checkout = factory.git_dir(job["cwd"])
                    except factory.FactoryError as exc:
                        self.launch_errors[key] = str(exc)
                        phases[key] = dict(state="blocked", reason=str(exc))
                        continue
                    try:
                        conflict = next((entry for entry in active
                                         if (job["write"] or writer(entry[2], occupancy_runtime))
                                         and factory.git_dir(entry[2]["request"]["cwd"]) == checkout), None)
                        if conflict is not None:
                            reason = "An active writer/reader owns this checkout; use an independent worktree"
                            blocking_workers = [conflict]
                    except factory.FactoryError as exc:
                        reason = "Worktree occupancy is unavailable: " + str(exc)
            if reason is None and job["harness"] == "codex":
                self.refresh_capacity()
                reason = self.capacity_error or (capacity_reason(self.capacity, self.binary, self.clock(),
                         limits["minimum_remaining_percent"], job) if self.capacity is not None else "Capacity is unavailable")
            if reason is not None:
                phases[key] = dict(state="waiting", reason=reason)
                if blocking_workers:
                    phases[key]["blocking_workers"] = [dict(task=task, id=identity) for task, identity, _, _ in blocking_workers]
                if capacity_limit is not None:
                    phases[key]["capacity_limit"] = capacity_limit
                continue
            try:
                with factory.task_lock(self.directory, job["task"], patience=LOCK_PATIENCE) as path:
                    current = factory.load_task(path, persist_migration=False)
                    if current["inputs"] != record["inputs"] or current["hold"] is not None:
                        raise factory.FactoryError("Task inputs/hold changed before launch; inspect current state before resuming")
                    command = self.command(path, job)
                    current, assignment = factory.launch(path, task=job["task"], assignment_id=job["id"],
                        role=job["role"], goal=job["goal"], cwd=job["cwd"], command=command,
                        binary=self.rex, server=self.server, purpose=job["purpose"], dependencies=job["after"])
                    records[job["task"]] = current
                    active.append((job["task"], job["id"], assignment, "running"))
                    self.metrics["launched"] += 1
                    phases[key] = dict(state="running")
            except (factory.FactoryError, OSError, ValueError) as exc:
                # An intent may already exist. Re-observe it next tick, never retry it.
                try:
                    saved = factory.load_task(self.directory / (job["task"] + ".json"))
                except (factory.FactoryError, OSError, ValueError) as read_error:
                    phases[key] = dict(state="unknown", reason=str(exc))
                    issues.append(dict(task=job["task"], reason=str(read_error), line=self.line))
                    records.pop(job["task"], None)
                    active.append((job["task"], job["id"], {"request": request}, "unknown"))
                    continue
                records[job["task"]] = saved
                if job["id"] in saved["assignments"]:
                    active.append((job["task"], job["id"], saved["assignments"][job["id"]], "unknown"))
                    phases[key] = dict(state="unknown", reason=str(exc))
                elif isinstance(exc, factory.ExecutionBusy):
                    phases[key] = dict(state="waiting", reason=str(exc))
                else:
                    self.launch_errors[key] = str(exc)
                    phases[key] = dict(state="blocked", reason=str(exc))
        rows = [dict(task=job["task"], id=job["id"], **phases[(job["task"], job["id"])]) for job in jobs]
        complete = all(row["state"] in {"completed", "approved"} for row in rows)
        settled = all(row["state"] in {"completed", "approved", "findings", "blocked", "failed", "lost", "abandoned", "stale", "conflict"} for row in rows)
        occupants = [dict(task=task, id=identity, cwd=item["request"]["cwd"], block_id=item.get("block_id"),
                          harness=(factory.native_harness(item["request"]["command"])
                                   or factory.local_launch_harness(item, measure_runtime=occupancy_runtime)),
                          state="launching" if item.get("state") == "launching" else state)
                     for task, identity, item, state in active]
        return dict(schema_version=1, result="complete" if complete else "needs_action" if settled else "pending",
                    jobs=rows, active_workers=len(active), worker_occupants=occupants,
                    worker_limits={key: limits[key] for key in ("workers", "tasks", "reserve_workers")},
                    issues=issues, tidy_issues=list(self.tidy_issues),
                    metrics=dict(self.metrics),
                    capacity=self.capacity, capacity_error=self.capacity_error)


def run(runner, *, seconds, once=False, timer=time.monotonic, sleep=time.sleep, harnesses=False) -> dict:
    """Run the plan, holding the line's lock for each tick and never while polling; the CLI also asks for the
    harness report.

    Ten runners held one line's lock through every slice, polls included, so admit, inputs and provision waited
    minutes. Between ticks the line's other controllers and commands run, as they did between slices. The first
    tick refuses a busy line; a later one another holder has is skipped, so a long hold never stretches the budget.
    """
    started = timer()

    def finish(value, elapsed, **changes):
        value.update(changes)
        if harnesses:
            # Measured after the probes, so they count as coordination overhead.
            value["harnesses"] = runner.harnesses()
            value.update(metrics=dict(runner.metrics), capacity=runner.capacity, capacity_error=runner.capacity_error)
            elapsed = timer() - started
        value["elapsed_seconds"] = elapsed
        return value

    with factory.execution_lock(runner.directory, runner.line):
        runner.select_writer_candidate()
        result = runner.tick()
    while True:
        elapsed = timer() - started
        if result["result"] != "pending" or once:
            return finish(result, elapsed)
        if elapsed >= seconds:
            return finish(result, elapsed, result="pending_at_budget")
        sleep(min(POLL_SECONDS, seconds - elapsed))
        elapsed = timer() - started
        if elapsed >= seconds:
            return finish(result, elapsed, result="pending_at_budget")
        with factory.try_execution_lock(runner.directory, runner.line) as held:
            if held:
                result = runner.tick()


def main(argv=None):
    try:
        factory.relocate("ready_runner.py", sys.argv[1:] if argv is None else argv)
    except (factory.FactoryError, OSError) as exc:  # A runtime that can't install refuses like any other command.
        print("ready-runner: " + str(exc), file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=factory.default_state_dir())
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--from-writer", metavar="ASSIGNMENT_ID")
    parser.add_argument("--codex", required=True, help="Native Codex CLI; also sandboxes every writer's factory commit")
    parser.add_argument("--claude", help="Native Claude Code CLI; required when the plan has Claude jobs")
    parser.add_argument("--claude-usage-cwd", help="Absolute directory for the Claude quota probe (default: system /tmp)")
    parser.add_argument("--grok", help="Native Grok CLI; required when the plan has Grok jobs")
    parser.add_argument("--antigravity", help="Native Antigravity CLI (agy); required when the plan has Antigravity jobs")
    parser.add_argument("--rex", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--seconds", type=int, default=600,
                        help="Dispatch budget in seconds, before the separate native quota observations")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not 1 <= args.seconds <= factory.MAX_NATIVE_SECONDS:
            raise factory.FactoryError("Use an orchestration budget between 1 and 86400 seconds")
        plan = validate_plan(factory.decode_json(args.plan.read_text()))
        runner = Runner(args.state_dir, plan, codex=args.codex, claude=args.claude, grok=args.grok, antigravity=args.antigravity, rex=args.rex, server=args.server,
                        from_writer=args.from_writer, claude_usage_cwd=args.claude_usage_cwd)
        result = run(runner, seconds=args.seconds, once=args.once, harnesses=True)
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0 if result["result"] == "complete" else 1
    except (factory.FactoryError, native_codex.CodexProbeError, OSError, ValueError, TimeoutError) as exc:
        print("ready-runner: " + str(exc), file=sys.stderr)
        return factory.EXIT_BUSY if isinstance(exc, factory.ExecutionBusy) else 1
