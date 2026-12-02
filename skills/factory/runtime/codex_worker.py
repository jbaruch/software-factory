"""One explicit native Codex assignment; retain its original events and compact result."""
import argparse
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True

import factory
import factory_commit

# One native event line's bound. At 1 MiB, ordinary agent output (an `rg --files` across home directories,
# a few large files printed in one shell call) ended whole runs (#147); 64 MiB still bounds memory per line.
NATIVE_LINE_LIMIT = 64 * 1024 * 1024


def native_environment():
    """Keep native subscription configuration without host credentials."""
    allowed = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
               "TMPDIR", "TMP", "TEMP", "TERM", "COLORTERM", "CODEX_HOME", "XDG_CONFIG_HOME",
               "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    return {**{key: value for key, value in os.environ.items() if key in allowed},
            "PYTHONDONTWRITEBYTECODE": "1", "GIT_NO_REPLACE_OBJECTS": "1"}


class WorkerError(ValueError):
    pass


def native_object(pairs):
    # Observed CLI web-search telemetry repeats its item and execution IDs.
    # Neither ID supplies evidence or authority; retain the raw line and omit both.
    if sum(key == "id" for key, _ in pairs) > 1 and dict(pairs).get("type") == "web_search":
        return factory.unique_object([(key, value) for key, value in pairs if key != "id"])
    return factory.unique_object(pairs)


def outcome_schema(coordination=None):
    schema: dict = dict(type="object", additionalProperties=False,
                properties=dict(outcome=dict(type="string", enum=sorted(factory.RESULT_OUTCOMES)),
                                artifacts=dict(type="array", items=dict(type="string"))),
                required=["outcome", "artifacts"])
    if coordination is not None:
        import coordination_evidence
        schema["properties"]["outcome"]["enum"] = ["blocked", "completed"]
        schema["properties"]["outcome"]["description"] = coordination_evidence.report_guidance(coordination)
        schema["properties"]["answer"] = coordination_evidence.answer_schema(coordination)
        schema["required"].append("answer")
    return schema


def _walk_events(events):
    thread, phase, message, usage = None, "before-thread", None, None
    for event in events:
        if not isinstance(event, dict):
            raise WorkerError("Native output is not an event object; inspect the retained stream")
        kind = event.get("type")
        if kind == "thread.started":
            if phase != "before-thread" or not isinstance(event.get("thread_id"), str) or not event["thread_id"]:
                raise WorkerError("Native worker returned an ambiguous thread; inspect its original events")
            thread = event["thread_id"]
            phase = "before-turn"
        elif kind == "turn.started":
            if phase != "before-turn":
                raise WorkerError("Native lifecycle is out of order; reconcile the existing attempt")
            phase = "active"
        elif (kind == "error" and phase == "active" and isinstance(event.get("message"), str)
                and event["message"].startswith("Reconnecting... ")):
            # Codex lost its stream mid-turn and is reconnecting; acr-216's writer recovered and completed. A turn
            # that never recovers still ends in turn.failed or without turn.completed.
            continue
        elif kind in {"turn.failed", "error"}:
            raise WorkerError("Native worker failed; inspect its original events before another attempt")
        elif isinstance(kind, str) and kind.startswith("item."):
            item = event.get("item")
            # The native CLI emits nonfatal startup diagnostics after thread start.
            # They carry no report, turn or completion evidence.
            if phase == "before-turn" and kind == "item.completed" and isinstance(item, dict) and item.get("type") == "error":
                continue
            if phase != "active":
                raise WorkerError("Native lifecycle is out of order; reconcile the existing attempt")
            if kind == "item.completed":
                if not isinstance(item, dict):
                    raise WorkerError("Native item is malformed; inspect the retained stream")
                if item.get("type") == "agent_message":
                    message = item.get("text")
        elif kind == "turn.completed":
            if phase != "active":
                raise WorkerError("Native lifecycle is out of order; reconcile the existing attempt")
            phase = "finished"
            usage = event.get("usage")
    return thread, phase, message, usage


