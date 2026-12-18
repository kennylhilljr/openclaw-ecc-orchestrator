# Spec: spec-driven development improvements across the OpenClaw stack

Status: ready for implementation. The requirements below are the single source
of truth for the work listed in `RECOMMENDATIONS.md`. Each requirement has an id,
a status, and either a test that proves it, a plan unit that will build it, or
named evidence. `scripts/spec_lint.py` checks that structure on every test run.

## Objective

Make the code, the delivery workflow and the automated remediation bots
(issue-worker-bots, pr-review-bots) catch more defects earlier and recover from
stalls without a person noticing first. The users are the operator and the bots.
Success means measurable gains with no new approval step, no added latency on the
hot path, and no change to any existing behavior unless a requirement below says
so.

Six repositories are in scope: openclaw-ecc-orchestrator, ecc-customization,
agent-control-plane-infra, issue-worker-bots, pr-review-bots and skills-catalog.
This repository holds the spec, the plans and the checks that already exist.
Work in the other repositories is expressed as plan units in
`docs/sdd/plans/`, which this repository's own `scripts/plan_lint.py` validates.

## Assumptions

1. Python 3.11 and the standard library only, matching `pyproject.toml`.
2. Changes to other repositories go through their normal pull request flow.
3. Anything that needs a live service (GitHub, OpenClaw gateway, launchd) is
   written so its pure logic is unit tested and its wiring is read-only by default.
4. A new check may fail a build. It may not add a human step or a network call.

## Commands

```sh
# Lint the spec and print the requirement to test matrix
python3.11 scripts/spec_lint.py --matrix

# Lint a plan against a target repository's committed HEAD
python3.11 scripts/plan_lint.py docs/sdd/plans/orchestrator.json --repo .

# Run the tests added for this spec
PYTHONPATH=src python3.11 -m unittest tests.test_plan_lint_vacuous tests.test_spec_lint

# Full verification before a pull request
scripts/check.sh
```

## Project structure

```
docs/sdd/SPEC.md             this file, the requirements
docs/sdd/RECOMMENDATIONS.md  every recommendation with evidence and a plan unit
docs/sdd/plans/*.json        one plan per repository, valid work units
scripts/spec_lint.py         requirement structure and traceability check
src/openclaw_ecc_orchestrator/runs/plan_lint.py   plan lint, now with acceptance.vacuous
tests/test_plan_lint_vacuous.py, tests/test_spec_lint.py
```

## Code style

Standard library only, unittest classes, results as plain data, no network access
in a lint. A finding is a dict with `code`, `message`, `unit_ids` and `paths`.

```python
def _vacuous_reason(command):
    """Why an acceptance command cannot fail, or None when it can."""
```

## Testing strategy

Every implemented requirement names a unittest anchor in a `Verify:` line. Tests
are written from bugs and gaps that were found, not speculatively. The two gaps
found while writing this spec each have a regression test: acceptance commands
that cannot fail, and pytest-style tests that `unittest discover` never ran.

## Boundaries

- Always: run `scripts/check.sh` before a pull request, keep new checks
  deterministic and offline, keep new schema fields optional.
- Ask first: removing an existing lint finding, changing a document schema in a
  way that rejects a document that was valid before, installing launchd jobs.
- Never: commit secrets, point a test at real state, bypass the approval broker,
  add a step that waits for a person on the normal delivery path.

## Requirements

### REQ-PLAN-001 Acceptance commands must be able to fail
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::VacuousLintTest.test_vacuous_command_is_reported_for_its_unit
When a work unit lists an acceptance command that cannot fail, the plan lint shall report an acceptance.vacuous finding naming that unit.

### REQ-PLAN-002 Masked failures are vacuous
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::VacuousReasonTest.test_masked_failures
When an acceptance command ends in a step that always succeeds, such as a trailing true or exit 0, the plan lint shall treat the command as vacuous.

### REQ-PLAN-003 Real commands are not flagged
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::VacuousReasonTest.test_real_commands_pass
The plan lint shall not report acceptance.vacuous for a command that runs a real test, check or search.

### REQ-PLAN-004 Vacuous findings honor exemptions
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::VacuousLintTest.test_exemption_with_reason_suppresses_it
Where a unit carries a lint exemption with a reason for acceptance.vacuous, the plan lint shall suppress that finding and list the exemption.

### REQ-PLAN-005 Existing plans keep their digest
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::VacuousLintTest.test_representative_plan_has_no_new_finding
When a plan has no vacuous acceptance command, the plan lint shall produce the same findings as before this change.

