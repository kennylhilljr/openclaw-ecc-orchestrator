"""Conductor.assign_unit refuses an attempt over the agent's monthly cap (issues #92 and #98)."""

import importlib
import importlib.util
import os
import unittest
from unittest import mock

from openclaw_ecc_orchestrator.runs.manager import RunError
from openclaw_ecc_orchestrator.runs.store import iso

try:
    from ._integration import IntegrationBase
    from ._units import policy, work_unit
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase
    from _units import policy, work_unit

MODULE = "openclaw_ecc_orchestrator.runs.agent_budget"
DEC = "2026-12-05T10:00:00+00:00"


def run(*attempts, agent="worker", created="2026-12-01T00:00:00+00:00"):
    return {"run_id": "r", "created_at": created, "metadata": {"requested_by_agent": agent} if agent else {},
            "units": {"u1": {"id": "u1", "annotations": {"escalation": {"attempts": list(attempts)}}},
                      "u2": {"id": "u2"}}}


class TallyTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec(MODULE))
        self.b = importlib.import_module(MODULE)

    def tally(self, *runs, month="2026-12", tier_costs=None):
        return self.b.month_to_date_usd(runs, "worker", month, {1: 0.6} if tier_costs is None else tier_costs)

    def test_recorded_cost_wins_over_the_estimate(self):
        self.assertEqual(self.tally(run({"tier": 1, "cost_usd": 0.25, "at": DEC})), (0.25, []))

    def test_codex_attempt_counts_at_the_estimate(self):
        self.assertEqual(self.tally(run({"tier": 1, "cost_usd": 0, "runner": "codex", "at": DEC})), (0.6, []))

    def test_unpriced_tier_counts_zero_and_warns(self):
        usd, warnings = self.tally(run({"tier": 2, "cost_usd": 0, "at": DEC}))
        self.assertEqual((usd, len(warnings)), (0.0, 1))
        self.assertIn("unit u1", warnings[0])

    def test_month_boundary(self):
        doc = run({"tier": 1, "cost_usd": 1.0, "at": "2026-11-30T23:59:59+00:00"},
                  {"tier": 1, "cost_usd": 2.0, "at": "2026-12-01T00:00:00+00:00"})
        self.assertEqual(self.tally(doc, month="2026-11")[0], 1.0)
        self.assertEqual(self.tally(doc, month="2026-12")[0], 2.0)

    def test_attempt_without_at_counts_in_the_month_of_the_run(self):
        doc = run({"tier": 1, "cost_usd": 1.0}, created="2026-11-20T00:00:00+00:00")
        self.assertEqual(self.tally(doc, month="2026-11")[0], 1.0)
        self.assertEqual(self.tally(doc, month="2026-12")[0], 0.0)

    def test_other_agents_and_unattributed_runs_are_excluded(self):
        attempt = {"tier": 1, "cost_usd": 1.0, "at": DEC}
        self.assertEqual(self.tally(run(attempt, agent="main"), run(attempt, agent=None))[0], 0.0)

    def test_projection_is_the_larger_estimate(self):
        for args, expected in (((0.2, 1, {1: 0.6}), 0.6), ((0.9, 1, {1: 0.6}), 0.9), ((None, 2, {}), 0.0)):
            with self.subTest(args):
                self.assertEqual(self.b.projected_attempt_usd(*args), expected)

    # Spend entries (issue #98): one per assignment, closed when the attempt ends.

    def spent(self, *entries, attempts=(), **kw):
        doc = run(*attempts, **kw)
        doc["units"]["u1"]["spend"] = list(entries)
        return doc

    @staticmethod
    def entry(at=DEC, ended=True, cost=None, ran=True, tier=1, estimate=None):
        return {"attempt": 1, "tier": tier, "runner": "claude", "estimated_cost_usd": estimate, "at": at,
                "ended_at": at if ended else None, "cost_usd": cost, "reason": "runner_finished" if ended else None,
                "ran": ran if ended else None}

    def test_open_entry_counts_at_the_larger_projection(self):
        self.assertEqual(self.tally(self.spent(self.entry(ended=False, estimate=0.9))), (0.9, []))
        self.assertEqual(self.tally(self.spent(self.entry(ended=False, estimate=0.2))), (0.6, []))

    def test_open_entry_without_any_estimate_warns(self):
        usd, warnings = self.tally(self.spent(self.entry(ended=False, tier=2)))
        self.assertEqual((usd, len(warnings)), (0.0, 1))
        self.assertIn("running", warnings[0])

    def test_closed_entry_counts_at_its_cost(self):
        self.assertEqual(self.tally(self.spent(self.entry(cost=0.35))), (0.35, []))

    def test_closed_entry_without_cost_counts_at_the_tier_estimate(self):
        self.assertEqual(self.tally(self.spent(self.entry(cost=0.0))), (0.6, []))

    def test_entry_whose_runner_never_started_counts_zero(self):
        self.assertEqual(self.tally(self.spent(self.entry(cost=0.0, ran=False))), (0.0, []))

    def test_entry_counts_in_the_month_of_its_dispatch(self):
        doc = self.spent(self.entry(at="2026-11-30T23:59:00+00:00", cost=1.0))
        self.assertEqual(self.tally(doc, month="2026-11")[0], 1.0)
        self.assertEqual(self.tally(doc, month="2026-12")[0], 0.0)

    def test_escalation_attempts_before_the_first_entry_still_count_once(self):
        old = {"tier": 1, "cost_usd": 1.0, "at": "2026-12-01T00:00:00+00:00"}
        new = {"tier": 1, "cost_usd": 0.25, "at": "2026-12-06T00:00:00+00:00"}  # also in its spend entry
        doc = self.spent(self.entry(at="2026-12-05T00:00:00+00:00", cost=0.25), attempts=(old, new))
        self.assertEqual(self.tally(doc)[0], 1.25)

    def test_malformed_spend_raises(self):
        self.assertEqual(self.tally(self.spent()), (0.0, []))  # an empty list is fine
        doc = run()
        doc["units"]["u1"]["spend"] = {"attempt": 1}
        with self.assertRaises(TypeError):
            self.tally(doc)
        with self.assertRaises(AttributeError):
            self.tally(self.spent("not an object"))