def verify_failed_reader_events(events, expected_thread, error) -> None:
    """Verify the original failed turn without interpreting any report."""
    for event in events:
        if not isinstance(event, dict) or not isinstance(kind := event.get("type"), str):
            raise WorkerError("Restore the original failed Codex reader event objects")
        if event.get("thread_id", expected_thread) != expected_thread:
            raise WorkerError("Reconcile the failed Codex reader thread with its receipt")
        if error == ALLOWANCE_EXPIRED:
            if kind in ("item.started", "item.completed"):
                item = event.get("item")
                if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]:
                    raise WorkerError("Restore the original partial Codex reader item")
            elif kind not in ("thread.started", "turn.started", "error"):
                raise WorkerError("Restore the original partial Codex reader turn")
        elif kind.startswith("turn.") and kind not in {"turn.started", "turn.completed", "turn.failed"}:
            raise WorkerError("Inspect the unsupported turn in the failed Codex reader events")
    # A native failure ends the turn. A wrapper timeout leaves the original turn active.
    if error != ALLOWANCE_EXPIRED:
        if not events or events[0]["type"] != "thread.started" or events[-1]["type"] != "turn.failed":
            raise WorkerError("Restore the original terminal failed Codex reader events")
        end = -1
        if events[-2]["type"] == "error" and isinstance(events[-2].get("message"), str) and events[-2]["message"]:
            end = -2
        events = events[:end]
    thread, phase, _, _ = _walk_events(events)
    if thread != expected_thread or phase != "active":
        raise WorkerError("Reconcile the failed Codex reader with its original active turn")


def parse_events(events, coordination=None) -> dict:
    """A native completion is a carrier for a specialist report, never task acceptance."""
    thread, phase, message, usage = _walk_events(events)
    if phase != "finished":
        raise WorkerError("Native completion is missing or ambiguous; reconcile the existing attempt")
    if not isinstance(message, str):
        raise WorkerError("Native final message is missing; inspect its original events")
    try:
        report = factory.decode_json(message)
    except (ValueError, TypeError):
        raise WorkerError("Native final message is not a structured result; inspect its original events") from None
    if (not isinstance(report, dict) or set(report) != ({"outcome", "artifacts", "answer"} if coordination else {"outcome", "artifacts"})
            or not isinstance(report["outcome"], str) or report["outcome"] not in factory.RESULT_OUTCOMES
            or not isinstance(report["artifacts"], list) or not report["artifacts"]
            or any(not isinstance(ref, str) or not ref.strip() for ref in report["artifacts"])):
        raise WorkerError("Native result needs a supported outcome and original evidence references")
    if coordination is not None:
        import coordination_evidence
        coordination_evidence.validate_answer(report["answer"], coordination, report["outcome"])
    if usage is not None and (not isinstance(usage, dict)
            or any(type(usage.get(key)) is not int or usage[key] < 0
                   for key in ("input_tokens", "output_tokens"))):
        raise WorkerError("Native usage is malformed; retain unknown consumption instead of inventing it")
    return dict(thread_id=thread, report=report, usage=usage)


def read_events(path, content=None):
    """Read versioned local records without changing the original native lines."""
    try:
        lines = (factory.read_record(path) if content is None else content).splitlines()
    except (OSError, UnicodeDecodeError):
        raise WorkerError("Cannot read native events; restore the original stream and its access before collection") from None
    events = []
    for line in lines:
        try:
            record = factory.decode_json(line)
        except (ValueError, UnicodeError):
            raise WorkerError("Malformed native events; inspect the retained stream before collecting or retrying") from None
        if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
                or record["schema_version"] != 1 or record.get("kind") != "codex-event-line"
                or not isinstance(record.get("data"), str)):
            raise WorkerError("Unsupported native event record; inspect the original stream and update the adapter")
        try:
            record["data"].encode("utf-8")  # Invalid native bytes remain escaped evidence, never valid events.
            events.append(factory.decode_json(record["data"], object_pairs_hook=native_object))
        except (ValueError, UnicodeError):
            raise WorkerError("Malformed native events; inspect the retained stream before collecting or retrying") from None
    return events


