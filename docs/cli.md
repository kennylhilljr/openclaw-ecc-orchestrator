# Operator CLI

One command drives the runtime from a shell:

```
python3 -m openclaw_ecc_orchestrator <subcommand> [options]
ecc-orchestrator <subcommand> [options]
```

`ecc-orchestrator` is the console script declared in `pyproject.toml` under
`[project.scripts]`. Both forms call `openclaw_ecc_orchestrator.cli.main`.
The CLI uses the standard library only and builds everything on the public
runtime APIs (`RunManager`, `Conductor`, `MergeQueue`, `ApprovalBroker`,
`DecisionInbox`, `JsonlEventSink`, `WorktreeManager`, `run_gates`,
`summarize_required_user_actions`).

**Option names in this document.** Every option is written here without its
two leading hyphens. On the command line each one takes the usual long
option prefix: the option shown as `json` is typed as two hyphens followed by
`json`, `dry-run` as two hyphens followed by `dry-run`, and so on. The help
option of any subcommand lists them in full.

## Subcommands

| Subcommand | Kind | What it does |
| :- | :- | :- |
| `create-run` | gated | validate a plan (`plan`, `run-id`) and create a run pinned to the target branch tip |
| `lint-plan` | read only | lint a plan against the pinned target tree and print stable findings and their digest |
| `plan-check` | read only, paid | run the architect's milestone-start plan check on a plan file without creating a run; the verdict is cached by plan sha in `<state_dir>/plan-checks/`, findings exit 1, and `drive` skips its own check when the run's plan already passed |
| `status` | read only | runs, or one run's units with state, tier, runner, attempts, budget use, last runner health, pending approvals and `required_user_actions` |
| `dispatch` | gated | route, assign, create the worktree, run the runner, validate the handoff and verify; the unit ends in `reviewing` on success |
| `verify` | gated | re-run the gates in the unit worktree and check head, cleanliness and scope; changes no run state |
| `review` | gated | record an independent review; an approving review requests a merge approval bound to the verified head |
| `drive` | gated | deliver a milestone with the agent team (TEAM-DELIVERY-v2): the architect checks the plan first; then until every unit is merged it dispatches ready units (failed ones come back through the repair loop), runs `team-review` on units in review and processes the merge queue; at the end the architect's drift check, the delivery lead's retrospective and a pair of product owners from different providers decide; the product report goes to `<state_dir>/reports/`. It stops only when a unit needs the owner (with the delivery lead's diagnosis), when no step makes progress, at `max-cost-usd` (default the policy's total budget) or `max-hours`, or on a product rejection; run it again to continue. `agent <id>` attributes the run to an OpenClaw agent for its monthly cap |
| `team-review` | gated | run the agent team on a unit in `reviewing` (TEAM-DELIVERY-v2): the PR reviewer, plus the security reviewer, architect or designer when the diff calls for them, then the QA verifier in a throwaway checkout; each role rotates across the certified providers. Changes requested or a failed verification return the unit to the coder (`ready`); with `merge_approval` `agents` in `.orchestration/team.json` the agents approve the merge and the queue merges it after re-running the gates; with `human` the approval waits for the owner as before. A top-level `personas` map in `team.json` (role to name, for example `{"pr_reviewer": "verifier", "coder": "implementer"}`) puts the repository's persona file `.claude/agents/<name>.md` (read from the main repository, front matter removed) at the head of that role's prompt; `coder` and `steward` are accepted besides the team roles, and `drive`, `team-review` and dispatch fail when an assigned persona file is missing |
| `merge` | gated, destructive | enqueue the reviewed unit (consuming its merge approval) and process the queue until it is merged |
| `cleanup` | gated, destructive when it archives unique work | remove a stopped unit's worktree and branch |
| `resume` | gated | send a unit in `needs_user` or `failed` back to `ready`, keeping its worktree, attempt history and last failure |
| `reconcile` | gated | repair run state from the merge queue history (`run-id`): a unit still in `queued_for_merge` that the queue recorded as merged moves to `merged` with reason `reconciled_from_queue`; no ref moves and no approval is used |
| `approvals list` | read only | pending approval requests |
| `approvals approve` | gated | approve a request through the decision inbox |
| `approvals reject` | gated | reject a request through the decision inbox |
| `approvals process-inbox` | consumer | validate and apply the decision files OpenClaw wrote into the inbox, once or as a standing processor (`watch`); `dry-run` changes nothing |
| `events tail` | read only | print the event log; `since-seq`, `run-id`, `limit`, `follow` with `interval` and `max-polls` |
| `doctor` | read only | local self checks |
| `catalog-refresh` | writes the catalog snapshot | fetch the live model catalogs of the API providers (`providers`, default Gemini and Groq) into the configured `catalog` file (or `out`); run it through `bin/with-keychain-secrets` so the keys come from the Keychain |
| `preflight` | throwaway worktrees only | round trip through every certified coding runner: the real unit prompt, command line, environment and permissions must write a file, commit, run the gate commands (the uv version and a short git status), and write a schema valid handoff to the real handoff path; the orchestrator then runs a gate command; worktrees and branches are removed (`keep` keeps them); `runner` checks one |
| `review-plan` | writes review records only | print a plan and its hash; with `approve` write a review record |

