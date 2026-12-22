# Orchestrator runtime

Standard library only (Python 3.11). This document covers the execution side
of `openclaw_ecc_orchestrator`: durable run state, worktrees, runner
supervision, quality gates, conflict prediction, the merge queue, and the
OpenClaw boundary. The event and approval contract is in
[openclaw-events.md](openclaw-events.md).

## Module map

| Module | Responsibility |
| :- | :- |
| `runs.dag` | plan validation: unique ids, known dependencies, cycle report, topological layers, plan sha256 |
| `runs.store` | file backed run store: snapshot, per run lock, append only event log |
| `runs.fsutil` | atomic JSON write, durable JSONL append, flock based `FileLock` |
| `runs.state` | unit state machine and transition table |
| `runs.manager` | `RunManager`: leases, transitions, assignment, handoffs, budgets, resume |
| `runs.plan_lint` | deterministic, read only plan lint behind `lint-plan` and `create-run` |
| `runs.repair` | repair loop helpers: runner failure classification and the failure evidence for the next attempt |
| `runs.liveness` | pid liveness with zombie and pid reuse detection (Linux `/proc`, `ps` start times on macOS and the BSDs) |
| `runs.conductor` | `Conductor` facade tying one unit's lifecycle together |
| `runs.envelope` | the boundary result envelope |
| `worktrees.manager` | one branch plus one worktree per unit, root validation, safe cleanup |
| `worktrees.git` | argument list git wrapper |
| `process.supervisor` | runner processes: env allowlist, streaming, redaction, health monitoring, cancel |
| `process.health` | hang detection: progress signals, flat check streaks, health settings |
| `process.redact` | secret redaction for text and nested payloads |
| `gates.runner` | acceptance commands plus required checks, structured verification |
| `merge_queue.conflicts` | overlap prediction from declared scope and from changed files; actual diff stats; out of scope check |
| `merge_queue.dispatch` | dispatcher that never runs overlapping units in parallel |
| `merge_queue.queue` | sequential local merge queue; resolves approvals only through the broker |
| `tasks.scope` | repository relative path safety and scope glob matching |
| `worktrees.guard` | snapshot and diff of git state shared by all worktrees |
| `plugin.events` | versioned event emitter, JSONL and memory sinks |
| `plugin.approvals` | `ApprovalBroker`: bound approval requests and decision validation |
| `plugin.inbox` | file based decision inbox for non Python plugins |
| `plugin.summary` | `required_user_actions` summarizer |

## Invariants and where they are enforced

| Invariant | Enforcement |
| :- | :- |
| one unit = one branch + one worktree | `WorktreeManager.create` refuses an existing branch, path or marker |
| parallel workers never share a checkout | per unit worktree; `Dispatcher` defers overlapping scopes and re-checks under the run lock |
| no silent takeover | `assign_unit` refuses a unit owned by someone else; only `reassign_unit` changes owner and it records a handoff that the unit references |
| worktrees outside every repository and outside `.openclaw` | `validate_root` resolves symlinks, rejects the repo, any enclosing repo, and any `.openclaw` or `.git` component |
| cleanup never loses unique work | `cleanup` refuses uncommitted changes, untracked files, a detached or moved HEAD, and commits unreachable from the target branch or any remote, unless those commits are archived to a verified bundle first |
| gates block merges, warnings do not | a unit passes only when every required gate ran and exited 0; missing checks and refused commands fail |
| merges are sequential | one queue, one file lock, FIFO, compare and swap on the target ref |
| never push | no code path calls push; tests assert the remote ref is unchanged |
| approvals bound and single use | the merge queue accepts only a broker request id; `ApprovalBroker.consume` requires status `approved`, an unexpired request (injected clock), matching run, unit, action, session, plan hash and verified head, and marks it `consumed` |
| merged code is the reviewed code | verification records `head`; the review and the approval name that sha; the branch tip must equal it at enqueue and at merge |
| only declared files change | changed files outside `scope.files` fail verification and block enqueue |
| review matches the actual risk | the queue re-classifies with the actual changed files and line counts; the review must meet the resulting review tier and model family independence |
| plans and handoffs are validated | `create_run` runs `validate_work_unit` on every unit and `validate_repository_policy` on the policy; `verifying` requires a handoff that passed `validate_handoff` for the current attempt |
| runners do not touch shared git state | the conductor snapshots shared refs, config and hooks before a runner starts and diffs after it exits; any change blocks the unit |
| restart and conductor change | leases with expiry renewed while runners work, snapshot plus log replay, `resume` marks dead `assigned` or `running` units `interrupted` |

## Run store

```
<store root>/<run_id>/run.json      snapshot, replaced atomically
<store root>/<run_id>/events.jsonl  append only log, seq 1, 2, 3, ...
<store root>/<run_id>/.lock         per run flock
```

Every mutation takes the run lock, appends its events (each fsynced), then
atomically replaces the snapshot (temp file in the same directory, fsync,
`os.replace`, directory fsync) with `last_event_seq` set. Unit events carry
the full unit record, so loading is: read the snapshot, then replay any
events newer than its `last_event_seq`. If the snapshot is missing or
corrupt, the whole run is rebuilt from the `run.created` event onward. A torn
last log line is skipped on read and repaired on the next append.

