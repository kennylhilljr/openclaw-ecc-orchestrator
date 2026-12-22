"""Run manager: durable unit state, conductor leases, handoffs, resume.

Every mutation happens under the per-run lock and follows the same order:
append events to the log (fsync), then atomically replace the snapshot. On
load, events newer than the snapshot's `last_event_seq` are replayed, so a
crash between the two steps loses nothing. Each unit event carries the full
unit record, which makes the replay a plain overwrite.
"""

import copy
import time
import uuid

from .. import schemas
from ..routing.classify import classify
from . import state as S
from .dag import analyze_plan, normalize_units, plan_sha256
from .envelope import SCHEMA_VERSION, check, envelope
from . import liveness as L
from .store import RunStore, StoreError, iso, valid_identifier


class RunError(RuntimeError):
    pass


class LeaseError(RunError):
    pass


ATTENTION_STATES = {S.NEEDS_USER, S.INTERRUPTED, S.BLOCKED}
# "handoff" is deliberately absent: only record_handoff may write it, after
# validating the document, because the verifying transition trusts it.
ANNOTATION_KEYS = {"verification", "review", "merge", "conflicts", "notes", "escalation", "health",
                   "last_failure", "handoff_repair", "team", "budget_grant",
                   "skills_pass", "agent_cap"}


class _Tx:
    def __init__(self):
        self.events = []
        self.external = []

    def add(self, event_type, data):
        self.events.append((event_type, data))


def _new_unit_record(unit):
    return {
        "id": unit["id"],
        "state": S.PENDING,
        "owner": None,
        "attempts": 0,
        "attempts_by_tier": {},
        "minutes_used": 0.0,
        "cost_usd": 0.0,
        "budget": dict(unit.get("budget") or {}),
        "routing": None,
        "depends_on": list(unit.get("depends_on", [])),
        "scope_files": list((unit.get("scope") or {}).get("files", [])),
        "process": None,
        "workspace": None,
        "handoff_ref": None,
        "last_reason": None,
        "annotations": {},
        "history": [],
    }


def _apply_event(doc, event):
    data = event.get("data") or {}
    if event.get("type") in ("run.created", "run.replanned"):
        doc = copy.deepcopy(data["run"])
    elif doc is None:
        raise RunError("event log does not start with run.created")
    if event.get("type") == "run.metadata_updated":
        doc["metadata"] = copy.deepcopy(data["metadata"])
    elif event.get("type") == "run.team_spend_recorded":
        doc.setdefault("metadata", {}).setdefault("team_spend", []).append(copy.deepcopy(data["entry"]))
    if "unit" in data and "unit_id" in data:
        doc["units"][data["unit_id"]] = copy.deepcopy(data["unit"])
    if "lease" in data:
        doc["lease"] = copy.deepcopy(data["lease"])
    if "handoff" in data:
        ids = {h["id"] for h in doc.setdefault("handoffs", [])}
        if data["handoff"]["id"] not in ids:
            doc["handoffs"].append(copy.deepcopy(data["handoff"]))
    doc["last_event_seq"] = int(event["seq"])
    return doc


# Fields of a merge queue result that are kept on the unit as its `merge` annotation.
MERGE_SUMMARY_KEYS = ("status", "merged_commit", "previous_commit", "conflicts", "detail", "shared_skills_commit")
RECONCILED_REASON = "reconciled_from_queue"
_HEX = set("0123456789abcdef")


def _is_sha(value):
    return isinstance(value, str) and len(value) >= 40 and set(value) <= _HEX


def merge_evidence(run, records, still_queued=()):
    """Match merge queue history to the run's units in `queued_for_merge`.

    A record counts only when its status is `merged` and its run, unit, plan
    hash, branch and `verified_head` equal the run id, the unit id, the run's
    plan hash, the unit's workspace branch and its recorded verification head,
    and both `verified_head` and `merged_commit` are commit ids. The merged
    commit may differ from the verified head (a merge commit). Identical
    duplicates are one record; records that disagree on the merged commit are
    rejected. A unit that is still an item in the queue is never reconciled.
    Returns (matches, rejected): matches maps unit id to its record, rejected
    lists {unit_id, reasons} for units whose merged records failed a check.
    """
    run_id = run.get("run_id")
    still = set(still_queued or ())
    matches, rejected = {}, []
    for uid in sorted(run["units"]):
        unit = run["units"][uid]
        if unit["state"] != S.QUEUED_FOR_MERGE:
            continue
        candidates = [r for r in records or [] if isinstance(r, dict) and r.get("status") == "merged"
                      and r.get("run_id") == run_id and r.get("unit_id") == uid]
        if not candidates:
            continue
        if uid in still:
            rejected.append({"unit_id": uid, "reasons": ["unit is still an item in the merge queue"]})
            continue
        branch = (unit.get("workspace") or {}).get("branch")
        head = ((unit.get("annotations") or {}).get("verification") or {}).get("head")
        good, reasons = [], []
        for record in candidates:
            failed = []
            if record.get("plan_sha256") != run.get("plan_sha256"):
                failed.append(f"plan_sha256 {record.get('plan_sha256')!r} is not the run's")
            if not branch or record.get("branch") != branch:
                failed.append(f"branch {record.get('branch')!r} is not the unit's {branch!r}")
            if not _is_sha(head):
                failed.append(f"unit has no verified head ({head!r})")
            elif record.get("verified_head") != head:
                failed.append(f"verified_head {record.get('verified_head')!r} is not the unit's {head!r}")
            if not _is_sha(record.get("merged_commit")):
                failed.append(f"merged_commit {record.get('merged_commit')!r} is not a commit id")
            if failed:
                reasons.extend(r for r in failed if r not in reasons)
            else:
                good.append(record)
        if not good:
            rejected.append({"unit_id": uid, "reasons": reasons})
            continue
        commits = sorted({r["merged_commit"] for r in good})
        if len(commits) > 1:
            rejected.append({"unit_id": uid, "reasons": ["conflicting merged records: " + ", ".join(commits)]})
            continue
        matches[uid] = good[-1]
    return matches, rejected