Gated subcommands are the mutating ones. Each accepts `dry-run`, `json`,
`verbose`, `backup-dir <path>`, `yes` and `review-id <id>`.

## Output and exit codes

With `json` every command prints one envelope:

```json
{
  "ok": true,
  "operation": "dispatch",
  "changed": true,
  "checks": [{"name": "plan_hash_stable", "ok": true, "detail": "..."}],
  "warnings": [],
  "required_user_actions": [],
  "rollback_checkpoint": null,
  "data": {"plan": {}, "plan_sha256": "..."}
}
```

Without `json` a concise human summary is printed: a status line,
operation specific lines, failed checks, warnings, required user actions and
the rollback checkpoint. `verbose` adds every check and the data, and streams
runner output lines to stderr during `dispatch`. `events tail` with `follow`
and `json` prints one event per line instead of an envelope, and so does
`approvals process-inbox` with `watch` (one envelope per line, see below).

| Exit code | Meaning |
| :- | :- |
| 0 | ok |
| 1 | the operation failed (a check failed, a plan changed, the operator declined) |
| 2 | usage error: bad options, invalid identifiers, path traversal, a bad config file, `yes` without `review-id` |
| 3 | an approval or another user action is required; `required_user_actions` says which. `approvals process-inbox` also exits 3 when another processor already holds the inbox lock |

A read only command that succeeds exits 0 even when it reports required user
actions (for example `status` listing a pending approval).

**Redaction.** Every printed string passes through the runtime's redaction
engine (`handoffs.redaction`): envelopes through `redact_obj`, human lines,
prompts, progress lines and usage errors through `Redactor.redact`. Values
stored under secret looking keys are masked, which includes `session_id`
inside nested runtime records; listings therefore show the session of an
approval request as `requesting_session`. Plan hashes are computed over the
unredacted plan, so a printed plan is not guaranteed to hash to the printed
value when it contained something secret looking.

## Configuration

Sources, highest priority first: options, the JSON file named by `config`,
runtime defaults. Paths in the config file are resolved relative to the
file's directory; paths given as options relative to the working directory.

| Config key | Option | Default |
| :- | :- | :- |
| `state_dir` | `state-dir` | `$XDG_STATE_HOME/openclaw-ecc-orchestrator`, else `~/.local/state/openclaw-ecc-orchestrator` |
| `worktree_root` | `worktree-root` | `$XDG_DATA_HOME/openclaw-ecc-orchestrator/worktrees`, else `~/.local/share/openclaw-ecc-orchestrator/worktrees` |
| `repo` | `repo` | the working directory |
| `target_branch` | `target-branch` | `main` |
| `policy_file` | `policy-file` | `<repo>/.orchestration/config.yaml` when it exists, else no policy |
| `event_log` | `event-log` | `<state_dir>/openclaw-events.jsonl` |
| `decision_inbox` | `decision-inbox` | `<state_dir>/decisions` |
| `certifications` | `certifications` | none (no runner is certified, so assignment fails closed) |
| `catalog` | | none (API runners then cannot resolve a model) |
| `repo_checks` | | none: `{"required": [...], "commands": {"name": "command"}}` |
| `conductor_id` | | `ecc-cli` |
| `lease_ttl` | | 300 seconds |
| `runner_timeout`, `gate_timeout` | | none: no wall clock limit. Optional hard ceilings in seconds; discouraged, because health monitoring (`health` in the repository policy) already stops hung processes and a ceiling kills work that is still progressing |
| `approval_ttl`, `review_ttl` | | 3600 seconds each (merge or cleanup approvals; review records) |
| `tier_costs` | | none: `{"0": 0.05, "1": 0.5, "2": 2.0}` for the escalation controller |

