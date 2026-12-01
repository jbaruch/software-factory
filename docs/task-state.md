# Task admission and state

`factory.py` owns one JSON record per task, protected by the existing task lock.
Admission and inspection need no Rex connection or provider account:

```sh
python3 -B skills/factory/runtime/factory.py admit --task example --line example --goal 'Implement the agreed behavior' \
  --repo '/absolute/path/to/checkout' --acceptance 'docs/requirements.md#acceptance'
python3 -B skills/factory/runtime/factory.py show --task example
python3 -B skills/factory/runtime/factory.py pause --task example --reason 'Waiting for a scope decision'
python3 -B skills/factory/runtime/factory.py resume --task example
```

Repeat `--acceptance` for multiple original evidence references. Admission captures
the supplied repository's current Git commit as `initial_candidate`. This is an
admission snapshot, not review evidence or a live observation of the current head.
The repository must have a commit. References are operator-supplied; their content
and engineering adequacy are not assessed by this command.

Limits default to [`config/coordination.json`](../skills/factory/runtime/config/coordination.json); `--corrections` and `--investigations`
override them at admission. Zero is valid. Repeating identical admission inputs
returns the existing record, preserving the initial candidate if Git HEAD advances.
Changed inputs are refused; admission never resets usage. An existing task with
unclassified launches cannot acquire guessed budgets.
Changed scope requires explicit new admission; changing task or assignment IDs
must not disguise unchanged retries as progress.

## Review checkpoints and allowance extensions

Default correction/investigation counts are review checkpoints, not an automatic
hard stop on authorized work. The launcher still enforces the recorded effective
limit until an explicit extension is recorded. The external factory foreman may
review concrete new evidence and record an in-scope extension under standing
operator authorization without asking for the same permission again. A worker or
classifier cannot grant itself authority. Real user budgets, scope, holds and
uncertain external effects remain binding; reconcile unknown effects before retry.