### REQ-SPEC-005 Plans and spec agree both ways
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_spec_lint.py::SpecLintTest.test_repository_plans_cite_only_defined_requirements
The repository plans shall cite only requirements the spec defines, and every planned requirement shall be cited by the unit it names.

### REQ-TEST-001 Every test function runs under unittest
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_vacuous.py::PytestStyleBridgeTest.test_all_functions_run_under_unittest
The test suite shall run the plan lint tests that are written as plain functions when invoked through unittest discover, which is what scripts/check.sh and CI use.

### REQ-SPEC-001 Verify anchors must resolve
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_spec_lint.py::SpecLintTest.test_unresolved_anchor_cases
If an implemented requirement names a Verify anchor whose file, class or method does not exist, the spec lint shall report spec.verify_unresolved.

### REQ-SPEC-002 Planned work must name a real unit
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_spec_lint.py::SpecLintTest.test_planned_unit_must_exist_when_plans_folder_is_present
Where docs/sdd/plans exists, the spec lint shall report spec.unit_unknown for a planned requirement whose Unit is not in any plan.

### REQ-SPEC-003 The repository spec stays valid
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_spec_lint.py::SpecLintTest.test_repository_spec_is_clean
When the test suite runs, the spec lint shall find no findings in docs/sdd/SPEC.md, so drift between the spec and the tests fails the build.

### REQ-SPEC-004 Statements are EARS and testable
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_spec_lint.py::SpecLintTest.test_statement_must_be_ears_with_shall
The spec lint shall require each requirement to carry a statement that starts with The, When, While, If or Where and contains shall.

### REQ-NFR-001 No added latency on the hot path
Status: manual
Repo: openclaw-ecc-orchestrator
Evidence: docs/sdd/RECOMMENDATIONS.md
The new checks shall run only inside lint and test commands, shall make no network call, and shall not change dispatch, routing, merge or gate execution.

### REQ-NFR-002 No new human step
Status: manual
Repo: openclaw-ecc-orchestrator
Evidence: docs/sdd/RECOMMENDATIONS.md
The recommendations shall add automated checks and alerts only, and shall leave the approval broker and its gated commands unchanged.

### REQ-ORC-001 Work units can cite requirements
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_spec_refs.py::SpecRefsLintTest.test_unknown_ref_is_reported_for_its_unit
Where a work unit lists spec_refs and the plan lint is given a spec, the plan lint shall report spec.ref_unresolved for an id that the spec does not define.

### REQ-ORC-002 Spec refs are optional and validated
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_spec_refs.py::SpecRefsSchemaTest.test_malformed_refs_are_rejected
The work unit schema shall accept units without spec_refs, and shall reject a spec_refs entry that is not shaped like a requirement id, three parts joined by hyphens with a three digit number.

### REQ-ORC-003 Plans are checked against the spec
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_plan_lint_spec_refs.py::SpecFlagScriptTest.test_script_flags_an_undefined_ref
When scripts/plan_lint.py is given --spec, it shall exit 1 and report spec.ref_unresolved for a unit that cites an undefined requirement.

### REQ-ECC-001 One command reports drift
Status: planned
Repo: ecc-customization
Unit: ECC-01
When ecc drift runs, it shall report pins in stack.conf, installed versions, both ECC installs, unpinned MCP launchers and plist differences, and shall exit 0.

### REQ-ECC-002 Templates for specs and test plans
Status: planned
Repo: ecc-customization
Unit: ECC-02
When a project is created from the kit, the kit shall provide spec, product and test plan templates so every placeholder in team.json resolves.

### REQ-ECC-003 Requirement to test coverage is checked
Status: planned
Repo: ecc-customization
Unit: ECC-03
When ecc spec-lint runs, it shall fail if a requirement id has no plan row or an acceptance test id has no test.

### REQ-ECC-004 Observer hooks do not block tool calls
Status: planned
Repo: ecc-customization
Unit: ECC-04
Where a hook only observes or logs, the settings merge shall mark it asynchronous and limit its matcher to the tools it inspects.

### REQ-ECC-005 The command drain cannot loop
Status: planned
Repo: ecc-customization
Unit: ECC-05
If a queued GitHub command fails more than the allowed attempts, the drain shall move it to a dead-letter folder instead of leaving it in the queue directory.

### REQ-ECC-006 Cost defaults match the plan template
Status: planned
Repo: ecc-customization
Unit: ECC-06
The kit shall set the per-unit cost ceiling no higher than the plan template default and shall assign the top model tier only to high risk work.

