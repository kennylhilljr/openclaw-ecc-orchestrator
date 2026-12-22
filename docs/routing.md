# Routing

Routing decides which tier, runner and model handle a work unit, who reviews it, and when to escalate. Everything lives in `src/openclaw_ecc_orchestrator/routing/` and uses only the standard library. Every external effect (clock, catalog, breaker) is injected.

## Documents and validation

`schemas.py` is the authoritative validator for eight versioned documents: work unit, handoff, repository policy, routing decision, usage record, run status, verification result and runner certification record. Each carries `schema_version: "1.0"`. The JSON Schema (draft 2020-12) copies in `schemas/` exist for tooling; `tests/test_schemas_json.py` keeps their `required` lists and enum values in step with `schemas.DOCUMENT_SPECS`.

`.orchestration/config.yaml` is loaded with `schemas.load_repository_policy(text)`, which parses JSON only. Write the file as JSON compatible YAML (any JSON document is valid YAML 1.2) or parse it yourself and pass the resulting dict to `validate_repository_policy`.

Validators return a `ValidationReport` with `errors`, `violations` and `to_envelope(operation)`, which produces the standard result envelope (`ok`, `operation`, `changed`, `checks`, `warnings`, `required_user_actions`, `rollback_checkpoint`). Error text is redacted, so a report never echoes a credential that was present in the input.

Rejected inputs include: unknown `schema_version`; ids not matching `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` or that look like credentials; absolute, home relative, drive letter, control character, percent encoded or full width traversal paths in `scope.files`; negative budgets; tiers outside 0..2; `initial_tier` above `maximum_tier`; retired providers anywhere in the policy; OpenRouter without pinned `approved_models` and an explicit `data_policy`.

Handoff checks, when the work unit is passed in: `unit_id` must match, every changed file must be inside `scope.files` (a `file_outside_scope` violation otherwise), `succeeded` requires at least one command and every command exit code 0 with no unresolved failures (a `success_with_failures` violation otherwise), and no string may look like a secret (a `secret_detected` violation naming the field, never the value).

## Classification

```python
classify(unit, policy, diff_stats=None, *, previous_attempt_failed=False) -> Classification
```

`diff_stats` may hold `files` (changed paths), `files_changed`, `lines_changed`, or `lines_added` plus `lines_removed`. Without it the scope list is used.

| Signal | Points | Trigger |
| :- | :- | :- |
| mechanical_small | minus 2 | trait `mechanical` and at most 3 files |
| fixture_generation | minus 2 | trait `fixture_generation` |
| many_files | plus 1 | more than 3 files |
| many_modules | plus 2 | 3 or more distinct directories |
| large_diff | plus 1 | more than 300 changed lines |
| database | plus 3 | trait, or path tokens such as migrations, schema, sql, alembic |
| security | plus 4 | trait, required secrets, or path tokens such as auth, secret, credential, crypto |
| concurrency | plus 3 | trait, or path tokens such as thread, lock, scheduler, subprocess |
| architecture | plus 3 | trait, or path tokens such as contract, interface, protocol |
| no_acceptance_test | plus 2 | empty `acceptance.commands` |
| previous_attempt_failed | plus 2 | keyword argument or trait |

Paths are split into tokens on `/ _ . -`, whitespace, digits and case boundaries (`AuthService.ts` gives `auth` and `service`, `OAuth2Client` gives `o`, `auth` and `client`); each unsplit segment is kept whole too, so compound words such as `authmiddleware` are seen. A signal fires when a token equals a keyword, starts with a keyword prefix, or ends with a keyword suffix (`accesstoken`, `basicauth`).

| Signal | Keywords (whole token, prefix or suffix) |
| :- | :- |
| security | auth, authn, authz, oauth, jwt, jwk, rbac, abac, acl, iam, sso, saml, mfa, otp, tls, ssl, login, security, secret(s), credential(s), token(s), crypto, password(s), passwd, session(s), permission(s), privilege(s), cert(s), keystore, apikey |
| database | migration(s), schema(s), sql, db, database, alembic, ddl |