Review original evidence against the outstanding acceptance question: for example,
a reproduction that isolates the cause, a changed candidate with independently
verified improvement, or an investigation that supports a different next action.
Link that evidence and the applicable authorization in the extension reason;
reuse the task's existing reports rather than writing another history. Repeated
failures without new evidence require investigation or a changed approach, not
another unchanged retry. Substantive unresolved disputes retain the
[investigator -> Jev reassessment -> judge sequence](design.md#investigation-and-judgment).
An exhausted correction allowance goes to the `architecture` role first: it
diagnoses why the task is not converging, overengineering first, and returns a
simpler plan within the admitted goal or a supported reason it cannot be met. The
architect may call the investigator for facts; a disagreement, or an exhausted
investigation allowance, goes to the judge. Only the judge requests a concrete
operator decision, with the original evidence and options (#66). Extensions
are deliberate decisions, never automatic unlimited renewals.

For an authorized addition to an existing task, use:

```sh
python3 -B skills/factory/runtime/factory.py extend-allowance --task example --purpose correction \
  --additional 1 --expected-limit 1 --request-id approved-correction-one \
  --reason 'Standing authorization: <original reference>; progress: <original evidence>; next: <specific correction>'
```

A correction-escalation judge offers three dispositions. The brief quotes the
`judge` instructions in [`roles.json`](../skills/factory/references/roles.json).

- Bounded correction. The judge reports `completed`, with acceptance criteria and
  the final writer steps. The line records the round and a writing role implements
  it: pass `--purpose correction --additional 1 --judge JUDGE_ID`, citing a judge
  assignment whose `completed` result is on the task's current inputs. Each ruling
  grants one round, at most three per task; past that, the operator decides.
- Redesign within the admitted goal. The judge reports `completed` and names why
  the current approach is not converging. The line assigns `architecture` for the
  diagnosis above. A writer implements the resulting plan.
- Operator scope or risk. The judge reports `blocked` and names which first: scope
  (amend the issue or cut an acceptance item) or risk (ship with a real defect the
  change introduced). The operator decides.

Example: the correction allowance is exhausted (`show` reports correction
`remaining` 0) and the judge chooses redesign. The line makes no `extend-allowance`
call. It launches `architecture` with `--purpose work`, then the implementing
writer with `--purpose work` on the current candidate. `allowance_events` gains no
entry, and `show` reports the same correction `limit`, `used` and `remaining`, so
no extension was spent. A `--purpose correction` launch is still refused.

The existing [`extend_allowance` owner API](../factory.py) records an authorized
decision; without `--judge` it does not assess authorization or progress evidence. Replace the
example references and use the current effective limit from `show` for
`--expected-limit` (the example assumes `1`). It adds a positive number of
correction or investigation attempts to that limit. The supplied expected limit
must match. Original admission, consumed attempts, prior extension history,
selected revisions, reports and holds stay unchanged. It neither retries a failed
assignment nor starts a worker.
Repeat the same request ID and inputs after a lost reply; the replay adds nothing,
even after subsequent decisions. A reused ID with changed inputs or a stale
expected limit refuses. Changed scope still needs a new explicit admission.

The authenticated [operator view](operator-view.md) offers the same owner action
as an explicit human form, restricted to exactly one additional attempt with a
nonempty approval reason of at most 512 characters. It supplies the observed
limit and a unique request ID, records the decision under the existing task lock,
and redirects after success. Its task detail shows the original allowance-decision
history and admission limits alongside current used/remaining attempts. Refresh
never grants attempts. A worker/classifier cannot approve its own budget; the UI
does not dispatch assignments or remove holds.

## Launches and holds

For an admitted task, add `--purpose work`, `--purpose correction` or
`--purpose investigation` to the [start command](native-rex.md). The investigator
role requires the investigation purpose, and that purpose requires the investigator.
The operator declares the purpose; the launcher does not classify whether work is
a correction. Ordinary work has no attempt count limit in this slice.

Usage is derived from the recorded assignments. A new correction or investigation
reserves one attempt when its launch intent is saved, before the external command.
Failed or uncertain launches retain that reservation. Reconnection to the same
assignment consumes nothing further. New assignment IDs, worker changes, restarts
and pause/resume do not restore attempts. Correction exhaustion names the
investigator; investigation exhaustion names the operator. These are diagnostics,
not automatic dispatch or a substitute for investigation -> Jev -> judge.

Pause blocks new launches for that task. It does not interrupt existing processes.
Inspection, capture and reconciliation remain available while paused, including
repeating `start` for an existing assignment. Resume removes only the hold.
Each pause/resume records one control request in the task itself. Supply
`--request-id ID` to retry the same decision safely, including after a lost reply
or an intervening decision. Reusing an ID with different inputs refuses. Optional
`--expected-revision N` compares against the current number of control events and
refuses stale decisions. The dashboard supplies both values automatically.

`show` generates a snapshot and allowance arithmetic from the task record. It does
not query live processes, quota, results or acceptance. Without admission, allowances
are `null`, not unlimited or zero. Task state can contain command arguments and
briefs; keep credentials out of those inputs and keep the state directory private.

## Schema and ownership

The runtime owner is `factory.py`; all CLI readers and writers use its loader under
the task lock. Task records must be regular files; links, directories and FIFOs
refuse without resetting holds or history. `factory.read_record` optionally accepts
`max_bytes`, a nonnegative byte bound: it reads at most that bound plus one byte,
refuses overflow and decodes UTF-8 only within the bound. It retains the same
no-follow/nonblocking open and descriptor-based regular-file checks, plus owner,
single-link and private-permission checks with `private=True`. The default reader
behavior is unchanged. External consumers must not edit or migrate these records. The
runtime's `new_task`, `admit`, `launch`, `hold_task`, `extend_allowance`,
`provision_worktree`, `record_result`, `retry_writer_commit`, `collect_codex` and `collect_claude` functions own the following fields.

| Field | Meaning |
| --- | --- |
| `schema_version` | `11` for ordinary tasks, `13` after a bound native launch, `12` for imported writer history, `14` or `15` from the first local v9 managed Codex commit-writer reservation (ordinary or imported respectively) |
| `task` | Task slug matching the JSON filename |
| `admission` | `null`, or goal, repository, repository identity, initial candidate, acceptance references and correction/investigation limits |
| `inputs` | `null` without admission; otherwise the selected candidate commit and requirements revision |
| `acceptance` | Optional; maps each requirements revision `inputs` selected to the rendered GitHub acceptance text saved on its first selection |
| `hold` | `null`, or the operator's nonempty pause reason |
| `control_events` | Ordered pause/resume requests; each has a unique `id`, nullable integer `expected_revision`, `previous_hold`, resulting `hold`, and `at` in UTC epoch seconds |
| `provisioning` | `null`, or one immutable writer-worktree request, unique owner token, effect state and nullable returned Git directory |
| `allowance_events` | Ordered operator additions; each has a unique `id`, `purpose`, `previous_limit`, positive integer `additional`, nonempty `reason` and `at` in UTC epoch seconds |
| `rex` | `null` before connection, otherwise pinned binary, endpoint and host ID |
| `session_label`, `session_id` | Unique reconciliation marker and nullable returned Rex identity |
| `assignments` | Assignment IDs mapped to immutable request inputs, launch state, brief path, unique window marker, returned pane IDs, the Rex server `rex_instance` each new launch ran on and, once its tab is tidied, `closed` |

A new managed assignment records `native_launch` in the reservation that consumes
its launch attempt. Before Rex creates the pane, the same write records the
request digest, measured runtime and task version. The first local Codex writer
whose frozen mode produces v9 advances an ordinary v11/v13 task to v14 or an
imported v12 task to v15 with its digest-verified archive. Other native launches
retain the v11-to-v13 transition. The successor tag survives an abandoned launch.

At the first commit-only retry, the task owner backs up the original receipt,
verifies its bytes and saves `assignments[id].commit_retry` under lock.
Only a local, launched, attested Codex commit writer
with no collected result can spend this intent. Its exact fields are `original`,
the lowercase SHA-256 of the backed-up failed receipt bytes, and `observed`,
the failed Rex status with matching role, session, window, block and nonzero
integer wrapper exit (including a tidied status). A crash after this save
spends the attempt even before the receipt marker. Strict collection keeps
the intent. The owner refuses intent on older tags and refuses unknown tags
before migration or replay. A successor without intent must retain the bound
managed writer reservation. Reading an older task preserves its version.

Before reserving a native launch, Factory identifies the launch interpreter by its path, resolved executable,
version, prefixes and bytes of the launcher, mapped image and C API provider.
It also hashes the configured shared library or framework when installed. On
Linux the executable itself can provide the C API. The runtime digest also covers
the Factory installation path and its Python sources. A second digest binds the immutable request, including the brief
digest and command. It treats the unambiguous Codex writer spellings as equivalent.
Migration leaves earlier attempts without a launch attestation. For an installed
native command, the Rex checkout wrapper verifies the digest again while holding a shared
lock on the installed VERSION file. The installer needs the exclusive lock to
replace those files. The Factory CLI and ready runner take the same shared lock
before loading collection code and hold it through result registration. Retry a contended upgrade
after active workers and controllers finish.

Each new native assignment records the absolute Python invocation and executable device and inode in
`assignments[].interpreter` when the launcher observes its own interpreter. Older
assignments have no launch observation. Listing never backfills it. Each native
writer's optional `writer_source` records the physical checkout root and the
device/inode pairs displaced by normalization. The launcher and Rex entry save
these pairs before replacing files. A later writer reusing that checkout carries
the exclusions forward. Incomplete history leaves external files unproved.

An assignment's own `state` records only its launch (`launching`, `launched` or
`abandoned`), never whether its process is still alive. Read `closed` for that: a
`launched` assignment with `closed.state` `failed` and a null `result` ended without
a collectable receipt, and its job needs a new ID.

A tidied assignment's `closed` object holds its final process `state` (`exited`,
`failed` or `lost`), the observed `exit` (null when lost), the lost `reason` (null
otherwise), the `session_id` the pane lived in, the absolute path of its retained
terminal `capture` (null when lost) and the UTC epoch time `at`. A task's optional
`line` names its factory line (absent means `default`); every task of a line shares
one session, whose `session_label` is the line's name, so a coordinator whose Rex
session carries that name gets its line's tabs beside its own. Once the session holds
no tab at all, tidying kills it and sets the task's `session_id` to null; the next
launch of any of the line's tasks joins or opens the session under that label.
`factory.py line --task TASK --line LINE` moves a task with nothing open to another
line. Schema version 11 adds the optional `acceptance` map: for each requirements
revision `inputs` selected, the acceptance issues' text captured the first time.
Every agent's brief renders the entry for the current `inputs.requirements`; selecting
a revision again, even after others, reuses its first capture. Migrating version 10 adds
none, so a migrated task whose acceptance names issues refuses new launches until
`inputs` selects the revision again and captures it.

