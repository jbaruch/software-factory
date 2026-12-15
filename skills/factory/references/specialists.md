# Specialist assignments

Dispatch one assignment per useful result. Don't staff a role without work for it.

- Name a catalog role to add its instructions to the worker's brief: `code-review`, `backend`, `frontend`, `architecture`, `investigator`, `documentation`, `qa`, `security` or `cost`. See `skills/factory/specialists.py` (`ROLE_BRIEFS`). Any other name is a label without instructions.
- A role names a responsibility, not permission to edit, approve, or perform an external action.
- Assign an independent reviewer through the selector for every writer candidate's exact commit. A diff-only PR bot does not satisfy independent verification. Urgency never reduces required review.
- Use `read-shell` for a reviewer that must run tests or other checks.
- For the selector, describe the requested output, material uncertainty, and stakes in a short, non-confidential task description. Keep exact revisions, readable paths, allowed edits and tools, and acceptance checks in the local brief.
