# Software Factory

A small skill for choosing specialists, models, and thinking levels across parallel software assignments. Its on-demand Jev selector uses the task and current native subscription usage. Rex runs the agents and passes messages. Run `rex skill show` for its built-in guide. Your repository owns its development and release workflow.

To adopt the skill in a project, run `acr install github:jbaruch/software-factory`, then `acr realize`.

Realize the skill for the foreman's agent. Its selector calls Jev only through the host's Jev gateway, named in `JEV_ENDPOINT`, using the standard Jev client from [jbaruch/coding-policy](https://github.com/jbaruch/coding-policy)'s `jev` skill. Install that skill under `$HOME` or pin its `jev-client.py` with the launcher's `--jev-client` argument. Rex workers need their briefs, not a Factory installation. The selector discovers eligible Claude Code, Codex, Grok, and Antigravity worker routes on the Rex host.

Enable `sharedSkills: true` for Antigravity foremen. Grok reads the shared tree or one compatible native skill tree. Use [ACR's supported adapter combinations](https://github.com/jbaruch/agentic-context-registry/blob/main/docs/adapters.md). For sessions outside a project that installs Factory, use the host's user-level copy: link `~/.claude/skills/factory` and `~/.agents/skills/factory` to `~/.local/share/software-factory/current/skills/factory`. `python3 scripts/refresh_current.py` points `current` at the latest verified release. Never pin a versioned copy; the retired `~/.local/share/software-factory/foreman/vX/` paths now refuse to run.

| Skill | Purpose |
| --- | --- |
| [Factory](skills/factory/SKILL.md) | Select models and balance subscriptions across Claude Code, Codex, Grok, and Antigravity. |


## Working on Software Factory

Read `docs/design.md` before changing the Factory skill. Keep model selection and subscription balancing in the skill and agent operations in Rex.

Run `python3 -m unittest discover -s tests -v`, `python3 scripts/check_design.py` and `acr validate . --json` for relevant changes. After publishing a release, run `python3 scripts/refresh_current.py` on the Rex host so the user-level copy follows it. Tests must not contact providers or manipulate live Rex sessions. Package validation does not establish live quota or judgment quality.

Agents working here follow `jbaruch/coding-policy`, declared in `agents.yaml` for Claude Code, Codex and Cursor. `AGENTS.md`, `CLAUDE.md` and the agents' skill and hook directories are generated and gitignored. In a fresh checkout or worktree, run `acr install`, then `acr realize`.
