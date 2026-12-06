# Worker selection

Submit ready assignments together from the foreman's Rex session on the worker host:

```sh
python3 -B "$FACTORY_SKILL/dispatch.py" < "$ready_json"
```

On Mini, the existing `~/.local/bin/factory-jev-dispatch` takes the same `dispatch.py` path and stdin. It supplies the host's TypeSafe credential. Do not source its private settings or put the credential in an assignment.

```json
{
  "workers": [
    {
      "id": "verify-1483",
      "role": "Backup readback verifier",
      "description": "Compare the local evidence and return any mismatch. No shell or edits are needed.",
      "access": "read",
      "cwd": "/absolute/path/to/isolated-checkout"
    }
  ]
}
```

Use a real task description, not the ID. Name the specialist and its authorized access. Use `read` or `write` for file tools without shell. Use `read-shell` or `write-shell` when the worker may use shell in its sandbox, even for simple file operations. For a file-only writer, name the exact readable inputs and paths it may edit. Assign required checks and Git operations the worker cannot run to the foreman. An optional `brief` carries these details locally. No model, provider, ballot, quota, or command belongs in this input.

The script reads native catalogs and the included subscription windows once per batch. It uses the current host and account. Put any optional `FACTORY_PROBE_CWD` in the host's existing launcher environment, only if it needs an already trusted checkout for native Grok or Claude quota views. These reads use temporary Rex panes, never send a model prompt, and close their own panes. Do not grant trust or switch accounts to clear a probe failure. If a pool is unavailable, the script explains why and still evaluates the others. Effort variants share their actual native quota pool.

The script sends each role, short description, approved access, eligible model options and quota evidence to TypeSafe. Keep the description free of secrets and private implementation details. It keeps the optional full brief, checkout and argv local. It checks access and quota before selection and rechecks quota before launch. See [dispatch.py](../dispatch.py) for the selection and failure contract.

The launcher compares live readings from the same pool and reset window, at least five minutes and at most two hours apart. A decrease supplies measured burn in percentage points per hour, time to empty, and a signed projection at reset. A rising balance, a changed reset, or a stale sample establishes a new baseline. Unchanged rounded readings do not prove zero burn. A forecast informs ranking rather than refusing a route. Current short and weekly limits still apply. Use a live quota refusal from a worker over a conflicting cached reading.

Factory owns `~/.local/state/software-factory/quota-samples-v1.sqlite3`. Schema v1 holds one row per native pool and window with the reset instant, observation instant, remaining percentage and optional last measured burn. Only the launcher reads or replaces it, during refills. It keeps no task data or credentials. Missing, incompatible, or unreadable samples do not prevent a refill. Clear this local history when changing the host's native subscription account.

Read the JSON line for each worker. `pane_opened` gives the model, effort, pool, Rex references, and an immediate process readback. Count a running process, collect a terminal exit, and inspect an unverified process before counting or retrying it. Repair an `invalid_input` row and resubmit only that assignment. Inspect Rex before retrying a `launch_unverified` row. Denied tools, no expected artifact, or no actionable output is not acceptance even if the worker exited 0. Preserve any actual edits before handoff or retry.

For `not_sure`, read the concrete reason. When the request itself lacks a required input, fix that input and resubmit only that assignment. For a genuine judgment call, use the same task, access and eligible subscription evidence. Record the reason for the choice in the existing task. Do not guess missing quota, widen permissions, enable overage, or fall back to a paid API. Use a shell-free, named Rex window with the same selector title order if a foreman must launch directly. Preserve `--ephemeral` on one-shot Codex launches.

The command exits 0 when all windows opened, 1 when a result needs foreman attention, and 2 for invalid input or missing Rex context. It does not write a registry, change permissions, or schedule probes.