Only `import-writer` creates schema 12. Its required `writer_origin` object has flat
fields `schema_version` (1, copied from the bundle), `archive` (absolute path), `sha256`, `source_host`, `source_task`,
`source_assignment`, `destination_host`, `candidate`, `requirements`, `contributors`
(sorted source assignment IDs and their contexts), `used` (correction and investigation
counts), and `judge_rounds`. Launch and approval check these values against the private
archive at the operator-pinned digest. Observation preserves schema 11 byte for
byte. An origin outside schema 12 or 15, or an invalid or missing origin on either,
refuses. The earlier private #257 producer also used 12 for ordinary tasks.
A missing origin, a matching version string or a launch digest alone cannot
distinguish its output from a damaged import. Preserve the original. An offline
owner conversion requires an independently retained snapshot bound to the exact
ordinary producer and task bytes. On a copy of that verified snapshot, change
only the schema tag to 13 and validate the complete record with the owner loader
before resuming. If provenance is unavailable, restore a verified backup or keep
the task stopped.

A task still holding a session from before keeps its label, the `factory-<line>`
session lines first used or its own `factory-<task>-<8 hex>`, until that session
closes; a task holding none joins its line's.

An assignment's launch state is `launching` (intent saved, pane not yet confirmed),
`launched` (pane IDs returned) or `abandoned`. Only `factory.py abandon` sets
`abandoned`, after confirming no pane or pending session carries the launch marker;
it keeps an `abandoned` object with the operator's nonempty `reason` and UTC epoch
time `at`, has no pane IDs or result, and still counts toward its purpose's allowance.

