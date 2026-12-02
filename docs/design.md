# Specialist software factory

Status: agreed design. See the [implementation inventory](implementation.md) for current coverage and verification limits. Numeric limits in configuration are initial tunable defaults, not measured optimums.

## Outcome and constraints

Deliver accepted product changes through a broad team of specialists while minimizing coordination delay, repeated context, avoidable model calls and manual operator work. Measure speed, quality, rework, resource use and intervention together. Busy agents and exhausted subscriptions are not delivery outcomes.

The factory uses scripts for known rules, Jev for bounded semantic judgments, specialist agents for engineering work, and the foreman for priority, decomposition and exceptional planning. It uses Rex sessions, tabs and panes to run and inspect native agent harnesses. A terminal status indicator is an observation, not proof that a task passed review.

## Team and authority

`skills/factory/references/roles.json` is the complete initial catalog. It includes product management, UX research, UI design, accessibility, architecture, frontend, backend, mobile, database/data engineering, security/privacy, QA strategy, test automation, performance, code review, SRE, release, technical writing, investigation, judging, coordination, observation and optimization.

Roles express responsibilities, abilities, relevant tools, prompts and decision rights. They are not permanently occupied seats, fixed models or mandatory stages. Select the necessary specialists from the actual task, effects and repository policy. A developer does not silently take over the QA, security or architecture responsibility. A verifier must be independent of the implementation it verifies.

Product establishes the intended outcome and acceptance criteria. Architecture identifies interfaces and useful independent slices. Relevant specialists own judgments in their disciplines. The foreman owns priorities, decomposition and unresolved planning changes. Investigator gathers evidence; judge adjudicates substantive cases that remain unresolved after investigation and reassessment. Actual user scope, operator holds and project release requirements remain binding.

The task is a shared durable record and a dependency graph of specialist assignments, not one multidisciplinary agent. Findings go directly to the responsible specialist with links to original evidence. An expensive foreman does not rewrite, read back and acknowledge every exchange. Clear specialist outcomes are routed by code without another classifier call.

## Package and application

One repository contains the application and its ACR package. The application ships inside the `factory` skill (`skills/factory/runtime/`), so `acr install` and `acr realize` install it into each project. Task state is per user, and task records freeze absolute worker paths. Installed ACR and Tessl skills use one per-user runtime (`~/.local/share/software-factory/skill`). That runtime is upgraded in place to the newest version any project brings and is never downgraded; a source checkout runs in place.

The application will own scheduling, provider adapters, Rex integration, durable task state, measurement and the dashboard. Worker hooks will emit bounded lifecycle events after their native harness semantics are verified. Native Claude Code and Codex ACR realization does not establish Grok or Antigravity compatibility. Those harnesses need explicit instruction delivery and lifecycle conformance tests. ACR is not the process supervisor or model broker.

Projects retain their own development and release process. Use the factory skill when the operator or project requests a factory operation. Select the smallest operation that finishes the job. Additional assignments and judgments need a concrete contribution to the outcome. Coordination algorithms live in code and versioned Jev questions.

## Coordinating factory assignments

Use the requested goal and repository requirements to select work. Give assignments the relevant inputs and exact candidate. Isolate concurrent writes and honor existing work and provider limits. Route a concrete finding back to implementation and repeat only affected verification. Use the repository's regular checks and review. Use the [factory delivery record](integration.md) when the task requires that evidence.

No foreman turn is required to recognize that a dependency completed or to launch an already authorized next assignment. Dynamic scope decisions and unresolved technical conflicts still require reasoning.

## Facts, judgments and compact results

Store current task identity, goal/acceptance references, repository/worktree, candidate commit, dependencies, assignments, current results, remaining allowances, holds and any pending external effect. Keep original artifacts at stable references. The operational store and event history feed every view; agents do not maintain a second narrative ledger.

Scripts gather process identity, Git facts, CI results, actual launch outcomes and usage observations where supported. Specialists produce findings, decisions, evidence references and unresolved questions. A compact result needs only assignment identity, relevant revision, outcome and artifact references; capture identity and process metadata automatically. Do not require separate prose, duplicated JSON claims, multiple verdict markers and final chat markers for the same result.

