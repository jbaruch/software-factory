---
name: factory
description: Select models and balance native subscriptions when assigning parallel software work in Rex.
---

# Software Factory

Process steps in order. Do not skip ahead.

## Step 1 — Select models

Match assignments to models with the needed tools, effort, and subscription headroom. Read [native model and usage views](references/model-selection.md). Proceed immediately to Step 2.

## Step 2 — Run agents

Launch independent ready work in parallel through Rex. Use `rex skill show` for unfamiliar commands. Launch newly ready work while other agents run. Wait only on a real dependency, isolation conflict, or lack of a suitable route with headroom. Choose the specialists the work needs, including independent verification where required. Isolate writers under the repository's rules. Give each agent the exact brief and readable inputs. Ask for a short result with the artifact, checks, and blockers.

Use native runs that exit after reporting. Keep one background `rex wait` per worker while taking ready work. Reuse its handle. Proceed immediately to Step 3 for each terminal worker. Continue launching ready work in Step 2.

## Step 3 — Close out

Read the terminal result once. Keep the artifact, checks, and any blocker in the existing task or PR. Capture only for missing evidence or failure. Close the settled pane after saving what is needed to resume. Notify the next owner only if there is a real handoff. A worker's exit is not acceptance. Use repository checks and independent review.

On merge or approved abandonment, retire the task's own worktree and branch in the repository's normal order. Keep unique edits and required evidence. Note the reason and owner for any checkout left behind. Use normal host caches and retire task-owned disposable files. Finish here when the task is settled.