Assignment requests retain role, goal, working directory, command and instruction
hash. New admitted assignments also contain the declared purpose, an input
snapshot and any declared dependencies. Each assignment has a nullable `result` and boolean `native_collected`, initially
false. Only `collect_codex` or `collect_claude`, after strict successful original Rex, receipt, events,
brief, repository, worktree/Git-directory and HEAD validation and immutable result
registration, sets it true. Generic `record_result` never grants collection proof.
Historical native replay requires this proof and still verifies the complete
original result/evidence against the admitted repository and retained Git objects.
States are
`launching` or `launched`, describing the effect, not completion of engineering work.
[Delivery](integration.md) adds no assignment: `delivered` records one
`<task>.<release-judgment>.delivered.json` receipt beside the task record, an
artifact rather than a second release ledger. Final acceptance is generated from
selected original native delivered-evidence reports; no model report alone
establishes delivery.
Allowance totals are generated output; no second usage ledger is stored.
Effective limits start at the immutable admission limits. Each allowance event's
`previous_limit` equals the effective limit for its correction/investigation
purpose at that position, then `additional` is added. Event IDs are unique within
allowance history; timestamps use the same finite year-9999 bound as hold events.
Malformed or missing history refuses without resetting it. Admission-free tasks
have an empty allowance history and unknown allowance totals.
Control revision is generated from the event count. A supplied expected revision
equals the event's position; `null` records a request without that precondition.
Hold values in an event are null or nonempty strings. Timestamps are finite,
nonnegative epoch seconds through year 9999; sequence comes from list order rather
than wall-clock order. Later events chain from the previous hold, and the final
event agrees with the current hold. Duplicate IDs or damaged history refuse reads.
An identical request replay returns the current record without another write,
even when a subsequent decision has changed the hold. These records trace control
effects; they do not interrupt workers or change scope, reports or allowances.

Schema 9 adds only per-assignment `native_collected` provenance. Versions 0–8
migrate with this flag false, preserving original assignments/results, admission,
selected inputs, controls, holds, allowance history and used attempts. Migration
never infers collection from a matching report or invents historical proof.
Legacy results remain available for inspection but cannot supply historical native
approval or delivery until the original released Factory and Python strictly
collect them with the original checkout, Git directory and required HEAD available. If cleanup or
later work has removed that strict original context, retained artifacts alone
cannot recover collection proof; do not backfill it or use a replacement checkout.

Schema 8 combines the earlier schema-6 provisioning owner and schema-7 allowance
owner. A schema-6 record retains its provisioning intent and gains only an empty
`allowance_events` list. A schema-7 record retains its allowance history and gains
only `provisioning: null`. Versions 0–5 gain both empty fields. Migration preserves
original admission, used attempts, control requests, holds, selected inputs and
assignment history; it grants no attempts and adopts no existing worktree.
Older-version records carrying fields their owner did not support refuse without
rewriting. Missing required fields and unsupported future versions also refuse.

The original unversioned launcher record is legacy version 0. Version 1 added
admission and holds. The owner migrates either on read, preserving requests,
launch intents, limits, holds and IDs. It adds `result: null` to old assignments,
without inventing revision-bound evidence. Old assignments can reconnect but
cannot acquire results retroactively. Admitted version 1 tasks initialize current
inputs from their recorded initial candidate. `show` reads the legacy format in memory. Version 2 added revision-bound inputs/results.
Version 3 used a Git common-directory path plus filesystem device/inode. Those
numbers can be reused after deletion and cannot establish admission continuity.
Version 4 replaces that active pin with `{common_dir, repository_id}`. The path is
absolute; the ID is a lowercase 32-character UUID hex string. Linked worktrees
share the Git-local marker described below; ordinary clones do not inherit it.
Version 5 adds `control_events`. The owner migrates versions 0–4 on read,
preserving their holds/history and adding an empty event list. It never invents
historical control requests. Existing holds without events remain valid. Version-4
consumers must update before using version-5 task files; they refuse newer gates.
Version 6 introduced nullable `provisioning` in the retained prototype. Version 7
introduced operator allowance additions on main without interpreting that
prototype's records. Both formats now migrate through the schema-9 contract above.
Older readers must update before opening schema-9 task files.
Before repository-backed mutations the owner verifies this identity and the
initial commit. Revision reads verify the marker before and after Git resolves the commit. Launch
passes the saved identity through checkout validation; `checkout_exec.py` checks
the selected candidate and marker in Rex's actual working directory before
executing any new admitted command. A refusal leaves the saved attempt available
for inspection; it never retries the command. Existing panes reconnect unchanged.