Defaults are derived at run time from `HOME` and the XDG variables of the
invoking environment; no personal path is built in. Unknown config keys are a
usage error.

Other state lives under the state dir: `runs/` (run store), `approvals.json`
(broker), `merge-queue.json`, `reviews/` (review records), `logs/` (runner
and gate logs). The merge queue scratch root is `<worktree_root>/_merge-scratch`.

**Path rules.** Every path, from an option or the config file, is refused
when it contains a `..` component or a NUL byte, before anything resolves
it. The state dir, event log and decision inbox must not be inside the
repository, a `.git` directory, any `.openclaw` directory or `~/.openclaw`.
The worktree root must pass `worktrees.manager.validate_root` (outside every
repository, no `.openclaw` or `.git` component). The backup dir follows the
state dir rules. Run, unit, review and request ids must match
`^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$`, must not start with a dot and must not
contain `..`.

**Policy file limitation.** `.orchestration/config.yaml` is parsed with
`schemas.load_repository_policy`, which reads JSON only. Write it as JSON
compatible YAML (any JSON document is valid YAML 1.2). Real YAML syntax such
as `key: value` lines is rejected (`policy_valid` fails). The policy is
validated at `create-run` and stored with the run; later commands use the
stored policy, never the file. Every check the policy lists in
`required_checks` is added to the configured `repo_checks`, so a config
cannot drop a policy check; a required check without a configured command
fails the gates.

**Certifications.** `certifications` names a JSON list (or
`{"records": [...]}`) of runner certification records, or a certification
run summary (`{"results": [{"record": ...}]}`, as written by
`runners.certify` (its out option) and copied to `cert-latest.json` by
`bin/recertify-weekly`). Only valid,
unexpired, `certified` records for known runners survive
(`runners.registry.certified_runners`).

## Plans and hashes

Every gated subcommand first builds a plan: a deterministic JSON document
(no timestamps) that records the operation, its arguments, the relevant
state (unit state, verified head, branch and target tips, approval status,
queue contents, the predicted routing and the exact runner argv), the
resolved context (state dir, repository, target branch, conductor id, event
log) and the backup dir. The plan hash is the SHA-256 of its canonical JSON
(`plugin.approvals.plan_digest`: sorted keys, compact separators, ASCII).

* `dry-run` prints the plan and hash and changes nothing: no state file, no
  lock file, no git ref, no worktree, no backup. The tests compare the state
  dir, the worktree root, every git ref, the worktree list and HEAD before
  and after each gated subcommand's dry run. The merge queue's own dry run
  may write git objects through merge-tree; the CLI dry run does not call it.
* Before executing, the command takes the run lease where it changes run
  state (`dispatch`, `review`, `merge`), rebuilds the plan and refuses with
  `plan_hash_stable` failed if the hash differs from the one that was
  confirmed or approved.

## The confirmation gate

A gated subcommand executes only through one of these paths.

| Plan | Allowed through |
| :- | :- |
| non destructive | an interactive confirmation on a TTY (`y` or `yes`), or `yes` with `review-id` naming a valid review record |
| destructive | an approval admitted through the `ApprovalBroker`, or (cleanup only) an interactive confirmation where the operator types the word `yes`. The `yes` option is ignored with a warning |

Without `yes`, on a TTY the plan and its hash are printed to stderr and the
operator is asked. Not on a TTY the command refuses: exit 3, `ok` false,
`operator_confirmed` failed and a `confirm_plan` required action carrying the
plan hash. `yes` without `review-id` (and `review-id` without `yes`) is a
usage error.

