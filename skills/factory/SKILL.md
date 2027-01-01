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
- From the project root, `python3 -B "$FACTORY_SKILL/seats.py" report` prints `{"seats", "busy", "idle"}` for the foreman's Rex session. It exits 1 with a repair when Rex or the setting cannot be read. The project's `.factory.json` sets `seats`; without it the script's default applies. See the script's docstring.
- Title a window you launch outside the selector as the selector titles its workers, `<provider>/<model> <effort> · <role> · <id>`, so it fills a seat.
- Factory's stop hook holds a foreman's turn once while seats are idle. Fill them, or name one concrete blocker per idle seat.
- Before scoping a PR, check its linked open issues with `gh`. Split work whose rollout or verification differs.

- Keep investigation and independent patches parallel.
- Use `rex skill show` for unfamiliar commands.
- Prepare the specialist assignments the work needs, including required independent verification. Read the specialist reference in this Factory installation.

  ```text
  skills/factory/references/specialists.md
  ```

- Isolate writers under the repository's rules.
- When the foreman's working directory is the main checkout, it owns that checkout under coding-policy's contract.
- Never give a worker the main checkout as its cwd.
- Create every worker worktree under `~/.worktrees`, never in a plan, scratch, or temporary directory.
- Give a reader that needs no repository the directory `python3 -B "$FACTORY_SKILL/closeout.py" reader-dir <task>` prints. Never create directories in the `~/.worktrees` root yourself.
- Never symlink `node_modules` or another shared directory into a worktree.
- Keep the foreman's own working notes for a task in the task worktree's `.factory-input/`, prepared by `python3 -B "$FACTORY_SKILL/closeout.py" notes <worktree>`. It appends `/.factory-input/` once to the repository's shared `info/exclude`, so the notes never reach a commit, then prints `{"path": ...}` and exits 0, or prints `{"kept": <why>}` and exits 1 when it cannot prepare the folder; see the command's docstring. Closeout retires the notes with the task. Never keep them under `~/.local/state/software-factory`.
- Never lock a task worktree.
- Write worker input files under `.factory-input/` in the worker's checkout.
- Tell each worker to stop every process it starts before reporting.
- Assign required checks and Git steps the writer cannot run to the foreman before launch.
- Give each worker the exact brief, readable inputs, and tools the assignment needs.
- Give each planner and writer the owner's problem in the owner's words, never only your chosen mechanism, and list every paid or metered call and stored record the design adds or relies on, with its purpose. Give design reviewers the outcome to judge: the affected feature's end-to-end data flow, or a rendered, realistic sample of what the owner sees. The selector refuses an assignment without them; see [model selection](references/model-selection.md).
- Ask for a short result with the artifact, checks, and blockers.
- Give the next specialist the exact finding or candidate revision when their work is ready.
- Assign an independent reviewer for each writer candidate as soon as its commit exists.

Proceed immediately to Step 2.

## Step 2 — Run agents

Use the [worker selector](references/model-selection.md) for every new worker, including replacements and retries. Submit ready seats together when possible. Never copy a native launch as the default.

The selector opens named Rex windows for decided routes. On `not_sure`, choose deliberately from the same role, task, and eligible subscription evidence. Record the choice and one-line reason in the existing assignment. Use the same window naming for a foreman launch. Never bypass the selector on the first attempt.

Mark public work `"public": true`: anything published or attributed to the owner, such as upstream issues, PR text, posts or replies. On its `not_sure`, wait until Factory offers a route; never launch it on another.

Pass `--ephemeral` on every one-shot `codex exec` launch through Rex, including reviews and retries. Never retry without it. Leave interactive Codex sessions unchanged.

Use the repository's host-capacity command for the heavy local builds and full test runs it covers on that host. Let that command own the wait, build parallelism, and cache. Continue independent analysis, edits, and reviews while a check waits. Do not bypass the command or turn a host slot into a worker limit.

On Mini, run disposable builds and checks through `/usr/local/libexec/mini-job run -- <command>` when they fit leased execution. Pass the actual command and arguments. The helper passes through stdout and stderr and returns the command status or the shell-style signal status. Usage errors exit 2. Setup or launch errors report a diagnostic and exit nonzero. It supplies private `TMPDIR`, `MINI_SCRATCH`, and npm cache directories, which the half-hourly sweep removes after the run. Go builds keep the inherited `GOCACHE`, by default the shared Go build cache. See `execute` and `main` in the installed helper.

For work that needs a warm cache, use a repo-owned cache and record its owner and cleanup method in the task. Do not leave unowned cache directories in `/private/tmp`.

Before launching workers, the selector runs the installers for the rules each checkout declares in `agents.yaml` (ACR) or `tessl.json` (Tessl), once per checkout per batch: a new worktree has none of them. The brief names them. It refuses a worker whose rules cannot be installed with `invalid_input` and the reason; install them in that checkout and resubmit. See `skills/factory/rules.py`. Claude file-only workers load the checkout's project settings and `CLAUDE.md` with every hook disabled.

Use native runs that exit after reporting. The selector saves each worker's output to its `log` and its exit status to its `exit_file`, and the worker's window closes when it exits. Keep one background `rex wait` per worker while taking ready work. Reuse its handle.