Older admissions upgrade with `repository_identity: null`, preserving scope,
holds, attempts and reports without inventing a historical pin from today's path.
Version 3's nonnull filesystem pin is retained as `legacy_repository_identity`
with its original `common_dir`, integer `device` (nonnegative) and `inode` (positive).
This optional field is inspection-only. Old tasks remain inspectable and
reconnectable, but refuse new repository-backed work. The operator must inspect
the original history and authorize a new admission; migration never resets the
old task or automatically carries its approvals forward.
Legacy records containing newer-version fields refuse migration. The loader validates
request identity and evidence references before using saved results as dependencies.
Recorded Rex identity without assignment history also refuses action. Live
connections verify the saved session label before reusing its ID.
Commands then act only on their own saved block in that session; operator splits,
renames, moves, closed panes and extra tabs never block other assignments, and a
missing block or session reports `lost`. Duplicate JSON keys or pane identities
refuse loading; pending launches cannot have pane IDs. A session window labeled
`<catalog role>-<assignment>-<8 hex>` but missing from history refuses as lost
history; other operator tab names are ignored. Malformed Rex shapes require
API compatibility inspection.
Assignment-map order preserves launch order; dependencies
must reference earlier entries. Task inputs are null only without admission, and
the investigator role and investigation purpose remain paired on reads.
Unadmitted assignments cannot carry admitted-only purpose, input or dependency
fields. New brief filenames separate task and assignment IDs with a dot; existing
records keep their original paths and frozen contents.
Create responses must match the
live session marker and pane before the launcher saves `launched`; mismatches
retain the original pending intent for reconciliation without another effect.
Session markers must match `factory-<task>-<8hex>`; window markers must match
`<role>-<assignment-id>-<8hex>`. A complete pane tuple cannot be reassigned to
another owner by swapping saved fields. Admission reads only needed defaults;
both explicit limit flags work without the defaults file.

This is a gate store under the coding policy's Stateful Artifacts migration
exception: an unsupported version or damaged gate data refuses the action with a
diagnostic. It must never be treated as an empty task permitting a fresh launch.
Newer schemas require an updated runtime. Keep existing state for recovery;
deleting it is not reconciliation. Missing records allow first launch or admission;
inspection and pause/resume of a missing task fail.

The [ready-work runner](ready-runner.md) uses these existing intents/results and
serializes launch decisions with the owner's `.execution.lock`. It adds no task
fields or migrations. No acceptance or release is implied by admission,
a saved intent, a reported result or process exit.

## Writer worktree provisioning

After admission and explicit input selection, provision one named writer checkout:

```sh
python3 -B skills/factory/runtime/factory.py --state-dir '/absolute/path/to/private-state' provision \
  --task example --id backend --path '/absolute/path/to/new-writer'
python3 -B skills/factory/runtime/factory.py --state-dir '/absolute/path/to/private-state' show --task example
```

The destination's parent must exist. The destination must be absent and outside
existing checkouts, Git directories and the task store. The branch is
`factory/<task>/<id>` and must not already exist or have an ancestor/descendant
local-ref conflict, including case variants. The API is
`provision_worktree(task_record_path, worktree_id=..., destination=...)`; callers
hold the existing execution and task locks, as the CLI does. There is one
provisioning request per task in this slice; it does not consume or restore
specialist correction/investigation attempts.

Before Git mutation, the owner atomically saves `provisioning` with `id`,
`request: {path, branch, inputs}`, a unique `owner_token`, `state: provisioning`
and `git_dir: null`. Admission supplies the immutable repository identity. Paths
are absolute with a resolved existing parent. A paused task or pending launch
blocks new provisioning. Missing legacy repository identity refuses action.
Git creates a locked worktree without checkout; its lock reason includes this
task, worktree ID and owner token. Before materializing files, the owner saves the
checkout, Git admin and reciprocal pointer inode identities in the pending intent.
The owner writes the new index and independent
regular files directly from raw blobs, preserves executable modes, verifies the
selected candidate and repository, then saves `state: provisioned` and `git_dir`.
No checkout hooks, clean/smudge filters or provider calls run. Existing source
checkouts may be dirty and remain unchanged.

