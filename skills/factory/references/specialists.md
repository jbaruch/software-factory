# Specialist assignments

Dispatch one assignment per useful result. Don't staff a role without work for it.

- Name a catalog role to add its instructions to the worker's brief: `code-review`, `simplicity`, `backend`, `frontend`, `ux`, `architecture`, `investigator`, `verifier`, `judge`, `documentation`, `qa`, `security` or `cost`. See `skills/factory/specialists.py` (`ROLE_BRIEFS`). Any other name is a label without instructions.
- A role names a responsibility, not permission to edit, approve, or perform an external action.
- Assign an independent reviewer through the selector for every writer candidate's exact commit. A diff-only PR bot does not satisfy independent verification. Urgency never reduces required review.
- Use `read-shell` for a reviewer that must run tests or other checks.
- For the selector, describe the requested output, material uncertainty, and stakes in a short, non-confidential task description. Keep exact revisions, readable paths, allowed edits and tools, and acceptance checks in the local brief.

## Review battery

The review battery decides who reviews a pull request; the foreman does not. Submit `{"review": {"repo": "owner/name", "pr": <number>}}` to the selector, through the same launcher as workers; it needs no Rex session. It prints one JSON object:

- `required`: the roles to launch on `head`. Launch each, add more if useful, never drop one.
- `head`: the commit every piece of evidence was read at. Ask again after a push.
- `roles`: each optional role's answer, for the record.
- `split: true` with an empty `required`: the PR is too large to review as one change. Send it back to its writer to split.
- `reason`: present when Jev was unavailable or answered invalidly, which requires every reviewer, or when the PR must be split.
- `blocked_rounds` and `next`: the escalation step if the review of `head` blocks. A round is a head the selector answered a review request for and a review blocked, before or after the request; a block from before the selector began its round record counts too. After a redesign, add `"design": {"started": "<UTC time>", "redesigns": <n>}` to the request so the new design gets its own count; `skills/factory/reviewers.py` documents both fields.

Exit 0 on Jev's answer, 1 when `reason` is set, 2 when the request, a GitHub read or the local round record failed, with the fix on stderr. Nothing from the PR's content is stored: the selector keeps only the repository, PR number, head and time of each review request it answered, and when the record began, in `~/.local/state/software-factory/review-rounds-v1.sqlite3`, to count rounds. See `skills/factory/reviewers.py` for the battery, its answers and how they map to reviewers.