Examples that match: `src/AuthService.ts`, `src/middleware/authMiddleware.ts`, `src/rbac.py`, `app/models/user_token.py`, `lib/OAuth2Client.java`, `db/Migrations/0001.sql`, `src/UserMigration.ts`. Deliberate non matches: `author`, `authority` (different words, though `authorization` does match) and `tokenizer` (text processing, not credentials), so `docs/author.md` and `src/tokenizer_utils.py` are not security paths; `clock.py` is not a lock. Everything else errs toward a false positive, which only raises the tier and review tier; a false negative could route security work to a cheap unreviewed path. `policy.high_risk_paths` globs remain the authoritative override for anything the heuristics miss. Path heuristics can only raise a score; declare traits (`mechanical`, `fixture_generation`, `database`, `security`, `concurrency`, `architecture`, `previous_attempt_failed`) to be explicit.

Score to tier: 0 or below is Tier 0, 1 to 5 is Tier 1, 6 or more is Tier 2.

Overrides, applied in order:

1. A scope or diff path overlapping any `policy.high_risk_paths` glob forces risk high. A scope glob overlaps when either literal prefix contains the other, which errs toward high.
2. Risk sets a floor: high 2, medium 1, low 0.
3. `routing.initial_tier` raises the floor.
4. `routing.maximum_tier` caps the score tier.
5. If the risk floor exceeds `maximum_tier` the classification is invalid (`ok` false). Nothing lowers a floor.

`Classification` fields: `ok`, `unit_id`, `score`, `signals` (list of `{name, points, reason}`), `risk`, `declared_risk`, `risk_minimum_tier`, `minimum_tier`, `score_tier`, `chosen_tier`, `maximum_tier`, `review_tier`, `requires_independent_review`, `small_deterministic`, `reasons`, `errors`. `to_routing_decision(decided_at, runner, provider, model, estimated_cost_usd)` builds a routing decision document.

`review_tier` is 2 for security, database or architecture signals, high risk, or a Tier 2 choice; 0 for a small deterministic diff (low risk, acceptance commands present, at most 3 files, at most 50 changed lines or a mechanical or fixture trait); 1 otherwise.

## Runner selection

```python
select_runner(tier, certified_runners, catalog, policy, exclude_providers=(), *,
              role="author", risk="low", breaker=None, now=None, large_context=False,
              exclude_runners=(), exclude_families=()) -> Selection
```

`certified_runners` may be a list of names, a list of certification records, or the dict returned by `registry.certified_runners`. Tier maps to a capability class: 0 economical, 1 standard, 2 advanced.

A candidate must be: not retired, a known profile, allowed by `policy.allowed_providers`, not excluded, not behind an open breaker, permitted in the role, serving the class, allowed for the risk (Groq never for high risk), satisfying its profile condition (for example `large_context`), and resolvable to a model. API runners resolve from the live catalog using `policy.model_preferences` glob patterns, dropping deprecated, absent and `retired_model_ids` entries and refusing a stale catalog (`catalog_max_age_seconds`). OpenRouter additionally requires the model to be in `openrouter.approved_models`. CLI runners resolve an alias from `policy.cli_models` (Claude defaults to the haiku, sonnet and opus aliases).

Serving the class: Claude authors and reviews the standard and advanced classes only, because economical work goes to the cheap API workers. A single-provider team has none, so with `review_independence: persona` a runner also serves any class for which `policy.cli_models` names its model. Live finding (rm-m0f, 2026-10-23): research-mcp is Claude-only, and its low-risk units M0-17 and M0-18 routed to tier 0, found no author and stopped the drive with `no_progress: no eligible certified runner for tier 0 (economical) as author`. The fix (commit `93cc541`) is in `select_runner` in `src/openclaw_ecc_orchestrator/routing/selection.py`; regression test `SelectRunnerTests.test_single_provider_team_authors_tier0_with_its_economical_model` in `tests/test_routing_select.py`. Repositories with the default `provider` independence route as before.

