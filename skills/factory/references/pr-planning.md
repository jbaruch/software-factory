# PR planning

Run this check when choosing the scope of a new PR. Do not repeat it on each push or refill.

Set `FACTORY_SKILL` to the loaded Factory skill directory. Send one JSON request to its launcher:

```sh
python3 -B "$FACTORY_SKILL/dispatch.py" < "$pr_plan_json"
```

On Mini, use `~/.local/bin/factory-jev-dispatch "$FACTORY_SKILL/dispatch.py"` with the same stdin. It supplies the host's existing Jev route.

```json
{"plan_pr":{"repo":"owner/repository","number":123}}
```

Give the current GitHub issue or PR number. For unfiled work, use `scope` instead of `number`. Give a short, non-sensitive description. Include any known verification or rollout step that must finish before a later change.

Use the existing parent issue link when scoping one part of a larger change.

The planner uses existing `gh` access. It reads the full open backlog in the named repository. It sends titles, short summary and delivery excerpts, status, labels, and issue links to Jev. It does not send raw body fields or read comments or diffs. It does not send credentials as input to the model. See `skills/factory/pr_planning.py` at `recommend` for the decision contract.

Jev sees the parent and linked work before the rest of the open backlog. Only open items from the current repository can share the PR. Linked items from another repository supply rollout or compatibility context. The planner reads those exact items without scanning their repositories.

Read the one JSON result. A `recommend` result names one candidate URL and a proposed shared delivery boundary. Verify the boundary against both scopes and their readiness before grouping. `keep_separate` and `not_sure` are valid results. An `unavailable` result names the failure. Continue ordinary planning if there is no usable recommendation. Never hold ready work for the planner.

Split delivery when compatibility, rollout, rollback, or live verification needs differ.

The command exits 0 for a valid result, 1 when unavailable, or 2 for invalid input. It does not create, edit, close, or merge any issue or PR. Keep ordinary repository review and release requirements.