Tracked symlinks, submodules, partial clones, object alternates, sparse checkout,
executable fsmonitor, redirected worktree configuration and per-worktree config
are unsupported and visibly refuse. Working-tree transformations such as CRLF
conversion are bypassed: the new checkout contains the candidate's raw bytes.
Git filename output is decoded as UTF-8 without newline conversion. Before saving
intent, a private temporary name-only tree in the destination's existing parent
checks that file and directory names remain distinct on that filesystem. Case or
Unicode aliases refuse before branch/worktree creation; the probe removes only
its own temporary directory. Source validation also rejects different Git paths
that resolve to the same physical file, including during pending reconciliation.

Repeat the exact command after a restart or lost reply. A completed request
returns the same worktree after verifying its ownership, without writing state
or resetting subsequent writer edits. A pending request can reconcile only when
the uniquely locked worktree is already complete and clean and its four identities
match the pending intent. If the original observation was never saved, the worktree,
cache and intent remain pending for owner inspection. Read-only inspection is
permitted while held. Missing, partial, dirty or conflicting
outcomes remain pending for inspection, without retry, reset, deletion or repair.
A lock marker, branch, Git directory or repository identity mismatch refuses.
Missing or unreadable ownership metadata reports how to inspect the existing
resources without retrying, resetting or deleting them.
Changed name, path, candidate or requirements revision cannot rebind the saved
request. `show` and the existing operator view expose the saved provisioning
state and generated `inputs_current`; they do not observe live checkout health.

`rebase-worktree --task TASK --onto COMMIT` refreshes a candidate whose base moved:
it saves the change since the worktree diverged from COMMIT as a private patch,
moves the worktree onto COMMIT and selects it as the task's candidate; a writer then
replays the patch and resolves any conflicts.

For an operator-authorized closed, unmerged PR, `retire-closed-pr` binds the
current PR head and branch to the original task, holds new launches, and uses
the same owner release below. It deletes only the exact local source ref after
verified checkout removal. The remote ref and original task records stay intact.

`release-worktree --task TASK` removes the provisioned worktree once the task's
work is done. Under the owner's task lock it takes the exclusive
linked Git admin lock, reconciles registered stores, checkout users and
terminal receipts, and checks for active processes. For an originally bound
checkout at the selected candidate, Factory replays the task's matching
`delivered` receipt against the original approvals. The receipt binds the exact
PR head even after a squash merge. An unheld task can then release unattended
with terminal evidence for its workers. For an abandoned reader the owner
verifies the original rejected launch and absence of a receipt and event stream.
An observed checkout or admin user blocks
removal. A missing cwd for an unrelated PID allows release to proceed.

Other releases, including closed PR retirement and recovery based on a lost
worker or reset patch, require an attended window. The operator independently
excludes checkout and cache users through readback and confirms the task at the
terminal. The task and admin locks are held while the prompt waits.

The owner checks the clean worktree, branch, marker and physical checkout,
admin and pointer identities from provisioning. A completed pre-upgrade record
without `checkout_inodes` uses the same attended command. The owner verifies
the current registration, HEAD, branch and owner lock before confirmation and
again before Git removal. An invalid or changed saved identity blocks release.
The owner takes the same Git common directory inode lock
as writer provisioning and disposable reader add/remove. Writer provisioning
takes it before saving a fresh intent. A disposable reader waits for each Git
mutation without holding the line lock. Each Git mutator inherits the lock.
Provisioning and disposable reader materialization or native execution run
outside that lock. Fresh owner release holds it continuously through Git exit,
endpoint and deregistration verification, receipt publication and directory
sync, and final exact receipt, owner record and endpoint readback. The removal
child also inherits the task and admin locks, which the owner retains through
readback.
Immediately before Git removal, the owner saves and reads back a private
`TASK.worktree-release-intent.json`. Version 1 contains `schema_version`,
`phase: removing`, the branch and the checkout witness (paths, repository,
owner marker, tip and four inode pairs). The owner uses `checkout` for an
original binding and `observed_checkout` for the attended legacy observation.
The owner rechecks the evidence and registration, then unlocks its own marker.
For normal delivered release, Git moves the checkout to the unused sibling
`.factory-release-<owner_token>`. The owner verifies the same four inode pairs,
reciprocal Git pointers, branch and tip at the new path. It checks again for
observed users of the moved checkout and admin directory, then checks the index,
raw tracked bytes and modes, and extra paths including ignored files before
asking Git to remove the moved checkout without force. Git also checks for
late edits, executable-bit changes and untracked files. A caller that creates
files at the original path keeps them. Deliberate writes at the moved path
remain possible.