Cost per attempt comes from catalog pricing times `policy.cost_estimation` tokens, else `policy.runner_costs[runner][class]`, else unknown. Today only OpenRouter listings publish prices, so configure `runner_costs` for Gemini, Groq and the CLI runners. Candidates sort by known cost, unknown last, then runner name, then model. OpenRouter is fallback only for authoring: it is chosen only when no primary candidate exists, and the result role becomes `fallback`.

`Selection` fields: `ok`, `tier`, `role`, `runner`, `provider`, `family`, `model`, `capability_class`, `estimated_cost_usd`, `cost_source`, `independent_family`, `blocking`, `reasons`, `warnings`, `rejected` (each `{runner, reason}`), `candidates`.

## Reviewer selection

```python
select_reviewer(author, classification, certified_runners, catalog, policy, *,
                breaker=None, now=None) -> Selection
```

The review tier is `classification.review_tier`, raised to 2 when the author worked at Tier 2. A forged low author tier cannot lower it. The author runner is excluded when independence is required. A reviewer from a different model family is tried first. For Tier 2 or high risk reviews a different family is mandatory; otherwise the same family is accepted with a warning. When no qualified reviewer exists for Tier 2 or high risk work, `blocking` is true and the unit cannot complete. Families come from the runner profile, or for hosting providers (Groq, OpenRouter) from the model id; an unrecognised id yields a unique `unknown:` family.

A repository that uses one provider sets `review_independence: persona` in its policy (`config.yaml`; the default is `provider`). Independence then comes from a distinct reviewer persona in its own session (TEAM-DELIVERY v3), so the reviewer may use the author's runner and model family. The tier, certification and risk rules still apply, and `review_satisfies` accepts such a review in the conductor and the merge queue.

## Escalation

```python
EscalationController(unit, classification, *, tier_costs, clock, policy=None, breaker=None)
controller.next_action() -> {"action", "tier", "kind", "reason", "attempt"}
controller.record(AttemptOutcome(passed, objective_failure, cost_usd, ...)) -> next action
controller.to_record() -> dict
```