class AssignTests(IntegrationBase):
    """r-old holds two unpriced Codex attempts: 0.8 USD at 0.4 USD each."""

    def start(self, caps):
        if caps is not None:
            self.policy = policy()
            self.policy["budget"] = dict(self.policy["budget"], monthly_usd_by_agent=caps)
        self.c, self.m, _ = self.conductor("c1", tier_costs={0: 0.4, 1: 0.4, 2: 0.4})
        self.new_run("r-old", "worker")
        attempt = {"tier": 0, "cost_usd": 0, "runner": "codex", "passed": False, "objective_failure": True,
                   "at": iso(self.clock.t)}
        self.ok(self.m.annotate_unit("r-old", "c1", "u1", "escalation", {"attempts": [attempt, attempt]}))

    def new_run(self, run_id, agent):
        self.ok(self.c.create_run({"units": [work_unit("u1")]}, run_id=run_id,
                                  metadata={"requested_by_agent": agent} if agent else None))

    def assign(self, run_id, agent):
        self.new_run(run_id, agent)
        return self.c.assign_unit(run_id, "u1")

    def assert_refused(self, res, run_id, reason):
        self.assertFalse(res["ok"])
        unit = self.m.load(run_id)["units"]["u1"]
        self.assertEqual((unit["state"], unit["last_reason"]), ("needs_user", reason))
        self.assertEqual(unit["attempts"], 0)
        self.assertEqual(res["required_user_actions"][0]["kind"], "resolve_needs_user")
        return next(c["detail"] for c in res["checks"] if c["name"] == reason)

    def test_over_the_cap_is_refused(self):
        self.start({"worker": 1.0})
        detail = self.assert_refused(self.assign("r-new", "worker"), "r-new", "agent_monthly_cap_exceeded")
        for text in ("worker", "1.00", "0.8000", "0.4000", iso(self.clock.t)[:7]):
            self.assertIn(text, detail)

    def test_exactly_at_the_cap_is_allowed(self):
        self.start({"worker": 1.2})
        self.ok(self.assign("r-new", "worker"))
        self.assertEqual(self.m.load("r-new")["units"]["u1"]["state"], "assigned")

    def test_a_new_month_starts_from_zero(self):
        self.start({"worker": 1.0})
        self.assert_refused(self.assign("r-new", "worker"), "r-new", "agent_monthly_cap_exceeded")
        self.clock.t = 1701475200.0  # 2023-12-02, the month after FakeClock's default
        self.ok(self.assign("r-dec", "worker"))

    def test_uncapped_runs_are_not_refused(self):
        self.start({"worker": 0})
        self.ok(self.assign("r-none", None))
        self.ok(self.assign("r-other", "architect"))

    def test_policy_without_caps(self):
        self.start(None)
        self.ok(self.assign("r-new", "worker"))

    def test_unreadable_run_refuses_instead_of_undercounting(self):
        self.start({"worker": 100})
        real = self.m.load

        def load(run_id):
            if run_id == "r-old":
                raise RunError("corrupt")
            return real(run_id)

        with mock.patch.object(self.m, "load", side_effect=load):
            res = self.assign("r-new", "worker")
            self.ok(self.assign("r-none", None))  # uncapped: other runs are not read
        self.assertIn("r-old", self.assert_refused(res, "r-new", "agent_spend_unavailable"))
        # The refused unit stays needs_user; a fresh ready run shows the recovery.
        self.ok(self.assign("r-fresh", "worker"))

    def test_malformed_history_refuses(self):
        self.start({"worker": 100})
        self.ok(self.m.annotate_unit("r-old", "c1", "u1", "escalation", {"attempts": ["not an object"]}))
        self.assert_refused(self.assign("r-new", "worker"), "r-new", "agent_spend_unavailable")

    def test_unpriced_attempts_warn_in_the_result(self):
        self.start({"worker": 100})
        self.c.tier_costs = {}
        with self.assertLogs("openclaw_ecc_orchestrator.runs.conductor", "WARNING"):
            res = self.ok(self.assign("r-new", "worker"))
        self.assertEqual(len([w for w in res["warnings"] if "r-old" in w and "tier_costs" in w]), 2)

    def test_refusals_carry_the_warnings_too(self):
        self.start({"worker": 0})
        self.c.tier_costs = {3: 1.0}  # prices neither recorded attempt
        with self.assertLogs("openclaw_ecc_orchestrator.runs.conductor", "WARNING"), \
                mock.patch("openclaw_ecc_orchestrator.runs.conductor.projected_attempt_usd", return_value=1.0):
            res = self.assign("r-new", "worker")
        self.assert_refused(res, "r-new", "agent_monthly_cap_exceeded")
        self.assertTrue([w for w in res["warnings"] if "r-old" in w], res["warnings"])
        self.new_run("r-bad", "worker")
        self.ok(self.m.annotate_unit("r-bad", "c1", "u1", "escalation", {"attempts": ["not an object"]}))
        with self.assertLogs("openclaw_ecc_orchestrator.runs.conductor", "WARNING"):
            res = self.assign("r-new2", "worker")
        self.assert_refused(res, "r-new2", "agent_spend_unavailable")
        self.assertTrue([w for w in res["warnings"] if "r-old" in w], res["warnings"])

    def test_directory_without_a_run_is_ignored(self):
        self.start({"worker": 100})
        with self.assertRaises(RunError):
            self.m.load("typo")  # taking its lock creates the directory
        self.assertTrue(os.path.isdir(self.m.store.run_dir("typo")))
        self.ok(self.assign("r-new", "worker"))


if __name__ == "__main__":
    unittest.main()