On preflight failure or Git's dirty-worktree refusal, the owner verifies the
unlocked checkout and registration. It returns the moved checkout exclusively
to a vacant original path, restores the reciprocal pointer and verifies the
original binding before restoring its marker. Attended releases check and
restore the marker in place. An occupied path or interrupted move requires
inspection of the original path, its owner-token sibling, the admin directory
and the saved intent. Release requires both checkout paths to be absent and
deregistered before publishing a delivered removal receipt. If a replacement
appears during final readback, the owner withdraws its freshly published receipt.
A retry with an intact owner lock repeats the release checks and requires an
exact match to the synced intent.
If saving the intent or syncing its directory fails, Git removal does not start.
Restore owner-store access or free space, preserve any visible intent and both
endpoints, and retry the identical release.
Under the gate-store migration exception, only `release-worktree` writes the
sidecar and migrates accepted older versions on read. Version 1 has no predecessor.
Release refuses unsupported versions. For a surviving checkout, the sidecar's
presence alone retains dependent caches.

After successful Git exit and verified deregistration and endpoint absence,
release publishes the existing `TASK.worktree-release.json` completion receipt.
It uses version 2 for an original checkout and version 3 for an attended legacy
observation. This receipt takes precedence over the retained pre-removal intent.
Fresh publication requires byte-for-byte readback. Retries validate completed versions 1–3 in place,
including releases predating the sidecar. A two-link receipt requires inspection
of the original publication alias. Retry syncs the owner directory before
acknowledging a visible completion receipt.

When only intent survives and the destination is missing, release takes the
owner line's execution lock and the Git common directory lock, both nonblocking,
under the task lock. Contention returns
busy. Recovery verifies the repository, registration, endpoints and any
owner-token sibling. It saves `phase: absent`, reads it back and rechecks the
task and all paths under those locks. A repeat syncs the directory before
acknowledging that observation. Completion receipt readback also requires the
owner-token sibling to stay absent.
If saving the absence observation or syncing its directory fails, durability
is not confirmed. Restore owner-store access or free space, preserve any visible
intent and the observed endpoint state, and retry the identical release readback.
The result reports `phase: absent`, the provisioning token as `intent_id`, the
expected tip and `already_released: false`. Attribution remains unknown. A
replacement seen on readback blocks the result and stays intact.

The common directory lock serializes Factory provisioning, release certification
and recovery across lines and stores.
Another line, another store or a direct Git user can reuse the path after the
last observation. The result confers no reservation or cleanup authority.
Dependent caches retain their existing release and independent-exclusion
requirements.

Owner release leaves the branch available.
Collected writers keep their provenance after the checkout is gone.

Provisioning does not launch a writer, select new task inputs, hand off a produced
candidate, accept a task or grant merge/release authority. Select the provisioned
path explicitly in the existing assignment command.

## Repository marker

`factory.py` also owns `software-factory-repository.json` in the Git common
directory. This immutable record has exactly `schema_version: 1` and
`repository_id` (lowercase 32-character UUID hex). New explicit admissions create
it once with private file permissions and atomic no-replace publication; concurrent
admissions read the winning marker. Reads require an owner-private regular file
with one hard link and never follow marker symlinks. Task records and worker checks read it but
never repair, rotate or create it. It is identity data, not a task/approval ledger.
Git does not include it in commits, so normal clones and forks acquire their own
marker only on their own admission. Backups of the original Git directory must
preserve it; copying that entire directory also copies its identity.

Missing, damaged, duplicate-key or unsupported markers refuse repository-backed
work. Restore the original marker/access, or inspect the retained task history and
have the operator authorize a new admission. Never replace a missing marker to
repair an existing task's pin. There is no inferred migration from filesystem
identity and no automatic marker-version migration. Unsupported versions require
an updated owner. This record is a gate store under the same Stateful Artifacts
exception as task state; readers must refuse unknown/damaged records.

## Results and dependencies

Select the inputs before launching a new assignment:

```sh
python3 -B skills/factory/runtime/factory.py inputs --task example --candidate HEAD --requirements requirements-v1
python3 -B skills/factory/runtime/factory.py result --task example --id qa --candidate '<full-commit-sha>' \
  --requirements requirements-v1 --outcome approved --artifact 'evidence/qa.md'
```

