# Specialist assignments

Dispatch one assignment per useful result. Use the ordinary repository workflow for checks, reviews, and delivery. Don't staff a role without work for it.

| When the next result is | Who should do it | Evidence to hand off |
| --- | --- | --- |
| A user outcome, usability finding, or interaction design | Product defines acceptance. UX research evaluates user evidence. UI design specifies interaction states. Accessibility checks actual assistive use. | User goal, observed behavior or applicable requirements, and the unsettled decision or experience. |
| A technical design or a changed candidate | Architecture compares technical approaches. Frontend, backend, mobile, data engineering, and documentation do the corresponding work. Test automation owns test changes. | Current source and constraints, allowed paths, intended artifact, and relevant prior findings. |
| Independent findings or acceptance evidence | Code review inspects an exact diff. QA verifies behavior. Security, data engineering, accessibility, performance, SRE, or integration assess their affected surface. Cost assesses the recurring operating cost of the shipped software. | Exact revision, readable diff or test evidence, named effect, required checks, and verification limits. |
| An unexplained failure or an unresolved decision | Investigator resolves factual unknowns. Judge weighs a dispute that remains after relevant facts are gathered. Standby reasoner handles a bounded selector abstention. | For investigation, give symptoms, competing causes and prior attempts. For judgment, give the question, evidence, proposed dispositions and strongest objections. |
| Coordination, release readiness, or Factory improvement | Foreman prioritizes and hands off. Release assesses an exact delivery. Observer measures. Optimizer implements an authorized improvement. | Ready work and dependencies, delivery and review evidence, or the baseline and comparison cases, respectively. |

Independent verification:

- Assign an independent reviewer through the selector for every writer candidate's exact commit.
- A diff-only PR bot does not satisfy independent verification.
- Urgency or critical stakes never reduce required review. Launch reviews in parallel with the writer's checks.
- For a change to an interface another component consumes, such as IDs, queues, rate-limited host tools or approval contracts, assign integration review. Brief it with the consumer paths and host limits, not only the diff.
- Use `read-shell` for a reviewer that must run tests or other checks.

A worker can investigate without needing a judge. Resolve the factual question first. If a material disagreement survives, pass the investigator's result and conflicting recommendations to a fresh judge. Ask for a bounded correction, a redesign, or the decision only the operator can make. A judgment does not supersede required reviews or checks. Route the result to the responsible owner.

For the selector, describe the requested output, material uncertainty, and stakes in a short, non-confidential task description. A one-line review needs less reasoning than an independent review across a trust boundary. Avoid putting the only mention of the hard part in the local brief. Keep exact revisions, readable file or receipt paths, allowed edits and tools, and acceptance checks in that brief. Attach a readable diff for a file-only PR reviewer. Hand off checks a worker cannot execute.

Let the launcher choose an ordinary role when the requested result is clear. Name foreman, judge, release, or standby reasoner explicitly when you need that responsibility. Use task-specific context to specialize the role's instructions in the first worker prompt. Use a role's exact catalog name to load its instructions. An existing free-form name remains a label without a built-in brief. See `skills/factory/specialists.py` (`ROLE_BRIEFS`) for the role names and instructions. A role names a responsibility, not permission to edit, approve, or perform an external action.
