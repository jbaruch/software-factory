# Models and subscription usage

Reuse fresh native model and usage readings from the same account on the Rex host. Check a known compatible route first. Probe another only if it can improve fit or cover ready work the first cannot. Start verified work while other views load.

Open account-wide views from the project's existing trusted checkout, not a fresh worktree or a guessed directory. If a probe prompts for trust, retry once from a known trusted checkout or use an existing authenticated session. Do not grant trust to read quota. Submit the native usage command and read its panel. If the panel does not open, close your quota-only pane and use another verified route. Do not keep capturing an unresponsive panel. No model turn is needed.

| Agent | Model choices | Included usage |
| --- | --- | --- |
| Claude Code | `/model` and `/effort` | `/usage` |
| Codex | `/model` | `/status` |
| Grok | `grok models` | `/usage` inside interactive `grok` |
| Antigravity (agy) | `agy models` | `agy usage` or `/usage` in the agent |

Pick the least costly model and effort that can reliably do the job with the needed tools. Use stronger reasoning for ambiguous design, difficult debugging, or high-impact review. Prefer recent results on similar work to a permanent provider ranking. Use Neon or other new choices when the native catalog offers them and they fit the work. Pass the chosen model with the native `--model` option in the Rex launch. Set effort for that session using the provider's own options, without changing global defaults.

Start low for bounded checks and edits with a clear acceptance test. Use more reasoning for work that needs it, not for a role title or a PR label. Keep the choice and its reason on the existing assignment. If a worker hits a limit, reuse its result or patch and route only the work that's left.

Match native permissions to the role. For unattended writers, use a launch mode known to read the inputs, edit the checkout, and run its assigned checks without prompting. Use other eligible routes for readers. Restrict them to read-only tools or a native read-only sandbox if shell access is needed. Planning mode is not a read-only sandbox. For Claude file review, supply readable inputs and restrict the session to `--tools Read,Glob,Grep`. Keep normal provider permissions.

For headless Claude edits to existing files, `--tools` exposes tools but does not approve edits. From the isolated writer checkout, keep `dontAsk` and put the prompt before the tool flags:

```sh
claude -p "$brief" --model "$model" --permission-mode dontAsk \
  --tools Read,Glob,Grep,Edit \
  --allowedTools 'Edit(/path/to/approved-file)'
```

Supply one quoted `Edit(/path)` rule per approved file. A single leading slash anchors to the writer checkout. Existing deny rules, ask rules, and blocking hooks still apply. Check for an actual diff before treating the route as write-ready. This recipe does not cover creating files, running tests, or committing.

For equally suitable choices, spread work across independent subscriptions. Favor more headroom in the tightest applicable window, taking reset times and already-running work into account. Count shared pools once, including overlapping model groups reported by Antigravity. Keep room for verification and urgent work. If a view fails, do not guess the affected subscription's headroom or wait on it to launch work through other eligible subscriptions. Use only authorized subscription access. Do not enable overage, change accounts, or fall back to pay-per-use.
