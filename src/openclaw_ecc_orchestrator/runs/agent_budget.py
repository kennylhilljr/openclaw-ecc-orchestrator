"""Monthly spend of one OpenClaw agent, summed from run documents.

Pure functions, no I/O. The conductor loads the runs and compares the result
with the policy's `budget.monthly_usd_by_agent` before it dispatches an author
attempt, and the team step does the same before each reviewer, QA, product
owner or other team turn (docs/routing.md, "Monthly caps per agent").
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
    """`(usd, warnings)`: what `agent`'s recorded attempts and team turns cost
    in `month`.

    An entry recorded before entries carried `at` counts in the month its run
    was created. An entry with no recorded cost (Codex reports none, so it is
    stored as 0) counts at the configured estimate for its tier; without an
    estimate it counts 0 and adds a warning."""
    total, warnings = 0.0, []

    def add(entry, run, label):
        nonlocal total
        at = entry.get("at")
        if not (isinstance(at, str) and len(at) >= 7):
            at = str(run.get("created_at") or "")
        if at[:7] != month:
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
            record = (unit.get("annotations") or {}).get("escalation") or {}
            for attempt in record.get("attempts") or []:
                add(attempt, run, f"unit {unit_id}")
        for entry in team_spend(run):
            add(entry, run, f"unit {entry.get('unit_id')} {entry.get('role')} turn")
    return total, warnings


def projected_attempt_usd(selection_estimate, tier, tier_costs):
    """The larger of the selection's estimate and the tier's configured cost;
    a missing value counts as 0."""
    return max(_number(selection_estimate) or 0.0, _number(tier_costs.get(tier)) or 0.0)
