# Software Factory

A small skill for choosing models and balancing native subscriptions across parallel software assignments. Its on-demand Jev selector chooses each worker's route from current native usage and the assignment. Rex runs the agents and passes messages. Run `rex skill show` for its built-in guide. Your repository owns its development and release workflow.

To adopt the skill in a project, run `acr install github:jbaruch/software-factory`, then `acr realize`.

Realize the skill for the foreman's agent. Rex workers need their briefs, not a Factory installation. An Antigravity foreman reads the shared skill copy. Enable it with `sharedSkills: true` in `agents.yaml` and use [ACR's supported adapter combinations](https://github.com/jbaruch/agentic-context-registry/blob/main/docs/adapters.md).

| Skill | Purpose |
| --- | --- |
| [Factory](skills/factory/SKILL.md) | Select models and balance subscriptions across Claude Code, Codex, Grok, and Antigravity. |

## Existing Factory runs

This package no longer ships a runtime or hooks. It does not upgrade or remove a shared runtime, change scheduled jobs, or migrate task records. Finish already-started legacy work through its existing runtime and keep its records. If a project still needs the old commands for new work, pin its Factory dependency to the [legacy runtime release](https://github.com/jbaruch/software-factory/releases/tag/v0.39.54) with `acr install github:jbaruch/software-factory@v0.39.54 --pin`. On a host with an active shared runtime, use that installed entrypoint for existing work rather than activating another version.