def _action(kind, run_id, unit_id=None, detail=""):
    return {"kind": kind, "run_id": run_id, "unit_id": unit_id, "detail": detail}


def _liveness_status(result):
    """Normalize an is_alive result (bool or liveness status) to a status."""
    if result is True:
        return L.ALIVE
    if result is False or result is None:
        return L.DEAD
    return result if result in (L.ALIVE, L.DEAD, L.UNVERIFIED) else L.UNVERIFIED


class RunManager:
    def __init__(self, store, clock=time.time, id_gen=None, is_alive=None, emitter=None, lease_ttl=300.0,
                 probe=None):
        if not isinstance(store, RunStore):
            raise TypeError("store must be a RunStore")
        self.store = store
        self.clock = clock
        self.id_gen = id_gen or (lambda: uuid.uuid4().hex)
        # `probe` is the liveness platform strategy (see runs.liveness); `is_alive`
        # may override the check and return a bool or a liveness status string.
        self.probe = probe
        self.is_alive = is_alive or (lambda record: L.process_liveness(record, probe=self.probe))
        self.emitter = emitter
        self.lease_ttl = float(lease_ttl)

    # == loading ==
    def _load_unlocked(self, run_id):
        try:
            doc = self.store.load(run_id)
        except (StoreError, ValueError):
            doc = None
        base = int(doc.get("last_event_seq", 0)) if doc else 0
        for event in self.store.read_events(run_id, after_seq=base):
            doc = _apply_event(doc, event)
        if doc is None:
            raise RunError(f"run {run_id!r} not found")
        return doc

    def load(self, run_id):
        with self.store.lock(run_id):
            return self._load_unlocked(run_id)

    # == leases ==
    def _lease(self, conductor_id, ttl=None):
        now = self.clock()
        return {
            "conductor_id": conductor_id,
            "acquired_at": iso(now),
            "expires_at": now + (self.lease_ttl if ttl is None else float(ttl)),
        }

    def require_lease(self, run, conductor_id):
        lease = run.get("lease") or {}
        if lease.get("conductor_id") != conductor_id:
            raise LeaseError(f"conductor {conductor_id!r} does not hold the lease (holder {lease.get('conductor_id')!r})")
        if float(lease.get("expires_at", 0)) <= self.clock():
            raise LeaseError(f"lease of {conductor_id!r} expired")

    def _lease_blocker(self, run, conductor_id):
        lease = run.get("lease") or {}
        holder = lease.get("conductor_id")
        if holder and holder != conductor_id and float(lease.get("expires_at", 0)) > self.clock():
            return holder
        return None

    # == mutation core ==
    def _mutate(self, run_id, operation, conductor_id, fn, dry_run=False, require_lease=True):
        if not valid_identifier(run_id):
            return envelope(operation, ok=False, checks=[check("run_id_valid", False, repr(run_id))])
        with self.store.lock(run_id):
            try:
                run = self._load_unlocked(run_id)
            except RunError as exc:
                return envelope(operation, ok=False, checks=[check("run_exists", False, str(exc))])
            if require_lease:
                try:
                    self.require_lease(run, conductor_id)
                except LeaseError as exc:
                    return envelope(operation, ok=False, checks=[check("lease_held", False, str(exc))])
            work = copy.deepcopy(run)
            tx = _Tx()
            try:
                result = fn(work, tx) or {}
            except (S.IllegalTransition, RunError) as exc:
                return envelope(operation, ok=False, checks=[check(operation, False, str(exc))])
            ok = result.get("ok", True)
            common = dict(
                checks=result.get("checks") or [check(operation, ok)],
                warnings=result.get("warnings"),
                required_user_actions=result.get("required_user_actions"),
                data=result.get("data"),
            )
            if dry_run:
                return envelope(operation, ok=ok, changed=False, **common)
            for event_type, data in tx.events:
                event = self.store.append_event(run_id, event_type, data)
                work["last_event_seq"] = event["seq"]
            if tx.events:
                self.store.save(work)
            warnings = list(common.pop("warnings") or [])
            warnings.extend(self._emit_external(run_id, tx.events))
            return envelope(
                operation,
                ok=ok,
                changed=bool(tx.events),
                rollback_checkpoint={"run_id": run_id, "event_seq": run.get("last_event_seq", 0)},
                warnings=warnings,
                **common,
            )

    def _emit_external(self, run_id, events):
        if self.emitter is None:
            return []
        warnings = []
        for event_type, data in events:
            try:
                if event_type == "run.created":
                    run = data["run"]
                    self.emitter.emit("run.created", run_id, data={
                        "plan_sha256": run["plan_sha256"],
                        "unit_ids": sorted(run["units"]),
                        "layers": run["layers"],
                        "conductor_id": data.get("conductor_id"),
                    })
                elif event_type == "unit.state_changed":
                    payload = {k: data.get(k) for k in ("from", "to", "reason", "conductor_id")}
                    payload["owner"] = data["unit"].get("owner")
                    self.emitter.emit("unit.state_changed", run_id, unit_id=data["unit_id"], data=payload)
                    if data.get("to") in ATTENTION_STATES:
                        self.emitter.emit("attention.required", run_id, unit_id=data["unit_id"], data={
                            "state": data["to"], "reason": data.get("reason") or data["to"],
                        })
            except Exception as exc:  # emission must never corrupt durable state
                warnings.append(f"event emission failed for {event_type}: {exc}")
        return warnings

    # == unit helpers ==
    def _unit(self, run, unit_id):
        unit = run["units"].get(unit_id)
        if unit is None:
            raise RunError(f"unknown unit {unit_id!r}")
        return unit

    def _set_state(self, run, tx, unit_id, target, conductor_id, reason=None):
        unit = self._unit(run, unit_id)
        current = unit["state"]
        S.check_transition(current, target)
        if target == S.VERIFYING:
            handoff = (unit.get("annotations") or {}).get("handoff") or {}
            if not (handoff.get("valid") is True and handoff.get("attempt") == unit["attempts"]):
                raise RunError(f"unit {unit_id!r} has no valid handoff for attempt {unit['attempts']}; "
                               "record_handoff must pass before verifying")
        unit["state"] = target
        unit["last_reason"] = reason
        unit["history"].append({
            "from": current, "to": target, "at": iso(self.clock()),
            "conductor_id": conductor_id, "owner": unit.get("owner"), "reason": reason,
        })
        tx.add("unit.state_changed", {
            "unit_id": unit_id, "from": current, "to": target, "reason": reason,
            "conductor_id": conductor_id, "unit": copy.deepcopy(unit),
        })
        if target == S.MERGED:
            self._promote_ready(run, tx, conductor_id)

    def _touch(self, run, tx, unit_id, event_type="unit.updated"):
        tx.add(event_type, {"unit_id": unit_id, "unit": copy.deepcopy(self._unit(run, unit_id))})

    def _promote_ready(self, run, tx, conductor_id):
        for uid in sorted(run["units"]):
            unit = run["units"][uid]
            if unit["state"] != S.PENDING:
                continue
            if all(run["units"][d]["state"] == S.MERGED for d in unit["depends_on"]):
                self._set_state(run, tx, uid, S.READY, conductor_id, reason="dependencies_merged")

    @staticmethod
    def _budget_limits(unit):
        """Budget in schema terms. `attempts` is per tier (as the escalation
        controller uses it), `minutes` and `maximum_cost_usd` are per unit.
        Runs persisted before the rename may carry `max_attempts` (a total
        cap) and `max_minutes`; they are read as deprecated aliases only."""
        budget = unit.get("budget") or {}
        per_tier = budget.get("attempts")
        total = budget.get("max_attempts") if per_tier is None else None
        minutes = budget.get("minutes", budget.get("max_minutes"))
        cost = budget.get("maximum_cost_usd")
        return per_tier, total, minutes, cost

    def _budget_exhausted(self, unit, tier=None):
        """Attempts and cost are hard limits. `minutes` is advisory: a long
        running unit gets `long_running` attention events, never a stop."""
        per_tier, total, _minutes, cost = self._budget_limits(unit)
        grant_doc = (unit.get("annotations") or {}).get("budget_grant") or {}
        grant = max(0, int(grant_doc.get("attempts") or 0))
        used = int((unit.get("attempts_by_tier") or {}).get(str(tier), 0)) if tier is not None else unit["attempts"]
        if per_tier is not None and used >= int(per_tier) + grant:
            return f"attempts {used}/{int(per_tier) + grant} at tier {tier}"
        if total is not None and unit["attempts"] >= int(total) + grant:
            return f"attempts {unit['attempts']}/{int(total) + grant}"
        if cost is not None:
            # A grant may add dollars as well as attempts: an attempt grant alone
            # cannot reopen a unit that is over its cost cap (pr-review-bots#5).
            cost = float(cost) + max(0.0, float(grant_doc.get("cost_usd") or 0.0))
            if float(unit.get("cost_usd", 0.0)) >= cost:
                return f"cost {unit.get('cost_usd', 0.0)}/{cost} USD"
        return None

    # == public API ==
    def create_run(self, plan, conductor_id, run_id=None, dry_run=False, metadata=None, policy=None, replace=False):
        """Validate and persist a plan. Every unit must pass
        `schemas.validate_work_unit`; `policy`, when given, must pass
        `schemas.validate_repository_policy` and is stored with the run so
        classification uses it on every assignment.

        `replace=True` swaps the plan of the existing run `run_id`, keeping its
        id, while no unit has been dispatched (see `_replace_run`)."""
        op = "run.create"
        analysis = analyze_plan(plan)
        if not analysis["ok"]:
            return envelope(op, ok=False, checks=[check("plan_valid", False, e["message"]) for e in analysis["errors"]],
                            data={"errors": analysis["errors"], "cycle": analysis["cycle"]})
        units = normalize_units(plan)
        invalid = {}
        for index, unit in enumerate(units):
            report = schemas.validate_work_unit(unit)
            if not report.ok:
                label = unit.get("id") if isinstance(unit, dict) and isinstance(unit.get("id"), str) else f"#{index}"
                invalid[label] = list(report.errors) + [v.get("kind", "violation") for v in report.violations]
        if invalid:
            detail = "; ".join(f"{uid}: {', '.join(errs)}" for uid, errs in sorted(invalid.items()))
            return envelope(op, ok=False, checks=[check("work_units_valid", False, detail)],
                            data={"invalid_units": invalid})
        if policy is not None:
            preport = schemas.validate_repository_policy(policy)
            if not preport.ok:
                return envelope(op, ok=False, checks=[check("repository_policy_valid", False,
                                                            "; ".join(preport.errors) or "policy violations")],
                                data={"errors": list(preport.errors)})
        unsafe = [u["id"] for u in units if not valid_identifier(u["id"]) or u["id"].startswith(".")]
        if unsafe:
            # Unit ids become directory and branch names; refuse anything path-hostile.
            return envelope(op, ok=False, checks=[check("unit_ids_path_safe", False, repr(unsafe))])
        run_id = run_id or self.id_gen()
        if not valid_identifier(run_id):
            return envelope(op, ok=False, checks=[check("run_id_valid", False, repr(run_id))])
        now = self.clock()
        doc = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "created_at": iso(now),
            "plan_sha256": plan_sha256(units),
            "plan": {"units": copy.deepcopy(units)},
            "layers": analysis["layers"],
            "order": analysis["order"],
            "lease": self._lease(conductor_id),
            "units": {u["id"]: _new_unit_record(u) for u in units},
            "handoffs": [],
            "metadata": copy.deepcopy(metadata or {}),
            "policy": copy.deepcopy(policy),
            "last_event_seq": 0,
        }
        roots = [uid for uid in analysis["order"] if not doc["units"][uid]["depends_on"]]
        summary = {"run_id": run_id, "plan_sha256": doc["plan_sha256"], "layers": doc["layers"], "ready": roots}
        if replace:
            return self._replace_run(doc, summary, conductor_id, dry_run)
        if dry_run:
            return envelope(op, changed=False, checks=[check("plan_valid", True)], data=summary)
        with self.store.lock(run_id):
            try:
                self.store.create(doc)
            except StoreError as exc:
                return envelope(op, ok=False, checks=[check("run_id_unique", False, str(exc))])
            event = self.store.append_event(run_id, "run.created", {"run": copy.deepcopy(doc), "conductor_id": conductor_id})
            doc["last_event_seq"] = event["seq"]
            tx = _Tx()
            self._promote_ready(doc, tx, conductor_id)
            for event_type, data in tx.events:
                doc["last_event_seq"] = self.store.append_event(run_id, event_type, data)["seq"]
            self.store.save(doc)
        warnings = self._emit_external(run_id, [("run.created", {"run": doc, "conductor_id": conductor_id})] + tx.events)
        return envelope(op, changed=True, checks=[check("plan_valid", True), check("work_units_valid", True)],
                        warnings=warnings, data=summary, rollback_checkpoint={"run_id": run_id, "event_seq": 0})

    def _replace_run(self, doc, summary, conductor_id, dry_run):
        """Replace a run's plan in place. Refused once any unit has left
        pending or ready (an attempt, a worktree): its work belongs to the old
        plan. In research-mcp M1 every plan revision cost a new run id
        (rm-m1a to rm-m1f), and a stale id could still be driven."""
        op = "run.replace"
        run_id = doc["run_id"]
        with self.store.lock(run_id):
            try:
                old = self._load_unlocked(run_id)
            except RunError as exc:
                return envelope(op, ok=False, checks=[check("run_exists", False, str(exc))])
            started = sorted(uid for uid, u in old["units"].items()
                             if u["state"] not in (S.PENDING, S.READY) or u.get("attempts") or u.get("workspace"))
            if started:
                return envelope(op, ok=False, checks=[check(
                    "no_unit_dispatched", False,
                    f"units already dispatched: {', '.join(started)}; create a new run for the revised plan")],
                    data={"dispatched": started})
            holder = self._lease_blocker(old, conductor_id)
            if holder:
                return envelope(op, ok=False, checks=[check("lease_held", False, f"lease held by {holder!r}")])
            doc["created_at"] = old["created_at"]
            agent = (old.get("metadata") or {}).get("requested_by_agent")
            if agent:  # a revised plan stays attributed to the agent that asked for the run
                doc["metadata"]["requested_by_agent"] = agent
            spend = (old.get("metadata") or {}).get("team_spend")
            if spend:  # team turns already paid for keep counting toward the monthly cap
                doc["metadata"]["team_spend"] = copy.deepcopy(spend)
            doc["metadata"]["replaced"] = list((old.get("metadata") or {}).get("replaced") or []) + [
                {"plan_sha256": old["plan_sha256"], "at": iso(self.clock())}]
            summary = dict(summary, replaced_plan_sha256=old["plan_sha256"])
            checks = [check("plan_valid", True), check("no_unit_dispatched", True)]
            if dry_run:
                return envelope(op, changed=False, checks=checks, data=summary)
            event = self.store.append_event(run_id, "run.replanned", {"run": copy.deepcopy(doc),
                                                                      "conductor_id": conductor_id})
            doc["last_event_seq"] = event["seq"]
            tx = _Tx()
            self._promote_ready(doc, tx, conductor_id)
            for event_type, data in tx.events:
                doc["last_event_seq"] = self.store.append_event(run_id, event_type, data)["seq"]
            self.store.save(doc)
        warnings = self._emit_external(run_id, [("run.created", {"run": doc, "conductor_id": conductor_id})] + tx.events)
        return envelope(op, changed=True, checks=checks, warnings=warnings, data=summary,
                        rollback_checkpoint={"run_id": run_id, "event_seq": old.get("last_event_seq", 0)})

    def acquire_lease(self, run_id, conductor_id, ttl=None, dry_run=False):
        def fn(run, tx):
            holder = self._lease_blocker(run, conductor_id)
            if holder:
                raise LeaseError(f"lease held by {holder!r}")
            previous = (run.get("lease") or {}).get("conductor_id")
            run["lease"] = self._lease(conductor_id, ttl)
            data = {"lease": copy.deepcopy(run["lease"]), "previous": previous}
            if previous and previous != conductor_id:
                data["handoff"] = self._conductor_handoff(run, previous, conductor_id, "lease_expired")
            tx.add("lease.acquired", data)
            return {"data": {"lease": run["lease"], "previous": previous}}
        return self._mutate(run_id, "lease.acquire", conductor_id, fn, dry_run, require_lease=False)

    def renew_lease(self, run_id, conductor_id, ttl=None):
        def fn(run, tx):
            run["lease"] = self._lease(conductor_id, ttl)
            tx.add("lease.renewed", {"lease": copy.deepcopy(run["lease"])})
            return {"data": {"lease": run["lease"]}}
        return self._mutate(run_id, "lease.renew", conductor_id, fn)

    def release_lease(self, run_id, conductor_id):
        def fn(run, tx):
            run["lease"]["expires_at"] = self.clock()
            tx.add("lease.released", {"lease": copy.deepcopy(run["lease"])})
        return self._mutate(run_id, "lease.release", conductor_id, fn)

    def _conductor_handoff(self, run, frm, to, reason):
        handoff = {
            "id": f"handoff-{self.id_gen()}", "kind": "conductor", "from": frm, "to": to,
            "reason": reason, "at": iso(self.clock()),
        }
        run.setdefault("handoffs", []).append(handoff)
        return copy.deepcopy(handoff)

    def transfer_lease(self, run_id, from_conductor, to_conductor, ttl=None, reason="explicit_transfer"):
        def fn(run, tx):
            run["lease"] = self._lease(to_conductor, ttl)
            handoff = self._conductor_handoff(run, from_conductor, to_conductor, reason)
            tx.add("lease.transferred", {"lease": copy.deepcopy(run["lease"]), "handoff": handoff})
            return {"data": {"lease": run["lease"], "handoff": handoff}}
        return self._mutate(run_id, "lease.transfer", from_conductor, fn)

    def transition(self, run_id, conductor_id, unit_id, target, reason=None, dry_run=False):
        def fn(run, tx):
            if target == S.ASSIGNED:
                raise RunError("use assign_unit or reassign_unit to assign work")
            self._set_state(run, tx, unit_id, target, conductor_id, reason)
            return {"data": {"unit_id": unit_id, "state": target}}
        return self._mutate(run_id, "unit.transition", conductor_id, fn, dry_run)

    def set_requested_by_agent(self, run_id, conductor_id, agent, dry_run=False):
        """Attribute the run to the OpenClaw agent that asked for it. Set once:
        another agent's id is refused, so spend cannot move between caps."""
        def fn(run, tx):
            if not schemas.valid_agent_id(agent):
                raise RunError(f"invalid agent id {agent!r}")
            meta = run.setdefault("metadata", {})
            current = meta.get("requested_by_agent")
            if current and current != agent:
                return {"ok": False, "data": {"requested_by_agent": current},
                        "checks": [check("requested_by_agent_unchanged", False,
                                         f"run {run_id} was requested by {current}, not {agent}")]}
            if current != agent:
                meta["requested_by_agent"] = agent
                tx.add("run.metadata_updated", {"metadata": copy.deepcopy(meta)})
            return {"data": {"requested_by_agent": agent}}

        return self._mutate(run_id, "run.set_requested_by_agent", conductor_id, fn, dry_run=dry_run)

    def record_team_spend(self, run_id, conductor_id, entry, dry_run=False):
        """Append one team turn (a reviewer, QA, product owner or other team
        role) to the run's `metadata.team_spend`, so the monthly cap of the
        run's agent counts it (docs/routing.md, "Monthly caps per agent")."""
        def fn(run, tx):
            item = copy.deepcopy(dict(entry))
            run.setdefault("metadata", {}).setdefault("team_spend", []).append(item)
            tx.add("run.team_spend_recorded", {"entry": copy.deepcopy(item)})
            return {"data": {"entry": item}}

        return self._mutate(run_id, "run.record_team_spend", conductor_id, fn, dry_run=dry_run)

    def _routing_record(self, run, unit, unit_id, routing):
        """Classify the plan unit and merge the caller's runner selection.

        Returns (record, error). The record always carries the classify()
        decision, so every assignment has a routing decision on file even
        when no runner was selected (runner fields are then None)."""
        plan_unit = self.plan_unit(run, unit_id)
        classification = classify(plan_unit, run.get("policy"),
                                  previous_attempt_failed=unit["attempts"] > 0)
        if not classification.ok:
            return None, "; ".join(classification.errors) or "classification failed"
        routing = dict(routing or {})
        # Without an explicit tier a retry stays on the previous attempt's
        # tier: only the escalation controller moves a unit between tiers.
        previous = (unit.get("routing") or {}).get("tier")
        tier = routing.get("tier", previous if previous is not None else classification.chosen_tier)
        if not (isinstance(tier, int) and not isinstance(tier, bool)
                and classification.minimum_tier <= tier <= classification.maximum_tier):
            return None, (f"tier {tier!r} outside {classification.minimum_tier}.."
                          f"{classification.maximum_tier}")
        decision = classification.to_routing_decision(
            iso(self.clock()), runner=routing.get("runner"), provider=routing.get("provider"),
            model=routing.get("model"), estimated_cost_usd=routing.get("estimated_cost_usd"))
        report = schemas.validate_routing_decision(decision)
        if not report.ok:
            return None, "; ".join(report.errors)
        record = {
            "decision": decision, "tier": tier, "runner": routing.get("runner"),
            "provider": routing.get("provider"), "model": routing.get("model"),
            "family": routing.get("family"), "risk": classification.risk,
            "minimum_tier": classification.minimum_tier, "review_tier": classification.review_tier,
            "escalation": copy.deepcopy(routing.get("escalation")),
        }
        return record, None

    def _assign(self, run, tx, unit_id, worker_id, conductor_id, run_id, routing=None):
        unit = self._unit(run, unit_id)
        record, error = self._routing_record(run, unit, unit_id, routing)
        if error:
            self._set_state(run, tx, unit_id, S.NEEDS_USER, conductor_id, reason="routing_invalid")
            return {"ok": False, "checks": [check("routing_valid", False, error)],
                    "required_user_actions": [_action("resolve_needs_user", run_id, unit_id, error)]}
        exhausted = self._budget_exhausted(unit, record["tier"])
        if exhausted:
            self._set_state(run, tx, unit_id, S.NEEDS_USER, conductor_id, reason="budget_exhausted")
            return {"ok": False, "checks": [check("budget_available", False, exhausted)],
                    "required_user_actions": [_action("budget_exhausted", run_id, unit_id, exhausted)]}
        unit["attempts"] += 1
        by_tier = unit.setdefault("attempts_by_tier", {})
        by_tier[str(record["tier"])] = int(by_tier.get(str(record["tier"]), 0)) + 1
        # Dated spend entry for the agent's monthly cap (issue #98). Written with
        # the attempt counter, so a drive that checks the cap while this attempt
        # runs already counts it; the conductor closes it when the attempt ends.
        # An earlier attempt whose entry is still open ended without the
        # conductor seeing it (an early return before the runner started, a
        # crash, a surrender): close it now, so it stops counting as running.
        for earlier in unit.get("spend") or []:
            if isinstance(earlier, dict) and earlier.get("ended_at") is None:
                earlier.update({"ended_at": iso(self.clock()), "cost_usd": 0.0, "reason": "superseded",
                                "ran": bool(earlier.get("started_at"))})
        unit.setdefault("spend", []).append({
            "attempt": unit["attempts"], "tier": record["tier"], "runner": record["runner"],
            "estimated_cost_usd": (routing or {}).get("estimated_cost_usd"), "at": iso(self.clock()),
            "ended_at": None, "cost_usd": None, "reason": None, "ran": None})
        unit["owner"] = worker_id
        unit["routing"] = record
        self._set_state(run, tx, unit_id, S.ASSIGNED, conductor_id, reason="assigned")
        return {"data": {"unit_id": unit_id, "owner": worker_id, "attempt": unit["attempts"],
                         "handoff_ref": unit.get("handoff_ref"), "routing": copy.deepcopy(record)}}

    def assign_unit(self, run_id, conductor_id, unit_id, worker_id, dry_run=False, guard=None, routing=None):
        """Assign a ready unit. `guard(run, unit_id)` runs under the run lock and
        may raise RunError to veto (the dispatcher uses it for overlap checks).
        `routing` carries the runner selection (`tier`, `runner`, `provider`,
        `model`, `family`, `estimated_cost_usd`); the classify() decision is
        always recorded on the unit as `routing`."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            if unit["state"] != S.READY:
                raise S.IllegalTransition(f"unit {unit_id!r} is {unit['state']}, not ready")
            if unit.get("owner") not in (None, worker_id):
                raise RunError(f"unit {unit_id!r} belongs to {unit['owner']!r}; use reassign_unit to record a handoff")
            if guard is not None:
                guard(run, unit_id)
            return self._assign(run, tx, unit_id, worker_id, conductor_id, run_id, routing)
        return self._mutate(run_id, "unit.assign", conductor_id, fn, dry_run)

    def reassign_unit(self, run_id, conductor_id, unit_id, new_owner, reason, dry_run=False, routing=None):
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            allowed = {S.INTERRUPTED, S.FAILED, S.NEEDS_USER, S.READY, S.BLOCKED}
            if unit["state"] not in allowed:
                raise RunError(f"unit {unit_id!r} is {unit['state']}; only stopped units can be reassigned")
            previous_state = unit["state"]
            handoff = {
                "id": f"handoff-{self.id_gen()}", "kind": "unit", "unit_id": unit_id,
                "from": unit.get("owner"), "to": new_owner, "reason": reason,
                "previous_state": previous_state, "process": copy.deepcopy(unit.get("process")),
                "workspace": copy.deepcopy(unit.get("workspace")), "at": iso(self.clock()),
                "conductor_id": conductor_id,
            }
            run.setdefault("handoffs", []).append(handoff)
            unit["handoff_ref"] = handoff["id"]
            unit["process"] = None
            if previous_state != S.READY:
                self._set_state(run, tx, unit_id, S.READY, conductor_id, reason=f"handoff:{handoff['id']}")
            unit["owner"] = new_owner
            tx.add("handoff.recorded", {"unit_id": unit_id, "unit": copy.deepcopy(unit), "handoff": copy.deepcopy(handoff)})
            result = self._assign(run, tx, unit_id, new_owner, conductor_id, run_id, routing)
            result.setdefault("data", {})["handoff"] = copy.deepcopy(handoff)
            return result
        return self._mutate(run_id, "unit.reassign", conductor_id, fn, dry_run)

    def record_process(self, run_id, conductor_id, unit_id, process):
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            record = dict(process)
            if ("start_ticks" not in record and "start_token" not in record
                    and isinstance(record.get("pid"), int)):
                record.update(L.capture_identity(record["pid"], probe=self.probe))
            record.setdefault("recorded_at", iso(self.clock()))
            unit["process"] = record
            for entry in reversed(unit.get("spend") if isinstance(unit.get("spend"), list) else []):
                if isinstance(entry, dict) and entry.get("attempt") == unit["attempts"]:
                    entry.setdefault("started_at", record["recorded_at"])  # the runner started
                    break
            self._touch(run, tx, unit_id)
        return self._mutate(run_id, "unit.record_process", conductor_id, fn)

    def record_process_exit(self, run_id, conductor_id, unit_id, result):
        """Mark the unit's runner process finished, so a restart never treats
        a unit that is past its runner as a lost worker."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            proc = dict(unit.get("process") or {})
            proc.update({"finished": True, "finished_at": iso(self.clock()),
                         "exit_code": (result or {}).get("exit_code"), "signal": (result or {}).get("signal"),
                         "timed_out": bool((result or {}).get("timed_out")),
                         "cancelled": bool((result or {}).get("cancelled"))})
            unit["process"] = proc
            self._touch(run, tx, unit_id)
        return self._mutate(run_id, "unit.record_process_exit", conductor_id, fn)

    def surrender_unit(self, run_id, conductor_id, unit_id, reason="lease_lost", detail=None):
        """Escape hatch for a conductor that lost the run lease while its
        runner was in flight. Allowed without the lease, but only for the
        conductor recorded on the unit's process, and only toward
        `needs_user`: the unit is never advanced, the process record (pid)
        is kept for the operator, and a `verify_worker_process` action is
        returned."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            proc = unit.get("process") or {}
            if proc.get("conductor_id") != conductor_id:
                raise RunError(f"unit {unit_id!r} process was not started by {conductor_id!r}")
            if unit["state"] not in S.IN_FLIGHT:
                raise RunError(f"unit {unit_id!r} is {unit['state']}, not in flight")
            proc = dict(proc, surrendered_at=iso(self.clock()), surrender_detail=detail)
            unit["process"] = proc
            self._set_state(run, tx, unit_id, S.NEEDS_USER, conductor_id, reason=reason)
            text = (f"pid {proc.get('pid')} was started by {conductor_id}, which lost the run lease; "
                    f"confirm the process is stopped before reassigning")
            return {"required_user_actions": [_action("verify_worker_process", run_id, unit_id, text)],
                    "data": {"unit_id": unit_id, "state": S.NEEDS_USER, "pid": proc.get("pid")}}
        return self._mutate(run_id, "unit.surrender", conductor_id, fn, require_lease=False)

    def record_handoff(self, run_id, conductor_id, unit_id, handoff, head=None):
        """Validate a runner handoff with `schemas.validate_handoff(handoff,
        unit)` and record the outcome for the current attempt. The unit can
        enter `verifying` only after a valid handoff with status `succeeded`
        (and, when `head` is given, a commit sha naming that head)."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            plan_unit = self.plan_unit(run, unit_id)
            report = schemas.validate_handoff(handoff, plan_unit)
            problems = list(report.errors) + [v.get("kind", "violation") for v in report.violations]
            doc = handoff if isinstance(handoff, dict) else {}
            status = doc.get("status")
            if report.ok and status != "succeeded":
                problems.append(f"status {status}")
            sha = (doc.get("commit") or {}).get("sha") if isinstance(doc.get("commit"), dict) else None
            if report.ok and head is not None and not (isinstance(sha, str) and len(sha) >= 7
                                                       and head.startswith(sha)):
                problems.append("commit.sha does not name the worktree head")
            files = doc.get("files_changed") if isinstance(doc.get("files_changed"), list) else []
            usage = doc.get("usage") if isinstance(doc.get("usage"), dict) else {}
            cost = usage.get("cost_usd")
            unit["annotations"]["handoff"] = {
                "attempt": unit["attempts"], "valid": not problems, "status": status if isinstance(status, str) else None,
                "problems": problems, "violations": [dict(v) for v in report.violations],
                "commit": sha if isinstance(sha, str) else None,
                "files_changed": [f for f in files if isinstance(f, str)][:200],
                "cost_usd": cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
                "user_input_required": doc.get("user_input_required") is True,
                "recorded_at": iso(self.clock()),
            }
            self._touch(run, tx, unit_id)
            return {"ok": not problems, "checks": [check("handoff_valid", not problems, "; ".join(problems))],
                    "data": {"handoff": copy.deepcopy(unit["annotations"]["handoff"])}}
        return self._mutate(run_id, "unit.record_handoff", conductor_id, fn)

    def record_workspace(self, run_id, conductor_id, unit_id, workspace):
        def fn(run, tx):
            self._unit(run, unit_id)["workspace"] = dict(workspace)
            self._touch(run, tx, unit_id)
        return self._mutate(run_id, "unit.record_workspace", conductor_id, fn)

    def annotate_unit(self, run_id, conductor_id, unit_id, key, value):
        def fn(run, tx):
            if key not in ANNOTATION_KEYS:
                raise RunError(f"annotation key {key!r} not allowed")
            self._unit(run, unit_id)["annotations"][key] = copy.deepcopy(value)
            self._touch(run, tx, unit_id)
        return self._mutate(run_id, "unit.annotate", conductor_id, fn)

    def complete_merge(self, run_id, conductor_id, unit_id, summary, target=None, reason=None):
        """Record a processed queue item on its unit: the `merge` annotation and
        the resulting transition land in one event under the run lock and
        lease, so a run never holds one without the other."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            unit["annotations"]["merge"] = copy.deepcopy(summary)
            if target:
                try:
                    S.check_transition(unit["state"], target)
                except S.IllegalTransition as exc:
                    # The unit moved on while queued (cancelled, for example):
                    # keep the queue's result on it and report the refusal.
                    self._touch(run, tx, unit_id)
                    return {"ok": False, "checks": [check("merge_transition_legal", False, str(exc))],
                            "data": {"unit_id": unit_id, "state": unit["state"]}}
                self._set_state(run, tx, unit_id, target, conductor_id, reason)
            else:
                self._touch(run, tx, unit_id)
            return {"data": {"unit_id": unit_id, "state": unit["state"]}}
        return self._mutate(run_id, "unit.complete_merge", conductor_id, fn)

    def reconcile_merges(self, run_id, conductor_id, records, still_queued=(), dry_run=False):
        """Move each `queued_for_merge` unit that the merge queue history
        records as merged (see `merge_evidence`) to `merged` with reason
        `reconciled_from_queue`, evidence checked again under the run lock.
        Running it again changes nothing. Evidence that fails a check is
        reported and leaves the unit as it is."""
        def fn(run, tx):
            matches, rejected = merge_evidence(run, records, still_queued)
            for uid in sorted(matches):
                record = matches[uid]
                summary = {k: copy.deepcopy(record.get(k)) for k in MERGE_SUMMARY_KEYS}
                summary.update(status="merged", reconciled_from_queue=True, processed_at=record.get("processed_at"))
                self._unit(run, uid)["annotations"]["merge"] = summary
                self._set_state(run, tx, uid, S.MERGED, conductor_id, reason=RECONCILED_REASON)
            warnings = [f"{r['unit_id']}: merged record not used: {'; '.join(r['reasons'])}" for r in rejected]
            return {"warnings": warnings,
                    "checks": [check("merge_evidence_checked", True,
                                     f"{len(matches)} reconciled, {len(rejected)} rejected")],
                    "data": {"reconciled": sorted(matches), "rejected": rejected,
                             "merged_commits": {u: r["merged_commit"] for u, r in matches.items()}}}
        return self._mutate(run_id, "run.reconcile_merges", conductor_id, fn, dry_run)

    def record_usage(self, run_id, conductor_id, unit_id, minutes, cost_usd=0.0):
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            if float(minutes) < 0 or float(cost_usd) < 0:
                raise RunError("usage must be non-negative")
            unit["minutes_used"] = float(unit["minutes_used"]) + float(minutes)
            unit["cost_usd"] = float(unit.get("cost_usd", 0.0)) + float(cost_usd)
            self._touch(run, tx, unit_id)
            _, _, limit, cost_limit = self._budget_limits(unit)
            # Minutes are advisory (long_running attention while it runs). The
            # cost budget is a hard limit on the next attempt (`_assign`), not on
            # the attempt that just finished: its money is spent, so its work
            # still goes through verification and review (live finding,
            # pr-review-bots#5: a $1 unit's 2nd attempt fixed the review
            # finding, ended at $1.27 and was dropped as budget_exhausted).
            over_minutes = limit is not None and unit["minutes_used"] > float(limit)
            over_cost = cost_limit is not None and unit["cost_usd"] > float(cost_limit)
            return {"data": {"minutes_used": unit["minutes_used"], "cost_usd": unit["cost_usd"],
                             "over_minutes_budget": over_minutes, "over_cost_budget": over_cost}}
        return self._mutate(run_id, "unit.record_usage", conductor_id, fn)

    def end_attempt_spend(self, run_id, conductor_id, unit_id, attempt, cost_usd, reason, ran=True):
        """Close the spend entry of attempt number `attempt` with its reported
        cost. Idempotent: an entry that is already closed, or an attempt with
        no entry (dispatched before entries existed), is left unchanged and
        `data.ended` is False. `ran=False` marks an attempt whose runner never
        started, which costs nothing. Spend entries feed only the monthly cap
        (docs/routing.md, "Monthly caps per agent")."""
        def fn(run, tx):
            unit = self._unit(run, unit_id)
            if float(cost_usd) < 0:
                raise RunError("cost must be non-negative")
            entries = unit.get("spend") if isinstance(unit.get("spend"), list) else []
            entry = next((e for e in reversed(entries) if isinstance(e, dict) and e.get("attempt") == attempt), None)
            if entry is None or entry.get("ended_at") is not None:
                return {"data": {"ended": False}}
            entry.update({"ended_at": iso(self.clock()), "cost_usd": float(cost_usd), "reason": reason,
                          "ran": bool(ran)})
            self._touch(run, tx, unit_id)
            return {"data": {"ended": True, "entry": copy.deepcopy(entry)}}
        return self._mutate(run_id, "unit.end_attempt_spend", conductor_id, fn)

    def resume(self, run_id, conductor_id, dry_run=False, ttl=None):
        """Rebuild state, take the lease, and mark dead in-flight units interrupted."""
        def fn(run, tx):
            holder = self._lease_blocker(run, conductor_id)
            if holder:
                raise LeaseError(f"lease held by {holder!r}; wait for expiry or an explicit transfer")
            previous = (run.get("lease") or {}).get("conductor_id")
            run["lease"] = self._lease(conductor_id, ttl)
            lease_data = {"lease": copy.deepcopy(run["lease"]), "previous": previous}
            if previous and previous != conductor_id:
                lease_data["handoff"] = self._conductor_handoff(run, previous, conductor_id, "resume")
            tx.add("lease.acquired", lease_data)
            interrupted, unverified = [], []
            for uid in sorted(run["units"]):
                unit = run["units"][uid]
                # Only units whose runner may still be working are examined;
                # verifying, reviewing and queued_for_merge are past it.
                if unit["state"] not in S.IN_FLIGHT:
                    continue
                proc = unit.get("process")
                if proc and proc.get("finished"):
                    status = L.DEAD  # runner exited; its result was never processed
                else:
                    status = _liveness_status(self.is_alive(proc)) if proc else L.DEAD
                if status == L.ALIVE:
                    continue
                if status == L.UNVERIFIED:
                    # The worker may still be running: never hand the unit to
                    # someone else automatically; ask the operator instead.
                    self._set_state(run, tx, uid, S.NEEDS_USER, conductor_id, reason="liveness_unverified")
                    unverified.append(uid)
                    continue
                self._set_state(run, tx, uid, S.INTERRUPTED, conductor_id, reason="process_gone")
                interrupted.append(uid)
            tx.add("run.resumed", {"conductor_id": conductor_id, "previous": previous,
                                   "interrupted": interrupted, "unverified": unverified})
            actions = [_action("reassign_interrupted_unit", run_id, uid, f"previous owner {run['units'][uid]['owner']}")
                       for uid in interrupted]
            for uid in unverified:
                proc = run["units"][uid]["process"]
                actions.append(_action("verify_worker_process", run_id, uid,
                                       f"pid {proc.get('pid')} may still be running (identity unverified, "
                                       f"method {proc.get('start_method') or 'none'}); stop it or confirm it is "
                                       f"gone before reassigning"))
            return {"required_user_actions": actions, "data": {
                "interrupted": interrupted, "unverified": unverified, "previous_conductor": previous,
                "states": {uid: u["state"] for uid, u in run["units"].items()},
            }}
        return self._mutate(run_id, "run.resume", conductor_id, fn, dry_run, require_lease=False)

    # == queries ==
    @staticmethod
    def units_in(run, states):
        states = {states} if isinstance(states, str) else set(states)
        return sorted(uid for uid, u in run["units"].items() if u["state"] in states)

    def plan_unit(self, run, unit_id):
        for unit in run["plan"]["units"]:
            if unit["id"] == unit_id:
                return unit
        raise RunError(f"unknown unit {unit_id!r}")
