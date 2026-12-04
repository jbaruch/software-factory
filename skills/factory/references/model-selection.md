# Models and subscription usage

Reuse fresh native model and usage readings from the same account on the Rex host. Check a known compatible route first. Check other compatible subscriptions when they can improve fit or spread ready work. Reuse the readings across the batch.

Open account-wide views from the project's existing trusted checkout, not a fresh worktree or a guessed directory. If a probe prompts for trust, retry once from a known trusted checkout or use an existing authenticated session. Do not grant trust to read quota. Submit the native usage command and read its panel. If the panel does not open, close your quota-only pane and use another verified route. Do not keep capturing an unresponsive panel. No model turn is needed.

| Agent | Model choices | Included usage |
| --- | --- | --- |
| Claude Code | `/model` and `/effort` | `/usage` |
| Codex | `/model` | `/status` |
| Grok | `grok models` | `/usage` inside interactive `grok` |
| Antigravity (agy) | `agy models` | `agy usage` or `/usage` in the agent |

## Dispatch ready workers

Resolve `FACTORY_SKILL` to the directory containing the Factory `SKILL.md` loaded for this session. From the foreman's Rex session on the worker host, run:

```sh
python3 -B "$FACTORY_SKILL/dispatch.py" < "$batch_json"
```

The script reads the batch on stdin. The batch names verified subscription pools, eligible native routes, and the new workers. The host secret store supplies `TYPESAFE_API_KEY` to the script only. Use the existing TypeSafe account. Never put its key in the batch, worker environment, or task records.

An abbreviated batch has this shape. Replace example paths, model, effort, and usage with observations from the worker host:

```json
{
  "subscriptions": {
    "included-pool": "At 16:00, 5h window 24% used, up 4 points since 15:00, resets at 20:00. Weekly 31% used, resets Friday. One active worker."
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
    "role": "QA reader",
    "description": "Verify one documented CLI option against its native help.",
    "brief": "Verify the option at the pinned revision. Do not modify files.",
    "cwd": "/absolute/checkout",
    "routes": ["focused-reader"]
  }]
}
```

Use provider executable names `codex`, `claude`, `grok`, and `agy`, or absolute paths to those executables. Place `{brief}` where the native command expects its prompt. Set `{model}` and `{thinking}` in the native options. Use `native-default` only for a model without an effort option. Describe the model's fit using its native catalog and recent comparable work. Supply only routes known to have the tools and permissions that worker needs. Check newly available models, including Neon, through the native catalog. Reuse route inputs across seats with the same permissions.

The script sends each worker's role, short description, eligible model options, and quota evidence to TypeSafe. Keep descriptions free of secrets and private implementation details. The optional full `brief`, checkout, and native command stay local. See `dispatch.py` for the selector question and policy bounds.

Read the JSON line for each worker. `pane_opened` gives the chosen route and Rex references, not evidence of a live worker. Verify the process or collect an immediate exit. For `not_sure`, use the same role, task, usage, burn rate, and reset evidence to pick the least costly eligible model and effort that can do the work. Record why it fits and why the subscription has room before launching it. If none fits, name the specific missing capability or quota. For `launch_unverified`, inspect Rex before retrying. Never rerun a batch containing an already opened or unverified worker. The command exits 0 if all panes opened, 1 if any result needs the foreman, and 2 for invalid input or missing Rex context. It writes no additional state.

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

Give overlapping model groups one subscription pool identity, including shared groups reported by Antigravity. Include the applicable usage windows, time of the readings, burn rate where observed, reset times, and already-running work. Do not infer a rate from a single reading. If a view fails, leave its routes out until capacity is verified. Continue work through other eligible pools. Use only authorized worker subscriptions. Do not enable overage, change accounts, or fall back to pay-per-use.
