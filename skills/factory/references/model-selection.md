# Worker selection

Set `FACTORY_SKILL` to the loaded Factory skill directory. Use the same installed version for the specialist reference and the launcher. Submit ready assignments together from the foreman's Rex session on the worker host:

```sh
python3 -B "$FACTORY_SKILL/dispatch.py" < "$ready_json"
```

On Mini, the existing `~/.local/bin/factory-jev-dispatch` takes the same `dispatch.py` path and stdin. It supplies the host's TypeSafe credential and pins the Jev client. Do not source its private settings or put the credential in an assignment.

`dispatch.py` calls TypeSafe only through coding-policy's standard Jev client (`jev-client.py` in its `jev` skill). A trusted launcher pins its absolute path with `--jev-client PATH`. Without a pin, the script looks only under `$HOME` for an installed `acr__jbaruch__coding-policy__jev` skill, never in its working directory, which can be a worker checkout. The whole client path must be free of symbolic links. A missing, linked, unreadable or irregular client file, or a client older than coding-policy 0.10.87, returns `not_sure` for every assignment, with that reason.

```json
{
  "workers": [
    {
      "id": "verify-1483",
      "description": "Compare the local evidence and return any mismatch. No shell or edits are needed.",
      "access": "read",
      "cwd": "/absolute/path/to/isolated-checkout"
    }
  ]
}
```

Use a real task description, not the ID. State the authorized access. Omit `role` to select an ordinary [specialist](specialists.md) with the model and effort. Name a role to request it explicitly. Use `read` or `write` for file tools without shell. Use `read-shell` for a reviewer that must run tests or other checks. It runs without a sandbox, with the foreman's credentials. Only its brief forbids edits, commits, pushes and GitHub changes. Use `write-shell` when a writer needs shell, even for simple file operations. A `write-shell` writer runs without a sandbox or approval prompts, with the foreman's network, caches, `gh` and Git access. For a file-only writer, name the exact readable inputs and paths it may edit. Assign required checks and Git operations the worker cannot run to the foreman. An optional `brief` carries these details locally. No model, provider, ballot, quota, or command belongs in this input. Set `"public": true` when the output goes out publicly or under the owner's name, such as upstream issues, PR text, posts or replies. Factory then offers only the strong routes that `skills/factory/native_routes.py` defines (`STRONGEST`, `STRONG_EFFORTS`), and returns `not_sure` when none is available. Never relaunch public work on a route Factory did not offer.

The script reads native catalogs and the included subscription windows once per batch. It uses the current host and account. Put any optional `FACTORY_PROBE_CWD` in the host's existing launcher environment, only if it needs an already trusted checkout for native Grok or Claude quota views. These reads use temporary Rex panes, never send a model prompt, and close their own panes. Do not grant trust or switch accounts to clear a probe failure. If a pool is unavailable, the script explains why and still evaluates the others. Effort variants share their actual native quota pool. Each model's description comes from the [model ledger](model-ledger.md) when it has a row, and from the native catalog otherwise. Read the ledger before choosing a model by hand on `not_sure`.

The script sends the short description, approved access, any named role, eligible model options and quota evidence to TypeSafe. Keep the description free of secrets and private implementation details. It keeps the optional full brief, checkout and argv local. It prepends the selected role instructions to the local assignment. It checks access and quota before selection and rechecks quota before launch. Every answered Jev call, including the planning questions, is also kept for replaying question changes: what Jev received and answered goes to a private per-question file under `~/.local/state/software-factory/jev-cases/`, capped by `record_cases` in `dispatch.py`. A failure to record warns on stderr and does not stop the dispatch. See `skills/factory/dispatch.py` (`dispatch`, `main`) for the selection and failure contract.

The launcher supplies measured burn, estimated time to empty, and a forecast at reset when comparable readings exist. Forecasts inform ranking. Current short and weekly limits still decide eligibility. Use a live quota refusal from a worker over a conflicting cached reading. See `skills/factory/quota_samples.py` (`MIN_INTERVAL`, `MAX_INTERVAL`, `observe`) for sampling and `skills/factory/dispatch.py` (`usage_for_jev`) for forecasts.

Factory owns `~/.local/state/software-factory/quota-samples-v1.sqlite3`. Schema v1 holds one row per native pool and window with the reset instant, observation instant, remaining percentage and optional last measured burn. Only the launcher reads or replaces it, during refills. It keeps no task data or credentials. Missing, incompatible, or unreadable samples do not prevent a refill. Clear this local history when changing the host's native subscription account.

Read the JSON line for each worker. `pane_opened` gives the role, model, effort, pool, Rex references, an immediate process readback, and the worker's `log` and `exit_file` paths. They sit in the checkout's `.factory-input/`, which ignores itself in Git. Each attempt gets new files, so a retry never overwrites the evidence of a failed launch. The brief goes to the worker on stdin from a `.brief` file beside them, so no worker's command line carries brief text that another process's `pkill -f` pattern could match. Antigravity, with no verified stdin prompt, still takes it as an argument. When the worker ends for any reason, including a closed window, a watcher the launcher started outside the window stops every process the worker left behind, then writes the `exit_file`. That file holds 129 when the window was closed before the worker finished. That covers processes in the worker's process group, those carrying its `FACTORY_WORKER` environment marker, and their descendants. It sends SIGTERM, then SIGKILL after 5 seconds, and writes the `survivors` file as one JSON object: `{"cleanup": "ran" | "failed" | "unavailable", "processes": [{"pid", "age", "stopped_by", "command"}]}`, with an `error` string when cleanup failed. `stopped_by` is `TERM`, `KILL`, or `ALIVE` for a process that survived SIGKILL. An empty `processes` list after `ran` means the worker left nothing; `unavailable` means no watcher started, so nothing was stopped. If `<exit_file>.staged` remains with no `exit_file`, the watcher itself was killed, and that file holds the status. See `skills/factory/reap.py`. The worker's window closes when it exits. Count a running process, collect a terminal exit, and inspect an unverified process before counting or retrying it. Repair an `invalid_input` row and resubmit only that assignment. Inspect Rex before retrying a `launch_unverified` row. Denied tools, no expected artifact, or no actionable output is not acceptance even if the worker exited 0. Preserve any actual edits before handoff or retry.

For `not_sure`, read the concrete reason. When the request itself lacks a required input, fix that input and resubmit only that assignment. For a genuine judgment call, use the same task, access and eligible subscription evidence. Record the reason for the choice in the existing task. Do not guess missing quota, widen permissions, enable overage, or fall back to a paid API. Use a shell-free, named Rex window with the same selector title order if a foreman must launch directly. Preserve `--ephemeral` on one-shot Codex launches.

The Mini launcher reports an unavailable Jev route, SSH tunnel, or gateway once per batch. Affected assignments return `not_sure` with the same reason and no eligible-route evidence or launches.

The command exits 0 when all windows opened, 1 when a result needs foreman attention, and 2 for invalid input, missing credentials, or missing Rex context. It does not write a registry, change permissions, or schedule probes.
