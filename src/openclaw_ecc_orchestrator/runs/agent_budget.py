"""Monthly spend of one OpenClaw agent, summed from run documents.

Pure functions, no I/O. The conductor loads the runs and compares the result
with the policy's `budget.monthly_usd_by_agent` before it dispatches an author
attempt, and the team step does the same before each reviewer, QA, product
owner or other team turn (docs/routing.md, "Monthly caps per agent").

Author attempts come from each unit's `spend` entries: one per assignment,
dated at dispatch and closed by the conductor when the attempt ends, however
it ends (issue #98). An open entry counts at its projected cost, so a drive
running at the same time sees it. Escalation attempts count only for units
dispatched before spend entries existed.
"""

import math

from .store import iso


def _number(value):
    """`value` as a float when it is a real, finite number, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def month_key(ts):
    """The UTC calendar month of a unix timestamp, as `YYYY-MM`."""
    return iso(ts)[:7]


def requested_by(run):
    """The OpenClaw agent a run is attributed to, or None."""
    return (run.get("metadata") or {}).get("requested_by_agent")


def team_spend(run):
    """The run's recorded team turns (reviewers, QA, product owners and the
    other team roles), oldest first."""
    entries = (run.get("metadata") or {}).get("team_spend")
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def month_to_date_usd(runs, agent, month, tier_costs):
    """`(usd, warnings)`: what `agent`'s author attempts and team turns cost
    in `month`.

    An author attempt is a unit's `spend` entry and counts in the month of its
    `at` (its dispatch). While the entry is open (the attempt is running, or
    its conductor stopped) it counts at the projection, the larger of its
    `estimated_cost_usd` and the tier's estimate. A closed entry whose runner
    never started (`ran` False) counts 0. A closed entry with a recorded cost
    counts at that cost.

    Escalation attempts count only when they are older than the unit's first
    spend entry (runs from before entries existed), so no attempt counts
    twice. An escalation attempt or team turn recorded before entries carried
    `at` counts in the month its run was created.

    A closed entry, escalation attempt or team turn with no recorded cost
    (Codex reports none, so it is stored as 0) counts at the configured
    estimate for its tier; without an estimate it counts 0 and adds a
    warning. A malformed `spend` raises, so the caller refuses instead of
    undercounting."""
    total, warnings = 0.0, []

    def dated(entry, run):
        at = entry.get("at")
        if not (isinstance(at, str) and len(at) >= 7):
            at = str(run.get("created_at") or "")
        return at

    def add(entry, run, label):
        nonlocal total
        if dated(entry, run)[:7] != month:
            return
        cost = _number(entry.get("cost_usd"))
        if cost is not None and cost > 0:
            total += cost
            return
        tier = entry.get("tier")
        estimate = _number(tier_costs.get(tier))
        if estimate is None:
            warnings.append(f"run {run.get('run_id')} {label}: unpriced tier {tier} attempt has no "
                            "tier_costs estimate; counted as 0 USD")
            return
        total += estimate

    for run in runs:
        if requested_by(run) != agent:
            continue
        for unit_id, unit in (run.get("units") or {}).items():
            spend = unit.get("spend")
            if spend is not None and not isinstance(spend, list):
                raise TypeError(f"unit {unit_id} spend is {type(spend).__name__}, not a list")
            spend = spend or []
            first = spend[0].get("at") if spend else None
            record = (unit.get("annotations") or {}).get("escalation") or {}
            for attempt in record.get("attempts") or []:
                if first is not None and dated(attempt, run) >= first:
                    continue  # counted by its spend entry
                add(attempt, run, f"unit {unit_id}")
            for entry in spend:
                at = entry.get("at")
                if not (isinstance(at, str) and at[:7] == month):
                    continue
                if entry.get("ended_at") is None:
                    tier = entry.get("tier")
                    projected = projected_attempt_usd(entry.get("estimated_cost_usd"), tier, tier_costs)
                    if projected == 0 and _number(entry.get("estimated_cost_usd")) is None \
                            and _number(tier_costs.get(tier)) is None:
                        warnings.append(f"run {run.get('run_id')} unit {unit_id}: running tier {tier} attempt "
                                        "has no tier_costs estimate; counted as 0 USD")
                    total += projected
                elif entry.get("ran") is False:
                    continue
                else:
                    add(entry, run, f"unit {unit_id}")
        for entry in team_spend(run):
            add(entry, run, f"unit {entry.get('unit_id')} {entry.get('role')} turn")
    return total, warnings


def projected_attempt_usd(selection_estimate, tier, tier_costs):
    """The larger of the selection's estimate and the tier's configured cost;
    a missing value counts as 0."""
    return max(_number(selection_estimate) or 0.0, _number(tier_costs.get(tier)) or 0.0)