### REQ-ECC-007 Pins are checked
Status: planned
Repo: ecc-customization
Unit: ECC-07
When the machine is verified, bootstrap shall warn if the installed ECC version differs from ECC_VERSION in stack.conf.

### REQ-ECC-008 Python checks run on Linux
Status: planned
Repo: ecc-customization
Unit: ECC-08
The check workflow shall run Python only checks on a pinned Linux runner and use macOS only for tests that need it.

### REQ-PRB-001 Reviewers see the requirement
Status: planned
Repo: pr-review-bots
Unit: PRB-01
When prbot reviews a pull request that closes an issue, it shall include the issue text and plan units in the review prompt and report P1 for an unmet stated requirement.

### REQ-PRB-002 Finished reviews are not repeated
Status: planned
Repo: pr-review-bots
Unit: PRB-02
When every reviewer has already reviewed a pull request head, the watcher shall skip it without further API calls.

### REQ-PRB-003 Repeated review failures raise an alert
Status: planned
Repo: pr-review-bots
Unit: PRB-03
If a review fails three times for one head, the watcher shall send one attention alert and exit non-zero.

### REQ-IWB-001 Stalls are detected
Status: planned
Repo: issue-worker-bots
Unit: IWB-01
While a pull request waits past its threshold, the bot shall send one attention alert and record when the wait began.

### REQ-IWB-002 Retries back off and then alert
Status: planned
Repo: issue-worker-bots
Unit: IWB-02
When an entry fails again, the bot shall double its retry delay up to six hours and send one alert at the fifth failure.

### REQ-IWB-003 Cost and time are recorded
Status: planned
Repo: issue-worker-bots
Unit: IWB-03
When an entry changes step, the bot shall append one structured event with time, outcome, duration and cost where known.

### REQ-IWB-004 Merge needs a test that was red
Status: planned
Repo: issue-worker-bots
Unit: IWB-04
Where a unit is not mechanical, the merge gate shall require an acceptance command that failed at the base and passes at the head.

### REQ-IWB-005 Scope is checked at the gate
Status: planned
Repo: issue-worker-bots
Unit: IWB-05
When the merge gate evaluates a pull request, it shall reject files outside the union of the plan's unit scopes.

### REQ-IWB-006 Alerts are never lost
Status: planned
Repo: issue-worker-bots
Unit: IWB-06
If an attention alert cannot be delivered, the bot shall append it to a fallback log, and shall alert when a queue file is rejected.

### REQ-IWB-007 Untrusted intake is visible
Status: planned
Repo: issue-worker-bots
Unit: IWB-07
When intake refuses an issue as untrusted, the bot shall log the login and count, and alert once for a bot shaped login.

### REQ-INF-001 Specs and TODOs are linted
Status: planned
Repo: agent-control-plane-infra
Unit: INF-01
When scripts/check.sh runs, check_specs.py shall fail on duplicate ids, blocked items without a note, missing evidence files and a broken supersedes chain.

### REQ-INF-002 Requirements and tasks have ids
Status: planned
Repo: agent-control-plane-infra
Unit: INF-02
The migration spec shall number its definition of done and invariants, and each TODO item shall carry an id and a spec reference.

### REQ-INF-003 Decisions are recorded
Status: planned
Repo: agent-control-plane-infra
Unit: INF-03
The repository shall keep one decision record per past decision with status, date, context and supersedes fields.

### REQ-INF-004 Approval state is consistent
Status: planned
Repo: agent-control-plane-infra
Unit: INF-04
The delivery spec shall state one approval status, name what it supersedes, and pin approval to a hash that can match the current file.

### REQ-INF-005 TODO state matches the evidence
Status: planned
Repo: agent-control-plane-infra
Unit: INF-05
The TODO shall carry no partial item that a later completed item contradicts and no volatile test counts.

### REQ-INF-006 CI workflow is tested
Status: planned
Repo: agent-control-plane-infra
Unit: INF-06
The documented CI workflow shall parse and shall run scripts/check.sh, and a test shall fail if it does not.

## Success criteria

1. `scripts/spec_lint.py` reports no findings and every implemented requirement has a passing test.
2. Each plan in `docs/sdd/plans/` passes `scripts/plan_lint.py` against its target repository.
3. `scripts/check.sh` result is no worse than before: no test that passed now fails.
4. No requirement adds a human approval step or a network call on a hot path.

## Open questions

None block implementation. The audit read some files through a cache, so ECC-04
says to verify each hook claim against the live files before changing anything.