Actions are `attempt`, `repair`, `escalate`, `stop` and `done`. The controller starts at `chosen_tier` and allows `budget.attempts` per tier (capped at 2: one implementation plus one repair). It escalates one tier only after an objective failure, and never past `maximum_tier`. When another attempt at the current tier would push that tier's spend above one attempt at the next tier, it escalates instead of retrying cheaply. It stops when the cost budget (the tighter of the unit budget and the policy ceiling) is spent, or when the next attempt's projected cost does not fit. The time budget (`budget.minutes`, tightened by the policy's `max_minutes_per_unit`) is advisory: an attempt past it is marked `over_time_budget` in the history and never stops the unit; while a runner works past it the conductor emits `long_running` attention events instead (see [runtime.md](runtime.md#health-monitoring-instead-of-wall-clock-kills)). Escalation records carry `from_tier`, `to_tier`, `reason`, `attempts`, `elapsed_seconds`, `spent_usd`, aggregated `usage`, `target_runner` and `target_model` (filled from the first attempt at the new tier).

## Monthly caps per agent

The repository policy can cap what each OpenClaw agent spends per calendar month (UTC). Options below are written without their two leading hyphens, as in [cli.md](cli.md).

```json
"budget": {
  "max_cost_usd_per_unit": 5,
  "max_cost_usd_total": 50,
  "max_minutes_per_unit": 60,
  "monthly_usd_by_agent": {"main": 0.47, "worker": 10}
}
```

The keys are OpenClaw agent ids and the values are non-negative USD amounts. Only the syntax of an id is checked (`^[a-z0-9][a-z0-9_-]*$`), because the orchestrator does not read the Gateway config; a misspelled id caps nobody. A run keeps the policy it was created with, so a changed cap applies to runs created (or replaced) afterwards.

A run belongs to the agent in its metadata field `requested_by_agent`. The `drive` option `agent <id>` sets it before anything is dispatched, and it stays set for later drives and when the plan is replaced. A dry run does not set it. A drive that names another agent than the recorded one is refused with `requested_by_agent_unchanged`. A run without `requested_by_agent` has no cap and counts toward none. When a later drive attributes such a run, its earlier author attempts count toward that agent too, each in its own month; team turns made before the attribution were not recorded and do not count.

The cap counts two kinds of spend: author attempts (each unit's `spend` entries) and team turns. A team turn is one paid call of a team role on the run's behalf: the PR, security, architect and designer reviewers and the QA verifier in the team review (`team/review.py`), and the milestone turns of `drive` (`team/drive.py`): the architect's plan check and drift check, the delivery lead, the practices steward and the product owners. Every turn is recorded in the run's `metadata.team_spend` (role, unit, provider, model, tier, `cost_usd`, `at`, and whether it ended in an error), including a re-ask after an unusable reply, a turn that failed and a turn on a fallback provider, because each of them can cost money. Only runs with `requested_by_agent` record team turns. `ecc plan-check` outside a drive belongs to no run and is not counted.

Two paid runner calls inside an author attempt count the same way: the handoff repair turn (`Conductor._repair_handoff`) and the skills pass (`Conductor._run_skills_pass`). Each call whose runner started is recorded in `metadata.team_spend` with role `handoff_repair` or `skills_pass`, the unit, provider, model, the unit's routing tier, `cost_usd` (the runner's reported `total_cost_usd`, or 0, which the tally then counts at `tier_costs` for that tier), `at` and `error`. Before each call the cap is checked, projected at `tier_costs` for the unit's tier. A refused repair is skipped (the unit's `handoff_repair` annotation carries `skipped` and `detail`), the attempt fails as with any unrepaired handoff, and the next assignment stops for the owner with `agent_monthly_cap_exceeded`. A refused skills pass is skipped with status `skipped: agent_monthly_cap_exceeded` and the attempt goes on to the gates.

Before `Conductor.assign_unit` dispatches an author attempt for a capped agent, and before each team turn, the agent's author attempts and team turns of the current month are added up over all stored runs in the state directory:

