# Command reference

`factory.py` is `python3 -B "$SKILL_DIR/runtime/factory.py"` and `ready_runner.py` is `python3 -B "$SKILL_DIR/runtime/ready_runner.py"`. Their parsers, in each script's `main()`, are the source of truth for flags: `factory.py COMMAND --help` lists a command's flags, required ones unbracketed. `--state-dir`, `--rex` and `--server` go before the command.

These are normal operations examples. Factory invocations without explicit isolation use the configured per-user paths. For a disposable run, follow the [required offline pilot procedure](https://github.com/jbaruch/software-factory/blob/main/docs/native-rex.md#disposable-offline-acceptance-pilot) instead.

## Exit codes

- **0:** success; stdout is one JSON document, except for `--help`, which prints usage text.
- **1, stderr only:** refused, with `factory: REASON` (`ready-runner: REASON` from the runner) naming what to do next.
- **1, JSON on stdout:** a non-success result from `tidy` or `ready_runner.py`, or a failed build or readback from `go-caches --trim-go`.
- **1, JSON on stdout and `factory: REASON` on stderr:** `*-collect` saved the result but couldn't close the tab, or `go-caches --clean-task` could not complete the selected cleanup.
- **2:** the command line doesn't parse; argparse prints usage and the error on stderr.
- **75:** lock contention; stderr says so as `factory: REASON` (`ready-runner: REASON`). `factory.py` returns 75 on task, line execution or physical lock contention. A busy repository worktree mutation refuses a fresh `provision` before it saves intent. `ready_runner.py` returns 75 for line execution-lock contention. Follow the diagnostic and retry when the indicated lock clears. Carry the same assignment ID and inputs on native launch retry.

A command that fails may already have written part of its effect. Check with `show` or `status` before running it again.

## Controller terminals

Run one attempt in the existing foreman terminal with `ready_controller.py`.

```sh
python3 -B "$SKILL_DIR/runtime/ready_controller.py" \
  /absolute/task/logs/run-001.log /absolute/project /absolute/python3.11 -- \
  --plan /absolute/plan.json --codex /absolute/codex \
  --rex /absolute/rex --server 'unix:///explicit/socket' --seconds 600
```

Set `SKILL_DIR` to the absolute realized skill directory. Pass a fresh absolute
log path in an existing private directory, the absolute working directory, and the
absolute Python 3.11+ executable. Pass all runner flags after `--`. Include
`--claude`, `--grok` and `--antigravity` for installed harnesses and
`--from-writer` when selecting a writer. For retries and resumes,
reuse the interpreter in the existing assignment's `request.command[0]` from
`factory.py show --task TASK`. Frozen commands depend on that path.
[Interpreter resume limitation](https://github.com/jbaruch/software-factory/issues/239)

The command creates the private log before login-shell startup and captures both
streams there unchanged, including early diagnostics and any runner JSON. When
the direct child exits, the command records a standalone `controller_exit=N` line,
prints `{"log": "...", "controller_exit": N}` on stdout, and exits with status
`N`. Use the process exit status and stdout summary to determine the launcher
outcome. Startup descendants can append to the log after the exit record.
Invalid launcher arguments exit 2. Log open or write errors exit 1 with a
diagnostic on stderr. A child that exits zero before the runner acknowledges
startup yields launcher exit 1. Inspect the login shell and pinned interpreter
if the log reports that acknowledgment is missing. For a completed plan, look
for `"result": "complete"` in the runner's JSON. On exit 75, wait for the line
lock to clear. Reconcile existing effects with `show` or `status` before retrying
with a fresh log.

For background work, append `&` to the same invocation in the existing terminal.
Keep that shell until the command settles and collect its terminal result before
handoff.

## Rex helpers

A direct `rex run` tab is owned by the foreman that opens it, outside factory
worker collection. A visible command needs no `--keep-open` while it runs:

```sh
rex --autostart=false -S ENDPOINT run -s LINE --label preflight --shell=none -- /absolute/preflight
```

For optional visibility, reuse at most one log monitor per line. For example:

```sh
rex --autostart=false -S ENDPOINT run -s LINE --label controller-log --shell=none -- tail -F /absolute/task/logs/run-001.log
```

Save the endpoint used to open the helper and the full session, window and block
IDs returned by Rex. Keep the monitor visible while monitoring is needed. When
monitoring is done or switching logs, stop your owned monitor by its saved IDs.

```sh
rex --autostart=false -S ENDPOINT send-key -s SESSION_ID -b BLOCK_ID ctrl+c
```

If Rex retains the monitor, follow the finished-helper steps below. At handoff,
either stop it or give the next foreman its endpoint, full IDs and log path with
explicit ownership.
Preserve active unrelated monitors. Helpers normally auto-close on exit; Rex
can retain a quick failure for inspection even without `--keep-open`.

1. Inspect your retained helpers before handoff or wrap-up. A populated
   `last_exit` confirms the process finished.

   ```sh
   rex --autostart=false -S ENDPOINT block call -s SESSION_ID -b BLOCK_ID process
   ```

2. Capture needed output into existing task logs, receipts or plan results.

   ```sh
   rex --autostart=false -S ENDPOINT capture -s SESSION_ID -b BLOCK_ID --trim > /absolute/task/logs/helper.txt
   ```

3. Close the finished helper after any needed capture succeeds.

   ```sh
   rex --autostart=false -S ENDPOINT block close -s SESSION_ID BLOCK_ID
   ```

Deliberate `--keep-open` is an inspection exception with the same owner and closing
condition. Close only your finished helper block, preserving any user split.
Factory worker tabs retain [their own capture-before-close lifecycle](https://github.com/jbaruch/software-factory/blob/main/docs/native-rex.md#tab-tidying).

## Commands

Sources are in `skills/factory/runtime/factory.py` unless the row names another file.

| Command | Effect | Prints | Source |
|---|---|---|---|
| `admit` | Records the task's goal, acceptance, allowances and line, and selects the repository's HEAD as its first inputs | Task view | `admit()` |
| `line` | Moves a task with nothing open to another line | Task view | `move_line()` |
| `inputs` | Selects the candidate and requirements revision, reading uncaptured GitHub acceptance from `--acceptance-snapshot FILE` and including the comment selected with `--owner-decision PERMALINK` | Task view | `set_inputs()` |
| `extend-allowance` | Raises a correction or investigation allowance with the operator's approval, or adds the one correction round a current `completed` judge ruling grants (`--judge ID`, three per task) | Task view | `extend_allowance()` |
| `pause`, `resume` | Holds or releases new launches | Task view | `hold_task()` |
| `show` | None; an assignment's `state` is its launch, and `closed.state` how its process ended (`failed` with no result: relaunch under a new ID) | Task view | `task_view()` |
| `provision` | Creates the task's locked worktree on branch `factory/TASK/ID` | Task view | `provision_worktree()` |
| `result` | Records a non-native assignment's result | Task view | `record_result()` |
| `start`, `codex-start`, `claude-start`, `grok-start`, `antigravity-start` | Writes the brief, records the assignment and opens its Rex tab; an existing ID reconnects | Status object | `launch()` |
| `status` | Reconciles a pending launch | Status object | `status()` |
| `capture` | None | `{task, id, text}`, the pane's output, with optional `reason` for a recognized failure in a tidied Codex tab | `captured()` |
| `codex-collect`, `claude-collect`, `grok-collect`, `antigravity-collect` | Records the result from the worker's receipt and closes its tab | Task view; exit 1 with it when the tab didn't close (run `tidy`) | `collector()` |
| `tidy` | Saves each finished tab's output, when it has any (a lost attempt has none), and closes it | `{TASK: {closed, running, session_closed}}`, or `{TASK: {error}}`; exit 1 when any task failed | `tidy_tasks()` |
| `cancel` | Sends Ctrl-C to the pane; the worker records the attempt failed | `{cancelled, interrupted, next}` | `cancel_assignment()` |
| `abandon` | Marks a launch that never made a pane abandoned | Task view | `abandon_launch()` |
| `reset` | Saves a failed writer's leftover edits as a patch and restores its checkout | `{task, assignment, checkout, candidate, patch, next}` | `reset_writer()` |
| `rebase-worktree` | Saves the change as a patch, moves the worktree onto a new base and selects it | `{task, worktree, previous, candidate, patch, next}` | `rebase_worktree()` |
| `go-caches --repo PATH` | Inspects linked Go caches. Select `--trim-go /absolute/path/to/go` for hourly idle retirement and native aging or `--clean-task TASK` for attended exclusive retirement | JSON rows with path, allocated KiB, decision and reason. Idle retirement reports reclaimed bytes. Native aging reports entry counts and the bulk retention reason | `skills/factory/runtime/go_cache.py` `census()` |
| `release-worktree` | Removes the provisioned worktree and keeps its branch. Originally bound checkouts at the confirmed delivered tip can release unattended | `{task, worktree, branch, head, already_released}`. Removal returns the tip and `already_released: false`. Verified completion receipt on a no-work retry returns `head: null` and `already_released: true`. Intent-only absence adds `phase: absent` and `intent_id`, returns the expected tip and `already_released: false`, and produces no completion receipt. Branch or dependent retirement requires a verified completion receipt | `release_worktree()` |
| `retire-closed-pr` | Hold the task for its exact closed, unmerged PR; use the attended owner-release path before deleting its exact local branch | `{task, pr, hold, checkout, branch, remote_branch}`. Branch status is `removed` or `already_absent`. Requires `--task`, `--pr`, `--gh` and `--release-scripts`; refuses mismatches or unproved removal. The remote branch and task evidence stay intact | `retire_closed_pr()` |
| `delivered` | Confirms the release skill merged the head the release judgment approved, and records its receipt | The receipt; `--acceptance` adds `acceptance` | `skills/factory/runtime/integration.py` `delivered()` |
| `export-writer` | Exports a settled writer as source history for one-hop transfer; prints source host and SHA-256 | `{source_host, sha256, out}` | `skills/factory/runtime/writer_transfer.py` `export_writer()` |
| `import-writer` | Imports a writer bundle on the destination host; requires `--rex` and `--server` | Task view | `skills/factory/runtime/writer_transfer.py` `import_writer()` |
| `ready_runner.py` | Launches, collects and tidies a plan's jobs on its line | `{schema_version, result, jobs, …}`; exit 1 unless `result` is `complete` | `skills/factory/runtime/ready_runner.py` `run()` |

- **Task view:** the task record (`task`, `line`, `admission`, `inputs`, `assignments`, `hold`, `provisioning` and its event logs), plus `allowances` and each assignment's `result_current`.
- **Status object:** `{role, state, session_id, window_id, block_id, exit}`, plus `reason` for a lost or abandoned attempt and `closed: true` once tidied.

## GitHub acceptance at triage

Before triage, set `SKILL_DIR` to the installed Factory skill directory and `snapshot` to a new path in the foreman's private directory. Run the capture command once with the foreman's ordinary authenticated gh environment. Pass every issue or PR URL in admission order, skipping local references.

```sh
(umask 077 && set -C && python3 -B "$SKILL_DIR/runtime/capture_acceptance.py" "$ref" > "$snapshot")
```

Add further URLs as positional arguments. The first URL supplies the default revision, `PR<N>@<full head>` or `owner/repo#N@<updatedAt>`. For an operator-selected label, pass `--requirements "$requirements"` exactly. To inspect possible owner decisions, include `--comments-for "$parent_url"` on that first call. Inspect the saved response to select work and any owner permalink. If the command fails or the required evidence is absent, stop and report what is missing. A failed capture can leave an empty file at the new path.

**Snapshot contract.** The Factory capture command owns and writes a regular UTF-8 JSON file of at most 1 MiB. It emits one object on success, with integer `schema_version` equal to 1, the exact string `requirements`, and GraphQL `data` containing `ref1`, `ref2`, … in supplied order. Each reference includes its URL, title, body, creation/update/edit timestamps and latest title rename. PRs include their head OID. The requested parent includes its latest 20 comments with permalink, database ID, author identity and association, update time and body. On failure the command exits nonzero with a diagnostic on stderr. Capture uses one GitHub read and runs directly from the skill directory.

For an uncaptured GitHub revision, the offline reader `inputs` requires all three envelope fields, checks the integer version, ordered references, exact revision and any selected owner evidence before saving acceptance. Missing, invalid or unknown versions stop selection. The file stays read-only. Saved acceptance entries retain their original plain text.

Before selecting inputs, the foreman intentionally fetches any missing Git objects for the admitted pin and selected candidate. After a successful retrieval and admission, pass the saved file to `inputs`. Include `--owner-decision PERMALINK` only for an explicitly selected comment present in the file. This example is for normal operations, not the disposable pilot.

```sh
python3 -B "$SKILL_DIR/runtime/factory.py" inputs --task "$task" --candidate "$candidate" \
  --requirements "$(jq -er '.requirements' "$snapshot")" --acceptance-snapshot "$snapshot"
```

An incomplete or mismatched snapshot refuses input selection. Report the missing evidence. Keep retries, subsequent candidate selections and worker launches offline. Local-only acceptance and previously saved revisions need no snapshot.

## Cross-host writer transfer

Transfer a settled writer's provenance from SOURCE_HOST (task `SRC`) to DEST_HOST (task `DST`). Both commands use bundle `schema_version` 1. The bundle file must be outside the state directory, written to a path only the operator can read.

**On the source host** (hold the ordinary schema 11, 13 or 14 task):

```sh
# Export; prints source_host and sha256 — record both values.
python3 -B "$SKILL_DIR/runtime/factory.py" \
  export-writer --task SRC --id WRITER_ID \
  --to-host DEST_HOST_ID --to-task DST \
  --out /tmp/transfer.bundle
# {"source_host": "src-host-id", "sha256": "aabbcc...", "out": "/tmp/transfer.bundle"}
```

Transfer the bundle to the destination host by any secure operator channel. Confirm the SHA-256 of the received file matches the printed value before proceeding.

On the destination host, fetch the exact candidate into a local ref. Fetch the requirements revision if it is a Git commit. For GitHub acceptance, transfer the original foreman snapshot for the destination’s `inputs --acceptance-snapshot FILE`. Carry forward the original explicitly selected owner-decision permalink, if any. If original evidence is missing, stop the transfer without refetching GitHub. Use a fresh admission with the original acceptance references and select the same requirements revision.

```sh
# 1. Admit the task (use the exact candidate C and requirements R from the source).
python3 -B "$SKILL_DIR/runtime/factory.py" \
  admit --task DST --line DST --goal 'Imported writer provenance' \
  --repo /dst/checkout --acceptance "$ACCEPTANCE_REF"

# 2. For GitHub acceptance, set snapshot to the transferred original file.
# Set owner_decision to the source's selected permalink, or leave it unset if none.
set --
if [ -n "${owner_decision:-}" ]; then
  set -- --owner-decision "$owner_decision"
fi
python3 -B "$SKILL_DIR/runtime/factory.py" \
  inputs --task DST --candidate C --requirements R --acceptance-snapshot "$snapshot" "$@"

# 3. Import; --from-host and --sha256 come from the export output, never from the bundle.
python3 -B "$SKILL_DIR/runtime/factory.py" \
  --rex "$(command -v rex)" --server 'unix:///dst/rex.sock' \
  import-writer --task DST --file /path/to/transfer.bundle \
  --from-host src-host-id --sha256 aabbcc...
```

**Verify the destination is fresh before import** — `show --task DST` must have no assignments and no `writer_origin`. After import, `show` returns a schema-12 task view. Reserving a local v9 Codex commit writer advances it to schema 15 with the same digest-bound archive before Rex creates its pane. Imported history alone cannot authorize a retry. Run `resume --task DST` to allow launches, then verify with a plain read-only plan (no `--from-writer`).

The SHA-256 digest authenticates the operator-pinned bytes; it is not a host signature and cannot protect against a dishonest source host. The destination proves Git objects, repository, requirements and all new approvals independently.
