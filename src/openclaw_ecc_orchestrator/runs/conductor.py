"""Conductor facade: wires run state, worktrees, runners, gates, review,
approvals and the merge queue into one lifecycle per unit.

The conductor holds no authority of its own beyond the run lease; every
state change goes through the RunManager, so a replacement conductor can
resume from the store after a restart.

Lifecycle of one unit:

1. `assign_unit` classifies the plan unit, asks the escalation controller
   for the attempt tier, selects a certified runner for it, and records the
   routing decision with the assignment.
2. `start_unit` snapshots shared git state, creates the worktree and starts
   the runner with `ECC_HANDOFF_PATH` (where the runner writes its handoff)
   and `ECC_UNIT_ID` in its environment.
3. `wait_unit` renews the lease while the runner works, then: marks the
   process finished (and emits `unit.completed`), compares shared git state,
   records usage, validates the handoff (`schemas.validate_handoff`),
   verifies (gates, actual diff against scope, re-classification) and
   records the escalation outcome.

Runners and gates have no wall clock limit. While they run, the supervisor
checks their health every `health.interval_seconds` (`process.health`); only
`health.flat_checks_for_hang` consecutive checks without any progress signal
cancel the process group (reason `hung`). The first flat check emits
`attention.required` (`suspected_hang`), a confirmed hang emits
`attention.required` (`hung_cancelled`), and `unit.health` is emitted on each
health state change. `budget.minutes` is advisory: a runner that passes it
gets `attention.required` (`long_running`) once per multiple of the budget
and is never cancelled for it.
4. `record_review` accepts only a review that names the verified head and
   meets the review tier and independence for the actual diff, then
   requests a merge approval bound to that head.
5. `enqueue_merge` hands the broker request id to the merge queue, which
   consumes the approval through the broker.
"""

import contextlib
import copy
import json
import logging
import os
import threading
import time

from .. import schemas
from ..gates.runner import run_gates
from ..merge_queue.conflicts import diff_stats, out_of_scope_changes
from ..merge_queue.dispatch import Dispatcher
from ..merge_queue.queue import approval_request_id
from ..plugin.summary import summarize_required_user_actions
from ..process import health as H
from ..routing.classify import classify
from ..routing.escalation import AttemptOutcome, EscalationController, cost_grant, owner_grant, replay
from ..routing.selection import review_satisfies, select_reviewer, select_runner
from ..runners.cli_adapters import SUBAGENT_LINE, git_write_dir
from ..runners.registry import model_family
from ..worktrees.git import git_out, rev_exists, run_git
from ..worktrees.shared_skills import SharedSkillsError, dirty_shared_skills, init_shared_skills
from . import repair as R
from . import state as S
from .agent_budget import month_key, month_to_date_usd, projected_attempt_usd, requested_by
from .envelope import SCHEMA_VERSION, check, envelope
from .manager import MERGE_SUMMARY_KEYS, RunError
from .store import StoreError, iso

try:  # provided by the worktrees package; optional until it lands
    from ..worktrees.guard import diff_shared_git_state, refs_only, snapshot_shared_git_state, target_move_paths
    DEFAULT_GIT_STATE_GUARD = (snapshot_shared_git_state, diff_shared_git_state)
except ImportError:  # pragma: no cover - depends on the installed tree
    DEFAULT_GIT_STATE_GUARD = None

log = logging.getLogger(__name__)

MAX_PROGRESS_EVENTS = 200
MAX_HANDOFF_BYTES = 256 * 1024
HANDOFF_ENV = "ECC_HANDOFF_PATH"
# Placeholders a runner command may carry; start_unit replaces them with the
# attempt's handoff file and its folder. CLI runners cannot always read their
# environment (Claude print mode denies printenv) or write outside the
# worktree, so the literal path goes in the prompt and the folder is granted
# with --add-dir (live finding, run rmcp-m0d, 2026-10-19).
HANDOFF_PATH_TOKEN = "{ECC_HANDOFF_PATH}"
HANDOFF_DIR_TOKEN = "{ECC_HANDOFF_DIR}"
# Consecutive requests for changes from one reviewer role before the unit
# stops for the owner instead of trying again.
REJECTION_CAP = 3


def grant_git_dir(argv, path):
    """``argv`` with its ``--add-dir <path>/.git`` grant pointed at the directory
    git really writes when committing in the worktree at ``path``. The command
    is built before the worktree exists, when ``.git`` is not yet the pointer
    file of a linked worktree, so the grant named the pointer and Codex could
    not commit: ".git is outside the writable sandbox roots" (live finding,
    iwb runs 2026-11-06 to 2026-11-08: the first attempt of most units)."""
    if not argv:
        return argv
    stale, real = os.path.join(path, ".git"), git_write_dir(path)
    if real == stale:
        return argv
    return [real if a == stale and i and argv[i - 1] == "--add-dir" else a for i, a in enumerate(argv)]


