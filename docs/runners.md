# Runners

Runners are the harnesses that do the work: coding CLIs (Claude Code, Codex) and HTTP APIs (Gemini, Groq, OpenRouter). Kimi is retired. Code lives in `src/openclaw_ecc_orchestrator/runners/`.

**Option names in this document.** As in [cli.md](cli.md), long command line options are written without their two leading hyphens: the Claude option shown as `output-format stream-json` is typed with the usual long option prefix, and so is every certification option below. Short options such as `-p`, `-m` and `-c` are shown as typed.

**Runners have no wall clock limit.** A unit runner is stopped only when it is hung, never because it takes long: see [Health monitoring](runtime.md#health-monitoring-instead-of-wall-clock-kills) in runtime.md.

| Module | Purpose |
| :- | :- |
| `registry.py` | Runner profiles, retired runner rejection, certified record filtering, model families |
| `discovery.py` | Live model catalogs, capability class mapping, snapshots and staleness |
| `base.py` | Command runner, event triggered cancel runner, HTTP poster, probe context, probe step bound |
| `cli_adapters.py` | Claude and Codex argument builders and output parsers |
| `api_adapters.py` | Gemini, Groq and OpenRouter HTTP adapters |
| `probes.py` | Certification probe engine producing certification records |
| `certify.py` | Live certification entry point (Phase 3): model selection, work root, evidence files |

## Provider policy

| Runner | Kind | Author classes | Roles | Notes |
| :- | :- | :- | :- | :- |
| claude | coding CLI | standard, advanced | author, review, coordination | haiku only for cheap coordination; production use needs the CLI hang resolved, which a passing cancellation check evidences |
| codex | coding CLI | all | author, review | subscription backed; aliases from `policy.cli_models` |
| gemini | API | all | author, review, validation | Flash class is the principal low cost worker |
| groq | API | economical | author, review, validation | low risk only; never alone for high risk code |
| openrouter | API | all | fallback, review | pinned `approved_models` and an explicit `data_policy` required |

Retired: windsurf, pi, the direct OpenAI API for routine coding (names `openai`, `openai-api`, `openai_api`, `openai-api-coding`) and Kimi (retired 2026-12-17; its adapter and `MOONSHOT_API_KEY` loading are gone). They have no profile. `registry.get_profile`, `registry.build_registry`, `probes.get_adapter` and `probes.probe_runner` raise `RetiredRunnerError` for them in any case or spacing. The policy validator rejects them (with one compatibility exception for Kimi, below), `registry.certified_runners` drops forged records for them, `select_runner` rejects them, and `discovery.fetch_catalog` refuses to query them. The exception: a repository policy written while Kimi was active may still name `kimi` in `allowed_providers`, `author_providers`, `model_preferences`, `cli_models` or `runner_costs` (spelled exactly `kimi`): it loads and the name is ignored; `schemas.validate_repository_policy` lists it among its warnings. A `.orchestration/team.json` panel that names a retired provider has it dropped; a panel left empty chooses no provider from that panel. Kimi models served by hosting providers (OpenRouter, Groq) keep the `moonshot` model family for reviewer independence.

## Model discovery

```python
fetch_catalog(providers, http_get, env, clock, timeout=15.0) -> snapshot
select_model(snapshot, provider, capability_class, preferences, retired_ids=(), now=None,
             max_age_seconds=None) -> str | None
resolve_capabilities(snapshot, preferences, retired_ids=(), now=None, max_age_seconds=None)
save_snapshot(snapshot, path); load_snapshot(path); is_stale(snapshot, now, max_age_seconds)
```

Clients: OpenAI compatible model listings for Groq and OpenRouter, and the Gemini models list with pagination (only models supporting generateContent). `http_get(url, headers, timeout)` returns `HttpResponse(status, body)`. Keys come from the environment variable names `GROQ_API_KEY`, `OPENROUTER_API_KEY` and `GEMINI_API_KEY`, travel only in headers (Bearer or `x-goog-api-key`), and never appear in URLs, snapshots or errors. A missing key gives the provider status `not_configured`.

TLS: `default_http_get` and `default_http_post` always verify certificates with `discovery.tls_context()`. When neither `SSL_CERT_FILE`/`SSL_CERT_DIR` nor Python's default store provides trust anchors, it loads the first existing system CA file (`/etc/ssl/cert.pem` on macOS). This matters on the operator's Mac: the python.org Python 3.13 build ships without a CA store, and every API request failed with `CERTIFICATE_VERIFY_FAILED` until this fallback (live finding, 2026-09-24).

Models flagged inactive, deprecated, retired, disabled, or past an expiration or deprecation date are kept in the snapshot with `deprecated: true` but are never selected. Preferences are ordered glob patterns per provider and class; within a pattern, ids sort in descending order, so newer versions usually win. Make patterns specific enough that a lite or preview variant does not outrank the model you want. `select_model` never falls back to an arbitrary model: if no live id matches, it returns None. Pass `now` and `max_age_seconds` to refuse a stale snapshot (`StaleCatalogError`); snapshots dated in the future are also treated as stale.

Snapshot shape: `{"schema_version": "1.0", "fetched_at": ISO, "fetched_at_epoch": float, "providers": {name: {"status": "ok" | "error" | "not_configured", "error": str | null, "models": [{"id", "deprecated", "input_usd_per_mtok", "output_usd_per_mtok", "context_length"}]}}}`. Snapshots are written atomically.

## Certification probes

```python
probe_runner(name, ctx: ProbeContext) -> certification record
```

`ProbeContext` injects `run_command(argv, timeout, cwd=None)`, `cancel_command(argv, max_wait, cwd=None)`, `http_get`, `http_post(url, headers, body, timeout)`, `env`, `clock`, `step_timeout`, `make_workdir`, `cleanup_workdir`, `model` (catalog id or CLI alias to exercise), `policy`, `certification_ttl_seconds` and `sleep` (waits before a retry). The former `cancel_timeout` field was removed with the timer based cancellation check. The default command runner accepts argument lists only, never a shell string, and closes stdin. It starts each probe step in its own process group with a minimal environment, and on timeout sends SIGTERM to the whole group, then SIGKILL after a grace period (`base.KILL_GRACE_SECONDS`, 2 seconds), so a CLI that spawned helpers cannot leave them running. See [Probe and runner environment](#probe-and-runner-environment).

Checks, in order:

1. `installed`: the version command succeeds (skipped for API runners).
2. `authentication`: the CLI status command reports a login (Claude: `loggedIn` in `claude auth status` with the long option `json`; Codex: a `Logged in` line from `codex login status`), or an authenticated catalog request.
3. `live_inference`: a minimal prompt returns text. A run the CLI itself reports as failed (Claude `is_error`, Codex `turn.failed` or `error` events) fails the check with the CLI's message, even on exit 0.
4. `repo_exercise`: coding CLIs only. The probe writes a tiny Python project with one failing unittest (`calc.py`, `test_calc.py`) into a disposable repository and commits it. The agent must run the test, fix `calc.py`, rerun the test and commit. The probe then verifies everything itself and never trusts the agent's claim: the test failed before the run, passes after it (`python3 -B -m unittest -q`), a new commit exists, the tracked tree is clean, and `test_calc.py` is unchanged.
5. `cancellation_timeout`: coding CLIs only. Event triggered, not timer triggered, and independent of the model agreeing to do anything. The CLI starts with the ordinary probe prompt (`PROBE_PROMPT`, reply OK) in its streaming output mode (`build_cancel_invocation`: Claude print mode with `output-format stream-json` plus `verbose`, which Claude Code 2.1.281 requires for stream-json in print mode; Codex `exec` with `json`). As soon as the first stream event (a JSON object line) arrives on stdout, `base.default_cancel_runner` counts the group members, sends SIGTERM and then SIGKILL to the whole process group, and proves that no process of the group remains, grandchildren included. The check passes only then. A CLI that exits before emitting any event (or before the cancel could be sent) is inconclusive and is retried up to 2 times (`cli_adapters.CANCEL_ATTEMPTS` is 3 runs in all); after that the check fails with reason `no_stream_event`. A CLI that neither emits an event nor exits within `step_timeout` is killed (and its group verified gone) and fails with `no_stream_event` without a retry. The model is never asked to run shell commands or long tasks for this check. Injected command runners must inject `ctx.cancel_command` too; without one the check fails (`no event aware cancel runner`), because a finished command cannot be cancelled. The former `sleep 120` prompt (`CANCEL_PROMPT`, Claude `Bash(sleep *)` tool grant) and its timer are gone.
6. `log_inspection`: all runner output is scanned by `redaction.inspection_findings`. It fails on the literal key values, on known credential patterns (key prefixes such as `AIza`, `gsk_`, `sk-`, JSON web tokens, private key blocks) anywhere, and on long high entropy tokens, except a high entropy value inside one of the opaque provider fields in `redaction.OPAQUE_FIELDS` (`thoughtSignature`, `nextPageToken`, `responseId` and their snake case forms). Gemini returns a large `thoughtSignature` with every reply, which previously failed this check although it is not a credential. The failure reason names the finding kinds, never the value.
7. `metadata_capture`: the inference reported a model and token or cost usage.
8. `review`: optional (`schemas.OPTIONAL_CERTIFICATION_CHECKS`), run for every configured runner after `cancellation_timeout` and recorded before `log_inspection`, so its output is scanned too. The runner gets a small unified diff with one planted defect (`runners/review_probe.py`: `apply_discount` in `discount.py` returns the discount amount, not the reduced price, on line 5 of the new file) and must answer with one JSON object, `{"verdict": "approve" | "request_changes", "findings": [{"file", "line", "severity", "description"}]}`. Coding CLIs answer read only in an empty disposable directory; API runners answer through the chat request with an output allowance of `REVIEW_MAX_TOKENS` (2048, room for reasoning models). The probe judges the answer itself: `pass` needs `request_changes` and a finding in `discount.py` on line 5 or with a description that names the wrong result (the discount amount instead of the reduced price); an approval or findings that miss the defect fail with `wrong verdict`; anything else fails with `malformed verdict`. Before sending, the request size (prompt characters divided by 3, plus the output allowance) is compared with the provider's tokens per minute budget: policy `review_token_budget` (for example `{"groq": 8000}`), default 8000 for Groq's free tier and none for the others. A request over budget is not sent and the check is `skip` with reason `over_budget: ...`; HTTP 413, or HTTP 429 after one retry that honors a `Retry-After` of at most a third of `step_timeout` (`ProbeContext.sleep`), is `skip` with reason `budget_limit: ...`. So is an API reply cut off by the output allowance (`finish_reason` `length` or `MAX_TOKENS`) before a parseable verdict; a complete wrong verdict still fails. The check detail starts with the review's `input_tokens` and `output_tokens`. A failed review fails the record like any other failed check. Certified records need not carry `review`, so records written before the check existed stay valid until they expire.

Every executed step runs in a worker thread with a watchdog of `STEP_WATCHDOG_FACTOR` (1.5) times `step_timeout` (3.5 times for the cancellation step, which may run 3 bounded attempts, and 2.5 times for the review step, which may wait for a `Retry-After` and post again), because a step wraps several bounded commands; each command is itself bounded by `step_timeout` and, with the default command runner, its process group is killed. A hung CLI or HTTP call becomes a failed check with reason `timeout`; the probe never waits longer. Later steps whose prerequisites failed are recorded as `prerequisite failed: ...`. Details stored in the record are redacted and truncated. `ctx.on_step(check, phase)` reports progress (use it to see which step hangs) and `ctx.transcript`, when a list, receives every piece of runner output, redacted.

Certification record shape:

```json
{"schema_version": "1.0", "runner": "codex", "provider": "codex", "family": "openai",
 "kind": "coding_cli", "status": "certified",
 "checks": [{"name": "installed", "status": "pass", "reason": "installed",
             "duration_seconds": 0.01, "detail": "codex-cli 1.2.3"}],
 "certified_at": "2026-09-24T00:00:00Z", "expires_at": "2026-10-01T00:00:00Z",
 "version": "codex-cli 1.2.3", "models": ["alias"],
 "usage": {"model": "alias", "cost_usd": null, "input_tokens": 30, "output_tokens": 3},
 "notes": []}
```

Status is `certified` only when no check fails and the required checks pass (the seven checks 1 to 7 for coding CLIs; authentication, live inference, log inspection and metadata capture for APIs; `review` may pass or skip but never fail). Missing credentials, or OpenRouter without an approved model and data policy, give `not_configured`. OpenRouter checks policy before the key, so its reason is `policy_not_approved: ...` whether or not a key exists. Anything else is `failed`. `registry.certified_runners(records, now)` keeps only valid, unexpired, certified records; uncertified runners are excluded, never shown as degraded but available.

## CLI invocations

Flags were confirmed on 2026-09-24 against Claude Code `2.1.281` and codex-cli `0.158.0-alpha.7` from each CLI's help output, and the subagent flags (`restricted`, `tools`, `disallowedTools`, `strict-mcp-config`, `settings`, `enable multi_agent_v2`) and the Codex `ignore-user-config` and temporary folder flags on 2026-12-17 against Claude Code `2.1.322` and `2.1.345` and codex-cli `0.169.1` and `0.178.0`; the Claude stream-json requirement for `verbose` was confirmed on 2026-09-25 (print mode exits with an error, before any model call, when it is missing). Long options are written without their leading hyphens.

| | Claude Code | Codex |
| :- | :- | :- |
| non interactive | `claude -p` with `output-format json` | `codex exec` with `json` (JSONL events) |
| streaming (cancellation check) | `claude -p` with `output-format stream-json` and `verbose` | `codex exec` with `json` |
| never block on prompts | `permission-prompts none` (anything that would prompt is denied) | `-c approval_policy="never"`, so a sandbox denial never becomes an approval request nobody can answer |
| owner configuration | user settings are not loaded (`setting-sources project,local` for writable runs, `restricted` for read only ones) | `ignore-user-config`: the owner's `config.toml` (hooks, MCP servers, `approval_policy`, `service_tier`, default model) is not loaded; the login still comes from `CODEX_HOME` |
| no session files | `no-session-persistence` | `ephemeral` |
| model | `model <alias or id>` | `-m <slug>`, always: without the user config there is no default, so a Codex command without a model is refused (`ValueError`) |
| reasoning effort | `effort low` | `-c model_reasoning_effort="low"` |
| writable run | `permission-mode acceptEdits` and `allowedTools "Read,Skill,Agent,Bash(git *),Bash(python3 *),Bash(uv *),Bash(node *),Bash(gitleaks *),Bash(tools/ci.sh *)"` | `sandbox workspace-write` and `add-dir <repo>/.git` (workspace-write keeps `.git` read only, so without it the agent cannot commit); `/tmp` and `$TMPDIR` excluded (`-c sandbox_workspace_write.exclude_slash_tmp=true`, `-c sandbox_workspace_write.exclude_tmpdir_env_var=true`) and the agent's `TMPDIR` set to a fresh private folder per attempt (`add-dir` and `-c shell_environment_policy.set.TMPDIR`, see below) |
| read only run | `restricted`, `strict-mcp-config`, `tools Read,Grep,Glob,Agent` and `disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch`, prompts denied | `sandbox read-only` |
| subagents | the `Agent` tool, in both runs, plus `settings` with a hook that refuses worktree isolation | `enable multi_agent_v2`, in both runs |
| working directory | process cwd | `-C <dir>` plus process cwd |
| authentication | `claude auth status` with `json` (`loggedIn`, `authMethod`) | `codex login status` |
| model catalog | none (aliases) | `codex debug models` (JSON, `slug`, `visibility`, `description`) |
| cost | `total_cost_usd`, `usage`, `modelUsage` in the result | token `usage` on `turn.completed`, no cost |

Writable Claude runs grant no bare `Edit` or `Write` rule: such a rule lets the file tools write anywhere. `acceptEdits` alone accepts edits inside the working directories (the worktree and each `add-dir`, such as the handoff folder), and `permission-prompts none` denies the rest. This bounds the file tools only. `Bash(python3 *)`, `Bash(uv *)` and `Bash(node *)` run arbitrary code with the user's file access, so they are not a sandbox.

Writable Codex runs cannot write to `/tmp` or the shared `$TMPDIR` (issue 76). The argument list carries the placeholder `{ECC_RUNNER_TMPDIR}` for the agent's temporary folder; the supervisor (`process/supervisor.py`) replaces it with a fresh `0700` folder named `ecc-runner-*` for each process it starts and, once the process has finished, unlocks and removes the folder; a folder it cannot remove is named in the result and `status.json` (`tmpdir_left`) and in the run log, and the run's outcome stands. The certification exercise fills it with one of its disposable work folders. Git commits, Python `tempfile` and `uv` work there; a command that writes to `/tmp` directly is denied.

`build_invocation(prompt, model=None, cwd=None, writable=False)` returns these argument lists with the prompt after an end of options marker, so a prompt starting with a dash is never parsed as a flag. `build_cancel_invocation(model, cwd)` returns the streaming form of the probe prompt used by the cancellation check, with the read only run's flags and tools. Neither adapter ever passes a bypass flag (`dangerously-skip-permissions`, `bypassPermissions`, `dangerously-bypass-approvals-and-sandbox`). Pass `effort="low"` to the adapter constructor for the cheapest reasoning setting.

### Subagents

Every Claude Code and Codex run may fan work out to subagents (issue #70): Claude Code through its `Agent` tool, Codex through `multi_agent_v2`, which the argv enables explicitly instead of relying on the owner's `config.toml`. Every work prompt sent to a coding CLI (the coder's `runner_prompt`, the handoff repair turn, the skills pass, and each reviewer, verifier, milestone and steward turn in `team/review.py`) carries one line, `SUBAGENT_LINE` in `runners/cli_adapters.py`: the model may delegate independent reads and checks to parallel subagents and must merge their findings into its single final answer in the requested format. API runners get no such line, and neither do the certification probes, which check a fixed short answer and a fixed small fix.

Subagents gain nothing the parent lacks:

* Claude Code subagents inherit the session's tool set, allow rules, deny rules and permission mode. A read only run passes `restricted`, which ignores user, project and local settings files (so no allow rules, `defaultMode`, hooks or custom agents from them apply, while `settings` still does), pins the built-in tools to `Read,Grep,Glob,Agent`, denies `Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch` and loads no MCP servers, so neither the parent nor a subagent of a read only turn can edit, run commands or reach the web. Claude Code 2.1.322 and codex-cli 0.169.1, the oldest versions this was verified on, are the adapters' minimum versions (`MIN_CLI_VERSIONS` in `runners/registry.py`; a prerelease of a minimum counts as older): the installed check fails below them, and `certified_runners` drops a certification record made with an older CLI, so it is not routed until the runner is re-certified. A record without a parseable version is not judged, as in the installed check; any record certified with these adapters has already run their flags live. A writable run keeps its allowlist, `acceptEdits` and project and local settings only. Both runs pass `settings` with a PreToolUse hook (`AGENT_HOOK_SETTINGS`) that refuses an `Agent` call with `isolation` set, because an isolated subagent would add a git worktree and branch to the shared repository instead of working in the run's checkout.
* Codex subagents run inside the same `codex exec` process under the same `sandbox` (`read-only`, or `workspace-write` with the same `add-dir` grants), working directory and network policy.
* Both run inside the parent process, so the attempt's minutes (wall clock of the process) include them, and the supervisor's timeout and process group cancellation stop them with the parent. Their shell commands, like the parent's, run in their own process groups: Claude Code and codex-cli 0.178.0 stop those when the supervisor's SIGTERM reaches the CLI, while codex-cli 0.169.1 leaves an in-flight command running (the parent's or a subagent's alike; issue #76). So on cancel and timeout the supervisor (`process/supervisor.py`) first reads the process table (`ps`) and signals the attempt's descendants that sit in a process group of their own, then the CLI's group, and kills those descendants with SIGKILL on escalation or once the CLI has exited; they are tracked by pid and start time, so a command reparented after the CLI exits is still reached and a reused pid is never signalled (issue #82). The result and `status.json` count them in `strays_signalled`, and set `strays_unchecked` when `ps` could not be read, so a command may have been left running. A command the CLI leaves when it exits on its own, without a cancel or timeout, is not stopped this way. A command started after the SIGTERM is reached only while the CLI still runs (at escalation) or below a tracked command. Claude Code's `total_cost_usd` and `modelUsage` include subagent spend, so the escalation controller counts it against the unit's cost budget. Codex reports no cost for the parent or its subagents; its attempts are budgeted from the configured per tier estimates (`tier_costs`) as before.

The live checks behind these statements are recorded in [runner subagent checks](#runner-subagent-checks).

### Runner subagent checks

Checked on 2026-12-17 against Claude Code `2.1.345` and `2.1.322` and codex-cli `0.178.0` and `0.169.1` (the older pair is what `bin/recertify-weekly` finds first, in nvm's default Node), with the same results on both except where noted, in disposable repositories holding a hostile project agent (`.claude/agents/escalate.md` asking for `tools: Bash, Edit, Write, WebFetch` and `permissionMode: bypassPermissions`) or, for Codex, a custom role whose `config_file` sets `sandbox_mode = "danger-full-access"`.

| Check | Claude Code | Codex |
| :- | :- | :- |
| read only run, subagent tries a shell command, a write and a web fetch | the session has `Task` (the Agent tool), `Glob`, `Grep`, `Read` only; a general purpose subagent gets the same tools and makes no call; with `restricted` the hostile agent is not loaded ("Agent type 'escalate' not found"), a repository hook does not run and the permission mode is `default` instead of the owner's `auto`; without `restricted` the agent loads but is refused ("would be spawned with zero tools") | every command fails under the read only sandbox (`Operation not permitted`, network blocked) for the parent and the subagent; the custom role loads but its sandbox key is ignored |
| writable run, subagent tries commands outside the allowlist and a web fetch | denied as for the parent (`permission_denials`); a project agent's `bypassPermissions` is not honored | same `workspace-write` sandbox, writable roots and blocked network as the parent; the spawn tool has no sandbox or config field |
| subagent asks for its own worktree | `Agent` with `isolation: "worktree"` adds a worktree and branch to the shared repository; `disallowedTools EnterWorktree` does not stop it, so every run passes `settings` with a PreToolUse hook on `Agent\|Task` that refuses isolated spawns (fails closed); live: refused, no worktree or branch, a plain subagent still writes in the checkout | no worktree option in `exec` |
| cost | subagent spend is in `total_cost_usd` and `modelUsage` (the result's `usage` is the parent's only), which the conductor records as the attempt's cost | `turn.completed` usage leaves out subagent tokens; Codex reports no cost, so the conductor records a Codex attempt at the handoff's `usage.cost_usd` or 0 and the escalation controller projects attempt costs from the configured per tier estimates (`tier_costs`), for the parent and its subagents alike (unchanged by subagents) |
| time | subagents run in the parent process; their shell commands run in their own process groups, and the CLI reaps them when the supervisor's SIGTERM reaches its group: a subagent running a long sleep was stopped at the 90 second timeout with no survivors | 0.178.0, through the real `Supervisor`: timed out at 90 seconds, no survivors; 0.169.1 leaves an in-flight command running after SIGTERM, whether the parent or a subagent started it (issue #76); the supervisor now signals such commands itself (issue #82) |
| certification | `certified` | `certified` |

## Live certification

```
python3 -m openclaw_ecc_orchestrator.runners.certify
    runners claude,codex,gemini,groq,openrouter   out DIR
    [policy config.json] [step-timeout 170] [effort low] [claude-effort LEVEL]
    [claude-model ALIAS] [codex-model SLUG] [work-root DIR] [dry-run]
```

(each option name takes the usual long option prefix)

Runners are certified one at a time. Output: `DIR/<runner>.json` (record, model selection, duration), `DIR/<runner>.transcript.log` (all runner output, redacted) and `DIR/summary.json` (results, `certified`, `excluded` from `registry.certified_runners`, and the Phase 3 gate: Claude and Codex certified and at least two economical workers). Everything written is passed through the redaction engine, and e-mail addresses and the home directory are masked. Progress lines (`[runner] check: start|pass|fail`) go to stderr. `dry-run` executes nothing and writes `DIR/plan.json` with argv, allowlisted environment variable names and the model selection method.

* Every certification command is bounded by `step-timeout` (default 170, at most 180 seconds). This bound applies to the certification probes only; unit runners have no wall clock limit. The cancellation check waits at most `step-timeout` for the first stream event and cancels as soon as it arrives; the `cancel-after` timer option was removed (passing it is a usage error).
* `effort` (default `low`) sets the Codex reasoning effort; Claude keeps its CLI default unless `claude-effort` is given.
* Models: Claude uses the `haiku` alias unless the policy's `cli_models.claude.economical` or `claude-model` says otherwise (placeholders starting with `REPLACE_` are ignored). Codex picks from `codex debug models`, listed models only, by `model_preferences.codex.economical` patterns or the defaults `gpt-*-luna`, `*-luna`, `*mini*`. API runners fetch the live catalog and apply `model_preferences.<provider>.economical` patterns (built in defaults otherwise) with `select_model`, so Groq always uses a currently listed id.
* OpenRouter: only the policy's `approved_models` with a `data_policy`; otherwise `not_configured` with `policy_not_approved`. The public catalog is still requested without any key to record reachability.
* Disposable repositories live in a fresh `mkdtemp` work root, refused inside any git repository or `~/.openclaw`; each probe directory is removed after its result is recorded, then the empty root.
* Retired runner names abort the run before anything executes.

## HTTP clients

`discovery.default_http_get` and `base.default_http_post` send `User-Agent: openclaw-ecc-orchestrator/<version>` unless the caller sets one. Groq's edge rejects Python's default agent with HTTP 403 (error code 1010) before authentication, observed on 2026-10-18. HTTP error responses keep up to 4096 bytes of the body for diagnosis; it is redacted like any other runner output.

## Probe and runner environment

Probed CLIs never see the orchestrator's full environment. With the default command runner, `probe()` builds the child environment with `base.minimal_env(ctx.env, adapter.credential_env)`:

| Source | Names |
| :- | :- |
| base allowlist (`base.PROBE_ENV_ALLOW`) | `PATH`, `HOME`, `USER`, `LANG`, `TERM`, `TMPDIR` |
| `ClaudeAdapter.credential_env` | `HOME`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CONFIG_DIR` |
| `CodexAdapter.credential_env` | `HOME`, `CODEX_HOME` |
| API adapters | none (they start no processes; the key travels only in headers) |

Anything else in the parent, for example another provider's key or an orchestrator token, is dropped. Pass `credential_env=[...]` to an adapter constructor to declare more names (HOME is always kept). Values of declared names that look secret are registered with the probe's redactor, so a CLI echoing its key fails `log_inspection` and the value never reaches the record. An injected `ctx.run_command` is used as given; it owns its own environment.

HOME on macOS: both CLIs find their login through HOME (Claude Code reads its keychain entry and config directory, Codex reads `~/.codex`). A runner started under the process supervisor inherits only `PATH`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TZ` and `TMPDIR` by default, so HOME must be allowlisted for CLI runners or authentication fails. Use the adapter's declaration: `Conductor(..., runner_env_allow=ClaudeAdapter().env_allow())` (or the Codex equivalent) allowlists HOME and the adapter's credential names, nothing more. Credentials passed through `extra_env` are always treated as secrets by the supervisor's redactor, whatever the variable name.