**Destructive plans.** Every merge is destructive. A cleanup is destructive
when it archives unique work (unmerged commits, detached HEAD commits or
ignored files go into a bundle or tarball) before removing the worktree and
branch. A cleanup with unique work and no `archive` option is refused
outright with an `unmerged_work` action.

* `merge` proceeds only when the unit's merge approval, requested by
  `review`, is approved, unexpired and bound to the run, unit, `merge`
  action, run plan hash, review session and verified head
  (`ApprovalBroker.usable`); the queue consumes it on enqueue. Otherwise it
  exits 3 with an `approve` (pending), `reverify_and_reapprove` (rejected,
  expired or consumed) or `record_review` (no approving review) action. An
  interactive yes cannot replace the broker approval, because the queue
  accepts nothing else.
* A destructive `cleanup` on a TTY asks for the word `yes`. Not on a TTY it
  needs `session`: the first call creates a broker request for action
  `cleanup` bound to the run, unit, cleanup plan hash, session and branch tip
  and exits 3 with an `approve` action naming the request id. After
  `approvals approve`, the same cleanup with `approval-request <id>` and the
  same `session` consumes the approval (`ApprovalBroker.consume`) and runs.
  A changed plan changes the hash, so the approval no longer binds.

## Review records

`review-plan [approve operator <handle> session <id> [review-id <id>]] <subcommand> [args]`
builds the plan of the inner subcommand exactly as that subcommand would
(options such as `config` belong to the inner command; an end of options
marker before the inner subcommand is accepted). Without `approve` it prints
the plan and hash and writes nothing. With `approve` it writes
`<state_dir>/reviews/<review_id>.json`:

| Field | Value |
| :- | :- |
| `schema_version` | `"1.0"` |
| `review_id` | the record id (generated as `rev-<hex>` unless given) |
| `operation` | the gated operation, for example `dispatch` or `approvals.approve` |
| `plan_sha256` | SHA-256 of the exact plan |
| `destructive` | always `false` |
| `approved_by` | the `operator` handle |
| `session` | the `session` id |
| `approved_at`, `expires_at` | ISO 8601 UTC; `expires_at` is `approved_at` plus `review_ttl` |
| `plan` | the redacted plan, for audit |

Destructive plans are refused (`plan_not_destructive` failed, exit 1) and no
record is written. Using a record with `yes` checks: the file exists and was
not consumed, `schema_version` is `"1.0"`, `review_id` and `operation`
match, `plan_sha256` equals the recomputed plan hash, `destructive` is
exactly `false`, `approved_by` and `session` are valid handles, `approved_at`
is not in the future and the record has not expired. Any failure exits 3 with
a `review_plan` action. On success the record is moved atomically to
`reviews/consumed/` before execution, so it authorizes one run only.

## Operator identity

Identity is never inferred: not from `USER`, `LOGNAME`, git configuration or
the operating system. `approvals approve` and `approvals reject` require
`operator` and `session`; `review-plan approve` requires both too. Handles
must match `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$` (so an email address is
refused) and must not look like a secret.

## Approvals

`approvals approve <request_id>` builds the decision from the pending
request's binding (run, unit, action, plan hash) plus the operator's own
`session` and `operator`, writes it into the decision inbox (write to a
temporary name, then rename) and processes the inbox through
`DecisionInbox.process`, which resolves it with `ApprovalBroker.resolve`.
Every broker check applies: known request, still pending (so a replay fails
with `request_pending`), not expired, and run, unit, action, plan hash and
session equal to the request (a different session fails with
`binding_matches`, is audited and does not consume the request). The head
sha is bound by the runtime when the request is created and checked when the
approval is used; a decision that names a different `head_sha` is refused
(`head_sha_matches`). Other decision files waiting in the inbox are processed in
the same pass and reported as a warning. `approval.resolved` is emitted with
`decided_by`.

## Standing inbox processor

