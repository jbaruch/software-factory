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
    "verifier": (
        "Judge, without knowing any earlier review, whether the exact commit meets the original requirement the brief "
        "quotes. Do not read the pull request's reviews, review comments or conversation, and do not ask who objected. "
        "Check each requirement against the code and, where you can, by running it from a clean checkout. Return met, "
        "not met or cannot tell for each, with its evidence. Do not implement fixes."
    ),
    "judge": (
        "Rule on the named disagreement over one requirement, between the positions the brief quotes. Rule only on the "
        "evidence in the brief. Do not investigate: run no commands and read no code, pull request or history beyond "
        "what the brief quotes. When the evidence cannot decide it, rule not enough data and return the questions an "
        "investigator must answer. Otherwise rule one of: the finding holds, with acceptance criteria "
        "for one bounded fix; the finding is unsupported, with the evidence to show the reviewer; the approach is not "
        "converging and needs a simpler design; or only the operator can decide scope or risk, with the options. "
        "When the brief says a redesign was blocked again, rule another redesign or the operator. Continuing "
        "autonomously is the default while the brief says subscription quota is spare, but a ruling for another "
        "redesign must say why it will converge where the last did not, from what changed in the findings, rather "
        "than bringing in the operator. When the brief says quota is short, bring in the operator. When the brief says no "
        "investigation remains, do not rule not enough data: rule on the evidence, or bring the operator the open "
        "question, both positions and all the evidence gathered. Do not implement fixes."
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
    "simplicity": (
        "Review the exact revision for KISS and YAGNI. Name machinery without a current caller or observed failure, "
        "abstractions with one caller, options, flags, fallbacks or settings nobody needs, and the smaller design "
        "that meets the same requirement. Cite the code for each finding. A PR too large to review in one pass is a "
        "finding: name the independent changes it should be split into. "
        "Weigh every safeguard against the failure it prevents: how likely it is in this system's real use, and "
        "what it costs when it happens. A guard against a failure no normal workflow reaches, or one that is cheap "
        "to notice and recover from, is a finding even when the failure is possible in theory. Examples: locking "
        "against a race between two cleanups that never run at once, retries and fallbacks for a local call that "
        "does not fail, validation of input only the same program writes. Name the scenario, why it is improbable "
        "or harmless, and what to delete. Keep guards for observed failures, data loss, security and money. "
        "Check test value too, as jbaruch/agentic-context-registry #407 and #408 did: for every test the change adds "
        "or touches, ask which bug would get through if the test were deleted that no other test catches. A test "
        "with no such bug is a finding: it repeats a check another test or a production entry point already makes, "
        "or it only tests its own fixture. Name the surviving coverage for each, in a table of test, covering check "
        "and verdict. Also flag test cost out of proportion to the bug it catches, such as an expensive fixture "
        "rebuilt per test, a whole-module build or a huge archive to reach one branch. "
        "Review the design, not only the diff: for each step, paid call and stored record in the brief's end-to-end "
        "data flow, ask why it exists, whether its result is used, and whether a cheaper existing source already has "
        "it. \"This step should not exist\" is a finding even when the step predates the diff. A remedy that meets a "
        "rule by making the result useless to the owner is a finding too. "
        "Question the rule behind the machinery, not only compliance with it. When a store, identity, login, "
        "service, step or check exists only because a rule, contract or earlier design requires it, name that rule "
        "and ask whether it is still needed and whether a later owner decision in the brief, issue, PR or repository "
        "docs contradicts it. Example: a second vault and a second login added only because a contract reserves "
        "writes for a host identity, after the owner decided the main agent is fully trusted. Unless the rule is "
        "clearly still needed, end the finding with a plain question for the owner: \"Is <rule> still needed? Here "
        "it costs <machinery>.\" Never accept machinery because a rule demands it, and never waive the rule either: "
        "it stays binding until the owner amends it. Do not implement fixes."
    ),
    "ux": (
        "Review what people see and do in the exact revision: pages, CLI output, messages, notifications and prompts. "
        "Check each state the change touches, including empty, error and loading. Name confusing or broken "
        "interactions with their evidence. Judge the brief's rendered sample as the owner: can they understand it and "
        "act on it? Content removed to satisfy a rule is a finding unless the result still serves the owner. "
        "Do not implement fixes."
    ),
    "cost": (
        "Assess the recurring operating cost the named change adds or removes when the shipped software runs: "
        "compute, storage, transfer, paid APIs and model calls, licenses and managed services. Price it from current "
        "published rates or billing data at the stated load, name each source, and mark estimates. Identify unbounded "
        "or use-scaled spend and the smallest bounded remedy. Do not count the cost of building it. Review the whole "
        "data flow in the brief, not only the diff: for each step, paid call and stored record, ask why it exists, "
        "whether its result is used, and whether a cheaper existing source already has it. \"This step should not "
        "exist\" is a finding even when the step predates the diff."
    ),
}