## Unit state machine

```
pending -> ready -> assigned -> running -> verifying -> reviewing -> queued_for_merge -> merged
```

| From | Allowed targets |
| :- | :- |
| pending | ready, blocked, cancelled |
| ready | assigned, blocked, cancelled, needs_user |
| assigned | running, interrupted, failed, cancelled, needs_user |
| running | verifying, failed, cancelled, needs_user, interrupted |
| verifying | reviewing, failed, cancelled, needs_user, interrupted |
| reviewing | queued_for_merge, ready (changes requested), failed, cancelled, needs_user, interrupted |
| queued_for_merge | merged, failed, blocked, cancelled, needs_user |
| failed | ready, cancelled, needs_user |
| blocked | ready, cancelled, needs_user |
| needs_user | ready, cancelled |
| interrupted | ready, cancelled, needs_user |
| merged, cancelled | terminal |

`assigned` is reachable only through `assign_unit` or `reassign_unit`.
Pending units become ready automatically once all dependencies are merged.

## Leases, handoffs and resume

* A run has one lease: `{conductor_id, acquired_at, expires_at}`. Every
  mutating call names its conductor and fails unless that conductor holds an
  unexpired lease. Time comes from the injected clock.
* `transfer_lease(from, to)` is the explicit conductor handoff and records a
  `conductor` handoff entry.
* While a runner works, `Conductor.wait_unit` renews the lease every
  `lease_renew_interval` seconds of wall time and whenever half of the lease
  has passed on the injected clock. A lease that merely expired and was not
  claimed is taken back. If another conductor holds it, `surrender_unit`
  (allowed without the lease, only for the conductor recorded on the unit's
  process) moves the unit to `needs_user` with reason `lease_lost`, keeps the
  pid in the process record, and returns a `verify_worker_process` action.
* `wait_unit(timeout=...)` returning "still running", and a transient failure
  (`OSError`, `StoreError`, `TimeoutError`) while processing the result, keep
  the process handle, so the call can simply be repeated. Completed steps
  (exit record, git state check, usage) are not repeated.
* When the runner exits, `record_process_exit` marks the process record
  `finished` before anything else happens.
* `resume(run_id, conductor_id)` succeeds when the lease is free, expired, or
  already held by the caller. It records a `conductor` handoff when the holder
  changes. It examines only units in `assigned` or `running`: a unit whose
  process record is missing, finished, or dead becomes `interrupted`
  (reason `process_gone`, action `reassign_interrupted_unit`); a unit whose
  process identity cannot be verified becomes `needs_user` (reason
  `liveness_unverified`, action `verify_worker_process`); a live one is left
  alone. `verifying`, `reviewing` and `queued_for_merge` are past the runner
  and are never touched.
* `reassign_unit(unit, new_owner, reason)` works on stopped units only
  (`interrupted`, `failed`, `needs_user`, `blocked`, `ready`). It writes a
  `unit` handoff with the previous owner, state, process and workspace, sets
  `handoff_ref` on the unit, and assigns the new owner. Reviews by any past
  or present owner of the unit are refused as not independent.
* Budgets use the work unit schema names. `budget.attempts` is per tier and
  is checked on every assignment against `attempts_by_tier`;
  `budget.maximum_cost_usd` is per unit and is checked on every
  `record_usage` and again on assignment. Exhaustion of either moves the unit
  to `needs_user` with reason `budget_exhausted`. `budget.minutes` (per unit,
  all attempts) is advisory: it is never a kill and never a hard failure.
  While a runner works past it, the conductor emits `attention.required`
  with reason `long_running` once, and again at each further multiple of the
  budget; `record_usage` still accumulates `minutes_used` and reports
  `over_minutes_budget`, and the escalation controller only marks such an
  attempt `over_time_budget`. The policy's `budget.max_minutes_per_unit`
  tightens the advisory threshold the same way. Runs persisted before the
  rename may carry `max_attempts` (a total cap) and `max_minutes`; these are
  still read as deprecated aliases, but new plans using them fail
  validation.

## Plan validation, handoffs and routing

* `create_run` rejects the plan unless every unit passes
  `schemas.validate_work_unit` (unknown schema version, path traversal or
  absolute paths in `scope.files`, negative budgets, inverted tiers and so
  on), and, when the conductor has a repository policy, unless the policy
  passes `schemas.validate_repository_policy`. The policy is stored with the
  run. Two concurrent `create_run` calls with the same run id produce one
  winner; the others get an envelope with a failed `run_id_unique` check.
  The operator CLI first lints the plan against the pinned target tree and
  persists the stable finding digest, exemptions and any reviewed override.
* Runners receive `ECC_HANDOFF_PATH` and `ECC_UNIT_ID`. After the runner
  exits, `record_handoff` validates the handoff with
  `schemas.validate_handoff(handoff, unit)`; it must have status `succeeded`
  and its `commit.sha` must name the worktree head. A handoff that claims
  success with a failing command, lists files outside the scope, or is
  missing moves the unit to `failed`; a runner asking for input moves it to
  `needs_user`. `verifying` is refused without a valid handoff for the
  current attempt.