`approvals process-inbox` is the runtime's consumer of the decision inbox.
The OpenClaw plugin writes one decision file per approval into the inbox
(`decision_inbox`); this subcommand validates and applies them. It decides
nothing and never approves on its own: every file goes through
`DecisionInbox` and `ApprovalBroker.resolve`, the same path as `approvals
approve` and `approvals reject`. All broker checks apply: known request,
still pending (single use), not expired, run, unit, action, plan hash and
session equal to the request, a `head_sha` (when the decision names one)
equal to the head bound to the request, a valid `decision` and a non blank
`decided_by`. There is no `operator` option: the identity is the decision
file's `decided_by`, written by OpenClaw, and a file without it is refused.
A refused decision is audited and does not consume the request. Each
applied decision emits `approval.resolved`, emitted by the broker exactly as
for `approvals approve`.

| Mode | Options | Behavior |
| :- | :- | :- |
| once | (none) | process every pending file once, print one envelope, exit |
| watch | `watch`, `interval <seconds>` (0.5 to 60, default 2), `max-passes <n>` | poll the inbox every interval until SIGTERM or SIGINT (or after `max-passes` passes); the file in progress is finished before exiting 0 |
| dry run | `dry-run` | list the pending files and what would happen to each (`would`: `apply` or `refuse`, with the failed checks); takes no lock and changes nothing |

`interval` and `max-passes` without `watch`, and `dry-run` together with
`watch`, are usage errors (exit 2).

**Output.** Once and dry run print the standard envelope; `data` holds
`files` (one summary per file: `file`, `ok`, `outcome` or `would`,
`request_id`, `decision`, `decided_by`, `failed`), the counts `applied`,
`refused` and `errors`, the `inbox` and the lock. With `watch` and `json`
the processor prints one envelope per line: `data.event` is `started`,
`file` (one per processed file), `error` or `stopped` (with the reason, for
example `SIGTERM`, and the totals). Without `json` it prints one concise
line per event. Everything printed passes through the redaction engine, so
a secret planted in a decision file is never echoed.

**Exit codes.** 0 when the pass completed (refused decisions are reported,
they are not a processor failure) and after a clean stop in watch mode; 1
when processing a file raised an error in once mode; 2 for usage errors; 3
when another processor holds the lock.