- Find owned worker panes from their saved Rex references, not their labels.
- Treat a worker as settled only once its `exit_file` exists, even after `rex wait` returns. Read its exit status there.
- Collect immediate exits.
- Read the worker's result once from its `log`.
- Treat a `write-shell` writer that exits without a new commit or a reported blocker in its `log` as a failed launch. Dispatch it again.
- Save the artifact, checks, and any blocker in the existing task or PR outside Codex history.
- When the worker's `survivors` JSON does not say `cleanup: ran`, report it. Before removing the worktree, find processes still running from the worker's checkout and stop those by PID.
- When it lists a process `ALIVE`, confirm that PID still runs the listed command, then stop it.
- Never use `pkill`, `killall`, or a kill by name or pattern. Stop a process only by its PID.
- After reading `survivors` and stopping every leftover, run `python3 -B "$FACTORY_SKILL/closeout.py" worker <exit_file> --session <session> --window <window_id>` with the worker's saved Rex references. It archives and removes that attempt's files. The worker's scratch directory, its `TMPDIR`, is already gone: Factory deletes it without a backup as the worker exits.
- Remove a reader's worktree with `git worktree remove` once its result is saved and its worker closeout ran.
- Notify the next owner only for a real handoff.
- Treat an exit, including `0`, as a result to collect, not acceptance.
- Verify the expected result with repository checks.
- When a writer's PR is ready for review, submit `{"review": {"repo": "<owner/name>", "pr": <number>}}` to the selector the same way as workers. Launch one reviewer for each role in `required` on the returned `head`; you may add reviewers, never drop one. Ask again after a push that changes the diff. When the answer has `split`, the PR is too large to review as one change: launch no reviewer, send it back to its writer to split into PRs that each ship one change, and review those.
- After a redesign lands on a PR, add `"design": {"started": "<UTC time the design was ordered, YYYY-MM-DDTHH:MM:SSZ>", "redesigns": <n>}` to its review requests. `n` counts the redesigns architecture or a judge ordered since the operator last chose the design; send 0 for a design the operator chose. The new design then starts its own count.
- The review answer's `blocked_rounds` counts the Factory review rounds a review already blocked, in the current design when the request names one: heads the selector answered a review request for, not fix-up commits pushed between rounds, plus any block from before the selector began its round record. `next` says what to do if the review of `head` blocks too:
  - `fix`: the writer fixes it.
  - `verify`: before another fix, launch `verifier` on `head`. Its brief holds only the original requirement and the PR's stated problem, never a review. If it disagrees with the blocking review, that is a disagreement.
  - `redesign`: no further fix. Launch `architecture` with the original goal and the blocking findings to diagnose why the PR is not converging, overengineering first, and return a simpler plan or a supported reason the goal cannot be met. A writer implements the plan.
  - `judge`: a redesign was blocked too. Launch `judge` with the original goal, every redesign and the blocking findings. It orders another redesign, justifying why it will converge, or brings in the operator. Dispatch tells it whether its subscription has spare quota; when quota is short it must bring in the operator, so the loop stops as the budget runs out.
  - `operator`: the selector says the judge's redesigns are used up (`JUDGED_REDESIGNS` in `skills/factory/reviewers.py`). Bring the PR to the operator with the original goal, every redesign and the blocking findings; launch no further redesign.
- Send every disagreement to `judge` with the requirement and both positions: a writer disputing a finding, a verifier against a review, or an architect who finds the goal cannot be met. The judge does not investigate: it rules on the brief's evidence or rules not enough data with the questions to answer. Then launch `investigator` with those questions, and a new `judge` with the evidence it returns. Allow two investigator rounds per disagreement; the third judge's brief says no investigation remains, so it rules or brings the operator the open question, both positions and all the evidence. A ruling that a finding is unsupported goes on the PR with its evidence for the reviewer's next review; it never overrides a review gate. Only a judge brings a decision to the operator.
- When you ask the operator to decide, give the options, the deadline, an estimate of their time, and which work proceeds without the answer.
- After compaction or a foreman handover, check each open decision against its source and the current commit before acting on it.
- Count a writer result done only after every required reviewer, launched through the selector, reports on its exact commit.
- A diff-only PR bot is not independent review.

- A `write-shell` writer runs without a sandbox or approval prompts, like the foreman. Have it run the required checks, host-capacity command, `gh` and Git steps itself.
- On the first denial of a required check or Git step, have the writer hand off its patch, denied command, and unfinished steps.
- Have the foreman complete only the unfinished steps on the same candidate with the repository’s required checks and Git hooks.

If hook setup blocks a finished writer's commit, preserve the diff, fix the setup, and retry only `git commit` with hooks enabled.

When ready work can fill an open seat, return immediately to Step 1. When a PR has every required review on its head, proceed immediately to Step 3 for it. When the task has no ready or running work and no PR left to deliver, proceed immediately to Step 4.

## Step 3 — Deliver the PR

Invoke the repository's release skill for the PR from its first step:

```text
Skill(skill: "release", args: "existing-pr <PR URL>")
```

Never merge outside it. If the repository's rules install no `release` skill, follow the repository's documented release procedure instead. Return immediately to Step 1.

## Step 4 — Close out

The foreman owns closeout of the task's worktree, branch, and temporary files until a named owner takes over. On failure or abandonment, save unique edits and required evidence before any cleanup. On merge or approved abandonment, run `python3 -B "$FACTORY_SKILL/closeout.py" task <dir>` on each of the task's worktrees and reader directories, then retire the task's own worktree and its branch under the repository's rules. Remove task-owned disposable files or leave leased files to the existing sweep. Record the owner and reason for anything retained. Finish here.
