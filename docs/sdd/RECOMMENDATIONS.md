# Recommendations: spec-driven development across the OpenClaw stack

This list comes from four read-only audits of the six repositories, one pass over
the orchestrator code, and the operator's own list of suspected problems. Each
row says what was found, where, the fix, and the plan unit that carries it. The
requirement text for every row is in `SPEC.md`; the units are in `plans/`.

How to read the State column:

- **done**: built in this branch with a passing test.
- **planned**: a plan unit exists and lints clean against its target repository.
- **verify first**: the evidence came from an audit that read a cache or could not
  read a file. Confirm it against the live file before changing anything.
- **operator**: reported by the operator, not reproduced here.

Nothing below adds a human approval step. Where a row adds a check, the check is
offline, deterministic and runs in lint or test, not in dispatch, routing or merge.

## A. Specs and requirements (the spec-driven core)

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-01 | Give requirements stable ids and a status, and lint them. | The infra specs have no requirement ids, no per-requirement acceptance, no spec-to-test link (`MIGRATION_SPEC.md`, section 16 is prose). | spec_lint | done |
| R-02 | Check that every implemented requirement's test anchor exists. | Nothing ties a spec statement to a test today. | spec_lint | done |
| R-03 | Check that every planned requirement names a real plan unit. | Same gap on the planning side. | spec_lint | done |
| R-04 | Let work units cite the requirements they implement, as an optional field. | Work unit acceptance is a list of commands only (`schemas.py`, `DOCUMENT_SPECS["work_unit"]`). | ORC-01 | planned |
| R-05 | Add spec, PRD and test plan templates with REQ and AT ids. | `kit/.orchestration` references `{{SPEC}}`, `{{PRD}}`, `{{TEST_PLAN}}` and ships none of them. | ECC-02 | planned |
| R-06 | Add a requirement to test coverage check that fails CI on orphans. | `review-change` checks acceptance test ids by hand only. | ECC-03 | planned |
| R-07 | Number the definition of done and invariants in `MIGRATION_SPEC.md`, and give each TODO item an id with Spec and Issue fields. | `TODO.md` items carry no ids; progress is free text. | INF-02 | planned |
| R-08 | Lint the TODO and spec files: unique ids, blocked items carry a note, evidence files exist, supersedes chain is acyclic. | No `check_specs` exists; drift is caught by hand. | INF-01 | planned |
| R-09 | Keep a decision log with one record per decision. | Decisions such as OpenRouter parked and Kimi temperature 1 live in TODO prose. | INF-03 | planned |
| R-10 | Remove contradictions in the v8 delivery spec: draft versus approved, pending rows that are done, no supersedes link to v7. | `TEAM-DELIVERY-v8.md` lines 3, 5, 15, 226 and 227. | INF-04 | planned |
| R-11 | Pin approval to a commit plus a hash that ignores the Status line. | The pinned blob is a pre-approval revision and can never match the file. | INF-04 | planned |
| R-12 | Close stale TODO state, drop volatile test counts, and define the economical worker gate once. | `TODO.md` Phase 4 `[~]` items contradict Phase 3; section 10 and section 16 define the gate differently. | INF-05 | planned |
| R-13 | Mark the spec's directory layout as target versus current, and test it. | Section 4.1 lists `config/`, `runbooks/`, `schemas/` that do not exist. | INF-01 | planned |
| R-14 | Validate the spec's YAML examples against the orchestrator schemas. | The runtime parses `config.yaml` as JSON only; the spec shows YAML. | INF-01 | planned |

## B. Plan and acceptance quality

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-15 | Reject acceptance commands that cannot fail (`true`, `echo ok`, `exit 0`). | `runs/plan_lint.py` had no such check; a unit could pass on a no-op. | plan_lint | done |
| R-16 | Reject acceptance commands whose failure is hidden by a trailing `|| true`, `; true` or `|| exit 0`. | Same file; a real test could be masked. | plan_lint | done |
| R-17 | Run the 18 plan lint tests that `unittest discover` never ran. | `tests/test_plan_lint.py` uses plain functions; `scripts/check.sh` and CI run `unittest discover`, which collected 0 tests from it. | plan_lint | done |
| R-18 | Require a test that failed at the base and passes at the head for non-mechanical units. | `iwb:1835` records the red check as advisory; the `auto` level skips it. | IWB-04 | planned |
| R-19 | Make the analysis step list criteria and which unit covers each, and reject uncovered checkboxes. | `iwb:434` prompt has no criteria output. | IWB-04 | planned |
| R-20 | Re-check the pull request's files against the plan scope at the merge gate. | `scope_problems` runs at publish only (`iwb:3259`). | IWB-05 | planned |

## C. Review bots

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-21 | Give the reviewer the issue body, closing references and plan units, and ask it to report P1 for an unmet requirement. | `prbot:439` fetches only number, title, url, head, labels, commits. | PRB-01 | planned |
| R-22 | Stop re-reading finished pull requests every pass. | `watch_pr` (`prbot:664`) never persists done; 21 repos at 288 passes a day. | PRB-02 | planned |
| R-23 | Fetch labels in the list call. | `prbot:738`. | PRB-02 | planned |
| R-24 | Align the installed and repository launchd plists and fix the README. | Installed `StartInterval` is 300; the repository says 3600; README says the queue job is not installed, but it is. | PRB-02 | planned |
| R-25 | Alert after repeated review failures and exit non-zero. | `prbot:723-727` logs only; `cmd_watch` returns 0 (`:787`). | PRB-03 | planned |