**One processor per inbox.** The processor holds an advisory `flock` on
`<state_dir>/inbox-processor-<digest>.lock` (the digest is derived from the
inbox's real path; the lock is never inside the inbox) for as long as it
runs. A second processor for the same inbox exits 3 at once with
`processor_lock_acquired` failed and an `inbox_processor_running` action
naming the holder's pid; in watch mode it exits immediately too. `doctor`
reports whether the lock is held (`inbox_processor`), without creating
anything. `approvals approve` and `approvals reject` may run while the
processor does: each file is claimed with its own `flock` while it is
processed, so exactly one consumer handles it, and the command reads the
recorded result when the processor took its file first.

**Crash safety and robustness.** A file moves into `processed/` only after
the broker has persisted its state and the `<name>.result.json` envelope is
written. After a crash between the broker resolve and the move, the next
pass resolves the file again; the broker refuses it as already resolved
(`request_pending`), that refusal is recorded and the file moves, so a
decision is never applied twice. Malformed JSON, files over 64 KiB, non
objects and symlinks are refused into `processed/` with a reason; files that
vanish or appear mid scan are skipped or picked up by the next pass. An
exception while processing one file is reported (redacted) and the loop
continues; in watch mode a file that fails 3 times is set aside into
`processed/` with `processing_error`, without being resolved.

**Running it as a standing service.** The standing processor is
`approvals process-inbox` with `watch`, `interval 2` and `json`, plus
`state-dir` and `decision-inbox` (or a `config` file) naming the same
directories the plugin uses. With the defaults these are
`$HOME/.local/state/openclaw-ecc-orchestrator` (or the XDG state home) and
its `decisions` subdirectory; the options may be omitted when the defaults
apply, but the processor must consume the directory the plugin's `inbox`
names. On macOS it typically runs as a launchd agent; the agent's plist
lives in `integrations/launchd/`.

## Subcommand notes

* **Repair loop** (TEAM-DELIVERY-v2 section 5). A failed attempt records
  `last_failure` (reason, evidence the orchestrator saw: gate output tails,
  handoff errors, files, the runner's final message) and, when the unit's
  escalation controller allows another attempt, returns the unit to `ready`
  with reason `retry:<reason>`. The next `dispatch` reuses the worktree and
  branch, so earlier commits stay, and appends a failure brief (at most 6,000
  characters) to the prompt. A runner that exits cleanly with a missing or
  malformed handoff first gets one handoff only repair turn (not an attempt;
  `handoff_repair_turns` in `.orchestration/team.json`, default 1); a handoff
  whose problem is the work itself (claimed success with a failing command,
  files outside the scope) never gets one. A runner that is not signed in,
  missing or older than certified, or denied a tool goes to `needs_user`
  with the exact fix and does not charge the budget. `status` shows each
  unit's `last_failure`.
* **Team roles on API providers.** Gemini and Groq personas read
  their keys from the environment (`GEMINI_API_KEY`, `GROQ_API_KEY`); Kimi
  is retired; run `team-review` through `bin/with-keychain-secrets` so
  the keys come from the Keychain. The repository policy needs
  `model_preferences` for those providers and the catalog for model ids. The
  per turn cost cap applies only to per token prices from the catalog;
  configured `runner_costs` for the subscription CLIs are routing weights.
  Rotation state and per role turn counts live in
  `<state_dir>/team/<run_id>.json`; each unit's verdicts are in its `team`
  annotation.
* `lint-plan plan <file>` is read only. It checks DAG relationships,
  unordered overlapping scopes, acceptance paths against the pinned target
  tree, configured generated-file couplings, transitive capability
  requirements and structured exemptions. Findings are sorted before their
  SHA-256 digest is computed, so equivalent input produces the same review
  artifact. Active findings return a failed envelope and exit code 1.
* `create-run` requires `run-id` and `plan` (a JSON file holding
  `{"units": [...]}` or a list of work units; duplicate keys are refused).
  The plan pins the target tip as the base commit and refuses active lint
  findings. `allow-lint-findings` is an explicit override: its boolean,
  finding count and digest, plus applied exemptions, are included in the
  command plan reviewed by `review-plan` and persisted in run metadata.
  The run also records the plan file's path and sha256. `replace` swaps the
  plan of the existing run `run-id` and keeps the id, as long as no unit has
  left `pending` or `ready`; once one has, create a new run instead. The
  replaced plan's sha is kept in `metadata.replaced`.
* `plan-check plan <file>` runs the check `drive` runs at milestone start (the architect, rotating
  across certified providers) against the target branch tip, with a prompt that asks for one
  exhaustive pass over named categories: missing scope, missing `depends_on`, symbols or tables
  used before any unit creates them, composition wiring nobody owns, shared harness or CI steps a
  unit cannot change, and plan text that contradicts an approved design. The result is cached by
  plan sha, so checking an unchanged plan again costs nothing; `refresh` asks again. Fix, check,
  repeat, then `create-run`; a clean cached result for the run's plan sha replaces the drive's
  own paid check.
* `dispatch` works on a `ready` unit whose scope does not overlap an active
  unit. The plan predicts the routing the conductor will choose (classify,
  the escalation controller rebuilt from the persisted record,
  `select_runner` over the certified runners) and the runner command: the
  selected coding CLI adapter's `build_invocation` with a deterministic
  prompt, the model, the worktree and a writable run, plus the adapter's
  environment allowlist. API runners are not launched by the CLI (exit 3).
  If the actual assignment differs from the plan, the unit goes to
  `needs_user` with reason `routing_changed_since_plan`. `worker` overrides
  the owner id. Interrupting the command cancels the runner cooperatively and
  leaves the unit `failed` (retryable).
* **Test runner override.** `runner-command-json '<JSON argv>'` replaces the
  registry command, and is honored only together with `allow-test-runner`;
  without it the command is a usage error. The value must be a non empty
  JSON list of strings. It exists for tests and local rehearsals; the plan
  records `"source": "test_override"`, so a review record for a registry
  command never matches an overridden one.
* `verify` needs a unit in `verifying` or `reviewing`. It runs the gates
  with the same repository checks and command policy as the conductor,
  checks that the branch tip and worktree HEAD equal the verified head, that
  the worktree is clean and that the diff stays inside `scope.files`. It
  records nothing in the run.
* `review` requires `reviewer`, `runner`, `model`, `tier`, `verdict`,
  `head` and `session`; the conductor enforces independence, head binding,
  the review tier and model family independence for the actual diff. An
  approving review prints the merge approval request id.
* `merge` processes queue items ahead of the unit first (they were approved
  when enqueued) and reports them in `processed_before`. Nothing is pushed.
  The rollback checkpoint carries the previous target commit and the
  `update-ref` command that restores it.
* `resume` replays the unit's attempts through the escalation controller under the
  current policy and refuses when no attempt is left; the next dispatch then
  repairs with the last failure (for example a reviewer's findings) in its brief.
  A unit whose code passed but whose team review stalled goes back to `reviewing`.
  With the extra attempts option (1 to 3) the owner grants more attempts: they are
  recorded on the unit as `budget_grant`, held in reserve and spent where the unit
  would otherwise stop. The plan and its hash stay as approved.
* `reconcile` closes the window between the merge queue saving its history
  record and the run update that follows it (a crash, a lost lease or lock
  contention left rm-m1f unit M1-14 in `queued_for_merge` after the queue
  merged it). A merged record counts only when its run, unit, plan hash,
  branch and `verified_head` equal the run id, the unit, the run's plan hash,
  the unit's branch and its verified head, and `verified_head` and
  `merged_commit` are commit ids; the merged commit may differ from the
  verified head (a merge commit). Records that disagree on the merged commit,
  units still queued and units in any other state are left alone and listed
  under `rejected`. The plan lists the units it would move; the evidence is
  checked again under the run lock when it runs. Running it again changes
  nothing. `drive` runs the same step at start, before the plan check, and
  stops with `reconcile_failed` when it cannot. A merge whose run update fails
  exits 1 with the `run_state_updated` check failed and a `reconcile_run` action.
  To repair rm-m1f, run `ecc reconcile` with `run-id rm-m1f` against the
  configured state dir, then check with `status` that M1-14 is `merged`.
* `drive` heals before it stops (TEAM-DELIVERY v5 7.1): it sets aside a unit it cannot act on and continues
  with the rest, and the delivery lead grants bounded extra attempts, restarts a stalled review or retries a
  merge conflict on its own. Every stop prints the exact commands to run as `next:` lines, ending with
  the command that continues the drive. Before each later attempt the unit's branch receives the target's
  current tip (TEAM-DELIVERY v5 4.4).
* `drive` with `agent <id>` records the OpenClaw agent that asked for the run as `requested_by_agent`, before
  anything is dispatched. The run's author attempts, the handoff repair turns and the skills pass inside
  them, and team turns (reviewers, QA verifier, product owners and the other milestone roles) then count against that agent's `budget.monthly_usd_by_agent` (see
  [routing.md](routing.md#monthly-caps-per-agent)). A team turn over the cap stops the unit or the drive
  with `agent_monthly_cap_exceeded`. A dry run records nothing, and a drive that names another agent than the
  recorded one is refused.
* `drive` refuses a run whose plan file changed after `create-run` (same units in a new layout is not a
  change), before the architect's plan check. The stop names the file's plan sha and the next command:
  `create-run` with `replace` and the same run id while nothing was dispatched, otherwise a new run.
* `drive` runs the delivery lead's close step before the milestone review when `.orchestration/team.json`
  has a `milestone.close` block. Every check reads the target branch, so the drift check, the gates and
  the product owners start only from a target that holds the close step's commits:
  * `commands`: run in a detached checkout of the target (the plan-status generator that sets merged rows
    to done, trace-check with every merged unit due). `{units}` (merged unit ids, comma separated) and
    `{milestone}` are filled in. A non-zero exit stops with `close_command_failed`; a command that
    changes files stops with `close_changes_pending` until those changes are committed to the target.
  * `plan` and `test_plan`: the test plan must name the plan's file (for example `M1-plan-v6`), else
    `test_plan_stale`.
  * `handoff` (default `docs/build/{milestone}-handoff-v1.md`) must be on the target. When it is missing
    the drive drafts it under `<state_dir>/reports/` from `handoff_template` (read from the target) with
    the close evidence and stops with `handoff_missing`.
  * `owner_checks`: a list of `{"id", "title", "steps"}`. Each needs a line in the handoff on the target
    that names its id and a result (Passed or Failed); otherwise the drive stops with
    `owner_checks_pending` and prints every pending check's steps, instead of a product rejection.

  ```json
  {"milestone": {"name": "M1", "close": {
    "commands": ["tools/milestone-close.sh {units}"],
    "plan": "docs/build/M1-plan-v6.md", "test_plan": "docs/test/test-plan-v5.md",
    "handoff_template": "docs/sdd/templates/handoff.md",
    "owner_checks": [{"id": "OC-01", "title": "install and doctor", "steps": ["research-mcp install", "research-mcp doctor"]}]}}}
  ```
* `cleanup` refuses units that still occupy a checkout (`assigned` through
  `queued_for_merge`). `archive` bundles unique work first and the rollback
  checkpoint names the bundle and the restore command.
* `status` without `run-id` lists runs with unit state counts. With
  `run-id`, each unit carries `health`: the runner's last recorded health
  state (`healthy`, `suspected_hang` or `hung`, with the attempt, flat check
  streak, threshold, interval and check time), or null before any change was
  recorded. The human summary adds `health <state>` to running units.
* `doctor` checks the Python version (at least 3.11), git (at least 2.38,
  needed for merge-tree in write-tree mode), the repository, the state dir
  location and writability (without creating it), the worktree root, the
  policy file and the certification records. Bad locations are reported as
  failed checks (exit 1) instead of usage errors. The informational
  `inbox_processor` check (always passing) says whether a standing
  `approvals process-inbox` holds the inbox lock, with its pid; `data`
  carries the same as `inbox_processor`. The probe creates no file.

## Backups

`backup-dir <path>` copies, before execution, the run's store directory,
`approvals.json` and `merge-queue.json` into
`<path>/<operation>-<unix time>-<hex>/state/`, and records every
`refs/heads` ref in `manifest.json`. The envelope's `rollback_checkpoint`
gains a `backup` entry with the path, files and refs. Restoring is manual:
copy the files back and reset refs with `git update-ref`. The backup dir is
part of the plan, so a review record approves one specific backup location.

## Non interactive walkthrough

The end to end test drives this sequence against a real repository:

1. `create-run` with `run-id` and `plan`, after `review-plan approve` for the
   same arguments, run with `yes` and the returned `review-id`.
2. `dispatch` the ready unit the same way (the test uses the test runner
   override); the unit reaches `reviewing`.
3. `verify` the same way.
4. `review` the same way, naming the verified head from `status`; note the
   merge approval request id.
5. `approvals approve <request_id>` with `operator` and `session`, the same
   way.
6. `merge` with no confirmation option: the broker approval admits it.
7. `status` shows the unit `merged` and its dependents `ready`.
8. `cleanup` of the merged unit (not destructive) through a review record.

The event log then holds `run.created`, the unit's `unit.state_changed`
path from `ready` to `merged`, one `approval.requested`, one
`approval.resolved` and one `merge.completed` with `pushed` false.

## Leases and concurrency

All CLI invocations use one conductor id (`conductor_id`, default
`ecc-cli`). A command that changes run state takes the run lease with
`RunManager.acquire_lease`, which succeeds when the lease is free, expired or
already held by that id, and keeps it until it expires (`lease_ttl`).
Mutations are serialized by the run lock. A conductor with a different id
holding an unexpired lease blocks the CLI (exit 1, `lease_held`).

## Limitations

* `resume` takes only units in `needs_user` or `failed`, and there is no
  `reassign` subcommand. A unit left `assigned` or `running` by a crashed
  `dispatch`, or one marked `interrupted`, needs the Python API
  (`Conductor.resume`, `RunManager.transition`, `reassign_unit`). Failed
  units within budget return to `ready` on their own (repair loop).
* `dispatch` blocks until the runner exits and verification finishes. There
  is no wall clock limit; a runner is cancelled only when health checks find
  it hung (see [runtime.md](runtime.md#health-monitoring-instead-of-wall-clock-kills)).
  `unit.completed` in the event log marks the runner's exit.
* Review records are files in the state dir; anyone who can write there can
  forge one. They guard against accidental execution of an unreviewed plan,
  not against a local attacker, and they never admit destructive plans.
* The policy file must be JSON compatible YAML.