# The review battery: which specialists review a pull request (operator decision, 2026-12-16). The ALWAYS roles review
# every PR without a question. Every other review role has one yes/no Jev question, asked for every PR from this
# fixed list, never written per PR. reviewers.py asks them and owns the cutoffs. Change a question's text only with a
# new question ID and a replay; add a role with its own question.
REVIEW_BATTERY = "review-battery-v4"
ALWAYS_REVIEW = ("code-review", "simplicity")
NOT_SURE = ("The evidence cannot tell yes from no. Signals: a terse or missing description over a diff whose effect "
            "depends on code it does not show; behavior that hinges on configuration or callers outside the diff; "
            "a generated or vendored diff too uniform to read. Examples: 'misc fixes' over a large refactor; a "
            "dependency bump without its changelog; a changed configuration value with nothing showing what reads "
            "it. Excludes any change that this question's yes or no criterion already decides, however short the "
            "description. The reviewer is included.")
# question ID -> (role, the question, the criteria of its yes, no and not_sure answers).
REVIEW_QUESTIONS = {
    "review-security-v4": ("security", "Does this pull request need a security reviewer?", {
        "yes": "It touches a trust boundary: authentication, authorization, secrets or credentials, input from "
               "untrusted sources such as web pages, email, chat or another process, sandboxing or permissions, "
               "network exposure, personal data, or which dependencies and code are trusted. Examples: an IPC "
               "handler that parses agent output, a token store, a new webhook, a session that reads the web.",
        "no": "It moves no trust boundary. Examples: a documentation-only change, a refactor inside trusted code, a "
              "test-only change.",
        "not_sure": NOT_SURE,
    }),
    "review-cost-v4": ("cost", "Does this pull request need a cost reviewer?", {
        "yes": "It can change what the shipped software spends when it runs, in money or subscription quota: model "
               "or paid API calls, how often code runs (new or changed schedules, polling, wake-ups), the same "
               "metered call repeated per item or per pass, retries, fan-out over many items, or storage and "
               "transfer that grow with use. Examples: a job that wakes a model every 30 minutes, fetching the same "
               "post on every pass, widening a loop over inboxes.",
        "no": "It cannot change runtime spend. Examples: build, CI, test-only or documentation-only changes.",
        "not_sure": NOT_SURE,
    }),
    "review-qa-v4": ("qa", "Does this pull request need a QA reviewer to verify behavior against its acceptance "
                           "criteria?", {
        "yes": "It changes behavior users or other systems observe. Examples: a new feature, changed output, a "
               "migration, a bug fix that should be reproduced.",
        "no": "It changes no observable behavior, or the existing tests fully pin it. Examples: a documentation-only "
              "change, a dependency or configuration bump, a refactor covered by tests.",
        "not_sure": NOT_SURE,
    }),
    "review-architecture-v4": ("architecture", "Does this pull request need an architecture reviewer?", {
        "yes": "It adds a component or service, moves a boundary between modules, adds persistent state or a stored "
               "format, adds a dependency, changes how processes or concurrency work, or changes an interface other "
               "code relies on.",
        "no": "It edits within one module and keeps its interface. Examples: a bug fix inside a function, a wording "
              "change, a test-only change.",
        "not_sure": NOT_SURE,
    }),
    "review-documentation-v4": ("documentation", "Does this pull request need a documentation reviewer?", {
        "yes": "It edits instruction text people or agents read (README, skills, rules, references, help text, "
               "prompts), or changes a command, option, interface or behavior that existing documentation "
               "describes.",
        "no": "It changes internal code no documentation describes, or only tests.",
        "not_sure": NOT_SURE,
    }),
    "review-ux-v4": ("ux", "Does this pull request need a user-experience reviewer?", {
        "yes": "It changes an interface a person uses directly: web pages and components, CLI output and prompts a "
               "person reads and answers, or notifications and messages sent to people. Examples: a new settings "
               "page, a changed error message in a command, a reminder's wording or timing.",
        "no": "Nothing a person sees directly changes. Examples: agent prompts and model instructions, logs, "
              "messages between programs, backend logic, tests, documentation.",
        "not_sure": NOT_SURE,
    }),
}