def runner_usage(stdout):
    """``{"cost_usd": x}`` from a coding CLI's own JSON result line (Claude's
    ``total_cost_usd``), read from the raw stdout inside the process handle.
    Agents rarely fill ``usage`` in their handoff, so without this every unit
    reported 0.0 (live finding, rm-m0f)."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{") or "total_cost_usd" not in line:
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        value = doc.get("total_cost_usd") if isinstance(doc, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return {"cost_usd": float(value)}
    return {}


def fill_handoff_tokens(argv, handoff_path):
    """Return argv with the handoff placeholders replaced (no-op without them)."""
    folder = os.path.dirname(handoff_path)
    return [str(a).replace(HANDOFF_PATH_TOKEN, handoff_path).replace(HANDOFF_DIR_TOKEN, folder)
            for a in argv]
UNIT_ENV = "ECC_UNIT_ID"
_UNSET = object()
# Failures that leave durable state untouched and are worth retrying.
TRANSIENT_ERRORS = (OSError, StoreError, TimeoutError)


class Conductor:
    def __init__(self, conductor_id, *, manager, worktrees, supervisor, queue, broker=None, emitter=None,
                 repo_checks=None, target_branch="main", log_root, runner_timeout=None, gate_timeout=None,
                 runner_env_allow=(), protected_globs=(), clock=time.time, policy=None, certified_runners=None,
                 catalog=None, breaker=None, tier_costs=None, lease_renew_interval=10.0,
                 git_state_guard=_UNSET, health_override=None, auto_retry=False, handoff_repair_turns=0,
                 repair_timeout=900.0, skills_pass=None, skills_pass_argv=None, lessons_state_dir=None):
        """`runner_timeout` and `gate_timeout` are optional hard wall clock
        ceilings in seconds, None (off) by default; setting them is
        discouraged because health monitoring already stops hung processes.
        `health_override` (a `process.health.HealthSettings`) replaces the
        policy and unit health settings; tests use it for short intervals.
        `auto_retry` returns a failed unit to `ready` when its escalation
        controller allows another attempt (TEAM-DELIVERY-v2 5.1);
        `handoff_repair_turns` allows that many handoff-only repair turns per
        attempt (5.2), each limited to `repair_timeout` seconds."""
        self.id = conductor_id
        self.manager = manager
        self.worktrees = worktrees
        self.supervisor = supervisor
        self.queue = queue
        self.broker = broker
        self.emitter = emitter
        self.repo_checks = repo_checks
        self.target = target_branch
        self.log_root = os.path.abspath(log_root)
        self.runner_timeout = runner_timeout
        self.gate_timeout = gate_timeout
        self.runner_env_allow = tuple(runner_env_allow)
        self.protected_globs = tuple(protected_globs)
        self.clock = clock
        self.policy = policy
        self.certified_runners = certified_runners
        self.catalog = catalog
        self.breaker = breaker
        self.tier_costs = dict(tier_costs or {})
        self.lease_renew_interval = float(lease_renew_interval)
        # (snapshot(repo) -> dict, diff(before, after, allow_refs=()) -> list[str]) or None
        self.git_state_guard = DEFAULT_GIT_STATE_GUARD if git_state_guard is _UNSET else git_state_guard
        self.health_override = health_override
        self.auto_retry = bool(auto_retry)
        self.handoff_repair_turns = int(handoff_repair_turns)
        self.repair_timeout = float(repair_timeout)
        # team.json "skills_pass" (TEAM-DELIVERY v6 4.5); `skills_pass_argv(prompt, path)`
        # replaces the Claude command line in tests.
        self.skills_pass = dict(skills_pass) if isinstance(skills_pass, dict) else None
        self.skills_pass_argv = skills_pass_argv
        # TEAM-DELIVERY v7 4.6: failures and coders' `Lesson:` notes feed the run's lessons log.
        self.lessons_state_dir = lessons_state_dir
        self.dispatcher = Dispatcher(manager)
        self._handles = {}
        self._cancel_terminal = {}
        self._handoff_paths = {}
        self._log_paths = {}
        self._repair_argv = {}
        self._repairs_used = {}
        self._git_before = {}
        self._stages = {}
        self._controllers = {}
        self._lease_due = {}
        self._lock = threading.Lock()

    # == run level ==
    def create_run(self, plan, run_id=None, dry_run=False, metadata=None, replace=False):
        repo = self.worktrees.repo
        if not rev_exists(repo, f"refs/heads/{self.target}"):
            return envelope("run.create", ok=False, checks=[check("target_branch_exists", False, self.target)])
        base = git_out(["rev-parse", f"refs/heads/{self.target}"], repo)
        run_metadata = copy.deepcopy(metadata or {})
        run_metadata.update({"base_commit": base, "target_branch": self.target})
        return self.manager.create_run(plan, self.id, run_id=run_id, dry_run=dry_run, policy=self.policy,
                                       metadata=run_metadata, replace=replace)

    def resume(self, run_id, dry_run=False):
        return self.manager.resume(run_id, self.id, dry_run=dry_run)

    def abandon(self):
        """Forget live handles without touching durable state (simulated crash
        or clean conductor shutdown before a handoff)."""
        with self._lock:
            self._handles.clear()
            self._cancel_terminal.clear()
            self._handoff_paths.clear()
            self._git_before.clear()
            self._stages.clear()
            self._controllers.clear()
            self._lease_due.clear()

    def required_user_actions(self, run_id):
        run = self.manager.load(run_id)
        pending = self.broker.pending(run_id) if self.broker else []
        return summarize_required_user_actions(run, pending, queue_state=self.queue.state(), now=self.clock())

    def _attention(self, run_id, unit_id, reason, **data):
        return self._emit("attention.required", run_id, unit_id, dict(data, reason=reason))

    def _emit(self, event_type, run_id, unit_id, data):
        if self.emitter is None:
            return []
        try:
            self.emitter.emit(event_type, run_id, unit_id=unit_id, data=data)
        except Exception as exc:  # emission must never break the lifecycle
            return [f"event emission failed: {exc}"]
        return []

    # == health ==
    def health_settings(self, unit=None, policy=_UNSET):
        """Health settings for a unit: repository policy, then the unit's own
        `health` block, then the conductor's `health_override`."""
        policy = self.policy if policy is _UNSET else policy
        try:
            return H.resolve_health_settings(policy, unit, self.health_override)
        except H.HealthSettingsError:  # validated at create_run; never fail open or closed here
            return H.HealthSettings()

    def _health_listener(self, run_id, unit_id, attempt, settings, process="runner", gate=None, budget=None):
        """Callback for every health check of one process: emits
        `unit.health` on state changes, `attention.required` for
        `suspected_hang`, `hung_cancelled` and (runners) `long_running`."""
        notified = {"long_running": 0}

        def on_check(result):
            base = {"process": process, "attempt": attempt}
            if gate is not None:
                base["gate"] = gate
            if result.changed:
                self._emit("unit.health", run_id, unit_id, dict(
                    base, state=result.state, previous=result.previous_state, flat_checks=result.flat_checks,
                    flat_checks_for_hang=settings.flat_checks_for_hang,
                    interval_seconds=settings.interval_seconds, evidence=result.evidence))
                if process == "runner":
                    try:
                        self.manager.annotate_unit(run_id, self.id, unit_id, "health", {
                            "state": result.state, "attempt": attempt, "flat_checks": result.flat_checks,
                            "interval_seconds": settings.interval_seconds,
                            "flat_checks_for_hang": settings.flat_checks_for_hang,
                            "checked_at": result.evidence.get("checked_at")})
                    except Exception:  # noqa: BLE001 - status only; the lease may be elsewhere
                        pass
                if result.state == H.SUSPECTED_HANG:
                    self._attention(run_id, unit_id, "suspected_hang", detail=dict(base, evidence=result.evidence))
                elif result.state == H.HUNG:
                    self._attention(run_id, unit_id, "hung_cancelled", detail=dict(base, evidence=result.evidence))
            if budget and budget.get("seconds"):
                total = budget["used_seconds"] + float(result.elapsed_seconds or 0.0)
                multiple = int(total // budget["seconds"])
                if multiple >= 1 and multiple > notified["long_running"]:
                    notified["long_running"] = multiple
                    self._attention(run_id, unit_id, "long_running", detail=dict(
                        base, elapsed_minutes=round(total / 60.0, 2), budget_minutes=budget["minutes"],
                        multiple=multiple, note="budget.minutes is advisory; the runner keeps running"))
        return on_check

    def _minutes_budget(self, unit, plan_unit):
        """Advisory minutes budget of a unit (per unit, all attempts), tightened
        by the policy's `max_minutes_per_unit` when present."""
        budget = (plan_unit or {}).get("budget") or unit.get("budget") or {}
        minutes = budget.get("minutes", budget.get("max_minutes"))
        ceiling = ((self.policy or {}).get("budget") or {}).get("max_minutes_per_unit")
        values = [float(v) for v in (minutes, ceiling)
                  if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
        if not values:
            return None
        limit = min(values)
        return {"minutes": limit, "seconds": limit * 60.0,
                "used_seconds": float(unit.get("minutes_used") or 0.0) * 60.0}

    # == gates ==
    def gate(self, unit, worktree, run_id=None):
        """Run the unit's gates in `worktree`, health monitored. With
        `run_id`, health changes of a gate command are emitted as events."""
        settings = self.health_settings(unit)
        on_health = None
        if run_id is not None and unit.get("id"):
            listeners = {}

            def on_health(name, result):
                if name not in listeners:
                    listeners[name] = self._health_listener(run_id, unit["id"], None, settings, process="gate",
                                                            gate=name)
                listeners[name](result)
        return run_gates(unit, worktree, repo_checks=self.repo_checks, supervisor=self.supervisor,
                         protected_globs=self.protected_globs, timeout=self.gate_timeout,
                         log_dir=os.path.join(self.log_root, "gates"), clock=self.clock,
                         health=settings, on_health=on_health)

    # == routing ==
    def _classify(self, run, unit_id, stats=None, previous_attempt_failed=False):
        return classify(self.manager.plan_unit(run, unit_id), self.policy, stats,
                        previous_attempt_failed=previous_attempt_failed)

    def _controller(self, run, unit_id):
        """The unit's escalation controller, rebuilt from the persisted record
        (by replaying its attempts) after a conductor restart."""
        key = (run["run_id"], unit_id)
        with self._lock:
            ctrl = self._controllers.get(key)
        if ctrl is not None:
            return ctrl
        classification = self._classify(run, unit_id)
        if not classification.ok:
            return None
        ctrl = EscalationController(self.manager.plan_unit(run, unit_id), classification,
                                    tier_costs=self.tier_costs, clock=self.clock, policy=self.policy)
        record = (run["units"][unit_id].get("annotations") or {}).get("escalation") or {}
        replay(ctrl, record.get("attempts"), owner_grant(run["units"][unit_id]),
               cost_grant(run["units"][unit_id]))
        with self._lock:
            self._controllers[key] = ctrl
        return ctrl

    def _needs_user(self, run_id, unit_id, reason, detail, op):
        self.manager.transition(run_id, self.id, unit_id, S.NEEDS_USER, reason=reason)
        return envelope(op, ok=False, changed=True, checks=[check(reason, False, detail)],
                        required_user_actions=[{"kind": "resolve_needs_user", "run_id": run_id, "unit_id": unit_id,
                                                "detail": detail}])

    def _agent_cap_refusal(self, run, tier, selection):
        """`agent_cap_refusal` for the author attempt about to be dispatched."""
        return self.agent_cap_refusal(run, projected_attempt_usd(selection.estimated_cost_usd, tier,
                                                                 self.tier_costs))

    def _extra_call_refusal(self, run, tier, what):
        """`agent_cap_refusal` for a paid runner call inside an author attempt
        (the handoff repair turn, the skills pass), projected at `tier_costs`
        for the unit's tier (issue #104)."""
        return self.agent_cap_refusal(run, projected_attempt_usd(None, tier, self.tier_costs), what=what)

    def _record_extra_spend(self, run_id, unit_id, role, provider, model, tier, cost, error):
        """Record a handoff repair turn or skills pass in `metadata.team_spend`,
        dated now, so the monthly cap of the run's agent counts it (issue #104)."""
        run = self.manager.load(run_id)
        if requested_by(run) is None:
            return  # an unattributed run counts toward no cap (docs/routing.md)
        usable = isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0
        entry = {"role": role, "unit_id": unit_id, "provider": provider, "model": model, "tier": tier,
                 "cost_usd": float(cost) if usable else 0.0, "error": bool(error), "at": iso(self.clock())}
        res = self.manager.record_team_spend(run_id, self.id, entry)
        if not res.get("ok"):
            log.warning("run %s: %s by %s not recorded for the monthly cap: %s", run_id, role, provider,
                        "; ".join(str(c.get("detail")) for c in res.get("checks") or []))

    def agent_cap_refusal(self, run, projected, what="attempt"):
        """`(refusal, warnings)`. The refusal is `(reason, detail)` when spending
        `projected` USD next would take the run's agent over its monthly cap,
        or when this month's spend cannot be read in full; None when the work
        may go ahead. The warnings name attempts that could not be priced.
        `what` names the next spend in the detail (an attempt, a review turn)."""
        agent = requested_by(run)
        caps = ((self.policy or {}).get("budget") or {}).get("monthly_usd_by_agent") or {}
        if not isinstance(agent, str) or agent not in caps:
            return None, []
        month, spent, warnings, unreadable = month_key(self.clock()), 0.0, [], []
        store = self.manager.store
        for rid in store.list_runs():
            # A directory with neither a snapshot nor events holds no run:
            # taking the lock of an unknown run id leaves one behind.
            if not store.exists(rid):
                continue
            try:
                usd, notes = month_to_date_usd([self.manager.load(rid)], agent, month, self.tier_costs)
            except Exception as exc:  # never skip a run: that would undercount the month
                unreadable.append((rid, f"{type(exc).__name__}: {exc}"))
                continue
            spent += usd
            warnings += notes
        for note in warnings:
            log.warning(note)
        if unreadable:
            return ("agent_spend_unavailable", (
                f"agent {agent} has a monthly cap, but its spend for {month} cannot be read: "
                f"{', '.join(rid for rid, _ in unreadable)} failed to load ({unreadable[0][1]}); "
                "repair or remove these runs (a run that was only locked needs no repair), then resume the unit"
            )), warnings
        cap = float(caps[agent])
        if spent + projected > cap + 1e-9:
            nxt = "" if what == "attempt" else f" for the next {what}"
            return ("agent_monthly_cap_exceeded", (
                f"agent {agent} monthly cap {cap:.2f} USD for {month}: month to date {spent:.4f} USD plus "
                f"projected {projected:.4f} USD{nxt} exceeds the cap")), warnings
        return None, warnings

    def assign_unit(self, run_id, unit_id, worker_id=None, *, large_context=False):
        """Route and assign a ready unit: classify, take the tier from the
        escalation controller, select the cheapest eligible certified runner,
        and record the routing decision with the assignment. `worker_id`
        defaults to the selected runner name."""
        op = "unit.assign"
        run = self.manager.load(run_id)
        unit = run["units"].get(unit_id)
        if unit is None or unit["state"] != S.READY:
            return envelope(op, ok=False, checks=[check("unit_ready", False, unit["state"] if unit else "unknown")])
        ctrl = self._controller(run, unit_id)
        if ctrl is None:
            errors = "; ".join(self._classify(run, unit_id).errors)
            return self._needs_user(run_id, unit_id, "classification_invalid", errors, op)
        action = ctrl.next_action()
        if action["action"] in ("stop", "done"):
            return self._needs_user(run_id, unit_id, "escalation_stopped", action["reason"], op)
        classification = self._classify(run, unit_id)
        tier = action["tier"]
        selection = select_runner(tier, self.certified_runners or [], self.catalog, self.policy, role="author",
                                  risk=classification.risk, breaker=self.breaker, now=self.clock(),
                                  large_context=large_context)
        if not selection.ok:
            return self._needs_user(run_id, unit_id, "no_eligible_runner", "; ".join(selection.reasons), op)
        refusal, cap_warnings = self._agent_cap_refusal(run, tier, selection)
        if refusal:
            self.manager.annotate_unit(run_id, self.id, unit_id, "agent_cap", {"stage": "author",
                                                                                "at": iso(self.clock())})
            res = self._needs_user(run_id, unit_id, refusal[0], refusal[1], op)
            res["warnings"] = list(res.get("warnings") or []) + cap_warnings
            return res
        routing = {"tier": tier, "runner": selection.runner, "provider": selection.provider,
                   "model": selection.model, "family": selection.family,
                   "estimated_cost_usd": selection.estimated_cost_usd, "escalation": action}
        res = self.dispatcher.dispatch_unit(run_id, self.id, unit_id, worker_id or selection.runner,
                                            routing=routing)
        res["operation"] = op
        res["warnings"] = list(res.get("warnings") or []) + cap_warnings
        return res

    def _record_outcome(self, run_id, unit_id, passed, objective, reason, cost_usd=0.0):
        """Feed one finished attempt to the escalation controller, persist
        its record, and stop the unit (needs_user) when the controller says
        no further attempt is allowed."""
        run = self.manager.load(run_id)
        ctrl = self._controller(run, unit_id)
        if ctrl is None or ctrl.finished:
            return None
        routing = run["units"][unit_id].get("routing") or {}
        nxt = ctrl.record(AttemptOutcome(passed=passed, objective_failure=objective, cost_usd=max(0.0, cost_usd),
                                         runner=routing.get("runner"), provider=routing.get("provider"),
                                         model=routing.get("model"), reason=reason, at=iso(self.clock())))
        self.manager.annotate_unit(run_id, self.id, unit_id, "escalation", ctrl.to_record())
        if nxt["action"] == "stop":
            state = self.manager.load(run_id)["units"][unit_id]["state"]
            if S.NEEDS_USER in S.TRANSITIONS.get(state, ()):
                self.manager.transition(run_id, self.id, unit_id, S.NEEDS_USER, reason="escalation_stopped")
        elif not passed and self.auto_retry and nxt["action"] not in ("done",):
            state = self.manager.load(run_id)["units"][unit_id]["state"]
            if state == S.FAILED:
                self.manager.transition(run_id, self.id, unit_id, S.READY, reason=f"retry:{reason}")
                self._emit("unit.retry_scheduled", run_id, unit_id,
                           {"previous_reason": reason, "next_action": nxt.get("action"), "tier": nxt.get("tier")})
        return nxt

    # == repair support (TEAM-DELIVERY-v2 section 5) ==
    def return_for_changes(self, run_id, unit_id, reason, evidence):
        """A review, verification or merge found the work wanting (TEAM-DELIVERY-v2
        4.1 and 5.1): the attempt that passed the gates is re-recorded as an
        objective failure, so the escalation controller decides the next step
        (repair, escalate or stop) within the unit's budget, and the unit goes
        back to `ready` (reason `review:<reason>`) with the evidence for the
        failure brief. The worktree and branch stay."""
        op = "unit.return_for_changes"
        run = self.manager.load(run_id)
        unit = run["units"][unit_id]
        record = copy.deepcopy((unit.get("annotations") or {}).get("escalation") or {})
        attempts = record.get("attempts") or []
        if attempts and attempts[-1].get("passed"):
            attempts[-1].update(passed=False, objective_failure=True, reason=reason)
            record["final"] = None
            self.manager.annotate_unit(run_id, self.id, unit_id, "escalation", record)
        with self._lock:
            self._controllers.pop((run_id, unit_id), None)
        self._note_failure(run_id, unit_id, reason, evidence)
        streak = 0
        for attempt in reversed(attempts):
            if attempt.get("passed") or attempt.get("reason") != reason:
                break
            streak += 1
        if reason.endswith("_changes_requested") and streak >= REJECTION_CAP:
            # The same reviewer role keeps asking for changes: another attempt
            # rarely helps, so the owner reads the findings (live finding, rm-m0f
            # M0-20: seven attempts on six pr_reviewer rejections).
            return self._needs_user(run_id, unit_id, "repeated_rejections",
                                    f"{reason} {streak} times in a row", op)
        ctrl = self._controller(self.manager.load(run_id), unit_id)
        nxt = ctrl.next_action() if ctrl is not None else {"action": "stop", "reason": "no controller"}
        if nxt["action"] in ("stop", "done"):
            return self._needs_user(run_id, unit_id, "escalation_stopped",
                                    f"{reason}; escalation: {nxt.get('reason')}", op)
        res = self.manager.transition(run_id, self.id, unit_id, S.READY, reason=f"review:{reason}")
        if not res["ok"]:
            return res
        self._emit("unit.returned_for_changes", run_id, unit_id,
                   {"reason": reason, "next_action": nxt.get("action"), "tier": nxt.get("tier")})
        return envelope(op, ok=True, changed=True, checks=[check("returned_to_coder", True, reason)],
                        data={"next_action": nxt})

    def _lessons(self, run_id):
        if not self.lessons_state_dir:
            return None
        from ..team.learning import Lessons
        return Lessons(self.lessons_state_dir, run_id)

    def _note_failure(self, run_id, unit_id, reason, evidence, fix=None):
        """Record what the next attempt needs to know (`last_failure`)."""
        log = self._lessons(run_id)
        if log is not None:
            from ..team.learning import capture_failure
            try:
                capture_failure(log, unit_id, reason, evidence, at=iso(self.clock()))
            except OSError:
                pass
        try:
            unit = self.manager.load(run_id)["units"][unit_id]
            res = self.manager.annotate_unit(run_id, self.id, unit_id, "last_failure", {
                "reason": reason, "attempt": unit.get("attempts"), "evidence": evidence, "fix": fix,
                "at": iso(self.clock())})
        except TRANSIENT_ERRORS:
            return False
        return bool(res.get("ok"))

    def _stop_runner(self, run_id, unit_id, unit, stop, log_text, data):
        """Section 5.3: a failure retrying cannot fix. The unit goes to
        `needs_user` with the exact fix and the escalation record is not
        charged."""
        op = "unit.complete"
        kind, detail = stop
        runner = (unit.get("routing") or {}).get("runner")
        fix = R.stop_fix(kind, runner)
        self.manager.transition(run_id, self.id, unit_id, S.NEEDS_USER, reason=kind)
        self._note_failure(run_id, unit_id, kind, R.failure_evidence(kind, log_text=log_text), fix=fix)
        warnings = self._attention(run_id, unit_id, kind, detail=detail, fix=fix)
        return envelope(op, ok=False, changed=True, checks=[check("runner_ready", False, f"{kind}: {detail}")],
                        warnings=warnings, data=data,
                        required_user_actions=[{"kind": "resolve_needs_user", "run_id": run_id, "unit_id": unit_id,
                                                "detail": fix}])

    def _handoff_problems(self, run, unit_id, doc, missing):
        """(problems, repairable). Only a missing, unreadable or malformed
        handoff is repairable by a handoff-only turn. Semantic violations
        (claimed success with failing commands, files outside the scope) are
        about the work itself and never go to a repair turn, which could
        otherwise paper over them; a valid handoff that honestly reports
        failed, partial or blocked work is not a handoff problem at all."""
        if missing:
            return [missing], missing != "handoff_too_large"
        report = schemas.validate_handoff(doc, self.manager.plan_unit(run, unit_id))
        violations = [v.get("kind", "violation") for v in report.violations]
        return list(report.errors) + violations, not violations

    def _can_repair_handoff(self, key):
        with self._lock:
            return bool(self._repair_argv.get(key)) and self._repairs_used.get(key, 0) < self.handoff_repair_turns

    def _repair_handoff(self, run_id, unit_id, workspace, problems, data):
        """Section 5.2: one short turn that rewrites only the handoff. Not an
        attempt: the escalation record is not charged, but the turn counts toward
        the monthly cap of the run's agent (issue #104). Returns the re-read
        (doc, missing), or None when the cap refused the turn."""
        key = (run_id, unit_id)
        run = self.manager.load(run_id)
        routing = run["units"][unit_id].get("routing") or {}
        refusal, _ = self._extra_call_refusal(run, routing.get("tier"), "handoff repair turn")  # warnings logged
        if refusal:
            record = {"problems": problems[:20], "at": iso(self.clock()), "skipped": refusal[0],
                      "detail": refusal[1]}
            data["handoff_repair"] = record
            self.manager.annotate_unit(run_id, self.id, unit_id, "handoff_repair", record)
            return None
        with self._lock:
            self._repairs_used[key] = self._repairs_used.get(key, 0) + 1
            template = list(self._repair_argv.get(key) or [])
            handoff_path = self._handoff_paths.get(key)
            log_path = self._log_paths.get(key)
        prompt = R.handoff_repair_prompt(unit_id, HANDOFF_PATH_TOKEN, problems, R.HANDOFF_TEMPLATE, R.HANDOFF_RULES)
        argv = fill_handoff_tokens([prompt if a == R.REPAIR_PROMPT_TOKEN else a for a in template], handoff_path)
        self._emit("unit.handoff_repair", run_id, unit_id, {"problems": problems[:10]})
        record = {"problems": problems[:20], "at": iso(self.clock())}
        result = None
        try:
            handle = self.supervisor.start(argv, cwd=workspace["path"], env_allow=self.runner_env_allow,
                                           extra_env={HANDOFF_ENV: handoff_path, UNIT_ENV: unit_id},
                                           log_path=(log_path[:-4] + "-handoff-repair.log") if log_path else None,
                                           timeout=self.repair_timeout, parse_stdout=runner_usage)
            if handle.pid is None:
                result = handle.wait()
            else:
                while True:
                    try:
                        result = handle.wait(self.lease_renew_interval)
                        break
                    except TimeoutError:
                        self._keep_lease(run_id)
            record.update(exit_code=result.get("exit_code"), duration_s=result.get("duration_s"),
                          error=result.get("error"))
        except (OSError, TypeError, ValueError) as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
        if result is not None and result.get("pid") is not None:  # a runner that never launched cost nothing
            self._record_extra_spend(run_id, unit_id, "handoff_repair", routing.get("runner"),
                                     routing.get("model"), routing.get("tier"),
                                     (result.get("parsed") or {}).get("cost_usd"),
                                     result.get("error") or result.get("exit_code") != 0)
        doc, missing = self._read_handoff(key, None)
        record["handoff_found"] = missing is None
        data["handoff_repair"] = record
        self.manager.annotate_unit(run_id, self.id, unit_id, "handoff_repair", record)
        return doc, missing

    # == unit execution ==
    def _run_skills_pass(self, run_id, unit_id):
        """After an attempt by an author other than the skills runner (Claude Code by
        default), a fresh session of that runner applies the repository's build skills
        and its own (/simplify, /verify, /code-review, /security-review for high-risk
        units) to the unit's changes and commits fixes within scope, before the gates
        (TEAM-DELIVERY v6 4.5). Never fails the attempt: the gates and reviewers that
        follow judge the result; the record says what happened."""
        cfg = self.skills_pass
        if not cfg or cfg.get("enabled") is False:
            return None
        run = self.manager.load(run_id)
        unit = run["units"][unit_id]
        runner = cfg.get("runner", "claude")
        author = (unit.get("routing") or {}).get("runner")
        if not author or author == runner:
            return None
        path = (unit.get("workspace") or {}).get("path")
        if not path or not os.path.isdir(path):
            return None
        record = {"runner": runner, "author": author, "attempt": unit.get("attempts"), "at": iso(self.clock())}
        tier = (unit.get("routing") or {}).get("tier")
        refusal, _ = self._extra_call_refusal(run, tier, "skills pass")  # warnings already logged
        if refusal:  # the pass is skipped and the gates judge the attempt (issue #104)
            record["status"] = f"skipped: {refusal[0]}"
            record["detail"] = refusal[1]
            self.manager.annotate_unit(run_id, self.id, unit_id, "skills_pass", record)
            return record
        plan_unit = self.manager.plan_unit(run, unit_id)
        files = list((plan_unit.get("scope") or {}).get("files") or [])
        high = plan_unit.get("risk") == "high"
        skills = "/simplify, /verify and /code-review" + (", then /security-review" if high else "")
        base = git_out(["merge-base", "HEAD", f"refs/heads/{self.target}"], path)
        prompt = (
            f"You are the skills pass for work unit {unit_id}, written by {author}. Read AGENTS.md first. The unit's "
            f"changes are `git diff {base[:12]}...HEAD` on this branch. Run {skills} on those changes, following the "
            "repository skills in .agents/skills (run-research-mcp, simplify-change, verify-change, review-change"
            + (", security-review" if high else "") + "). Fix what they find, but only in the unit's files: "
            + ", ".join(files) + ". Run the unit's acceptance commands ("
            + "; ".join((plan_unit.get("acceptance") or {}).get("commands") or [])
            + ") after any fix, commit each fix on this branch with a message starting \"Skills pass:\", and never "
            "push, switch branches or touch other files. " + SUBAGENT_LINE + " Finish with one line: ECC_SKILLS "
            '{"simplify": "...", "verify": "...", "code_review": "..."' + (', "security_review": "..."' if high else "")
            + '} summarizing what each found and changed.')
        model = None
        if self.skills_pass_argv is not None:
            argv = list(self.skills_pass_argv(prompt, path))
            env_allow = ()
        else:
            from ..runners.probes import get_adapter
            names = {c.get("runner") if isinstance(c, dict) else c for c in (self.certified_runners or [])}
            if runner not in names:
                record["status"] = "skipped: runner not certified"
                self.manager.annotate_unit(run_id, self.id, unit_id, "skills_pass", record)
                return record
            adapter = get_adapter(runner)
            model = (((run.get("policy") or self.policy or {}).get("cli_models") or {}).get(runner) or {}).get(
                cfg.get("class", "standard"))
            try:
                argv = adapter.build_invocation(prompt, model=model, cwd=path, writable=True)
            except ValueError as exc:  # Codex without a model for this class (#76)
                record["status"] = f"skipped: {exc}"
                self.manager.annotate_unit(run_id, self.id, unit_id, "skills_pass", record)
                return record
            env_allow = tuple(adapter.env_allow())
        log_path = os.path.join(self.log_root, run_id, f"{unit_id}-skills-attempt{unit.get('attempts')}.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        before = git_out(["rev-parse", "HEAD"], path)
        res = self.supervisor.run(list(argv), cwd=path, env_allow=env_allow, log_path=log_path,
                                  timeout=float(cfg.get("timeout_minutes", 30)) * 60, parse_stdout=runner_usage)
        after = git_out(["rev-parse", "HEAD"], path)
        leftovers = git_out(["status", "--porcelain"], path)
        if leftovers:
            # Uncommitted edits from the pass are kept aside, never discarded and never verified.
            run_git(["stash", "push", "--include-untracked", "-m", f"skills pass leftovers {unit_id}"], path,
                    check=False)
        self._keep_lease(run_id, force=True)  # the pass can outlast the lease; take it back before recording
        if res.get("pid") is not None:  # a runner that never launched cost nothing
            self._record_extra_spend(run_id, unit_id, "skills_pass", runner, model, tier,
                                     (res.get("parsed") or {}).get("cost_usd"),
                                     res.get("error") or res.get("exit_code") != 0)
        record.update(status="ran" if res.get("exit_code") == 0 else f"exit {res.get('exit_code')}",
                      head_before=before, head_after=after,
                      commits=int(git_out(["rev-list", "--count", f"{before}..{after}"], path) or 0),
                      leftovers_stashed=bool(leftovers), log_path=log_path)
        self.manager.annotate_unit(run_id, self.id, unit_id, "skills_pass", record)
        return record

    def _sync_with_target(self, path):
        """Bring the target's current tip into an existing unit worktree before an
        attempt (TEAM-DELIVERY v5 section 4.4). Returns a note for the runner's
        prompt, or None when the branch already contains the tip."""
        repo = self.worktrees.repo
        try:
            tip = git_out(["rev-parse", f"refs/heads/{self.target}"], repo)
        except Exception:  # noqa: BLE001 - no target branch: nothing to sync
            return None
        short = tip[:12]
        if os.path.exists(os.path.join(git_out(["rev-parse", "--absolute-git-dir"], path), "MERGE_HEAD")):
            files = git_out(["diff", "--name-only", "--diff-filter=U"], path).split()
            return (f"A merge of {self.target} into your branch is still in progress"
                    + (f" with conflicts in: {', '.join(files)}" if files else "")
                    + ". Finish it first (resolve, then commit the merge), then continue the unit.")
        if run_git(["merge-base", "--is-ancestor", tip, "HEAD"], path, check=False).returncode == 0:
            return None
        dirty = [line for line in git_out(["status", "--porcelain", "--untracked-files=no"], path).splitlines() if line]
        if dirty:
            return (f"{self.target} has moved to {short}, but your branch has uncommitted changes, so ECC did not "
                    f"merge it. Commit your work, run `git merge --no-edit {self.target}`, resolve any conflicts, "
                    "and make the unit pass on top of it.")
        res = run_git(["merge", "--no-edit", "-m", f"Merge {self.target} ({short}) into the unit branch (ECC)", tip],
                      path, check=False)
        if res.returncode == 0:
            return (f"Before this attempt ECC merged {self.target} ({short}) into your branch. Your unit must pass on "
                    "top of it; dependency files it brought in are not yours to change.")
        files = git_out(["diff", "--name-only", "--diff-filter=U"], path).split()
        if not files:
            run_git(["merge", "--abort"], path, check=False)
            return (f"ECC could not merge {self.target} ({short}) into your branch: "
                    f"{(res.stderr or res.stdout).strip()[:300]}. Run `git merge --no-edit {self.target}` yourself "
                    "and resolve what it reports before continuing.")
        return (f"ECC started merging {self.target} ({short}) into your branch and it conflicts in: "
                f"{', '.join(files)}. Resolve these conflicts first, keeping both sides' intent, commit the merge, "
                "then continue the unit.")

    def _init_shared_skills(self, run_id, unit_id, path, op):
        """Initialize and check the shared skills submodule in a unit worktree
        before its runner starts. Returns (commit or None, stop envelope or None).
        The fetch may take several minutes (two tries of UPDATE_TIMEOUT), so the
        lease is renewed first, and kept alive meanwhile; a failed renewal stops
        before anything is fetched."""
        if not os.path.isfile(os.path.join(path, ".gitmodules")):
            return None, None  # what init_shared_skills returns too, without a heartbeat
        held, detail = self._keep_lease(run_id, force=True)
        if not held:
            return None, envelope(op, ok=False, checks=[check("lease_held", False, detail)])
        with self.lease_heartbeat(run_id):
            try:
                return init_shared_skills(path), None
            except SharedSkillsError as exc:
                failure = f"{exc.reason}: {exc.detail}" if exc.detail else exc.reason
        return None, self._needs_user(run_id, unit_id, "shared_skills_failed", failure, op)

    def start_unit(self, run_id, unit_id, runner_argv, extra_env=None, on_line=None, repair_argv=None):
        op = "unit.start"
        run = self.manager.load(run_id)
        unit = run["units"].get(unit_id)
        if unit is None or unit["state"] != S.ASSIGNED:
            return envelope(op, ok=False, checks=[check("unit_assigned", False, unit["state"] if unit else "unknown")])
        paths = self.worktrees.paths(run_id, unit_id)
        if not os.path.isdir(paths["path"]):
            # Branch from the target's current tip: a unit becomes ready only after its
            # dependencies merged there, so the run's starting commit would leave them out
            # (live finding, rmcp-m0f: M0-08 started without M0-01 and M0-03).
            base = self.target if rev_exists(self.worktrees.repo, f"refs/heads/{self.target}") \
                else (run.get("metadata") or {}).get("base_commit") or self.target
            created = self.worktrees.create(run_id, unit_id, base_ref=base, owner=unit["owner"])
            if not created["ok"]:
                return created
            workspace = {"path": created["data"]["path"], "branch": created["data"]["branch"],
                         "base_commit": created["data"]["base_commit"]}
            # Recorded before the shared skills check, so cleanup can find the
            # worktree even when the check fails.
            res = self.manager.record_workspace(run_id, self.id, unit_id, workspace)
            if not res["ok"]:
                return res
            commit, stop = self._init_shared_skills(run_id, unit_id, created["data"]["path"], op)
            if stop is not None:
                return stop
            if commit:
                workspace["shared_skills_commit"] = commit
                res = self.manager.record_workspace(run_id, self.id, unit_id, workspace)
                if not res["ok"]:
                    return res
        else:
            note = self._sync_with_target(paths["path"])
            if note and "--" in runner_argv:
                runner_argv = list(runner_argv)
                runner_argv[-1] = f"{runner_argv[-1]}\n\n{note}"
            # After the sync: merging the target can move the gitlink.
            commit, stop = self._init_shared_skills(run_id, unit_id, paths["path"], op)
            if stop is not None:
                return stop
            ws = dict(unit.get("workspace") or {})
            if commit and ws.get("path") and ws.get("shared_skills_commit") != commit:
                ws["shared_skills_commit"] = commit
                res = self.manager.record_workspace(run_id, self.id, unit_id, ws)
                if not res["ok"]:
                    return res
        before = None
        if self.git_state_guard is not None:
            try:
                before = self.git_state_guard[0](self.worktrees.repo)
            except Exception as exc:  # fail closed: never run a runner we cannot audit
                return envelope(op, ok=False, checks=[check("shared_git_state_snapshot", False, str(exc))])
        res = self.manager.transition(run_id, self.id, unit_id, S.RUNNING, reason=f"attempt {unit['attempts']}")
        if not res["ok"]:
            return res
        count = [0]

        def progress(stream, line):
            if on_line:
                on_line(stream, line)
            if self.emitter is not None and count[0] < MAX_PROGRESS_EVENTS:
                count[0] += 1
                try:
                    self.emitter.emit("unit.progress", run_id, unit_id=unit_id,
                                      data={"message": line, "stream": stream, "attempt": unit["attempts"]})
                except Exception:
                    pass

        log_path = os.path.join(self.log_root, run_id, f"{unit_id}-attempt{unit['attempts']}.log")
        status_path = log_path[:-4] + ".status.json"
        handoff_path = log_path[:-4] + ".handoff.json"
        os.makedirs(os.path.dirname(handoff_path), exist_ok=True)
        if os.path.lexists(handoff_path):
            os.unlink(handoff_path)
        env = dict(extra_env or {})
        env.update({HANDOFF_ENV: handoff_path, UNIT_ENV: unit_id})
        plan_unit = self.manager.plan_unit(run, unit_id)
        settings = self.health_settings(plan_unit, run.get("policy") or self.policy)
        health = H.HealthConfig(settings=settings, worktree=paths["path"], on_check=self._health_listener(
            run_id, unit_id, unit["attempts"], settings, budget=self._minutes_budget(unit, plan_unit)))
        runner_argv = fill_handoff_tokens(grant_git_dir(runner_argv, paths["path"]), handoff_path)
        repair_argv = grant_git_dir(repair_argv, paths["path"])
        handle = self.supervisor.start(list(runner_argv), cwd=paths["path"], env_allow=self.runner_env_allow,
                                       extra_env=env, on_line=progress, log_path=log_path,
                                       status_path=status_path, timeout=self.runner_timeout, health=health,
                                       parse_stdout=runner_usage)
        if handle.pid is None:
            result = handle.wait()
            self.manager.transition(run_id, self.id, unit_id, S.FAILED, reason="spawn_failed")
            self.manager.end_attempt_spend(run_id, self.id, unit_id, unit["attempts"], 0.0, "spawn_failed",
                                           ran=False)
            return envelope(op, ok=False, checks=[check("runner_started", False, result["error"])])
        rec = self.manager.record_process(run_id, self.id, unit_id,
                                          {"pid": handle.pid, "log_path": log_path, "conductor_id": self.id})
        key = (run_id, unit_id)
        with self._lock:
            self._handles[key] = handle
            self._handoff_paths[key] = handoff_path
            self._log_paths[key] = log_path
            self._repair_argv[key] = list(repair_argv) if repair_argv else None
            self._repairs_used[key] = 0
            self._git_before[key] = before
            self._stages[key] = {}
        return envelope(op, changed=True, checks=[check("runner_started", True)] + rec["checks"],
                        data={"pid": handle.pid, "log_path": log_path, "worktree": paths["path"],
                              "handoff_path": handoff_path, "health": settings.to_dict()})

    def cancel_unit(self, run_id, unit_id, reason="operator", terminal=True):
        """Cooperative cancel of the unit's runner; the unit ends cancelled
        (terminal) or failed (retryable)."""
        with self._lock:
            handle = self._handles.get((run_id, unit_id))
            self._cancel_terminal[(run_id, unit_id)] = (terminal, reason)
        if handle is None:
            target = S.CANCELLED if terminal else S.FAILED
            try:
                unit = (self.manager.load(run_id).get("units") or {}).get(unit_id) or {}
            except RunError:
                unit = {}  # the transition below reports the missing run
            res = self.manager.transition(run_id, self.id, unit_id, target, reason=f"cancelled:{reason}")
            if res["ok"] and unit.get("state") == S.ASSIGNED:  # no runner started for this attempt
                self.manager.end_attempt_spend(run_id, self.id, unit_id, unit.get("attempts"), 0.0,
                                               "cancelled_before_start", ran=False)
            elif res["ok"] and unit:
                # An entry still open here belongs to a runner this conductor no longer
                # holds (running or interrupted after a restart); closed ones are left as is.
                self.manager.end_attempt_spend(run_id, self.id, unit_id, unit.get("attempts"), 0.0,
                                               "cancelled_without_runner")
            return res
        handle.cancel(reason)
        return self.wait_unit(run_id, unit_id)

    # == lease keeping ==
    @contextlib.contextmanager
    def lease_heartbeat(self, run_id):
        """Keep the run lease alive through a long blocking step that has no
        runner handle to poll: the skills pass and the gates. The skills pass on
        rm-m0b M0-02 ran six minutes, the five-minute lease expired, and every
        later mutation was refused (live finding, 2026-10-21). Renewed every
        third of the lease, and once more at the end so the caller can record
        the result."""
        period = max(1.0, float(getattr(self.manager, "lease_ttl", 300.0)) / 3.0)
        stop = threading.Event()

        def beat():
            while not stop.wait(period):
                try:
                    self._keep_lease(run_id, force=True)
                except Exception:  # noqa: BLE001 - a missed beat is retried on the next one
                    pass

        thread = threading.Thread(target=beat, name=f"lease-{run_id}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)
            try:
                self._keep_lease(run_id, force=True)
            except Exception:  # noqa: BLE001 - the caller's own mutation reports a lost lease
                pass

    def _keep_lease(self, run_id, force=False):
        """Renew the run lease when due; re-acquire it when it merely expired.
        Returns (held, detail)."""
        now = self.clock()
        if not force and now < self._lease_due.get(run_id, 0.0):
            return True, ""
        res = self.manager.renew_lease(run_id, self.id)
        if not res["ok"]:
            # Expired but unclaimed: taking it back is safe, and completion
            # re-checks that the unit is still ours before touching it.
            res = self.manager.acquire_lease(run_id, self.id)
        if not res["ok"]:
            return False, "; ".join(c["detail"] for c in res["checks"] if not c["ok"])
        lease = (res.get("data") or {}).get("lease") or {}
        expires = float(lease.get("expires_at", now))
        self._lease_due[run_id] = now + max(0.0, (expires - now) / 2.0)
        return True, ""

    def _forget(self, key):
        with self._lock:
            self._handles.pop(key, None)
            self._cancel_terminal.pop(key, None)
            self._handoff_paths.pop(key, None)
            self._git_before.pop(key, None)
            self._stages.pop(key, None)

    def _surrender(self, run_id, unit_id, detail, data):
        op = "unit.complete"
        res = self.manager.surrender_unit(run_id, self.id, unit_id, reason="lease_lost", detail=detail)
        if res["ok"]:
            self._forget((run_id, unit_id))
        return envelope(op, ok=False, changed=res["changed"], checks=[check("lease_held", False, detail)] + res["checks"],
                        required_user_actions=res["required_user_actions"], data=data)

    def wait_unit(self, run_id, unit_id, timeout=None, handoff=None):
        """Wait for the unit's runner, renewing the lease every
        `lease_renew_interval` seconds (and whenever it is half spent on the
        injected clock). On a timeout or a transient failure the process
        handle is kept, so the call can simply be retried. If another
        conductor took the lease, the unit is surrendered to `needs_user`
        with its pid recorded. `handoff` overrides the handoff file."""
        op = "unit.complete"
        key = (run_id, unit_id)
        with self._lock:
            handle = self._handles.get(key)
        if handle is None:
            return envelope(op, ok=False, checks=[check("unit_has_process", False)])
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while True:
            held, detail = self._keep_lease(run_id)
            if not held:
                return self._surrender(run_id, unit_id, detail, {"pid": handle.pid})
            step = self.lease_renew_interval
            if deadline is not None:
                step = min(step, max(0.0, deadline - time.monotonic()))
            try:
                result = handle.wait(step)
                break
            except TimeoutError:
                if deadline is not None and time.monotonic() >= deadline:
                    return envelope(op, ok=False, checks=[check("runner_finished", False, "still running")],
                                    data={"pid": handle.pid})
        data = {"process": result}
        held, detail = self._keep_lease(run_id, force=True)
        if not held:
            return self._surrender(run_id, unit_id, detail, data)
        try:
            res, finished = self._complete(run_id, unit_id, handle, result, handoff, data)
        except TRANSIENT_ERRORS as exc:
            return envelope(op, ok=False, checks=[check("transient_failure", False, f"{type(exc).__name__}: {exc}")],
                            data=data)
        if finished and self._still_running(run_id, unit_id, handle):
            # A path reported the unit finished but its state never left
            # `running` (a refused transition): keep the handle so a retry can
            # complete it rather than stranding the unit with no process.
            finished = False
        if finished:
            self._forget(key)
        return res

    def _still_running(self, run_id, unit_id, handle):
        try:
            unit = self.manager.load(run_id)["units"][unit_id]
        except TRANSIENT_ERRORS:
            return True  # unknown: keeping the handle is the safe side
        return unit["state"] == S.RUNNING and (unit.get("process") or {}).get("pid") == handle.pid

    # == completion ==
    def _allowed_refs(self, run, unit_id):
        """Refs a runner's time window may legitimately see change: its own
        branch, plus the branches of the run's other units (the conductor
        creates them, and their runners commit to them in parallel). Tampering
        with another unit's branch still fails closed downstream: the merge
        queue requires that branch's tip to equal its verified head."""
        own = (run["units"][unit_id].get("workspace") or {}).get("branch") \
            or self.worktrees.paths(run["run_id"], unit_id)["branch"]
        refs = [f"refs/heads/{own}"]
        for uid in sorted(run["units"]):
            if uid != unit_id:
                refs.append(f"refs/heads/{self.worktrees.paths(run['run_id'], uid)['branch']}")
        return refs

    def _target_move(self, run, unit_id, before, after):
        """The target branch's move during a runner's window, judged by its new
        commits: a fast-forward whose files fall outside every active unit's
        scope (the owner's README or LICENSE commit, a pull of either) is not
        the unit's business; its next merge of the target picks it up. A
        rewrite, or a file inside any active scope, touches the scope. None
        when the target did not move (live finding, rm-m0f: four units stopped
        for commits that touched none of them)."""
        ref = f"refs/heads/{self.target}"
        old, new = (before.get("refs") or {}).get(ref), (after.get("refs") or {}).get(ref)
        if old == new or not old or not new:
            return None
        files = target_move_paths(self.worktrees.repo, old, new)
        scopes = [list((self.manager.plan_unit(run, uid).get("scope") or {}).get("files") or [])
                  for uid, u in sorted(run["units"].items()) if uid == unit_id or u["state"] in S.ACTIVE]
        touched = files is None or any(out_of_scope_changes(files, scope) != files for scope in scopes)
        return {"ref": ref, "old": old[:12], "new": new[:12], "files": (files or [])[:50],
                "touches_scope": touched}

    def _note_own_ref_move(self, ref, old, new):
        """The conductor itself moved `ref` (a local merge): advance every
        in-flight unit's baseline for that ref, but only when the baseline
        still shows `old`, so a runner's own move of the ref is still caught."""
        with self._lock:
            for before in self._git_before.values():
                refs = before.get("refs") if isinstance(before, dict) else None
                if isinstance(refs, dict) and refs.get(ref) == old:
                    refs[ref] = new

    def _read_handoff(self, key, handoff):
        if handoff is not None:
            return handoff, None
        path = self._handoff_paths.get(key)
        if not path or not os.path.isfile(path) or os.path.islink(path):
            return None, "handoff_missing"
        if os.path.getsize(path) > MAX_HANDOFF_BYTES:
            return None, "handoff_too_large"
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh), None
        except (ValueError, UnicodeDecodeError):
            return None, "handoff_unreadable"

    def _complete(self, run_id, unit_id, handle, result, handoff, data):
        """Process a finished runner. Returns (envelope, finished); when
        `finished` is False the handle is kept for a retry. Every step is
        recorded in `self._stages` so a retry does not repeat it."""
        op = "unit.complete"
        key = (run_id, unit_id)
        stage = self._stages.setdefault(key, {})
        run = self.manager.load(run_id)
        unit = run["units"][unit_id]
        proc = unit.get("process") or {}
        ending = stage.get("ending")
        if ending and unit["state"] == ending["target"] and proc.get("pid") == handle.pid:
            return self._finish_ending(run_id, unit_id, data)
        if unit["state"] != S.RUNNING or proc.get("pid") != handle.pid:
            return envelope(op, ok=False, checks=[check("unit_still_ours", False,
                                                        f"state {unit['state']}, pid {proc.get('pid')}")],
                            data=data), True
        if not stage.get("exit"):
            res = self.manager.record_process_exit(run_id, self.id, unit_id, result)
            if not res["ok"]:
                return envelope(op, ok=False, checks=res["checks"], data=data), False
            stage["exit"] = True
        if not stage.get("completed_event"):
            routing = unit.get("routing") or {}
            self._emit("unit.completed", run_id, unit_id, {
                "exit_code": result.get("exit_code"), "signal": result.get("signal"),
                "duration_seconds": result.get("duration_s"), "attempts": unit.get("attempts"),
                "tier": routing.get("tier"), "runner": routing.get("runner"), "model": routing.get("model"),
                "cancelled": bool(result.get("cancelled")), "cancel_reason": result.get("cancel_reason"),
                "hung": bool(result.get("hung")), "timed_out": bool(result.get("timed_out")),
                "error": bool(result.get("error"))})
            stage["completed_event"] = True
        # Read before the guard: a stopped attempt still reports its cost.
        doc, missing = self._read_handoff(key, handoff)
        cost = 0.0
        if isinstance(doc, dict) and isinstance(doc.get("usage"), dict):
            value = doc["usage"].get("cost_usd")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                cost = float(value)
        if not cost:
            cost = float((result.get("parsed") or {}).get("cost_usd") or 0.0)
        if not stage.get("guard"):
            before = self._git_before.get(key)
            if self.git_state_guard is not None and before is not None:
                after = self.git_state_guard[0](self.worktrees.repo)
                allow = self._allowed_refs(run, unit_id)
                target_move = self._target_move(run, unit_id, before, after)
                if target_move and not target_move["touches_scope"]:
                    allow.append(target_move["ref"])
                changes = list(self.git_state_guard[1](before, after, allow_refs=allow))
                if target_move and not target_move["touches_scope"] and not changes:
                    self.manager.annotate_unit(run_id, self.id, unit_id, "notes",
                                               {"target_moved_outside_scope": target_move})
                if changes:
                    data["shared_git_state_changes"] = changes
                    res = self.manager.end_attempt_spend(run_id, self.id, unit_id, unit["attempts"], cost,
                                                         "shared_git_state_changed")
                    if not res["ok"]:  # idempotent: the wait retries it
                        return envelope(op, ok=False, checks=res["checks"], data=data), False
                    res = self.manager.transition(run_id, self.id, unit_id, S.NEEDS_USER,
                                                  reason="shared_git_state_changed")
                    if not res["ok"]:
                        return envelope(op, ok=False, checks=res["checks"], data=data), False
                    self.manager.annotate_unit(run_id, self.id, unit_id, "notes", {
                        "shared_git_state_changes": changes,
                        "touches_scope": bool(target_move and target_move["touches_scope"]),
                        "refs_only": refs_only(changes)})
                    return envelope(op, ok=False, changed=True,
                                    checks=[check("shared_git_state_unchanged", False, ", ".join(changes))],
                                    required_user_actions=[{"kind": "resolve_needs_user", "run_id": run_id,
                                                            "unit_id": unit_id,
                                                            "detail": "runner changed shared git state: "
                                                                      + ", ".join(changes)}],
                                    data=data), True
            stage["guard"] = True
        if not stage.get("usage"):
            # Usage is additive. Remember the totals it starts from, so a retry
            # after a call that wrote the increment and then raised can tell it
            # already landed and does not charge the attempt twice.
            before = stage.get("usage_from")
            if before is not None and (float(unit.get("minutes_used") or 0.0),
                                       float(unit.get("cost_usd") or 0.0)) != before:
                stage["usage"] = True
            else:
                stage["usage_from"] = (float(unit.get("minutes_used") or 0.0), float(unit.get("cost_usd") or 0.0))
                usage = self.manager.record_usage(run_id, self.id, unit_id, minutes=result["duration_s"] / 60.0,
                                                  cost_usd=cost)
                if not usage["ok"]:  # lease lost or a store refusal: the unit is still running, retry
                    stage.pop("usage_from", None)
                    return envelope(op, ok=False, changed=True, checks=usage["checks"],
                                    required_user_actions=usage["required_user_actions"], data=data), False
                stage["usage"] = True
        if not stage.get("spend"):
            # Close the attempt's spend entry on every ending from here on:
            # cancelled, stopped (`_stop_runner`), failed or accepted (issue #98).
            res = self.manager.end_attempt_spend(run_id, self.id, unit_id, unit["attempts"], cost,
                                                 "cancelled" if result.get("cancelled") else "runner_finished")
            if not res["ok"]:
                return envelope(op, ok=False, changed=True, checks=res["checks"], data=data), False
            stage["spend"] = True
        cancel = self._cancel_terminal.get(key)
        if result["cancelled"] and cancel is not None:
            terminal, reason = cancel
            target = S.CANCELLED if terminal else S.FAILED
            res = self.manager.transition(run_id, self.id, unit_id, target, reason=f"cancelled:{reason}")
            if not res["ok"]:
                return envelope(op, ok=False, changed=True, checks=res["checks"], data=data), False
            return envelope(op, ok=True, changed=True, checks=res["checks"], data=data), True
        if result["error"] or result["timed_out"] or result.get("hung") or result["exit_code"] != 0:
            if result.get("hung"):
                reason = "hung"
            elif result["timed_out"]:
                reason = "runner_timeout"
            else:
                reason = f"runner_exit_{result['exit_code']}"
            log_text = R.read_tail(self._log_paths.get(key))
            stop = None
            if not (result["timed_out"] or result.get("hung") or result["error"]):
                stop = R.classify_runner_failure(log_text, result["exit_code"])
            if stop:
                return self._stop_runner(run_id, unit_id, unit, stop, log_text, data), True
            return self._end_unit(run_id, unit_id, S.FAILED, result["error"] or reason, data,
                                  [check("runner_succeeded", False, reason)],
                                  failure=(reason, R.failure_evidence(reason, log_text=log_text)),
                                  outcome=(reason, cost))
        workspace = unit.get("workspace") or {}
        dirty = None
        if workspace.get("path"):
            reference = run_git(["merge-base", "HEAD", f"refs/heads/{self.target}"], workspace["path"],
                                check=False).stdout.strip() or workspace.get("base_commit")
            dirty = dirty_shared_skills(workspace["path"], reference)
        if dirty:  # SUB-10: an edit inside the submodule is lost silently, so it fails the unit
            reason, detail = dirty
            data["shared_skills_dirty"] = detail
            return self._end_unit(run_id, unit_id, S.FAILED, reason, data, [check("shared_skills_clean", False, detail)],
                                  failure=(reason, R.failure_evidence(reason, files=[detail])),
                                  outcome=(reason, cost))
        return self._accept_handoff(run_id, unit_id, doc, missing, cost, data)

    def _end_unit(self, run_id, unit_id, target, reason, data, checks, failure=None, outcome=None):
        """Move a still-running unit to a terminal state, then record its
        failure evidence and escalation outcome. Returns (envelope, finished).

        The pending step is staged before the transition. If the transition is
        refused (the lease lapsed) the unit is still `running`: the handle is
        kept and the wait can be retried. If it raised after the state was
        written, the retry finds the unit in `target` and finishes the
        recording from the stage instead of dropping it."""
        op = "unit.complete"
        stage = self._stages.setdefault((run_id, unit_id), {})
        stage["ending"] = {"target": target, "checks": list(checks), "failure": failure, "outcome": outcome}
        res = self.manager.transition(run_id, self.id, unit_id, target, reason=reason)
        if not res["ok"]:
            stage.pop("ending", None)
            # The exit and usage are already recorded, so state changed.
            return envelope(op, ok=False, changed=True, checks=res["checks"], data=data), False
        return self._finish_ending(run_id, unit_id, data)

    def _finish_ending(self, run_id, unit_id, data):
        """Record the staged evidence and outcome. Returns (envelope, finished).

        The failure evidence (an idempotent annotation) stays staged until it
        is written, so a refused or failed write is retried by the next wait.
        The escalation outcome is recorded at most once: its controller
        changes in memory before it persists, so it is unstaged first and a
        retry never feeds the same attempt to it twice."""
        stage = self._stages.setdefault((run_id, unit_id), {})
        ending = stage["ending"]
        if ending["failure"]:
            if not self._note_failure(run_id, unit_id, *ending["failure"]):
                return envelope("unit.complete", ok=False, changed=True,
                                checks=[check("failure_recorded", False, "last_failure not written; retry")],
                                data=data), False
            ending["failure"] = None
        outcome, ending["outcome"] = ending["outcome"], None
        if outcome:
            reason, cost = outcome
            self._record_outcome(run_id, unit_id, False, False, reason, cost)
        stage.pop("ending", None)
        return envelope("unit.complete", ok=False, changed=True, checks=ending["checks"], data=data), True

    def _accept_handoff(self, run_id, unit_id, doc, missing, cost, data):
        op = "unit.complete"
        run = self.manager.load(run_id)
        workspace = run["units"][unit_id]["workspace"]
        problems, repairable = self._handoff_problems(run, unit_id, doc, missing)
        if problems and repairable and self._can_repair_handoff((run_id, unit_id)):
            repaired = self._repair_handoff(run_id, unit_id, workspace, problems, data)
            if repaired is not None:  # None: the monthly cap refused the turn (issue #104)
                doc, missing = repaired
        head = git_out(["rev-parse", "HEAD"], workspace["path"])
        if missing:
            evidence = R.failure_evidence(missing, handoff_problems=[missing],
                                          log_text=R.read_tail(self._log_paths.get((run_id, unit_id))))
            return self._end_unit(run_id, unit_id, S.FAILED, missing, data,
                                  [check("handoff_valid", False, missing)],
                                  failure=(missing, evidence), outcome=(missing, cost))
        log = self._lessons(run_id)
        if log is not None and isinstance(doc, dict):
            from ..team.learning import capture_handoff
            try:
                capture_handoff(log, unit_id, doc, at=iso(self.clock()))
            except OSError:
                pass
        res = self.manager.record_handoff(run_id, self.id, unit_id, doc, head=head)
        data["handoff"] = (res.get("data") or {}).get("handoff")
        if not res["ok"]:
            summary = data["handoff"] or {}
            if not summary:  # the record itself failed (lease, store): retry later
                # The exit and usage are already recorded, so state changed.
                return envelope(op, ok=False, changed=True, checks=res["checks"], data=data), False
            wants_user = summary.get("user_input_required") or summary.get("status") == "blocked"
            if wants_user and not summary.get("violations"):
                return self._end_unit(run_id, unit_id, S.NEEDS_USER, "runner_needs_user", data, res["checks"])
            reported = doc.get("unresolved_failures") if isinstance(doc, dict) else None
            evidence = R.failure_evidence(
                "handoff_invalid", handoff_problems=list(summary.get("problems") or [])
                + [f"unresolved: {f}" for f in (reported or []) if isinstance(f, str)][:10])
            return self._end_unit(run_id, unit_id, S.FAILED, "handoff_invalid", data, res["checks"],
                                  failure=("handoff_invalid", evidence), outcome=("handoff_invalid", cost))
        with self.lease_heartbeat(run_id):
            self._run_skills_pass(run_id, unit_id)
        return self._verify(run_id, unit_id, data, cost), True

    def _verify(self, run_id, unit_id, data, cost=0.0):
        op = "unit.complete"
        res = self.manager.transition(run_id, self.id, unit_id, S.VERIFYING)
        if not res["ok"]:
            return res
        run = self.manager.load(run_id)
        unit = run["units"][unit_id]
        workspace = unit["workspace"]
        plan_unit = self.manager.plan_unit(run, unit_id)
        dirty = git_out(["status", "--porcelain", "--untracked-files=all"], workspace["path"])
        if dirty:
            self._note_failure(run_id, unit_id, "uncommitted_changes", R.failure_evidence(
                "uncommitted_changes", files=dirty.splitlines()))
            self.manager.transition(run_id, self.id, unit_id, S.FAILED, reason="uncommitted_changes")
            self._record_outcome(run_id, unit_id, False, False, "uncommitted_changes", cost)
            return envelope(op, ok=False, checks=[check("work_committed", False, dirty.splitlines()[0])], data=data)
        with self.lease_heartbeat(run_id):
            verification = self.gate(plan_unit, workspace["path"], run_id=run_id)
        gates_passed = bool(verification["passed"])
        # A dependency may merge after this worktree was created.  Verify the
        # unit against the newest target commit it has incorporated, not the
        # worktree's creation point, or inherited dependency files look like
        # out-of-scope changes owned by this unit.
        base = git_out(["merge-base", workspace["branch"], self.target], self.worktrees.repo)
        stats = diff_stats(self.worktrees.repo, workspace["branch"], base)
        verification["base_commit"] = base
        verification["head"] = git_out(["rev-parse", "HEAD"], workspace["path"])
        verification["changed_files"] = stats["files"]
        verification["diff_stats"] = {k: stats[k] for k in ("files_changed", "lines_added", "lines_removed")}
        verification["handoff_valid"] = True
        verification["out_of_scope"] = out_of_scope_changes(stats["files"], plan_unit["scope"]["files"])
        classification = classify(plan_unit, self.policy, stats)
        verification["classification"] = {
            "ok": classification.ok, "risk": classification.risk, "minimum_tier": classification.minimum_tier,
            "review_tier": classification.review_tier, "errors": list(classification.errors),
            "signals": [s["name"] for s in classification.signals],
        }
        checks = [check("gates_passed", gates_passed),
                  check("changes_within_scope", not verification["out_of_scope"],
                        ", ".join(verification["out_of_scope"])),
                  check("classification_valid", classification.ok, "; ".join(classification.errors))]
        warnings = list(verification.get("warnings") or [])
        verification["passed"] = all(c["ok"] for c in checks)
        self.manager.annotate_unit(run_id, self.id, unit_id, "verification", verification)
        data["verification"] = verification
        if verification["out_of_scope"]:
            warnings += self._attention(run_id, unit_id, "out_of_scope_changes", files=verification["out_of_scope"])
            self._note_failure(run_id, unit_id, "out_of_scope_changes", R.failure_evidence(
                "out_of_scope_changes", files=verification["out_of_scope"]))
            self.manager.transition(run_id, self.id, unit_id, S.FAILED, reason="out_of_scope_changes")
            self._record_outcome(run_id, unit_id, False, False, "out_of_scope_changes", cost)
            return envelope(op, ok=False, checks=checks, warnings=warnings, data=data)
        if not classification.ok:
            self.manager.transition(run_id, self.id, unit_id, S.NEEDS_USER, reason="classification_invalid")
            return envelope(op, ok=False, checks=checks, warnings=warnings, data=data)
        if not gates_passed:
            self._note_failure(run_id, unit_id, "gates_failed", R.failure_evidence(
                "gates_failed", gates=verification.get("gates") or []))
            self.manager.transition(run_id, self.id, unit_id, S.FAILED, reason="gates_failed")
            self._record_outcome(run_id, unit_id, False, True, "gates_failed", cost)
            return envelope(op, ok=False, checks=checks, warnings=warnings, data=data)
        self.manager.transition(run_id, self.id, unit_id, S.REVIEWING, reason="gates_passed")
        self._record_outcome(run_id, unit_id, True, False, "gates_passed", cost)
        return envelope(op, changed=True, checks=checks, warnings=warnings, data=data)

    # == review / approval / merge ==
    def select_reviewer(self, run_id, unit_id):
        """Route the review of a unit in `reviewing` with
        `routing.select_reviewer`: the unit is re-classified with its actual
        diff (verified head against the base commit) and the author's routing
        record decides tier and model family independence. When no qualified
        reviewer exists for Tier 2 or high risk work the unit moves to
        `needs_user` (reason `no_qualified_reviewer`) with an attention event."""
        op = "unit.select_reviewer"
        run = self.manager.load(run_id)
        unit = run["units"].get(unit_id)
        if unit is None or unit["state"] != S.REVIEWING:
            return envelope(op, ok=False, checks=[check("unit_reviewing", False, unit["state"] if unit else "unknown")])
        head = (unit["annotations"].get("verification") or {}).get("head")
        if not head:
            return envelope(op, ok=False, checks=[check("verified_head_recorded", False)])
        base = (unit["annotations"].get("verification") or {}).get("base_commit") \
            or unit["workspace"]["base_commit"]
        stats = diff_stats(self.worktrees.repo, head, base)
        classification = self._classify(run, unit_id, stats)
        chosen = select_reviewer(unit.get("routing") or {}, classification, self.certified_runners or [],
                                 self.catalog, self.policy, breaker=self.breaker, now=self.clock())
        data = {"reviewer": {k: getattr(chosen, k) for k in (
            "runner", "provider", "family", "model", "tier", "capability_class", "independent_family",
            "blocking", "reasons", "warnings")}}
        if chosen.ok:
            return envelope(op, checks=[check("reviewer_selected", True, chosen.runner)],
                            warnings=list(chosen.warnings), data=data)
        detail = "; ".join(chosen.reasons)
        if not chosen.blocking:
            return envelope(op, ok=False, checks=[check("reviewer_selected", False, detail)], data=data)
        warnings = self._attention(run_id, unit_id, "no_qualified_reviewer", detail=detail)
        res = self._needs_user(run_id, unit_id, "no_qualified_reviewer", detail, op)
        res["warnings"] = list(res["warnings"]) + warnings
        res["data"] = data
        return res

    def record_review(self, run_id, unit_id, review, session_id, ttl_s=3600):
        """Record an independent review. An approving review must name the
        verified `head`, the `runner` and `model` that produced it and the
        `tier` it ran at; it must satisfy the review tier and model family
        independence derived from the actual diff. Only then is a merge
        approval requested, bound to that head."""
        op = "unit.review"
        run = self.manager.load(run_id)
        unit = run["units"].get(unit_id)
        if unit is None or unit["state"] != S.REVIEWING:
            return envelope(op, ok=False, checks=[check("unit_reviewing", False, unit["state"] if unit else "unknown")])
        review = review if isinstance(review, dict) else {}
        authors = {unit.get("owner")}
        for h in run.get("handoffs", []):
            if h.get("kind") == "unit" and h.get("unit_id") == unit_id:
                authors.update({h.get("from"), h.get("to")})
        authors.discard(None)
        reviewer = review.get("reviewer")
        independent = bool(reviewer) and reviewer not in authors and reviewer != self.id
        if not independent:
            return envelope(op, ok=False, checks=[check("review_independent", False, f"reviewer {reviewer!r}")])
        verification = unit["annotations"].get("verification") or {}
        head = verification.get("head")
        verdict = review.get("verdict")
        routing = unit.get("routing") or {}
        record = {"schema_version": SCHEMA_VERSION, "run_id": run_id, "unit_id": unit_id, "reviewer": reviewer,
                  "author": unit.get("owner"), "authors": sorted(authors), "verdict": verdict,
                  "independent": True, "notes": review.get("notes", ""), "runner": review.get("runner"),
                  "model": review.get("model"), "tier": review.get("tier"), "head": review.get("head"),
                  "session_id": session_id, "author_runner": routing.get("runner"),
                  "author_family": routing.get("family")}
        if review.get("runner"):
            try:
                record["family"] = model_family(review["runner"], review.get("model"))
            except (KeyError, ValueError):
                record["family"] = None
        if verdict == "approved":
            if self.broker is None:
                return envelope(op, ok=False, checks=[check("approval_broker", False)])
            tip = git_out(["rev-parse", f"refs/heads/{unit['workspace']['branch']}"], self.worktrees.repo)
            checks = [check("review_head_matches", bool(head) and review.get("head") == head,
                            f"review={review.get('head')} verified={head}"),
                      check("branch_matches_verified_head", bool(head) and tip == head, f"tip={tip}")]
            if not all(c["ok"] for c in checks):
                return envelope(op, ok=False, checks=checks)
            base = (unit["annotations"].get("verification") or {}).get("base_commit") \
                or unit["workspace"]["base_commit"]
            stats = diff_stats(self.worktrees.repo, head, base)
            classification = self._classify(run, unit_id, stats)
            sufficient, reasons = review_satisfies(review, routing, classification, self.certified_runners,
                                                   self.catalog, self.policy, breaker=self.breaker, now=self.clock())
            if not sufficient:
                warnings = self._attention(run_id, unit_id, "review_insufficient", detail="; ".join(reasons))
                return envelope(op, ok=False, warnings=warnings,
                                checks=checks + [check("review_sufficient", False, "; ".join(reasons))])
            req = self.broker.request(run_id=run_id, unit_id=unit_id, action="merge", plan_sha256=run["plan_sha256"],
                                      session_id=session_id, ttl_s=ttl_s, head_sha=head,
                                      summary=f"merge {unit_id} at {head[:12]} into {self.target}")
            if not req["ok"]:
                return req
            record["approval_request_id"] = req["data"]["request_id"]
            res = self.manager.annotate_unit(run_id, self.id, unit_id, "review", record)
            if not res["ok"]:
                return res
            return envelope(op, changed=True, checks=checks + [check("review_independent", True),
                                                                check("review_sufficient", True)],
                            required_user_actions=req["required_user_actions"],
                            data={"review": record, "approval_request": req["data"]})
        res = self.manager.annotate_unit(run_id, self.id, unit_id, "review", record)
        if not res["ok"]:
            return res
        target = S.READY if verdict == "changes_requested" else S.FAILED
        self.manager.transition(run_id, self.id, unit_id, target, reason=f"review:{verdict}")
        return envelope(op, ok=False, changed=True, checks=[check("review_approved", False, str(verdict))],
                        data={"review": record})

    def enqueue_merge(self, run_id, unit_id, approval=None):
        """Queue a reviewed unit. Only the approval's request id is used; the
        queue resolves and consumes it through the broker."""
        op = "merge.enqueue"
        run = self.manager.load(run_id)
        unit = run["units"][unit_id]
        if unit["state"] != S.REVIEWING:
            return envelope(op, ok=False, checks=[check("unit_reviewing", False, unit["state"])])
        review = unit["annotations"].get("review") or {}
        rid = approval_request_id(approval) if approval is not None else review.get("approval_request_id")
        expected = review.get("approval_request_id")
        if expected and rid != expected:
            return envelope(op, ok=False, checks=[check("approval_usable", False,
                                                        f"approval {rid!r} is not the one requested for this review")])
        res = self.queue.enqueue(run_id=run_id, plan_sha256=run["plan_sha256"], unit=self.manager.plan_unit(run, unit_id),
                                 branch=unit["workspace"]["branch"],
                                 verification=unit["annotations"].get("verification"), review=review,
                                 approval=rid, author=unit.get("owner"), routing=unit.get("routing"))
        if res["ok"]:
            moved = self.manager.transition(run_id, self.id, unit_id, S.QUEUED_FOR_MERGE, reason="approved")
            if not moved["ok"]:
                return moved
        return res

    def process_merge_queue(self):
        res = self.queue.process_next()
        data = res.get("data") or {}
        status = data.get("status")
        if status in (None, "empty", "would_merge"):
            return res
        run_id, unit_id = data["run_id"], data["unit_id"]
        summary = {k: data.get(k) for k in MERGE_SUMMARY_KEYS}
        if status == "merged" and data.get("previous_commit") and data.get("merged_commit"):
            self._note_own_ref_move(f"refs/heads/{self.target}", data["previous_commit"], data["merged_commit"])
        target = {"merged": S.MERGED, "conflict": S.BLOCKED, "stale": S.BLOCKED, "gate_failed": S.FAILED,
                  "shared_skills_failed": S.BLOCKED}.get(status)
        # The queue has already saved its history record. The annotation and the
        # transition are one checked run mutation; when it fails (lost lease, a
        # crash, lock contention) the queue history is the evidence that
        # `reconcile_merges` recovers the unit from (issue #93, rm-m1f M1-14).
        moved = self.manager.complete_merge(run_id, self.id, unit_id, copy.deepcopy(summary), target,
                                            reason=f"merge:{status}")
        if not moved["ok"]:
            detail = "; ".join(f"{c['name']}: {c['detail']}" for c in moved["checks"] if not c["ok"])
            res = dict(res, ok=False,
                       checks=list(res["checks"]) + [check("run_state_updated", False, detail)],
                       warnings=list(res["warnings"]) + [f"state update failed: {detail}"])
            try:
                still_queued = self.manager.load(run_id)["units"][unit_id]["state"] == S.QUEUED_FOR_MERGE
            except Exception:  # noqa: BLE001 - unreadable state: reconcile is still the way back
                still_queued = True
            if status == "merged" and still_queued:
                res["required_user_actions"] = list(res.get("required_user_actions") or []) + [{
                    "kind": "reconcile_run", "run_id": run_id, "unit_id": unit_id,
                    "detail": "the queue merged the unit but the run state was not updated",
                    "command": f"ecc reconcile --run-id {run_id}"}]
        return res

    def reconcile_merges(self, run_id, dry_run=False):
        """Recover units the merge queue merged while the run update after it
        failed. Reads one queue snapshot under the queue lock, releases it,
        then checks the evidence again under the run lock and lease
        (`RunManager.reconcile_merges`). Never merges or consumes an approval."""
        op = "merge.reconcile"
        try:
            snap = self.queue.snapshot()
        except (OSError, ValueError) as exc:
            return envelope(op, ok=False, checks=[check("queue_readable", False, f"{type(exc).__name__}: {exc}")])
        repo, target = snap.get("repo"), snap.get("target_branch")
        same = (repo in (None, self.queue.repo)) and (target in (None, self.queue.target))
        if not same:
            return envelope(op, ok=False, checks=[check("queue_matches", False,
                                                        f"queue state is for {repo}@{target}, not "
                                                        f"{self.queue.repo}@{self.queue.target}")])
        still = [i.get("unit_id") for i in snap.get("items") or [] if i.get("run_id") == run_id]
        res = self.manager.reconcile_merges(run_id, self.id, snap.get("history") or [], still_queued=still,
                                            dry_run=dry_run)
        res["operation"] = op
        return res
