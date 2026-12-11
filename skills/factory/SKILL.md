---
name: factory
description: Plan the scope of related pull requests, select models, and balance native subscriptions for parallel software work in Rex.
---

# Software Factory

Process steps in order. Do not skip ahead.

## Step 1 — Prepare ready work

- At admission, when work becomes ready, and after collecting a terminal result, prepare independent ready assignments for the open seats before waiting.
- Count live assignments, not panes.
- Name the concrete reason for any idle seats.
- Run the PR planner once when planning each new PR. Read its contract in this Factory installation.

  ```text
  skills/factory/references/pr-planning.md
  ```

- Keep investigation and independent patches parallel.
- Use `rex skill show` for unfamiliar commands.
- Prepare the specialist assignments the work needs, including required independent verification. Read the specialist reference in this Factory installation.

  ```text
  skills/factory/references/specialists.md
  ```

- Isolate writers under the repository's rules.
- Create every worker worktree under `~/.worktrees`, never in a plan, scratch, or temporary directory.
- Never lock a task worktree.
- Write worker input files under `.factory-input/` in the worker's checkout.
- Add `/.factory-input/` once to `info/exclude` under `git rev-parse --git-common-dir`.
- Tell each worker to stop every process it starts before reporting.
- Assign required checks and Git steps the writer cannot run to the foreman before launch.
- Give each worker the exact brief, readable inputs, and tools the assignment needs.
- Ask for a short result with the artifact, checks, and blockers.
- Give the next specialist the exact finding or candidate revision when their work is ready.
- Assign an independent reviewer for each writer candidate as soon as its commit exists.

Proceed immediately to Step 2.

## Step 2 — Run agents

Use the [worker selector](references/model-selection.md) for every new worker, including replacements and retries. Submit ready seats together when possible. Never copy a native launch as the default.

The selector opens named Rex windows for decided routes. On `not_sure`, choose deliberately from the same role, task, and eligible subscription evidence. Record the choice and one-line reason in the existing assignment. Use the same window naming for a foreman launch. Never bypass the selector on the first attempt.

Pass `--ephemeral` on every one-shot `codex exec` launch through Rex, including reviews and retries. Never retry without it. Leave interactive Codex sessions unchanged.

Use the repository's host-capacity command for the heavy local builds and full test runs it covers on that host. Let that command own the wait, build parallelism, and cache. Continue independent analysis, edits, and reviews while a check waits. Do not bypass the command or turn a host slot into a worker limit.

On Mini, run disposable builds and checks through `/usr/local/libexec/mini-job run -- <command>` when they fit leased execution. Pass the actual command and arguments. The helper passes through stdout and stderr and returns the command status or the shell-style signal status. Usage errors exit 2. Setup or launch errors report a diagnostic and exit nonzero. It supplies private `TMPDIR`, `MINI_SCRATCH`, `GOCACHE`, and npm cache directories for the existing hourly sweep. See `execute` and `main` in the installed helper.

For work that needs a warm cache, use a repo-owned cache and record its owner and cleanup method in the task. Do not leave unowned cache directories in `/private/tmp`.

Use native runs that exit after reporting. If the pane holds the only copy of the result, launch with Rex `--keep-open` and keep its pane or unique session reference in the existing task. Keep one background `rex wait` per worker while taking ready work. Reuse its handle.

- Find owned worker panes from their saved Rex references, not their labels.
- If the exit is unclear, use `rex block call process -s "$session" -b "$block"` to confirm a recorded exit with no live child or foreground process.
- Collect immediate exits.
- Read the terminal result once.
- Save the artifact, checks, and any blocker in the existing task or PR outside Codex history.
- Stop any process still running from the worker's checkout or temporary directory.
- Remove a reader's worktree with `git worktree remove` once its result is saved.
- Capture only for missing evidence or failure.
- Close each settled worker window once its result is saved.
- Notify the next owner only for a real handoff.
- Treat an exit, including `0`, as a result to collect, not acceptance.
- Verify the expected result with repository checks.
- Count a writer result done only after an independent reviewer launched through the selector reports on its exact commit.
- A diff-only PR bot is not independent review.
- Record the reviewer's assignment ID next to the writer's.

- A `write-shell` writer runs without a sandbox or approval prompts, like the foreman. Have it run the required checks, host-capacity command, `gh` and Git steps itself.
- On the first denial of a required check or Git step, have the writer hand off its patch, denied command, and unfinished steps.
- Have the foreman complete only the unfinished steps on the same candidate with the repository’s required checks and Git hooks.

If hook setup blocks a finished writer's commit, preserve the diff, fix the setup, and retry only `git commit` with hooks enabled.

When ready work can fill an open seat, return immediately to Step 1. When the task has no ready or running work, proceed immediately to Step 3.

## Step 3 — Close out

Before any merge, name the independent review result on the exact commit being merged. The foreman owns closeout of the task's worktree, branch, and temporary files until a named owner takes over. On failure or abandonment, save unique edits and required evidence before any cleanup. On merge or approved abandonment, retire the task's own worktree and then its branch under the repository's rules. Remove task-owned disposable files or leave leased files to the existing sweep. Record the owner and reason for anything retained. Finish here.
