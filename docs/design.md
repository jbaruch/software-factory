# Factory design

Factory has two responsibilities: pick a model and effort appropriate to the assignment, and balance work across the actual subscription pools with room to run it. The foreman supplies current native model and usage views from the host that will run the agent. Jev chooses an eligible route for each worker. Each subsequent decision sees the launches already assigned from that usage snapshot. An uncertain or unavailable selection returns to the foreman with the same evidence. No provider gets a permanent role or priority.

Rex owns agent sessions, launches, communication, and waiting. No Factory process needs to hold a line open or admit another set of independent assignments. Give each writer its own worktree under the repository's ordinary isolation policy. Use the repository's checks and review for delivery. Keep decisions and evidence in the existing issue, pull request, or agent session.

The package ships instructions and one on-demand selector. It passes the selected native command to Rex without a shell and records no state. The host provides the existing TypeSafe credential only to the selector process. The package installs no controller, hooks, shared runtime, quota scraper, or cleanup job. Existing pinned runtimes and records remain separate. See [existing Factory runs](../README.md#existing-factory-runs).