## D. Remediation bot reliability

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-26 | Detect stalls: record when a wait began and alert once past a threshold. | `pr_gate` returns wait with a log line only (`iwb:3652`, `3668-3672`). This is the past incident class "stall with no alert". | IWB-01 | planned |
| R-27 | Back off retries and alert at the fifth failure. | `RETRY_AFTER = 3600` fixed (`iwb:417`); analysis failures never touch `attempts` (`iwb:1266-1273`). | IWB-02 | planned |
| R-28 | Shorten the first retry for transient errors. | Same constant; faster recovery, not slower. | IWB-02 | planned |
| R-29 | Write one structured event per transition with cost and duration. | `log()` is plain text; no cost per merged pull request or issue-to-merge time exists. | IWB-03 | planned |
| R-30 | Record `picked_up_at` so issue-to-merge and idle time can be computed. | `iwb:3422` has `started_at` only. | IWB-03 | planned |
| R-31 | Keep a fallback log when an attention alert cannot be delivered. | `openclaw_attention` returns False and callers ignore it (`prbot:489-502`). | IWB-06 | planned |
| R-32 | Write tracebacks to a per-run log. | `iwb:4251` keeps `short(e, 300)` only. | IWB-06 | planned |
| R-33 | Alert when a queue file moves to `-rejected`. | `QUEUE_MAX_ATTEMPTS = 24` then silent (`iwb:4590`, `4675`). | IWB-06 | planned |
| R-34 | Make untrusted intake visible: count by login, alert once for a bot shaped login. | `trusted_openers` (`iwb:263`); this is the past incident "intake only trusts certain accounts". | IWB-07 | planned |
| R-35 | Load config once per pass and cache label events. | `iwb:249`, `263`, `269`: a paginated request per candidate issue. | IWB-07 | planned |

## E. Machine setup, hooks and cost (ecc-customization)

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-36 | Add one read-only `ecc drift` command: pins versus installed, both ECC installs, MCP launchers, plists. | `stack.conf:27` pins `openclaw@2026.9.6`; the machine reports 2026.11.1 (operator says 2026.11.3). No drift check exists beyond kit-diff. | ECC-01 | planned |
| R-37 | Pin the ECC version and warn on mismatch. | `stack.conf:16` says ECC 2.2.2 was validated; `s_ecc` installs whatever is current. | ECC-07 | planned |
| R-38 | Scan MCP configs for `@latest` or unversioned `npx`. | Operator reports four such servers; none are in the ecc-customization repository, so the configs outside it must be scanned. | ECC-01 | operator |
| R-39 | Mark observer hooks asynchronous and narrow `.*` matchers. | ECC `hooks.json` has about 16 `.*` matchers and 7 async flags. | ECC-04 | verify first |
| R-40 | Make the repository's own post-edit hook asynchronous. | An audit reported a 600 second synchronous post-edit hook; this repository's `.claude/settings.json` shows 150 seconds, so the claim comes from a different file. | ECC-04 | verify first |
| R-41 | Keep the command drain event driven and add a dead-letter folder. | `QueueDirectories` plus `StartInterval 3600` plus `RunAtLoad`; failed files can re-trigger the job. | ECC-05 | planned |
| R-42 | Render the plist from a template. | It hardcodes `/Users/bkh223` and a Node patch version. | ECC-05 | planned |
| R-43 | Lower the per-unit cost ceiling and send only high risk work to the top tier. | `team.json` ceiling is 10; `plan-json.json` default is 5. | ECC-06 | planned |
| R-44 | Point the gemini standard tier at a non-lite model. | `team.json` standard equals economical for gemini. | ECC-06 | planned |
| R-45 | Confirm reviewer panels short circuit, and if not, call the third member only on disagreement. | All panels list three providers. | ECC-06 | verify first |
| R-46 | Run Python only checks on Linux. | `check.yml` uses `macos-latest` with a 3.9 and 3.13 matrix. | ECC-08 | planned |
| R-47 | Align the runner lists. | Operator: `ECC_RUNNERS=claude,codex,gemini` against a recertify default that also checks Groq and Kimi. | ECC-01 | operator |
| R-48 | Reduce duplicate polling: hourly backup for the 5 minute watcher when the queue job delivers events. | Operator and audit agree; see R-22 and R-24. | PRB-02 | planned |
| R-49 | Lower the default model for the ops agent and thinking settings. | Operator: ops agent on Opus, `alwaysThinkingEnabled` on. Not reproduced; `~/.claude/settings.json` shows `sonnet` as the default model. | none | operator |

## F. Orchestrator

| ID | Recommendation | Evidence | Unit | State |
|---|---|---|---|---|
| R-50 | Keep `unittest` and pytest style tests in one runnable form. | R-17. | plan_lint | done |
| R-51 | Report cost per merged unit and time from plan to merge from the existing event log. | The event log and `runs/store.py` hold the timestamps; no summary command uses them for this. | IWB-03 | planned |

## What is not recommended

- Removing either ECC install. The Claude Code and Codex runners each need their own.
- Running a live model call inside any lint. The checks stay string and file based.
- Changing the approval broker, the merge queue or `run_gated`. They are the safety boundary.

## Baseline observation

The full suite at the starting commit ran 1156 tests with 15 failures, 7 errors and
11 skips in this sandbox. `AGENTS.md` says process tests fail where `ps` is blocked.
The comparison against this branch is in the delivery notes for the pull request.
