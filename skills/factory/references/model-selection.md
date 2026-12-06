# Models and subscription usage

Build each refill's route list from the configured subscriptions that could serve its ready roles, not the previous batch's provider list. Reuse native model and quota readings that still apply on the same Rex host and account. Refresh stale or missing readings once per pool, not once per seat. Omit models without verified quota or the required tools and permissions. A quota-only pane is not a worker.

Open account-wide views from the project's existing trusted checkout, not a fresh worktree or a guessed directory. If a probe prompts for trust, retry once from a known trusted checkout or use an existing authenticated session. Do not grant trust to read quota. Submit the native usage command and read its panel. If the panel does not open, close your quota-only pane and use another verified route. Do not keep capturing an unresponsive panel. No model turn is needed.

| Agent | Model choices | Included usage |
| --- | --- | --- |
| Claude Code | `/model` and `/effort` | `/usage` |
| Codex | `/model` | `/status` |
| Grok | `grok models` | `/usage` inside interactive `grok` |
| Antigravity (agy) | `agy models` | `agy usage --json` or `/usage` in the agent |

## Dispatch ready workers

Resolve `FACTORY_SKILL` to the directory containing the Factory `SKILL.md` loaded for this session. From the foreman's Rex session on the worker host, run:

```sh
python3 -B "$FACTORY_SKILL/dispatch.py" < "$batch_json"
```

The script reads the batch on stdin. The batch names verified subscription pools, eligible native routes, and the new workers. The host secret store supplies `TYPESAFE_API_KEY` to the script only. Use the existing TypeSafe account. Never put its key in the batch, worker environment, or task records.

On a Mini with the scoped OneCLI route, use the host's `~/.local/bin/factory-jev-dispatch` wrapper with the same `dispatch.py` path and stdin. Do not source its private proxy settings yourself.

An abbreviated batch has this shape. Replace example paths, model, effort, and usage with observations from the worker host:

```json
{
  "subscriptions": {
    "included-pool": {
      "snapshot": "Dec 5 16:00 CST. 5h 24% used, up 4 points since 15:00. Weekly 31% used. One active worker.",
      "active_workers": 1,
      "windows": [
        {"name": "5h", "remaining_pct": 76, "burn_pph": 4, "reset_at": "2026-12-05T20:00:00-06:00"},
        {"name": "weekly", "remaining_pct": 69, "reset_at": "2026-12-11T16:00:00-06:00"}
      ]
    }
  },
  "routes": {
    "focused-reader": {
      "provider": "codex",
      "pool": "included-pool",
      "model": "observed-native-model",
      "thinking": "low",
      "fit": "Read-only checks with clear expected behavior",
      "argv": ["codex", "exec", "--ephemeral", "--sandbox", "read-only", "--model", "{model}", "-c", "model_reasoning_effort=\"{thinking}\"", "{brief}"]
    }
  },
  "workers": [{
    "id": "check-docs",
    "role": "CLI contract reviewer",
    "description": "Verify one documented CLI option against its native help.",
    "brief": "Verify the option at the pinned revision. Do not modify files.",
    "cwd": "/absolute/checkout",
    "routes": ["focused-reader"]
  }]
}
```

Use provider executable names `codex`, `claude`, `grok`, and `agy`, or absolute paths to those executables. Place `{brief}` where the native command expects its prompt. Set `{model}` and `{thinking}` in the native options. Use `native-default` only for a model without an effort option. Describe the model's fit using its native catalog and recent comparable work. Supply only routes known to have the tools and permissions that worker needs. Check newly available models, including Neon, through the native catalog. Reuse route inputs across seats with the same permissions.

Give the selector a useful sentence about the task and its demands. Include the required tools, what makes the problem routine or difficult, and consequences that justify deeper reasoning. The assignment ID is not a description. Name the specialist's actual job. Offer all verified compatible routes that can do that job, with a relevant `fit` description for each model and effort. A lone route is valid when no other verified route fits.

The script sends each worker's role, short description, eligible model options, and quota evidence to TypeSafe. Keep descriptions free of secrets and private implementation details. The optional full `brief`, checkout, and native command stay local. See `dispatch.py` for the selector question, reset handling, and policy bounds.

Provide structured `windows` when you have the values. Use the native remaining percentage, not percent used. Set `burn_pph` only from comparable readings of the same window. Include the displayed reset and UTC offset. Provide `active_workers` only when observed. If using only a snapshot, supply its earliest applicable `reset_at`, or `null` if not shown. See `dispatch.py` for reset handling and projections. A projection is not a quota reading.

Read the JSON line for each worker. `pane_opened` gives the chosen route, its `fit_probability`, any preference `probability`, the eligible routes considered, and Rex references. A sole eligible route has no preference score. Verify the process or collect an immediate exit. Repair an `invalid_input` row and resubmit only that assignment. Inspect Rex before retrying a `launch_unverified` row. The command exits 0 if all windows opened, 1 if any result needs the foreman, and 2 for invalid input or missing Rex context. It writes no additional state.

For `not_sure`, use the same role, task, usage, burn rate, and reset evidence. Choose the least costly adequate model and effort from `eligible_routes`. If the list is empty, name the missing capability or refresh the quota evidence for a new selection. Record why the route fits and has room. Use the selected native command and a window title in the selector's order, such as `codex/gpt-6.2-sol medium · QA · 1483-backup`:

```sh
rex window new -s "$REX_SESSION" -c "$checkout" --shell=none --focus=false \
  --keep-open --json "$title" -- "${argv[@]}"
```

Use `argv` as an array of native command arguments. Save the returned window and block IDs in the assignment. Never rerun a batch containing an already opened or unverified worker.

## Prepare eligible routes

Include low effort for bounded work and stronger reasoning options for ambiguous design, difficult debugging, or high-impact review. Prefer recent results on similar tasks to a permanent provider ranking. Keep the selected route in the existing assignment. If a worker hits a limit, reuse its result or patch and route only the work that's left.

Match native permissions to the role. For unattended writers, use a launch mode known to read the inputs, edit the checkout, and run its assigned checks without prompting. Use other eligible routes for readers. Restrict them to read-only tools or a native read-only sandbox if shell access is needed. Planning mode is not a read-only sandbox. For Claude file review, supply readable inputs and restrict the session to `--tools Read,Glob,Grep`. Keep normal provider permissions.

For headless Claude edits to existing files, `--tools` exposes tools but does not approve edits. From the isolated writer checkout, keep `dontAsk` and put the prompt before the tool flags:

```sh
claude -p "$brief" --model "$model" --permission-mode dontAsk \
  --tools Read,Glob,Grep,Edit \
  --allowedTools 'Edit(/path/to/approved-file)'
```

Supply one quoted `Edit(/path)` rule per approved file. A single leading slash anchors to the writer checkout. Existing deny rules, ask rules, and blocking hooks still apply. Check for an actual diff before treating the route as write-ready. This recipe does not cover creating files, running tests, or committing.

Use the quota group identity reported by Antigravity. Effort variants within the Gemini group are not separate pools. Include Antigravity's Claude/GPT group only if the current account shows it. Do not use standalone Claude usage as its reading. Include the applicable usage windows, time of the readings, burn rate where observed, reset times, and already-running work. Do not infer a rate from a single reading. If a view fails, leave its routes out until capacity is verified. Continue work through other eligible pools. Use only authorized worker subscriptions. Do not enable overage, change accounts, or fall back to pay-per-use.