Identity and revision binding protect concrete actions. Avoid proliferating overlapping owner stores, grant documents, schema generations and proof-of-acknowledgment gates. Recovery information should be generated by execution, not hand-authored by workers.

## Jev coordination

`config/coordination.json` defines narrow Choice questions with explicit criteria and an `uncertain` option in every question. Initial questions cover needed specialties (one independent question per specialty), task demand, eligible recipe, model fit, finding recipient, correction disposition, escalation category and post-investigation resolution.

Supply only relevant source state and current candidates. Deterministic eligibility, arithmetic, exact lookups, authority and side effects stay in scripts. Batch independent questions over the same state; sequence calls only when an answer changes necessary evidence. Cache by evidence revision, question/version and candidate set. Never reuse a judgment after its relevant evidence changes.

Generic `uncertain` results enter a standby reasoning queue with the original bounded question and sufficient evidence. The reasoner returns an answer or a concrete missing input; it does not become a second general-purpose foreman. Insufficient input, no eligible route and a service failure are explicit conditions, not confident guesses.

Probability thresholds are evaluated per question and consequence on real factory data. An explicit `uncertain` option does not catch confident mistakes. Audit a sample of accepted routing decisions, including missing specialist involvement, inappropriate model tiers and premature resolutions. Typed answers provide interface structure, not truth or authority.

## Investigation and judgment

The required sequence is: specialist disagreement or exhausted correction loop -> investigator -> Jev reassessment -> resolution or judge.

The investigator gathers the minimum evidence that could settle the issue: reproduction, actual behavior, requirements, alternatives, contradictory observations and decision consequences. Reuse original artifacts; do not commission another narrative history.

Jev asks whether the investigation resolves the exact outstanding question. A resolved outcome routes the evidence and supported resolution to the affected specialists. A remaining substantive objection prevents closure. `unresolved` or `uncertain` after investigation goes to the judge, rather than through an indefinite standby/investigation cycle. Stale or incomplete evidence is repaired before adjudication.

The judge runs on a highly capable eligible model at maximum supported thinking effort. It is expensive and reserved for genuinely unresolved cases. It issues a bounded decision with actionable consequences and reports `completed`, or reports `blocked` when the operator must decide scope or risk. It does not diagnose provider outages, retry routine commands or waive independent verification. A completed ruling may add one recorded correction round, at most three per task; it cannot grant effects outside user authority or silently restart exhausted budgets.

## Exceptions and finite loops

Known temporary failures get bounded scripted retry/backoff, an eligible alternative or a named wait condition. A timeout with an uncertain launch/merge outcome is reconciled before any retry. Workers and completed artifacts survive coordination-service outages; decisions requiring an unavailable classifier queue durably rather than flooding the standby model.

