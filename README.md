# Software Factory

A small skill for choosing specialists, models, and thinking levels across parallel software assignments. Its on-demand Jev selector uses the task and current native subscription usage. Rex runs the agents and passes messages. Run `rex skill show` for its built-in guide. Your repository owns its development and release workflow.

To adopt the skill in a project, run `acr install github:jbaruch/software-factory`, then `acr realize`.

Realize the skill for the foreman's agent. Its selector calls TypeSafe through the standard Jev client from [jbaruch/coding-policy](https://github.com/jbaruch/coding-policy)'s `jev` skill. Install that skill under `$HOME` or pin its `jev-client.py` with the launcher's `--jev-client` argument. Rex workers need their briefs, not a Factory installation. The selector discovers eligible Claude Code, Codex, Grok, and Antigravity worker routes on the Rex host.

Enable `sharedSkills: true` for Antigravity foremen. Grok reads the shared tree or one compatible native skill tree. Use [ACR's supported adapter combinations](https://github.com/jbaruch/agentic-context-registry/blob/main/docs/adapters.md). For a standalone install, download a verified release and use the skill under `skills/factory` in that package. Read its references and invoke its selector from that same installed copy.

| Skill | Purpose |
| --- | --- |
| [Factory](skills/factory/SKILL.md) | Select models and balance subscriptions across Claude Code, Codex, Grok, and Antigravity. |

## Existing Factory runs

Use the current skill for all new assignments. Remove legacy skill entries from new-session discovery after the current skill is available.

This package ships no runtime or hooks. Keep the original runtime and state for existing legacy assignments and owner-bound cleanup. Use the installed owner entrypoint to collect old work or release an owned checkout. Preserve unique edits and original receipts. Confirm removal before cleaning its branch. Leave pinned maintenance jobs on their existing runtime until their owner verifies a replacement. Do not install or activate legacy Factory for new work.

## Working on Software Factory

Read `docs/design.md` before changing the Factory skill. Keep model selection and subscription balancing in the skill and agent operations in Rex.

Run `python3 -m unittest discover -s tests -v`, `python3 scripts/check_design.py` and `acr validate . --json` for relevant changes. Tests must not contact providers or manipulate live Rex sessions. Package validation does not establish live quota or judgment quality.

Agents working here follow `jbaruch/coding-policy`, declared in `agents.yaml` for Claude Code, Codex and Cursor. `AGENTS.md`, `CLAUDE.md` and the agents' skill and hook directories are generated and gitignored. In a fresh checkout or worktree, run `acr install`, then `acr realize`.
