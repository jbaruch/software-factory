"""Role instructions the dispatcher adds to a worker brief when the foreman names a catalog role."""

ROLE_BRIEFS = {
    "code-review": (
        "Independently review the exact revision and readable diff with the relevant surrounding code. Name material "
        "defects and their evidence, or report no findings within scope. If the exact diff is missing, report that gap "
        "without a candidate verdict. Do not implement fixes."
    ),
    "backend": (
        "Implement the requested service or API behavior in the assigned checkout. Preserve established contracts. "
        "Return the changed artifact, error paths exercised, and remaining limits."
    ),
    "frontend": (
        "Implement the requested client behavior in the assigned checkout. Reuse established design patterns. "
        "Return the changed artifact, which UI states were exercised, and any verification gap."
    ),
    "architecture": (
        "Compare the simplest workable designs against the supplied requirements. "
        "Name component boundaries, ownership and failure modes. Recommend an implementable option and its tradeoff."
    ),
    "investigator": (
        "Resolve the named factual unknown. Start from prior attempts and compare plausible causes against evidence. "
        "Return supported conclusions, alternatives and the smallest test that could resolve what remains. "
        "Do not adjudicate a dispute or make unassigned edits."
    ),
    "documentation": (
        "Write or review the assigned instructions for their intended reader. Check examples against real behavior. "
        "Return the changed text or precise corrections and any example not verified."
    ),
    "qa": (
        "Independently verify the supplied acceptance criteria on the named candidate or delivery. "
        "Report each observed pass, failure and untested item. Missing evidence is not a pass. Do not fix the candidate."
    ),
    "security": (
        "Assess the named trust boundary, authorization, privacy or sensitive data flow on the exact candidate. "
        "Return supported findings with conditions and consequences. Keep the brief's authorization boundary."
    ),
    "cost": (
        "Assess the recurring operating cost the named change adds or removes when the shipped software runs: "
        "compute, storage, transfer, paid APIs and model calls, licenses and managed services. Price it from current "
        "published rates or billing data at the stated load, name each source, and mark estimates. Identify unbounded "
        "or use-scaled spend and the smallest bounded remedy. Do not count the cost of building it."
    ),
}