* Each assignment of an author attempt writes a `spend` entry on the unit, dated at dispatch, and the attempt counts in the month of that date. The conductor closes the entry when the attempt ends, however it ends: the runner finished, was cancelled, was stopped by a runner failure such as a sign-in or usage limit, or was stopped with `shared_git_state_changed`.
* While the entry is open (the attempt is running, or its conductor stopped) it counts at the projection, the larger of the runner's `estimated_cost_usd` and `tier_costs` for the tier, so a drive running at the same time sees it. An attempt whose runner never started (a spawn failure, a cancel before start) counts 0. When the next attempt of the unit is assigned while an earlier entry is still open (the attempt ended without the conductor seeing it, for example after a crash or a surrender), the earlier entry is closed: at 0 when its runner never started, otherwise at `tier_costs` for its tier. Cancelling a unit whose runner this conductor does not hold (for example an `interrupted` unit after a restart) closes a still open entry at `tier_costs` for its tier (0 with a warning when the tier has no estimate).
* Units dispatched before `spend` entries existed count by their escalation record: those attempts that are older than the unit's first `spend` entry, so none counts twice. An escalation attempt recorded before `at` existed counts in the month its run was created. A team turn counts in the month of its `at` timestamp.
* An ended attempt or a turn with a recorded cost counts at that cost. One without (`cost_usd` missing or 0) counts at the configured `tier_costs` for its tier, or at 0 with a warning (in the log and the assignment's result) when the tier has no estimate. Set `tier_costs` for every tier that Codex works at, otherwise its attempts do not use up the cap.
* The next author attempt is projected at the larger of the selected runner's `estimated_cost_usd` and `tier_costs` for the tier. The next team turn is projected at the larger of the provider's per token (catalog) estimate and `tier_costs` for the role's tier; configured `runner_costs` are routing weights, not dollars, and are not used.

When the month to date plus the projection exceeds the cap, the unit goes to `needs_user` with reason `agent_monthly_cap_exceeded`; the detail names the agent, the cap, the month, the spend and the projection, and for a team turn the role (`projected 0.4000 USD for the next verifier turn`). When a stored run cannot be loaded, the unit goes to `needs_user` with reason `agent_spend_unavailable`, because skipping the run would undercount the month. After the cause is gone (a new month, a repaired run), `resume` sends the unit back to `ready`, or, when the cap stopped its team review, back to `reviewing` on the same verified head, so the author does not run again. The unit's `agent_cap` annotation records which stage was refused. Verdicts already paid for in that review stay in its `team` annotation until the resumed review runs; it starts again from the first reviewer. A milestone turn over the cap stops `drive` with the same reason and detail; a delivery lead diagnosis that would go over the cap is skipped and the drive stops for the owner as it would anyway.

Codex reports no cost, so its attempts are recorded at the handoff's `usage.cost_usd` or 0, and the escalation controller uses `tier_costs` only to project the next attempt. Counting past attempts at the estimate happens only in this monthly tally; recorded costs and the per unit budgets do not change. The `spend` entries feed only this tally, not the escalation controller or the per unit budgets.

The OpenClaw plugin is read-only by design: it shows runs and relays approval decisions, but never starts or drives a run and never sets `requested_by_agent`. The CLI `drive` option `agent <id>` is the only way to attribute a run ([#95](https://github.com/kennylhilljr/openclaw-ecc-orchestrator/issues/95)).

Known gaps:

* The cap covers only author attempts and team turns made by the orchestrator, not interactive OpenClaw turns.
* The cap check and the assignment of different runs are not one atomic step, so two drives that check in the same instant can still both pass.
* A team turn, handoff repair turn or skills pass counts only once it has ended and been recorded, so a call still running is not yet counted.

## Circuit breaker

`CircuitBreaker(failure_threshold, cooldown_seconds, clock)` or `CircuitBreaker.from_policy(policy, clock)`. After `failure_threshold` consecutive failed attempts a provider's breaker opens for `cooldown_seconds`; it then goes half open, where one failure reopens it and one success closes it. Provider names are normalised. Pass the breaker to `select_runner` to skip open providers, and to `EscalationController` to record outcomes automatically.

## Where the runtime applies routing

| Step | Call |
| :- | :- |
| `create_run` | `validate_work_unit` for every unit, `validate_repository_policy` for the policy |
| assignment (`Conductor.assign_unit`) | `classify`, `EscalationController.next_action`, `select_runner`; the routing decision is validated and stored on the unit |
| monthly cap (`Conductor.assign_unit`) | after `select_runner` and before the dispatch: the month's spend of the run's `requested_by_agent` against `budget.monthly_usd_by_agent` |
| monthly cap (`TeamStep._turn`) | before each reviewer, QA, product owner or other team turn, the same check with the turn's projection; after the turn, its cost goes to `metadata.team_spend` |
| monthly cap (`Conductor._repair_handoff`, `Conductor._run_skills_pass`) | before the handoff repair turn and the skills pass, the same check projected at `tier_costs` for the unit's tier; after the call, its cost goes to `metadata.team_spend` |
| handoff | `validate_handoff(handoff, unit)` before the unit may enter `verifying` |
| verification | `classify` again with the actual changed files and line counts |
| review (`Conductor.select_reviewer`, `record_review`) | `select_reviewer` and `review_satisfies` against the re-derived classification |
| merge queue enqueue | `classify` with the actual diff at the branch tip and `review_satisfies` again, so a review that no longer meets the review tier blocks the merge |
| after each attempt | `EscalationController.record`; its record is persisted and replayed after a restart |

A high risk unit therefore reaches the merge queue only with a Tier 2 review from a runner outside the author's model family, unless the policy sets `review_independence: persona`.