Candidate references resolve to existing commits in the admitted repository.
Each new admitted launch checks that its working directory belongs to that Git
repository, is checked out at the selected candidate and has no uncommitted inputs.
This includes ignored files and directories: use a clean isolated worktree and
keep runtime state, caches and output outside that checkout. Verification clears
ambient Git overrides (preserving standard author/committer identity) so repository/worktree/index/object/config environment
settings cannot redirect the checks to another source. Verification uses absolute
Git executables from the operating system's default executable path, ignoring
inherited `PATH`. The Python exec guard disables environment and user-site startup
loading; the eventual command retains its environment. The exec consumer removes
direct routing variables from the launched command too. It preserves inherited
Git configuration and checks its keys through Git before execution. Inherited
source-routing options or damaged configuration refuse
launch; SSH, credential helpers, TLS trust and terminal prompting remain available.
Git reads bind the worktree to the actual checkout root; redirecting `core.worktree` settings and hidden index flags
(`assume-unchanged`/`skip-worktree`/`fsmonitor-valid`) refuse execution. Disable
fsmonitor for the assignment checkout. This runtime refuses repositories containing
submodules; recursive submodule input validation is not implemented.
Tracked file bytes and executable modes must match the raw candidate tree;
index timestamps are only hints. Working-tree filters that change those bytes
require a clean checkout without those transformations for this runtime.
Verification disables replacement objects and the untracked cache, so neither
can substitute the selected source or hide an added input.
The launch wrapper also receives the worktree's absolute Git directory: linked
worktrees share repository identity but cannot substitute for the assigned checkout.
Child commands force `GIT_NO_REPLACE_OBJECTS=1`, keeping ordinary Git reads bound
to the same unreplaced source used by verification.
Filesystem enumeration permits only candidate files and their implied directories,
excluding the root Git metadata entry. Empty untracked directories refuse launch
even when Git status reports a clean checkout.
This runtime requires independent regular source files. Tracked symlinks refuse
launch. Shared hard links are copied into independent regular files before launch,
without changing their aliases. Source bytes and modes must still match the
candidate. Materialize symlinked inputs into the assigned
checkout before admitting work that needs them.
Linked worktrees are supported. Reconnection does not restart or rebind existing work.
Requirements revisions are explicit nonempty identifiers; the operator must
change the identifier when the relevant requirements change. Admission defaults
the identifier to its initial Git commit. Set it explicitly before launch for
requirements versioned elsewhere. The runtime does not monitor external documents.

### GitHub acceptance

For an uncaptured revision with admitted GitHub references, the foreman supplies the
[saved triage response](../skills/factory/references/commands.md#github-acceptance-at-triage)
to `inputs --acceptance-snapshot FILE`. The installed capture command owns the versioned file. Its linked contract defines the writer and offline reader.
`PR<N>@<head>` must identify an admitted PR at that head. For a timestamp-bound
`owner/repo#N@T`, creation, the latest body edit and latest title rename must all
fall at or before T, and the named issue’s `updatedAt` must reach at least T. Later closures, labels and unrelated comments can advance
`updatedAt` while leaving acceptance current. The revision and candidate are separate
inputs. Selecting a new candidate against a saved revision reuses its original text.

To include a later GitHub owner decision, supply its snapshot on a new requirements revision with
`inputs --owner-decision 'https://github.com/OWNER/REPO/issues/123#issuecomment-456'`.
The parent issue or PR must be in the task's admission. The capture includes the selected comment,
GitHub author identity, edit time and original body alongside the issue. Reviews use
the captured decision to interpret acceptance within the authorized task. Previous
captures and reviews stay bound to their original revision. For an `OWNER/REPO#123@TIME`
revision, use a time that includes the selected comment's edit time.

Each new admitted launch puts the selected inputs into its request and role brief.
The brief also includes the admitted task goal and original acceptance references.
Reconnection uses the existing instruction hash and brief; a role/template change
does not rewrite an already-started assignment's context.
Results report one of `completed`, `approved`, `findings` or `blocked`, plus at
least one original evidence reference. These are specialist reports; registration
does not establish their correctness or satisfy the project's release gates.
The requirements revision must match the assignment. Reviews and findings must
report the candidate they assessed. `completed` may report a produced commit,
allowing implementation to return a new candidate for independent review.

Repeating the same result is safe; conflicting reports require a new assignment.
Unknown launches must be reconciled before recording a result. Changing task
inputs retains prior reports as history. `show` generates `result_current` by
comparing the reported candidate and requirements revision with current inputs.
A late report for previous inputs remains historical. Reconnecting preserves the
original assignment's inputs and never rebinds its evidence to the current task.

Add `--after earlier-id` before the start command's `--` delimiter for each required
dependency. Dependencies must name existing assignments in the same task. New
launches require each dependency to have a current `completed` or `approved`
result. Findings, blocked or stale reports cannot advance work. Referencing only
earlier assignments keeps this launch graph acyclic without a planner. These are
launch guards; no background scheduler or automatic acceptance is implemented.

Explicit read-only Claude commands use the same schema-9 assignment owner,
input invalidation, holds, dependencies, immutable results and cumulative attempt
allowances. `claude_worker.py` owns its version-1 execution artifacts; the
[receipt/event reader contract](native-providers.md#explicit-claude-assignments)
requires original artifacts for every collection or historical approval. No
additional task store or mutable approval record is introduced. Team requested
metadata uses the worker's parser without provider probes; observed model and
readiness remain unknown in that view.