ALLOWANCE_EXPIRED = "Native execution allowance expired; inspect the existing attempt"
CODEX_EXIT_FAILURE = "Native Codex exited unsuccessfully; inspect the retained events and Rex pane"
CODEX_SAFETY_REFUSAL = "Native Codex reported a provider safety refusal; inspect the retained native error"


def exit_diagnostic(events):
    # A rollout log can follow a safety refusal. Only the native terminal event
    # establishes the reported cause, and its raw text stays in the private stream.
    failure = next((event.get("error") for event in reversed(events) if event.get("type") == "turn.failed"), None)
    message = failure.get("message") if isinstance(failure, dict) else None
    if isinstance(message, str) and message.startswith("This content was flagged for possible cybersecurity risk."):
        return CODEX_SAFETY_REFUSAL
    return CODEX_EXIT_FAILURE


def capture_diagnostic(output):
    # A rejected turn/start RPC is emitted by the CLI on stderr before it can
    # emit turn.failed. Only the final CLI error gets a startup diagnosis.
    lines = output.rstrip().rsplit("\n", 2)
    if lines[-1] == "codex-worker: " + CODEX_SAFETY_REFUSAL:
        return CODEX_SAFETY_REFUSAL
    if (len(lines) >= 2 and lines[-1] == "codex-worker: " + CODEX_EXIT_FAILURE
            and re.fullmatch(r"Error: turn/start: turn/start failed: thread not found: "
                             r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12} \(code -32600\)", lines[-2])):
        return "Native Codex reported a missing session at turn startup; inspect the retained capture before replacing the attempt"
    return None


# factory.py cancel sends Ctrl-C to the pane. asyncio.run turns that SIGINT into cancelling the worker's
# execution, and the terminal delivers the same SIGINT to the native child.
CANCELLED = "Cancelled by an interrupt in its pane (factory.py cancel or Ctrl-C); inspect the retained attempt without retrying"


async def with_sigterm(execution):
    """Cancel this CLI execution once, allowing its asynchronous cleanup to finish."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None

    def terminate(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        loop.call_soon_threadsafe(task.cancel, signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return await execution
    finally:
        signal.signal(signal.SIGTERM, previous)


def cancelled():
    """Record a pane interrupt as the attempt's failure, then let cleanup await normally."""
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("cancelled() runs only inside the worker's execution task")
    task.uncancel()
    return CANCELLED


async def stop_child(process):
    if process.returncode is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
    except ProcessLookupError:
        await process.wait()
        return  # The owned process already exited.
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        try:
            process.kill()
        except ProcessLookupError:
            pass  # The owned child exited before the signal; still observe its exit below.
        await process.wait()


async def stop_worker_child(process):
    # A reaped child can leave stdout open in another process.
    async with asyncio.timeout(10):
        await stop_child(process)
        while await process.stdout.read(64 * 1024):
            pass  # Discard buffered output until EOF under the same stop deadline.


async def finish_native_child(process, receipt):
    """Record the stop outcome before the worker releases its scratch directory."""
    stop_confirmed = False
    try:
        await stop_worker_child(process)
    except TimeoutError:
        receipt.update(state="failed", scratch_removed=False, exit_code=process.returncode,
                       error=f"{receipt['error'] or 'Native cleanup failed'}; child stop timed out, retain directories for reconciliation")
        return False
    except asyncio.CancelledError as exc:
        # A first SIGTERM can arrive while another failure is already stopping the child.
        if exc.args != (signal.SIGTERM,):
            raise
        interrupt = cancelled()
        receipt.update(state="failed", error=receipt["error"] or interrupt)
    except OSError as exc:
        receipt.update(state="failed", error=f"{receipt['error'] or 'Native cleanup failed'}; cannot stop owned child ({type(exc).__name__})")
    else:
        stop_confirmed = True
    receipt["exit_code"] = process.returncode
    if not stop_confirmed or process.returncode is None:
        unconfirmed = "child exit" if process.returncode is None else "child stdout closure"
        receipt["scratch_removed"] = False
        receipt.update(state="failed", error=f"{receipt['error'] or 'Native cleanup failed'}; {unconfirmed} unconfirmed, retain directories for reconciliation")
        return False
    return True


# Codex 0.166 adds MCP servers at runtime that `mcp list` never shows: the Codex Apps server behind `apps`, plugin
# servers and hosted connectors behind `plugins` (review of #159). Listing and launch both run with them off.
RUNTIME_MCP_OFF = ("--disable", "apps", "--disable", "plugins")


def codex_says(binary, cwd, environment, arguments):
    """Ask Codex about its effective configuration in this checkout; an answer it cannot give refuses the launch."""
    try:
        answer = subprocess.run([str(binary), *arguments], cwd=str(cwd), env=environment,
                                capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise factory.FactoryError(f"Cannot ask Codex `{' '.join(arguments[-3:])}` here ({type(exc).__name__}); the "
                                   f"worker refuses to launch with MCP servers it cannot turn off. Check that {binary} "
                                   "still runs and `codex mcp list` answers in the checkout, then launch again") from None
    if answer.returncode != 0:
        # Codex's stderr can quote a malformed configuration line, token and all, so it never reaches the error
        # the receipt keeps (review of #159).
        raise factory.FactoryError(f"Codex `{' '.join(arguments[-3:])}` exited {answer.returncode}; the worker refuses to "
                                   "launch with MCP servers it cannot turn off. Run `codex mcp list` in the checkout to see why")
    return answer.stdout


def mcp_listing(binary, cwd, environment, arguments):
    try:
        servers = json.loads(codex_says(binary, cwd, environment, [*arguments, "mcp", "list", "--json"]))
    except ValueError:
        servers = None
    if not isinstance(servers, list) or any(not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in servers):
        raise factory.FactoryError("Codex returned no readable MCP server list; the worker refuses to launch with servers "
                                   "it cannot turn off: inspect `codex mcp list --json`")
    return servers


def configured_mcp_servers(binary, cwd, environment):
    """Every MCP server the checkout's Codex configuration files define, across all layers, once Codex confirms
    the worker's overrides leave none of them, and no runtime contribution, on. With plugins off, the list holds
    only names a `-c` override can address."""
    names = [item["name"] for item in mcp_listing(binary, cwd, environment, RUNTIME_MCP_OFF)]
    # Codex splits a `-c` key on every dot and keeps quotes literally, so `mcp_servers."a.b".enabled` would define a
    # new, invalid server and fail the launch; a name it cannot address refuses instead.
    unaddressable = [name for name in names if not re.fullmatch(r"[A-Za-z0-9_:@/-]+", name)]
    if unaddressable:
        raise factory.FactoryError(f"Codex MCP server {unaddressable[0]!r} cannot be turned off with a `-c` override; "
                                   "rename it without dots or remove it, then launch again")
    # Managed configuration outranks command-line flags (review of #159), so Codex itself reports what stays on.
    overrides = [*RUNTIME_MCP_OFF, *mcp_overrides(names)]
    still_on = [item["name"] for item in mcp_listing(binary, cwd, environment, overrides) if item.get("enabled") is not False]
    states = {fields[0]: fields[-1] for fields in map(str.split, codex_says(binary, cwd, environment, [*overrides, "features", "list"]).splitlines())
              if len(fields) >= 3}
    still_on += [f"the {feature} feature" for feature in ("apps", "plugins") if states.get(feature) != "false"]
    if still_on:
        raise factory.FactoryError(f"Codex keeps {', '.join(still_on)} on despite the worker's overrides, as managed "
                                   "configuration can; the worker refuses to launch with MCP. Have whoever manages this "
                                   "Mac's Codex configuration turn it off, or launch on another harness")
    return names


def mcp_overrides(names):
    """Turn off every configured MCP server for this run, as the Claude worker runs without MCP. A Tessl server
    from a checkout's committed .codex/config.toml rewrote the tracked AGENTS.md, and the factory commit took it
    with the writer's work (#153)."""
    return [part for name in names for part in ("-c", f"mcp_servers.{name}.enabled=false")]


def receipt_version(write, commit_message):
    return factory.CODEX_COMMIT_RECEIPT_VERSION if write and commit_message is not None else factory.SCRATCH_RECEIPT_VERSION


async def execute(args, *, spawn=asyncio.create_subprocess_exec, clock=time.time, timer=time.monotonic,
                  git_scope=None, scan=None, mcp_servers=None):
    git_scope = git_scope or factory_commit.isolated_git
    scan = scan or factory_commit.scan_staged
    mcp_servers = mcp_servers or configured_mcp_servers
    if args.receipt.exists() or args.events.exists():
        raise factory.FactoryError("Native attempt already has artifacts; collect or inspect it, never relaunch it blindly")
    try:
        binary = args.codex.resolve(strict=True)
    except OSError:
        raise factory.FactoryError(f"Cannot access native CLI {str(args.codex)!r}; inspect/restore the saved executable before authorizing another attempt") from None
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise factory.FactoryError(f"Native CLI {str(binary)!r} is not executable; inspect/restore the saved executable before authorizing another attempt")
    if type(args.seconds) is not int or not 1 <= args.seconds <= factory.MAX_NATIVE_SECONDS:
        raise factory.FactoryError(f"Supply a positive native execution allowance of at most {factory.MAX_NATIVE_SECONDS} seconds before creating an attempt")
    factory.check_commit_message(args.commit_message, write=args.write)
    if os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY"):
        raise factory.FactoryError("Remove API-key overrides from this worker environment and use native ChatGPT sign-in")
    try:
        instructions = args.brief.read_text()
    except (OSError, UnicodeDecodeError):
        raise factory.FactoryError(f"Cannot read original brief {str(args.brief)!r}; inspect/restore the saved assignment input before authorizing another attempt") from None
    digest = hashlib.sha256(instructions.encode()).hexdigest()
    if digest != args.brief_sha256:
        raise factory.FactoryError("Assignment brief changed; inspect the original task before launching")
    if args.write:
        factory.check_role_write(args.role)
    if args.role is not None and instructions.split("\n", 1)[0] != "# Assignment: " + args.role:
        raise factory.FactoryError("Worker role differs from the bound assignment brief; inspect the original request")
    if factory.carries_judgment(args):
        import release_evidence  # The minimal isolated worker ships without it.
        release_evidence.check_brief(args, instructions)
    coordination = None
    if any(getattr(args, key, None) is not None for key in ("decision_store", "decision", "question")):
        import coordination_evidence
        if not coordination_evidence.binding(args.decision, args.question, args.role, write=args.write):
            raise factory.FactoryError("Bind the original decision and question before a coordination worker starts")
        coordination = coordination_evidence.read(instructions, args.decision,
            args.question, args.role, dict(candidate=args.candidate, requirements=args.requirements), write=args.write)
        if args.role == "judge":
            coordination_evidence.validate_judge_capacity(coordination.get("judge_capacity"), binary,
                args.model, args.effort, coordination.get("judge_model"), clock())
    try:
        identity = factory.decode_json(args.repo_identity)
    except (ValueError, TypeError):
        raise factory.FactoryError("Cannot decode repository identity; inspect the original assignment before another attempt") from None
    if not factory.valid_repository_identity(identity):
        raise factory.FactoryError("Invalid repository identity; inspect the original assignment before another attempt")
    if not args.worktree_git_dir.is_absolute():
        raise factory.FactoryError("Restore the saved absolute worktree Git directory before launching")
    report_source = factory.check_worker_cwd(args, identity)
    if args.write:
        factory_commit.prepare_writer(args, binary, (
            Path(factory.git_worktree(args.cwd)), factory.git_common_dir(args.cwd), args.worktree_git_dir))
    if args.commit_message is not None:
        factory_commit.prepare_commit(args, scan=scan)
    schema = args.receipt.with_suffix(".schema.json")
    # The receipt is this native effect's before-start intent, separate from the Rex launch.
    receipt: dict = dict(schema_version=receipt_version(args.write, args.commit_message), kind="codex-execution", job=args.job, state="starting",
                   scratch=None, scratch_identity=None, scratch_removed=None, native_process=None,
                   interpreter=factory.interpreter_identity(sys.executable), retained_files={},
                   inputs=dict(candidate=args.candidate, requirements=args.requirements),
                   repository_identity=identity,
                   worktree_git_dir=str(args.worktree_git_dir),
                   brief_sha256=digest, cwd=str(args.cwd), requested_model=args.model,
                   requested_effort=args.effort, binary=str(binary), writer=args.write,
                   created_at=clock(), finished_at=None,
                   elapsed_seconds=None, exit_code=None, thread_id=None, report=None, usage=None,
                   candidate=None, events=str(args.events), error=None, commit=None)
    # Claim the effect before writing any artifact; a concurrent caller cannot replace this receipt.
    fd = os.open(args.events, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        factory.save(schema, outcome_schema(coordination))
        factory.save(args.receipt, receipt)
    except OSError:
        os.close(fd)
        raise
    started, process = timer(), None
    directory = None
    scratch_handles = contextlib.ExitStack()
    cleanup_errors = []
    events = []
    # Readers run unconfined, so they work in a disposable checkout of the candidate.
    checkouts, workdir = contextlib.ExitStack(), "."
    cleanup_unconfirmed = False
    reader_admin_stat = None
    try:
        try:
            if not args.write:
                reader_dir, reader_admin_stat, report_source = checkouts.enter_context(factory.reader_checkout(
                    str(args.repo), args.candidate, factory.reader_checkout_path(args.receipt), identity=identity,
                    can_remove=lambda: not cleanup_unconfirmed and (process is None or process.returncode is not None)))
                workdir = str(reader_dir)
            with os.fdopen(fd, "w") as stream:
                if args.commit_message is not None:
                    instructions += "\n" + factory_commit.WRITER_CONTRACT + "\n"
                try:
                    directory = Path(tempfile.mkdtemp(prefix="sf-codex-shell-",
                                                     dir=Path(tempfile.gettempdir()).resolve()))
                except OSError:
                    raise factory.FactoryError("Cannot allocate the private native shell directory; restore temporary storage access/space and reconcile this attempt before another launch") from None
                # Off the event loop: it runs Git, and xattr on macOS.
                scratch = scratch_handles.enter_context(factory.scratch_directory(args.receipt, receipt))
                environment = await asyncio.to_thread(factory.worker_environment,
                    {**native_environment(), "ZDOTDIR": str(directory)}, workdir, scratch=scratch)
                # JSON basic-string escapes also fit TOML, except raw DEL;
                # keep non-BMP Unicode literal rather than JSON surrogate pairs.
                shell_path = json.dumps(str(directory), ensure_ascii=False).replace("\x7f", "\\u007f")
                spawning = False
                try:
                    # A seekable private stdin avoids argv limits and pipe backpressure.
                    # The child owns its inherited descriptor; the parent closes its copy.
                    with tempfile.TemporaryFile() as prompt:
                        prompt.write(instructions.encode("utf-8"))
                        prompt.seek(0)
                        # No --strict-config: tessl writes its own `tessl` tables into .codex/config.toml, which
                        # Codex ignores with a warning and strict mode made fatal for every assignment.
                        configured = await asyncio.to_thread(mcp_servers, binary, workdir, environment)
                        spawning = True
                        process = await spawn(str(binary), "--no-daemon", "exec",
                                          "--disable", "multi_agent", "--disable", "multi_agent_v2",
                                          *RUNTIME_MCP_OFF,
                                          "--ephemeral", "--json", "--color", "never",
                                          "--output-schema", str(schema), "--model", args.model,
                                          # Operator policy: agents run unconfined and never prompt; the factory
                                          # keeps isolated worktrees and owned commits; merges stay with the release skill.
                                          "--dangerously-bypass-approvals-and-sandbox",
                                          "-c", "model_reasoning_effort=" + json.dumps(args.effort),
                                          "-c", "allow_login_shell=false",
                                          "-c", "features.shell_snapshot=false",
                                          "-c", "shell_environment_policy.experimental_use_profile=false",
                                          "-c", "shell_environment_policy.set.ZDOTDIR=" + shell_path,
                                          *mcp_overrides(configured),
                                          "--cd", workdir, "-",
                                          cwd=workdir, env=environment,
                                          limit=NATIVE_LINE_LIMIT,
                                          stdin=prompt, stdout=asyncio.subprocess.PIPE)
                except asyncio.CancelledError as exc:
                    if spawning and exc.args == (signal.SIGTERM,):
                        cleanup_unconfirmed = True
                    raise
                except OSError:
                    raise factory.FactoryError("Cannot start the saved native CLI; restore executable access/local process resources and inspect the retained attempt before authorizing another ID") from None
                factory.record_native_process(args.receipt, receipt, process)

                async def consume():
                    while True:
                        try:
                            line = await process.stdout.readline()
                        except ValueError:
                            raise factory.FactoryError(f"Native event exceeded the {NATIVE_LINE_LIMIT // (1024 * 1024)} MiB line limit; inspect the existing Rex pane and retained stream, then reduce command output or update the adapter before authorizing another attempt") from None
                        if not line:
                            break
                        text = line.decode("utf-8", errors="surrogateescape")
                        stream.write(json.dumps(dict(schema_version=1, kind="codex-event-line", data=text)) + "\n")
                        stream.flush()
                        try:
                            line.decode("utf-8")
                            event = factory.decode_json(text, object_pairs_hook=native_object)
                        except (UnicodeDecodeError, ValueError):
                            raise factory.FactoryError("Malformed native event; inspect the retained stream and update the adapter before another attempt") from None
                        shown = factory.pane_line("codex", event)
                        if shown is not None:
                            print(shown, flush=True)
                        if not isinstance(event, dict):
                            raise factory.FactoryError("Native output is not an event object; inspect the retained stream")
                        events.append(event)
                        if (event.get("type") == "thread.started" and receipt["thread_id"] is None
                                and isinstance(event.get("thread_id"), str) and event["thread_id"]):
                            receipt["thread_id"] = event["thread_id"]
                    return await process.wait()

                deadline = factory.native_clock() + args.seconds
                receipt["exit_code"] = await factory.within_budget(consume(), deadline=deadline)
                os.fsync(stream.fileno())
            if receipt["exit_code"] != 0:
                raise factory.FactoryError(exit_diagnostic(events))
            receipt.update(parse_events(events, coordination))
            factory.check_tool_evidence("codex", events, args, coordination)
            factory.retain_report_files(receipt, args, workdir, deadline=deadline, source=report_source,
                                        reader_admin_stat=reader_admin_stat)
        finally:
            # Retire native resources before any factory-owned Git callbacks.
            # mkdtemp has no finalizer: an unconfirmed child keeps its directory.
            try:
                if process is not None:
                    cleanup_unconfirmed = True
                    await stop_worker_child(process)
                    cleanup_unconfirmed = process.returncode is None
            except TimeoutError:
                cleanup_errors.append("Cannot stop the owned native child; child stop timed out, retain directories for reconciliation")
            except OSError:
                cleanup_errors.append("Cannot stop the owned native child; inspect its process and reconcile this attempt before another launch")
            finally:
                if process is not None:
                    receipt["exit_code"] = process.returncode
                if cleanup_unconfirmed:
                    receipt["scratch_removed"] = False
                scratch_handles.close()
            if directory is not None:
                if cleanup_unconfirmed:
                    cleanup_errors.append(f"Native termination is unconfirmed; retain shell directory {str(directory)!r} until owned-child reconciliation confirms exit")
                else:
                    try:
                        shutil.rmtree(directory)
                    except OSError:
                        cleanup_errors.append(f"Cannot remove owned native shell directory {str(directory)!r}; restore access and remove only this directory after reconciling the attempt")
        if cleanup_errors:
            raise factory.FactoryError("Native resource cleanup failed; factory Git was not started")
        candidate = factory_commit.commit_completed(argparse.Namespace(**{**vars(args), "sandbox": binary}),
                                                    receipt, identity, git_scope=git_scope, scan=scan)
        if not args.write:
            if candidate != args.candidate:
                raise factory.FactoryError("Read-only assignment's candidate changed; do not reuse its verification")
            factory.check_report_index(workdir, reader_admin_stat=reader_admin_stat)
        receipt.update(candidate=candidate, state="completed")
    except TimeoutError:
        receipt.update(state="failed", error=ALLOWANCE_EXPIRED)
    except asyncio.CancelledError:
        receipt.update(state="failed", error=cancelled())
    except OSError:
        receipt.update(state="failed", error="Native process/event-stream I/O failed; inspect the retained stream, storage and Rex pane, restore access/space and reconcile this attempt before another launch")
    except (factory.FactoryError, ValueError, KeyError, TypeError) as exc:
        receipt.update(state="failed", error=str(exc))
    finally:
        # The reader checkout goes last, once the native child is confirmed stopped.
        if not args.write and cleanup_unconfirmed:
            cleanup_errors.append("Native termination is unconfirmed; retain the reader checkout until owned-child reconciliation confirms exit")
        try:
            checkouts.close()
        except factory.FactoryError as exc:
            cleanup_errors.append(str(exc))
        if cleanup_errors:
            receipt.update(state="failed", error="; ".join(filter(None, [receipt["error"], *cleanup_errors])))
        receipt.update(finished_at=clock(), elapsed_seconds=timer() - started)
        factory.save(args.receipt, receipt)
    return receipt


def parser():
    command = argparse.ArgumentParser(description=__doc__)
    for field in ("codex", "repo", "cwd", "brief", "events", "receipt", "worktree-git-dir"):
        command.add_argument("--" + field, type=Path, required=True)
    for field in ("job", "candidate", "requirements", "brief-sha256", "model", "effort", "repo-identity"):
        command.add_argument("--" + field, required=True)
    factory.add_judgment_arguments(command)
    command.add_argument("--role", help="Owner-selected role; required for writer execution")
    command.add_argument("--decision-store", type=Path, help="Original Jev decision store; frozen before the native launch")
    command.add_argument("--decision", help="Exact original Jev decision ID")
    command.add_argument("--question", help="One unresolved question from that decision")
    command.add_argument("--write", action="store_true")
    command.add_argument("--commit-message", help="With --write, let the factory stage/commit a completed result using this message")
    command.add_argument("--seconds", type=int, default=600, help="Initial execution allowance; no automatic retry")
    return command


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        receipt = asyncio.run(with_sigterm(execute(args)))
        if receipt["state"] != "completed":
            print("codex-worker: " + receipt["error"], file=sys.stderr)
            if factory.retryable_commit(receipt, args) and receipt.get("commit_retry_evidence"):
                task, _, key = args.job.partition("/")
                command = [sys.executable, str(factory.ROOT / "factory.py"), "--state-dir", str(args.receipt.parent),
                           "retry-commit", "--task", task, "--id", key]
                print('Writer completed. Preserve the checkout, index, receipt and events. After repairing pre-commit, run PATH="/path/to/pre-commit-venv/bin:$PATH" ' + shlex.join(command), file=sys.stderr)
            return 1
    except OSError:
        print("codex-worker: Cannot access execution artifacts; restore storage access/space and inspect the retained pane/attempt before retrying", file=sys.stderr)
        return 1
    except (factory.FactoryError, ValueError) as exc:
        print("codex-worker: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