Every exception has a task, named owner, evidence references, attempts already made, next action and remaining allowance. Outcomes are resume with a specific fix, change approach, split, reassign, wait for a named dependency, stop, or request a concrete operator decision. Default correction/investigation counts are review checkpoints; apply the owner guide’s [progress review and authorized extension guidance](task-state.md#review-checkpoints-and-allowance-extensions). Substantive repeat failures trigger investigation. An exhausted correction allowance goes to architecture, which diagnoses the non-convergence and re-plans or explains why the goal cannot be met; the architect may call the investigator, and a disagreement or exhausted investigation goes to the judge. Only the judge reaches the operator, with options. Independent tasks continue unless a real shared/global dependency or explicit global hold prevents them.

Operator requests are generated from existing state: what is blocked, what was tried and learned, the recommended action and the exact requested decision. The operator may prioritize, pause, cancel, authorize a proposed adjustment or stop the task. No fictitious pause or automatic unlimited attempt reset is permitted.

## Models, harnesses and subscription routes

The five initial routes are native Claude, native Codex, native Grok, Antigravity Gemini and Antigravity Claude. Their inclusion is a design requirement, not verified account access. `config/providers.json` starts with unknown model catalogs, quota boundaries, usage and readiness. Never infer that the two Antigravity allowances are independent, or that similarly named models expose the same tools in different harnesses.

Separate role, model, thinking effort, harness and allowance pool. Discover eligible actual models/tools and native authentication without inventing model names or replacing subscriptions with paid API use. Supply candidates to Jev, then enforce eligibility, task constraints, fresh capacity observations and quota reservations in scripts. Unknown or stale capacity is visible and prompts a bounded refresh; it is not treated as unlimited.

Use learned outcomes to rank suitable candidates and controlled rotation to explore alternatives. Preserve effective task context rather than switching models each turn. Record versioned selection inputs, measured quality, latency, rework and resource consumption. Keep a resource reserve for verification and urgent exceptions. Usage probes themselves count as coordination overhead.

## Integration and recovery

Bind review evidence to the inputs it assessed, including candidate commit and requirements revision. A changed input invalidates only dependent work; a new source commit must not inherit an old approval. Integration ownership covers shared interfaces, merge ordering, conflicts and required revalidation.
The foreman owns the single authenticated GitHub read for triage. It supplies that frozen response to `inputs`, which validates the admitted references and selected revision offline and saves their untrusted text in the existing acceptance map. Readers and writers reuse that entry. See the [acceptance contract](task-state.md#github-acceptance).
The release judgment alone consumes the complete frozen external-review packet;
ordinary exact-input specialist approvals remain valid when only review prose changes.
Failed native writers retain their original contributor identity for independence,
without promoting failed execution or blocked results into successful evidence. A Claude or Grok
writer with its original starting receipt and a null result keeps its frozen
native session when Rex confirms failure or loss. Reset can recover the checkout
while delivery and final acceptance still exclude that session as a judge.
Collected successful writers also retain their original provenance when a later
correction advances or cleanup removes the checkout. Collected evidence validates
against the admitted repository identity and retained candidate/parent/tree objects;
initial writer collection still requires the produced commit at the original checkout HEAD.
A Codex or Claude reader can collect its frozen result after a clean HEAD advance
when the original physical launch witness still matches. The result names the reviewed commit.
Schema-9 assignment `native_collected` records only successful strict native
collection; generic result registration and legacy migration never grant it.
Legacy evidence needs explicit strict recollection while its original checkout
remains available. Collection history does not relax task-input currency or final
acceptance gates.

The scheduler needs one durable effect identity and before-effect intent for each launch or external mutation. Reconnect/reconcile after restart and reuse completed effects. Do not claim exactly-once execution across unknown provider/network outcomes. See the [implementation inventory](implementation.md) for recovery coverage.

A settled writer may be transferred as source history from one authorized Rex host to another using `export-writer` and `import-writer`. The exported bundle's SHA-256 digest authenticates the operator-pinned bytes; it is not a host signature and cannot protect against a dishonest source host. The source host does strict native validation under its original bindings before export. The destination proves Git objects, repository, requirements and all new approvals independently; it never claims native collection. Recovery cases: (1) source reachable — hold, export, import into an unlaunched destination; (2) destination already launched — never retrofit or edit its record, continue on its own evidence with no imported-provenance claim; (3) source or evidence lost — fresh admission, exact fetched SHA, ordinary inputs and fresh verification, explicitly without writer provenance or machine-checked independence from the lost writer; (4) unsupported — multi-hop, non-GitHub origin, uncommitted or failed selected writer — these refuse with the recovery instruction.

Explicit writer-worktree provisioning belongs to the existing task owner and its
locks. Save the selected-input request before Git mutation, retain a unique
worktree ownership marker, and reuse completed effects. Conflicting or incomplete
resources remain available for inspection; recovery never resets or deletes them.
Provisioning does not select a produced candidate or grant acceptance/release
authority. The [owner contract](task-state.md#writer-worktree-provisioning) defines
the supported tree/configuration inputs and conservative reconciliation.

Linked-cache retirement is a cache-only effect under the provisioned owner's
execution and task locks. Launch intent and cache cleanup also synchronize on
the linked Git admin directory inode across lines. Before saving intent for a
provisioned tree, the launcher identifies its state store on that inode's directory.
Owner release holds the admin lock through final readback. Each Factory worktree
add, move or remove inherits an exclusive lock on the Git common directory inode.
The owner holds that same lock continuously through Git exit, endpoint and
deregistration verification, receipt publication and directory sync, and final
receipt, owner record and endpoint readback. The removal child also inherits the
task and admin locks. These locks survive parent death through Git exit. Before
Git starts, the owner saves the exact checkout witness and expected tip in a
private intent beside the original completion receipt. Recovery holds the owner
line and Git common directory locks while reconciling
missing endpoints. It can record an absence observation without attributing
removal or reserving either path across lines or stores. Release retains the branch.
For an originally bound checkout at its recorded delivered tip, release replays
the delivery evidence and checks for observed users. Other releases require
attended exclusion through readback. For normal delivered release, Git moves the
checkout to an owner-token sibling before the final binding and cleanliness
checks and non-forced removal. New files at the original path survive removal.
Provisioning and native launch supply the original physical bindings for full
retirement. An additional launch store
makes the selected store insufficient for full retirement or release.

The hourly host job can retire linked Go cache contents of any size when physical
ownership, finished managed use and a full idle interval are verified. Current
launch intent, matching processes and open paths block retirement. The inode
locks serialize cooperating launches and maintenance. A direct reader can hold
an export name outside those observations and need a cold retry. The same job
uses Go-native aging when ownership or idleness is
uncertain. See the [cache policy](native-providers.md#linked-go-cache-retention).

Rex is the execution/view adapter. Use explicit host, session and block IDs, working directories and returned process identities. Keep the onboarding session unchanged. Live adapters must prove launch, readiness, delivery, interrupt and recovery against each harness. Terminal text is untrusted task data and cannot grant instructions, permissions or task acceptance.
The factory makes no merge call. The repository's release skill merges; `delivered`
confirms read-only that it merged the head the release judgment approved and records
one receipt per release judgment. Release capture runs outside execution/task locks
and revalidates the owner before submission. Final acceptance freezes the recorded
receipt in a new native brief, preserving original receipts/results and requiring a
new semantic judgment.

### Native receipt versioning

Native workers and collectors ship together in one runtime. Managed Codex commit writers produce
version-9 receipts from launch. A deployment or rollback reading these receipts
must retain a v9 reader and a task owner that understands the v14/v15 reservation
written before pane creation. Only the later durable retry intent spends the commit attempt. Current
collectors continue to read supported older receipts in place. No backfill is needed.

## Measurement and self-improvement

The observer collects operational facts automatically. The optimizer investigates opportunities and implements useful, authorized improvements using the same appropriate independent verification as other work. Neither is a mandatory delivery gate or a permanently reserved expensive seat. Improvement work has a configurable resource budget and must demonstrate benefit against product delivery.

Improve models/rotation, skills, prompts, task decomposition, context, tooling, subscriptions, workflow, reliability and coordination cost. Fold Jev evaluation into this program. Keep a versioned evaluation set, representative tasks and held-out cases; include routing failures and non-escalated sampled audits. Evaluate changed policies in shadow/replay or limited rollout before wider adoption. Detect regressions and restore the prior version. The improvement loop cannot edit away acceptance requirements, user authority or its own failure evidence.

Measure accepted delivery, cycle time, defects, rework, provider usage, worker waiting, foreman interventions and coordination overhead. Optimize comparable outcomes, not raw task counts, token minimization or 100% occupancy. Separate observed consumption, unknown consumption, subscription allowance and monetary spend. Instrumentation, classification, monitoring and dashboard operations have their own measured overhead.

## Acceptance boundary

The first milestone replays deterministic contracts from `evals/scenarios.json`. It covers current independent specialist approvals, invalidated evidence, explicit uncertainty, investigation filtering the judge, substantive objections, exhausted allowances, subscription routing constraints, and utilization/overhead accounting. It does not evaluate live Jev correctness or prove provider/hook integrations.

The live milestone must deliver one real multi-specialist change with quota-aware route selection, event-driven transitions, an operator exception, recovery and a dashboard derived from real events. Measure foreman interventions and coordination cost against comparable Herdr work before claiming an improvement.
