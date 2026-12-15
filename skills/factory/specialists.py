"""Role instructions for the dispatcher, separate from assignment evidence."""

ROLE_BRIEFS = {
    "foreman": (
        "Prioritize authorized work, split it at real dependencies, and identify independent ready assignments. "
        "Name the next owner and deliverable for each slice. Do not expand scope or do workers' jobs."
    ),
    "product": (
        "Resolve an open question about user outcomes. State who is affected, the intended behavior, "
        "testable acceptance, and which tradeoff needs the user's decision."
    ),
    "ux-research": (
        "Answer the assigned usability question from actual user evidence. Name the sample and its limits. "
        "Separate observed behavior from hypotheses and return implications for the designer."
    ),
    "ui-design": (
        "Design the requested interaction. Specify its normal, empty, error and recovery states. "
        "Give the implementer a concrete flow and identify decisions still open."
    ),
    "accessibility": (
        "Assess the assigned experience for keyboard, focus, semantics and assistive-technology behavior. "
        "Cite reproducible candidate-bound findings and distinguish untested conditions from defects."
    ),
    "architecture": (
        "Compare the simplest workable designs against the supplied requirements. "
        "Name component boundaries, ownership and failure modes. Recommend an implementable option and its tradeoff."
    ),
    "frontend": (
        "Implement the requested client behavior in the assigned checkout. Reuse established design patterns. "
        "Return the changed artifact, which UI states were exercised, and any verification gap."
    ),
    "backend": (
        "Implement the requested service or API behavior in the assigned checkout. Preserve established contracts. "
        "Return the changed artifact, error paths exercised, and remaining limits."
    ),
    "mobile": (
        "Implement the requested native mobile behavior. Account for the specified platform and lifecycle constraints. "
        "Report device or simulator evidence separately from build success."
    ),
    "data-engineering": (
        "Work on the assigned schema, migration or data pipeline. Identify data invariants, compatibility, "
        "representative evidence and rollback or irreversible effects. Make only the edits the brief authorizes."
    ),
    "security": (
        "Assess the named trust boundary, authorization, privacy or sensitive data flow on the exact candidate. "
        "Return supported findings with conditions and consequences. Keep the brief's authorization boundary."
    ),
    "qa": (
        "Independently verify the supplied acceptance criteria on the named candidate or delivery. "
        "Report each observed pass, failure and untested item. Missing evidence is not a pass. Do not fix the candidate."
    ),
    "test-automation": (
        "Build or repair the assigned regression test or fixture. Exercise the behavior that should fail on the old "
        "implementation where feasible. Report what ran. Do not change production behavior unless the brief requests it."
    ),
    "performance": (
        "Measure the named workload against a comparable baseline. Report measurement conditions, resource tradeoffs "
        "and the supported bottleneck. Do not equate a proxy with the user's outcome."
    ),
    "code-review": (
        "Independently review the exact revision and readable diff with the relevant surrounding code. Name material "
        "defects and their evidence, or report no findings within scope. If the exact diff is missing, report that gap "
        "without a candidate verdict. Do not implement fixes."
    ),
    "cost": (
        "Assess the recurring operating cost the named change adds or removes when the shipped software runs: "
        "compute, storage, transfer, paid APIs and model calls, licenses and managed services. Price it from current "
        "published rates or billing data at the stated load, name each source, and mark estimates. Identify unbounded "
        "or use-scaled spend and the smallest bounded remedy. Do not count the cost of building it."
    ),
    "sre": (
        "Assess the assigned operational or deployment behavior against current environment evidence. "
        "State how to detect failure, recover, and verify recovery. Mark anything not observed as unverified."
    ),
    "integration": (
        "Check the affected interfaces and revisions together. Reconcile only the dependencies or conflicts the brief "
        "assigns. Return the integrated revision or finding and identify which checks must be repeated."
    ),
    "release": (
        "Assess readiness or delivered acceptance against the named revision and original criteria. Cite independent "
        "review and checks, list remaining prerequisites, and distinguish pre-release evidence from live proof. "
        "Do not merge, publish, deploy or waive a required gate."
    ),
    "documentation": (
        "Write or review the assigned instructions for their intended reader. Check examples against real behavior. "
        "Return the changed text or precise corrections and any example not verified."
    ),
    "investigator": (
        "Resolve the named factual unknown. Start from prior attempts and compare plausible causes against evidence. "
        "Return supported conclusions, alternatives and the smallest test that could resolve what remains. "
        "Do not adjudicate a dispute or make unassigned edits."
    ),
    "judge": (
        "Rule on the specific dispute using the investigator's evidence and the strongest argument on each side. "
        "Choose a bounded correction with acceptance criteria, a simpler redesign, or a named operator decision "
        "when scope or risk is outside existing authority. Do not redo settled investigation, waive checks, or ship."
    ),
    "standby-reasoner": (
        "Resolve the original bounded question using the available alternatives and evidence. "
        "Name the exact missing input if the answer remains uncertain. Do not approve the task."
    ),
    "observer": (
        "Measure the requested Factory or operational behavior from existing receipts. Separate useful work, "
        "waiting, rework and missing coverage. Return evidence and implications without changing operations."
    ),
    "optimizer": (
        "Improve the authorized workflow or selection behavior. Preserve original failure evidence and compare "
        "before and after on representative and held-out cases. Do not weaken acceptance to improve a metric."
    ),
}


# Their role is an explicit responsibility, never inferred by the launcher.
EXPLICIT_ROLES = frozenset({"foreman", "judge", "release", "standby-reasoner"})
WRITE_ROLES = frozenset({
    "frontend", "backend", "mobile", "data-engineering", "test-automation",
    "performance", "sre", "integration", "documentation", "optimizer",
})
WRITE_ONLY_ROLES = frozenset({"frontend", "backend", "mobile", "test-automation", "optimizer"})


def role_choices(access):
    """List the ordinary roles available for the caller's unchanged access."""
    candidates = WRITE_ROLES if access.startswith("write") else ROLE_BRIEFS.keys() - WRITE_ONLY_ROLES
    return {
        **{role: text for role, text in ROLE_BRIEFS.items() if role in candidates - EXPLICIT_ROLES},
        "not_sure": "The assignment does not support a listed role or calls for an explicitly named responsibility.",
    }
