# Factory design

Factory has two responsibilities: pick a model and effort appropriate to the assignment, and balance work across the actual subscription pools with room to run it. The foreman uses current native model and usage views from the host that will run the agent. No provider gets a permanent role or priority.

Rex owns agent sessions, launches, communication, and waiting. No Factory process needs to hold a line open or admit another set of independent assignments. Give each writer its own worktree under the repository's ordinary isolation policy. Use the repository's checks and review for delivery. Keep decisions and evidence in the existing issue, pull request, or agent session.

The package is instructions only. It installs no controller, hooks, CLI, shared state, credential access, or cleanup job. Existing pinned runtimes and records remain separate. See [existing Factory runs](../README.md#existing-factory-runs).