* `Conductor.assign_unit` classifies the unit (`routing.classify`), asks the
  unit's `EscalationController` for the attempt tier, picks the cheapest
  eligible certified runner with `select_runner`, and records the routing
  decision (a validated routing decision document plus runner, model,
  family, tier, risk and review tier) on the unit. Assignments through the
  plain dispatcher record the classification with no runner. Each finished
  attempt is fed back to the controller and its record is persisted, so a
  new conductor rebuilds the controller after a restart. A `stop` from the
  controller moves the unit to `needs_user` (`escalation_stopped`).
* Findings from the research-mcp M0 run `rm-m0f` (2026-10-25), fixed in
  commit `c02a6c8`, with the file and the fix for each; regression tests in
  `tests/test_m0_retro.py`:
  * M0-22, a Keychain unit, merged on an inconclusive verifier verdict,
    because ECC accepts that verdict when its own gates passed on the same
    head. In `team/review.py` a unit that needs the security reviewer (high
    risk, a `high_risk_paths` file or a security signal) now stops in
    `needs_user` (`verifier_inconclusive`) instead; other units keep the old
    acceptance.
  * M0-20 took seven attempts on six pr_reviewer rejections. In
    `runs/conductor.py`, `return_for_changes` stops the unit in `needs_user`
    (`repeated_rejections`) when the same `<role>_changes_requested` reason
    ends `REJECTION_CAP` (3) attempts in a row. The owner reads the findings
    and resumes or rescopes; `ecc resume` allows one more attempt.
  * Four retries had no cause in the retrospective: the
    `shared_git_state_changed` stops never reach the escalation record.
    `Drive.retro_table` in `team/drive.py` now lists every transition into
    `needs_user`, `failed` or `blocked`, and every review return, from the
    run's event log.
  * Every unit reported `cost_usd` 0.0, because agents rarely fill `usage` in
    their handoff. `start_unit` in `runs/conductor.py` passes `runner_usage`
    as the supervisor's `parse_stdout`, which reads Claude's
    `total_cost_usd` from the raw result line; the handoff value still wins
    when it is set.
* `Conductor.select_reviewer` re-classifies with the verified diff and calls
  `routing.select_reviewer` with the author's routing record. When no
  qualified reviewer exists for Tier 2 or high risk work, the unit moves to
  `needs_user` with reason `no_qualified_reviewer`.

## Worktrees

```
<root>/<repo name>-<hash>/<run_id>/<unit_id>             worktree
<root>/<repo name>-<hash>/<run_id>/<unit_id>.owner.json  ownership marker
<root>/<repo name>-<hash>/_archive/*.bundle              archived unique commits
```

The operator configures `<root>` (for example `~/agent-worktrees`). The
marker sits beside the worktree so it never appears as an untracked file.
Branches are named `ecc/<run_id>/<unit_id>`. Run and unit ids must match
`^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$`, may not start with a dot, and may not
contain `..`; `create_run` rejects plans with other unit ids.

Cleanup order: inspect (read only), optionally bundle the unique commits and
verify the bundle, remove the worktree (without force, except as described
under "Shared skills submodule" below), delete the branch, delete the marker.
A locked worktree fails the `worktree_not_locked` check instead of raising. The envelope's `rollback_checkpoint` names the bundle and
a restore command (a git fetch from the bundle into the branch). Every
mutating call accepts `dry_run=True` and then only reports its plan.

### Shared skills submodule

A consumer repository may carry the skills catalog as a git submodule at
`.agents/skills/shared` (skills-catalog SPEC SUB-5, SUB-10, SUB-15; DESIGN
4.2 and 4.5). `git worktree add` does not initialize submodules, so
`worktrees/shared_skills.py` does it in the harness, never in an agent:

- `init_shared_skills(worktree)` runs right after `worktree add` in the
  preflight worktree (`cli/preflight.py`), the merge check fallback and the
  merge worktree (`merge_queue/queue.py`), the verifier checkout
  (`team/review.py`) and the unit worktree (`Conductor.start_unit` in
  `runs/conductor.py`, also on a restart in an existing worktree, after the
  target is merged in), before any runner or gate starts. A failed check in a
  unit worktree sends the unit to `needs_user` with reason
  `shared_skills_failed`; the workspace stays recorded so cleanup can find it. It checks that the
  `.gitmodules` URL is exactly `https://github.com/kennylhilljr/skills-catalog.git`,
  then runs `git submodule update --init --depth 1 -- .agents/skills/shared`
  with `protocol.allow=never`, `protocol.https.allow=always`,
  `protocol.file.allow=never`, `protocol.ext.allow=never`,
  `submodule.recurse=false` and the URL pinned on the command line. A failed
  fetch is retried once with an empty credential helper and no extra auth
  header.
