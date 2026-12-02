# Models and subscription usage

Reuse fresh native model and usage readings from the same account on the Rex host. Check routes that can improve fit or provide needed capacity. Stop probing once suitable routes cover the ready work. Start verified work while other views load.

Open account-wide views from an already-trusted directory. If a fresh checkout prompts for trust, retry the view once from an existing trusted directory. Do not grant trust to read quota. These views do not require a model turn.

| Agent | Model choices | Included usage |
| --- | --- | --- |
| Claude Code | `/model` and `/effort` | `/usage` |
| Codex | `/model` | `/status` |
| Grok | `grok models` | `/usage show` in `grok dashboard` |
| Antigravity (agy) | `agy models` | `agy usage` or `/usage` in the agent |

Pick the least costly model and effort that can reliably do the job with the needed tools. Use stronger reasoning for ambiguous design, difficult debugging, or high-impact review. Prefer recent results on similar work to a permanent provider ranking. Use Neon or other new choices when the native catalog offers them and they fit the work. Pass the chosen model with the native `--model` option in the Rex launch. Set effort for that session using the provider's own options, without changing global defaults.

Match native permissions to the role. For unattended writers, use a launch mode known to read the inputs, edit the checkout, and run focused checks without prompting. Use other eligible routes for readers. Keep normal provider permissions.

For equally suitable choices, spread work across independent subscriptions. Favor more headroom in the tightest applicable window, taking reset times and already-running work into account. Count shared pools once, including overlapping model groups reported by Antigravity. Keep room for verification and urgent work. If a view fails, do not guess the affected subscription's headroom or wait on it to launch work through other eligible subscriptions. Use only authorized subscription access. Do not enable overage, change accounts, or fall back to pay-per-use.