- `check_shared_skills(worktree)` then requires `catalog.json` in the
  submodule and a `git submodule status` line with neither `-` nor `+`. It
  fails with `submodule URL not allowed` or `shared skills missing` and
  returns the pinned catalog commit. The commit is recorded as
  `shared_skills_commit` in the preflight result, the merge queue history,
  the unit's workspace, the unit's `merge` annotation and its `team`
  annotation.
- After a unit's runner exits and before its handoff is accepted, the
  conductor runs `git -C <wt>/.agents/skills/shared status --porcelain`
  (`dirty_shared_skills`). Output, a moved submodule commit, or files in an
  uninitialized submodule folder fail the unit with
  `edit inside shared skills`: such an edit makes no diff in the parent and
  would be lost.
- `WorktreeManager.cleanup` refuses a worktree whose shared submodule has
  changed, untracked or non-regenerable ignored files (checked inside the
  submodule with explicit flags, so `status.showUntrackedFiles` and the
  parent's submodule ignore settings cannot hide them), whose submodule HEAD
  differs from the staged or committed gitlink, whose submodule stores any
  commit object (held by a branch, tag, the stash, a reflog, `ORIG_HEAD`,
  `FETCH_HEAD` or nothing at all) outside the history of any commit the
  target branch or a parent remote ever pinned there and of the catalog
  remote-tracking refs (the unit branch's own gitlink is not trusted),
  that holds any other initialized submodule, a non-empty folder at another
  submodule's path or another submodule's git directory (sibling or nested,
  including a deinitialized one), or that is locked. `archive=True` does not cover any of these. Otherwise it removes
  the worktree with a single `git worktree remove --force`, since git
  refuses to remove a worktree that holds an initialized submodule.
- `submodule` stays in `GIT_REFUSED_SUBCOMMANDS` (`gates/runner.py`), so an
  agent's gate command cannot initialize or update it.

Without an `.agents/skills/shared` entry in `.gitmodules` none of this runs.
A failed check fails the step: preflight reports a `shared_skills` check,
the merge queue item ends `shared_skills_failed` (the unit is blocked), and
the verifier step stops the unit for the owner with `shared_skills_failed`.
Unit worktrees created by `WorktreeManager.create` are not initialized yet.

## Runner supervision

* argv lists only; each runner gets its own session and process group.
* Environment: only `PATH`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ`, `TMPDIR` plus
  names the caller allowlists, plus explicit `extra_env` values. Unrelated
  credentials in the parent environment are never inherited.
* Values of allowlisted variables whose names look secret are added to the
  redactor, so a runner echoing its token cannot leak it.
* stdout and stderr are streamed line by line, redacted, then passed to the
  callback and appended to the log file.
* No wall clock limit by default. With a health configuration (the conductor
  always passes one for runners and gates), a monitor thread checks the
  process every `health.interval_seconds` and cancels the group only when it
  is hung (see [Health monitoring](#health-monitoring-instead-of-wall-clock-kills)).
  An optional hard `timeout` still exists for callers that set one
  explicitly; it is off by default and discouraged.
* stdout and stderr are read in chunks, so bytes are counted as they arrive
  even without a newline (progress bars), then split into lines.
* A hang cancel and a cooperative cancel both send SIGTERM to the group and
  SIGKILL after the grace period. When the main child exits, leftover group
  members are killed while the child is still an unreaped zombie, so the
  group id cannot be recycled underneath us.
* The exit record (`status.json`) has argv (redacted), pid, times, exit code,
  signal, timeout, cancel and `hung` flags, line and byte counts, and a
  `health` summary (last state, checks, flat streak, last evidence).

## Quality gates

Acceptance commands and required check commands arrive as strings. They are
split with `shlex.split` and executed without a shell; shell operator tokens
(`&&`, `|`, `;`, redirections) are rejected as invalid. Protected command
globs (push, hard reset, force flags, recursive delete, sudo, network tools,
publish and deploy commands, plus any configured globs) are refused before
execution. Each gate records argv, status, exit code, duration, timeout and
`hung` flags and a truncated, redacted output tail. Gate commands have no
wall clock limit either (the former fixed 600 second kill is gone): they are
health monitored with the same settings as the unit's runner, and a hung
gate gets status `hung`, which fails the gates. `passed` is true only when at least one
gate ran and every gate passed.

## Conflicts, dispatch and the merge queue

* Before dispatch: declared `scope.files` entries are compared conservatively
  (literal paths, directory prefixes, globs). The dispatcher never assigns a
  unit whose scope overlaps an active unit (`assigned` through
  `queued_for_merge`); the check is repeated under the run lock. A unit with
  an empty or missing `scope.files` means the whole repository: it overlaps
  every unit, so it only runs alone.
* After work: changed files and line counts come from a numstat `git diff`
  between the merge base and the unit branch; overlapping sets are reported.
  Files outside the declared `scope.files` globs (`*` never crosses `/`, a
  literal directory covers its subtree) fail verification with an
  `attention.required` event (`out_of_scope_changes`); they never pass as a
  warning. Verification records `head`, `changed_files`, `diff_stats`,
  `out_of_scope` and the re-classification.
* Review: `record_review` accepts an approving review only when it names the
  verified `head`, the branch tip still equals that head, and it names the
  `runner`, `model` and `tier` that produced it. The unit is re-classified
  with the actual diff; the review must reach the resulting review tier and,
  for Tier 2 or high risk work, come from a runner outside the author's model
  family (`routing.selection.review_satisfies`, the rule `select_reviewer`
  applies). Only then is a merge approval requested, bound to that head.
* The queue (constructed with the `ApprovalBroker`) accepts a unit only when
  every check passes: verification passed for that unit with a valid handoff
  and no out of scope files; the branch tip equals the verified head; an
  independent approving review names the same head and satisfies the review
  tier and family independence derived again from the actual changed files;
  and the approval request id resolves in the broker to an approved,
  unexpired request bound to the run, unit, `merge`, session, plan hash and
  head. The request is consumed on enqueue. Approval records handed in by a
  caller are never trusted; only their request id is read. Refusals emit
  `attention.required` (`out_of_scope_changes`, `review_insufficient`).
* Processing (one item at a time, under a lock): refuse if the branch tip
  differs from the verified head; predict the merge with git merge-tree (write-tree mode), falling
  back to a throwaway worktree; merge for real in a throwaway detached
  worktree under the scratch root; re-run gates on the merged tree; then
  fast forward the target locally. If the target is checked out, the fast
  forward runs in that checkout (which must be clean); otherwise the ref is
  updated with compare and swap. Nothing is pushed.
* Run state after processing: the queue saves its history record under the
  queue lock first; `Conductor.process_merge_queue` then records the `merge`
  annotation and the resulting transition in one run mutation
  (`RunManager.complete_merge`), so the run never holds one without the other.
  When that mutation fails (lost lease, crash, lock contention) the result is
  unsuccessful, keeps the merge data and rollback checkpoint, and asks for
  `ecc reconcile`. `Conductor.reconcile_merges` reads one queue snapshot,
  releases the queue lock, then under the run lock and lease moves each
  `queued_for_merge` unit with a matching `merged` record (same run, unit,
  plan hash, branch and verified head; valid `verified_head` and
  `merged_commit`; no conflicting records; not still queued) to `merged` with
  reason `reconciled_from_queue`, promoting its dependents. It never merges or
  consumes an approval, and running it again changes nothing. `ecc drive`
  calls it at start and again when a queued unit finds the queue empty
  (issue #93: rm-m1f M1-14 stayed `queued_for_merge` after the queue merged it;
  operators repair such a run with `ecc reconcile` against their configured
  state).

## Conductor facade

`Conductor` wires the pieces: `create_run` pins the base commit and
validates the plan, `assign_unit` routes and assigns, `start_unit` snapshots
shared git state, creates the worktree and starts the runner under health
monitoring, `wait_unit` keeps the lease, records the exit (emitting
`unit.completed`), checks shared git state, records usage, validates the
handoff and runs verification, `cancel_unit` cancels
cooperatively, `select_reviewer` routes the review, `record_review` enforces
independence, head binding and the review tier and requests a bound
approval, `enqueue_merge` and `process_merge_queue` drive the queue and
update unit state, and `required_user_actions` summarizes what the operator
must do. `tests/test_resume_integration.py` drives a three unit plan through
success, failure, cancellation, reassignment, conflict, budget exhaustion,
and a restart with a conductor change.

Shared git state: when `worktrees.guard` is importable (it is the default
`git_state_guard`; pass `git_state_guard=None` to disable or a pair of
callables to replace it), `start_unit` takes a snapshot before the runner
starts and the completion step diffs it after the runner exits. Allowed
changes are the unit's own branch, the branches of the run's other units
(the conductor creates them and their runners commit to them in parallel),
and target branch moves made by this conductor's own merges (the baseline of
every in flight unit is advanced only when it still shows the pre merge
commit). Remote-tracking refs (`refs/remotes/*`, including `origin/HEAD`)
are ignored: the owner's push or pull moves them. A target branch move by
anyone else is judged by its new commits: when the old tip is an ancestor of
the new one and no changed file falls inside the scope of this unit or any
active unit (an owner's README or LICENSE commit), the unit continues and
gets a `target_moved_outside_scope` note; its next merge of the target picks
the commits up. Anything else moves the unit to `needs_user` with reason
`shared_git_state_changed` and an `attention.required` event. The unit's
`notes` record `touches_scope` and `refs_only`; when only refs moved and no
scope was touched, `ecc drive` returns the unit to `ready` itself (at most
twice per unit) instead of stopping for the owner. Tampering with
another unit's branch is caught later: the queue refuses a tip that differs
from that unit's verified head.

## Health monitoring instead of wall clock kills

A task that takes a long time but completes is the desired outcome. The
conductor therefore sets no wall clock limit on runners or gates
(`runner_timeout` and `gate_timeout` default to None). A process is stopped
only when it is hung, and hang status is established by checks at regular
intervals (`process.health`).

Every `health.interval_seconds` (default 120) the monitor samples these
signals and compares each with the previous check:

| Signal | Source |
| :- | :- |
| alive | `runs.liveness` (pid identity; a zombie counts as not alive) |
| CPU | cumulative CPU time of the whole process group: `/proc` on Linux (including reaped children), otherwise `ps -A -o pid= -o pgid= -o stat= -o time=` under `LC_ALL=C` with a 5 second bound; growth below 0.1 percent of the interval is treated as idle noise |
| output | new stdout or stderr bytes |
| events | new stream events (JSON object lines) |
| worktree | digest of `git status` (porcelain v2 with the branch header, so HEAD moves count) plus mtime and size of each changed path, run through the hardened orchestrator git wrapper; only for a git checkout |
| process set | the set of live pids in the group changed |

A check is flat only if the process is alive, every signal was read and none
moved. A signal that could not be read makes the check indeterminate: it
neither counts as flat nor resets the streak, so a failing probe can never
make a busy process look hung. `health.flat_checks_for_hang` (default 5)
consecutive flat checks mean the process is hung; any movement resets the
count. A process that is no longer alive is never hung: the normal exit path
handles it.

States and events:

| Transition | Event |
| :- | :- |
| healthy to `suspected_hang` (first flat check of a streak) | `unit.health`, `attention.required` reason `suspected_hang` with the evidence |
| `suspected_hang` back to healthy (a signal moved) | `unit.health` |
| to `hung` (threshold reached) | the group is cancelled through the normal cancel path with reason `hung`; `unit.health` and `attention.required` reason `hung_cancelled` with the evidence |

`unit.health` is emitted only on a state change, never every tick. Evidence
holds numbers and flags only (CPU seconds and delta, byte and event totals
and deltas, group size, which signals moved or were unknown, the streak), no
paths, commands or output, and passes through event redaction. The runner's
last health state is also kept in the unit's `health` annotation, which
`status` shows. A hung runner moves the unit to `failed` with reason `hung`
and is fed to the escalation controller like any failed attempt, so normal
retry, escalation, reassignment or `needs_user` follows. A hung gate fails
verification.

Settings live in the repository policy (`health.interval_seconds`, 30 to
1800; `health.flat_checks_for_hang`, 2 to 20) and a work unit may override
either key in its own `health` block; both are validated at `create_run` and
in the JSON Schema files. `Conductor(health_override=...)` replaces them;
`HealthSettings.for_tests` allows intervals below 30 seconds and exists for
tests only. With the defaults a completely silent, idle process is cancelled
after about 10 minutes without any progress signal; a process that is busy
on CPU, printing, changing its worktree or starting processes is never
cancelled, however long it runs.

An operator may still configure a hard ceiling (`runner_timeout`,
`gate_timeout` in the CLI config, or the conductor arguments). It is off by
default and discouraged: it kills work that is still progressing.

## Known limitations

* Process liveness and pid reuse detection use Linux `/proc` or, on macOS
  and the BSDs, `ps` start times with one second resolution.
* Health signals follow the runner's process group. A helper that moves
  itself to another session or group is not seen by the CPU and process set
  signals (its output and worktree changes still count).
* `long_running` notices are raised at health check time, so they can arrive
  up to one `health.interval_seconds` after the budget multiple passes.
* Locks are advisory `flock` locks and assume a local filesystem.
* A merge queue dry run may write git objects (never refs) through merge-tree.
* Scope overlap matching is intentionally conservative and can defer units
  that would not actually collide.
* Protected command globs are a guard rail, not a sandbox; runners and gates
  still execute with the operator's filesystem permissions.
* The shared git state baseline lives in the conductor's memory. Branches or
  merges made by another process (another run's conductor on the same
  repository, or a person) while a runner works are reported as violations,
  which fails closed but may need an operator to confirm and resume.

## Hardening: process, worktrees, gates and runners

This section covers `process/`, `worktrees/`, `gates/`, `runners/` and
`handoffs/redaction.py`. Where it differs from the sections above, this
section is current.

### Process monitor

* Exit detection prefers `os.waitid` with `WNOWAIT`, so the main child stays
  an unreaped zombie while leftover group members are killed. When `waitid`
  is missing or raises (`NotImplementedError`, `AttributeError`, `OSError`),
  the monitor falls back to kqueue `EVFILT_PROC` with `NOTE_EXIT` (macOS and
  BSD), and then to `Popen.poll()`.
* Any exception in the monitor thread kills the process group, reaps the
  child and finishes the handle with `error` set to `monitor_failed: ...`
  (redacted). `wait()` also notices a monitor thread that died without a
  result, so it never blocks forever.
* `ProcessHandle.wait(timeout=None)` accepts a timeout in seconds and raises
  `TimeoutError` when the process is still running; waiting never kills.

### Redaction

There is one engine, `handoffs.redaction`; `process.redact` re-exports it.

| Covered | How |
| :- | :- |
| `sk-`, `sk-ant-`, `sk-or-`, `sk-proj-`, `gsk_`, `AIza`, `ghp_`, `gho_`, `github_pat_`, `glpat-`, `xox*`, `AKIA`, `ASIA`, `hf_`, JWTs, bearer credentials | prefix patterns |
| long mixed case tokens | entropy rule (hex digests up to 64 characters are kept). Inside an absolute path under a common root (`/private/`, `/var/`, `/tmp/`, `/Users/`, `/home/` and similar), each path segment is judged on its own, so macOS temp paths such as `/private/var/folders/<x>/<id>/T/tmpXXXX` stay readable while a long random segment is still masked. A credential with "/" in it is caught by also judging windows of adjacent random looking segments (mixed case base64 pieces joined by single short or non word pieces); a random window masks every piece of it, while word like, dotted, dashed and acronym heavy segments break a window |
| provider account and key ids in error bodies (`org-<hex>`, `ak-<id>`) | prefix patterns |
| `NAME=value`, `name: value`, JSON pairs with a secret looking name; `Authorization` headers; URL passwords | value rules that keep the name and mask the value |
| private key blocks | masked whole inside one text; `StreamRedactor` masks every line from BEGIN through END when a key arrives line by line |
| argv | `redact_argv` masks the value of token, password, passphrase, api key, secret, auth, cookie and similar flags in both the separate and the equals form, and `NAME=value` pairs with a secret looking name |
| literal values | `Redactor.add_secret`; the supervisor registers every `extra_env` value, whatever its variable name, for that process only |

Log lines, the line callback, `status.json`, the returned result and error
messages all pass through the process redactor. Errors never echo a value.

A CLI turn no longer reads its verdict from the log. `team.invoke.run_cli`
passes the adapter's `parse_output` to `Supervisor.run` as `parse_stdout`. The
process handle keeps the raw stdout in memory, parses it when the process ends,
redacts the string values of the parsed result with that process's redactor,
and returns them as `parsed`, which is not written to `status.json`. The raw
stdout is then dropped. Output the adapter cannot parse is a runner error
(`unparsable CLI output`), never a verdict. Before this change (commit
`fffa9f2`), 38 of the 63 Claude result lines logged in runs rm-m0b, rm-m0d and
rm-m0f were invalid JSON after masking; each became `no ECC_REVIEW line` and
counted as changes requested. The change is in
`src/openclaw_ecc_orchestrator/process/supervisor.py` (`parse_stdout`,
`ProcessHandle._parsed`) and `src/openclaw_ecc_orchestrator/team/invoke.py`
(`run_cli`); regression tests in `tests/test_invoke_raw_parse.py`. The rules
below still matter for every log line and for API turns.

Redaction should leave a JSON line parseable, so a log stays readable. The
three live findings below broke Claude's result line, and the verdict check
reported `no ECC_REVIEW line` (or `no ECC_VERIFY line`) even though the reply
had one. The name rule therefore masks a quoted value inside its quotes, and
`_benign_named_value` leaves unmasked the values that cannot be credentials:
JSON structure tokens, `null`, `true` and `false`, and numbers on counter
fields (names ending in `count`, `limit` or `tokens`). These values may
carry the brackets that close their object or array, as in
`"thinking_tokens":15327}`.

Live findings: rm-m0b (2026-10-22) lost a verifier verdict to
`"session_id":[REDACTED]` and `"thinking_tokens":[REDACTED]` written over
`null`. The rm-m0d plan check (2026-10-23) stopped with
`plan_check_failed: reviewer output unusable: no ECC_REVIEW line`. Claude CLI
had started writing a number for `thinking_tokens`, and `_NUMBER_RE` in
`src/openclaw_ecc_orchestrator/handoffs/redaction.py` did not accept the
closing `}`, so the number and the brace were both masked. The fix (commit
`a4a7d79`) lets `_NUMBER_RE` end in `[}\]]*`, the same allowance
`_JSON_LITERALS_RE` already had. Regression test:
`JsonLineTests.test_counter_closing_an_object_stays_json` in
`tests/test_redaction_engine.py`.

In run rm-m0f (2026-10-23), M0-20 used up six attempts on reviews that read
`no ECC_REVIEW line`, though the last reviewer had approved. Inside Claude's
result string the quotes are escaped. For `SecretState.INVALID = \"invalid\"`
and `test_secrets.py:62\"`, the name rule took the backslash before the quote
as an unquoted value and masked it, so the quote ended the JSON string. The
fix (commit `fff89ae`) is in the same file,
`src/openclaw_ecc_orchestrator/handoffs/redaction.py`: the first rule of
`_VALUE_RULES` now accepts a value in escaped quotes (`\"...\"`) and a name in
escaped quotes, and `_redaction_spans` masks inside the escaped quotes and
leaves the trailing backslash of an unquoted value outside the mask. Values in
escaped quotes, such as `\"api_key\": \"...\"` inside a JSON string, were not
masked before and are now. Regression test:
`JsonLineTests.test_escaped_quotes_inside_a_json_string_stay_escaped`.

### Orchestrator git

`worktrees.git.run_git` is the only way the orchestrator runs git. It passes
a minimal environment (`PATH`, `HOME`, `LANG`, `TMPDIR`, `USER`, `LOGNAME`,
names allowlisted through `env_allow` or `set_git_env_allow`, never a
`GIT_*` name) plus `LC_ALL=C`, `GIT_CONFIG_NOSYSTEM=1`,
`GIT_TERMINAL_PROMPT=0` and `GIT_OPTIONAL_LOCKS=0`. Every command starts with
`-c` overrides: `core.fsmonitor=false`, `core.hooksPath=/dev/null`, an empty
`core.sshCommand`, `credential.helper` and `core.askPass`, and
`protocol.ext.allow=never`. A worker that plants an fsmonitor or hook in
shared config therefore cannot run code inside orchestrator git calls.

### Shared git state guard

A unit worktree shares refs, config, hooks and objects with the repository.
`worktrees.guard` detects worker changes to that shared state:

```python
snapshot_shared_git_state(repo_path) -> dict
diff_shared_git_state(before, after, allow_refs=()) -> list[str]
```

The snapshot records the main worktree HEAD, every ref under `refs/heads`,
`refs/tags`, `refs/remotes` and `refs/replace`, digests of `packed-refs`,
the shared `config` and `config.worktree`, `info/attributes`, `info/exclude`
and `objects/info/alternates`, digests of risky config keys (for example
`core.fsmonitor`, `core.hooksPath`, `alias.*`, `include.*`, `includeIf.*`,
`credential.*`, `remote.*.url`, `url.*.insteadOf`, `filter.*`,
`diff.external`, `gpg.program`), and a listing digest of `hooks/`. The diff
returns readable lines such as `ref moved: refs/heads/main a1b2 -> c3d4`,
`risky config added: config:core.fsmonitor` or `hook added: hooks/post-merge`.
Config values are never echoed. `allow_refs` takes full ref names, globs, or
branch names (the unit branch is usually the only one); remote-tracking refs
are always allowed. `target_move_paths(repo, old, new)` lists the files a
branch move changed, or returns None for a rewrite, and `refs_only(changes)`
says whether a diff holds nothing but ref moves. Take the snapshot
before the runner starts and diff after it exits; any line is a violation.
Worker set filter drivers would run during a later checkout of the unit
branch, so a non empty diff must stop the unit before its branch is merged.

### Cleanup of ignored files and detached HEAD work

`WorktreeManager.cleanup` also treats as unique work:

* gitignored files (from `git status` with the ignored option), except regenerable caches
  such as `__pycache__`, `*.pyc`, `.pytest_cache`, `.mypy_cache` and
  `.ruff_cache`. Without `archive=True` they block cleanup; with it they are
  written to an `ignored.tar.gz` tarball named after the run, unit and tip beside the bundle,
  verified, and a `tar` restore command is returned.
* commits the worktree HEAD visited (current detached HEAD and HEAD reflog)
  that no branch, tag or remote reaches and that were never the unit branch
  tip. They block cleanup; with `archive=True` they go into the bundle under
  `refs/ecc-archive/<run>/<unit>/detached-head` (or `orphan-<sha>`), and the
  temporary refs are deleted again afterwards.

### Gate command policy and environment

`gates.runner.check_command_policy(argv, extra_globs, allow_wrappers)` is
allowlist first and returns a refusal reason or None:

| Refused | Detail |
| :- | :- |
| shells and wrappers | `sh`, `bash`, `zsh`, `dash`, `fish`, `env`, `xargs`, `eval`, `exec`, `sudo`, `nohup`, `time`, `nice`, `command`, `busybox`, `timeout`, `xcrun`, `sandbox-exec` and similar, matched case insensitively on the basename, unless `repo_checks["allow_wrappers"]` lists them; the inner command of an allowlisted wrapper is checked again |
| shell control sequences in any argument | `;`, `&&`, `||`, `|`, backticks, `$(`, `${`, redirections, newlines; the inline program of `python -c`, `node -e` and similar is code and exempt |
| git | only read only subcommands run; `push`, `remote`, `config`, `update-ref`, `credential`, unknown subcommands (possible aliases) and any `-c` outside a small safe set, such as `alias.*`, are refused |
| recursive delete | `rm` with any recursive spelling (`-r`, `-R`, combined short flags, the long recursive option or its prefixes); `find` with delete or exec actions |
| protected globs | the default list plus configured globs, as a final guard rail |

Gates inherit `HOME` (plus `env_allow`) and get `TMPDIR` set to a fresh per
unit directory under `tmp_root` (default: the system temp dir), removed after
the gates finish.

### Runner and probe environment

Certification probes run each step with `runners.base.minimal_env`: `PATH`,
`HOME`, `USER`, `LANG`, `TERM`, `TMPDIR` plus the adapter's declared
`credential_env` names. Each step gets its own process group; on timeout (a
bound on certification probes only, never on unit runners) the
group receives SIGTERM, then SIGKILL after `KILL_GRACE_SECONDS`. Claude and
Codex adapters declare `HOME` by default because on macOS both CLIs find
their login through it; pass `adapter.env_allow()` as the supervisor
allowlist for unit runners. Details are in [runners.md](runners.md).
