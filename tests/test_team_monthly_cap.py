"""Reviewer, QA, product owner and other team turns count toward the run
agent's monthly cap, and a turn over the cap is refused (issue #94)."""

import json
import os
import unittest

try:
    from ._integration import IntegrationBase
    from ._units import policy as make_policy
    from ._units import work_unit
    from .test_team_drive import DriveBase
    from . import test_team_learning as TL
    from ._integration import git
    from .test_team_review import TeamBase
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase
    from _units import policy as make_policy
    from _units import work_unit
    from test_team_drive import DriveBase
    import test_team_learning as TL
    from _integration import git
    from test_team_review import TeamBase

from openclaw_ecc_orchestrator.cli import commands as CMD
from openclaw_ecc_orchestrator.runs import agent_budget as B
from openclaw_ecc_orchestrator.runs.store import iso
from openclaw_ecc_orchestrator.team.review import AgentCapRefused

DEC = "2026-12-05T10:00:00+00:00"
FLAT = {0: 1.0, 1: 1.0, 2: 1.0}


def run_with_team(*entries, agent="worker", created="2026-12-01T00:00:00+00:00"):
    return {"run_id": "r", "created_at": created, "units": {},
            "metadata": dict({"requested_by_agent": agent} if agent else {}, team_spend=list(entries))}


class TallyTests(unittest.TestCase):
    def tally(self, *runs, month="2026-12", tier_costs=None):
        return B.month_to_date_usd(runs, "worker", month, {1: 0.6} if tier_costs is None else tier_costs)

    def test_recorded_team_turn_cost_counts(self):
        self.assertEqual(self.tally(run_with_team({"role": "pr_reviewer", "tier": 1, "cost_usd": 0.25, "at": DEC})),
                         (0.25, []))

    def test_unreported_team_turn_counts_at_the_estimate(self):
        self.assertEqual(self.tally(run_with_team({"role": "verifier", "tier": 1, "cost_usd": 0, "at": DEC})),
                         (0.6, []))

    def test_unpriced_team_turn_counts_zero_and_warns(self):
        usd, warnings = self.tally(run_with_team({"role": "product_owner", "unit_id": "_milestone", "tier": 2,
                                                  "cost_usd": 0, "at": DEC}))
        self.assertEqual((usd, len(warnings)), (0.0, 1))
        self.assertIn("product_owner", warnings[0])

    def test_team_turns_are_dated_by_their_own_month(self):
        doc = run_with_team({"tier": 1, "cost_usd": 1.0, "at": "2026-11-30T23:59:59+00:00"},
                            {"tier": 1, "cost_usd": 2.0, "at": "2026-12-01T00:00:00+00:00"})
        self.assertEqual(self.tally(doc, month="2026-11")[0], 1.0)
        self.assertEqual(self.tally(doc, month="2026-12")[0], 2.0)

    def test_other_agents_and_unattributed_runs_are_excluded(self):
        entry = {"tier": 1, "cost_usd": 1.0, "at": DEC}
        self.assertEqual(self.tally(run_with_team(entry, agent="main"), run_with_team(entry, agent=None))[0], 0.0)

    def test_malformed_ledger_is_ignored_not_fatal(self):
        doc = run_with_team({"tier": 1, "cost_usd": 1.0, "at": DEC})
        doc["metadata"]["team_spend"].append("not an object")
        self.assertEqual(self.tally(doc)[0], 1.0)
        doc["metadata"]["team_spend"] = "nonsense"
        self.assertEqual(self.tally(doc)[0], 0.0)


class ResumeTargetTests(unittest.TestCase):
    def unit(self, stage, head="h1", reason="agent_monthly_cap_exceeded"):
        return {"last_reason": reason, "annotations": {"agent_cap": {"stage": stage, "head": head}}}

    def test_only_a_review_stop_on_the_same_head_goes_back_to_review(self):
        self.assertTrue(CMD._review_cap_stop(self.unit("review"), "h1"))
        self.assertTrue(CMD._review_cap_stop(self.unit("review", reason="agent_spend_unavailable"), "h1"))
        self.assertFalse(CMD._review_cap_stop(self.unit("author"), "h1"))
        self.assertFalse(CMD._review_cap_stop(self.unit("review", head="h0"), "h1"))
        self.assertFalse(CMD._review_cap_stop(self.unit("review", reason="no_eligible_runner"), "h1"))


class TeamStepCapTests(TeamBase):
    def attributed(self, cap=None, tier_costs=FLAT):
        self.setup_unit()
        self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))
        self.c.tier_costs = dict(tier_costs)
        if cap is not None:
            self.c.policy["budget"] = dict(self.c.policy["budget"], monthly_usd_by_agent={"worker": cap})

    def month_spent(self):
        return B.month_to_date_usd([self.m.load("r1")], "worker", iso(self.clock())[:7], self.c.tier_costs)[0]

    def ledger(self):
        return self.m.load("r1")["metadata"].get("team_spend") or []

    def test_every_team_turn_is_recorded(self):
        self.attributed()
        res = self.step.run("r1", "u1")
        self.assertTrue(res["ok"], json.dumps(res, default=str)[:2000])
        roles = [e["role"] for e in self.ledger()]
        self.assertEqual(roles, [r for r, _ in self.calls])
        self.assertEqual(roles, ["pr_reviewer", "verifier"])
        for entry in self.ledger():
            self.assertEqual(entry["unit_id"], "u1")
            self.assertIn(entry["tier"], FLAT)
            self.assertEqual(entry["at"][:7], iso(self.clock())[:7])

    def test_a_re_ask_is_a_second_paid_turn(self):
        self.attributed()
        self.replies["pr_reviewer"] = [lambda head: "no verdict here", "approved"]
        self.assertTrue(self.step.run("r1", "u1")["ok"])
        self.assertEqual(len(self.providers("pr_reviewer")), 2)
        self.assertEqual([e["role"] for e in self.ledger()].count("pr_reviewer"), 2)

    def test_the_ledger_survives_a_replay_from_the_event_log(self):
        self.attributed()
        self.assertTrue(self.step.run("r1", "u1")["ok"])
        before = self.ledger()
        os.remove(self.m.store.snapshot_path("r1"))
        self.assertEqual(self.ledger(), before)

    def test_unattributed_runs_record_nothing(self):
        self.setup_unit()
        self.assertTrue(self.step.run("r1", "u1")["ok"])
        self.assertNotIn("team_spend", self.m.load("r1").get("metadata") or {})

    def test_review_turn_over_the_cap_is_refused(self):
        self.attributed()
        self.c.policy["budget"] = dict(self.c.policy["budget"],
                                       monthly_usd_by_agent={"worker": self.month_spent() + 0.5})
        res = self.step.run("r1", "u1")
        self.assertFalse(res["ok"])
        unit = self.unit()
        self.assertEqual((unit["state"], unit["last_reason"]), ("needs_user", "agent_monthly_cap_exceeded"))
        self.assertEqual(self.calls, [])  # nothing was paid for
        detail = next(c["detail"] for c in res["checks"] if c["name"] == "agent_monthly_cap_exceeded")
        for text in ("agent worker", "pr_reviewer turn", "1.0000", iso(self.clock())[:7]):
            self.assertIn(text, detail)
        self.assertEqual(res["required_user_actions"][0]["kind"], "resolve_needs_user")
        cap = unit["annotations"]["agent_cap"]
        self.assertEqual((cap["stage"], cap["head"]), ("review", self.head))
        self.assertTrue(CMD._review_cap_stop(unit, self.head))

    def test_qa_turn_over_the_cap_is_refused_after_the_review(self):
        self.attributed()
        self.c.policy["budget"] = dict(self.c.policy["budget"],
                                       monthly_usd_by_agent={"worker": self.month_spent() + 1.5})
        res = self.step.run("r1", "u1")
        self.assertFalse(res["ok"])
        self.assertEqual(self.unit()["last_reason"], "agent_monthly_cap_exceeded")
        self.assertEqual([r for r, _ in self.calls], ["pr_reviewer"])
        self.assertIn("verifier turn", res["checks"][0]["detail"])
        team = self.unit()["annotations"]["team"]
        self.assertEqual(team["reviews"][0]["verdict"], "approved")  # the paid verdict is kept

    def test_exactly_at_the_cap_is_allowed(self):
        self.attributed()
        self.c.policy["budget"] = dict(self.c.policy["budget"],
                                       monthly_usd_by_agent={"worker": self.month_spent() + 2.0})
        self.assertTrue(self.step.run("r1", "u1")["ok"])

    def test_plan_check_consult_outside_a_run_is_not_capped(self):
        self.attributed(cap=0)
        res = self.step.consult("architect", "ECC_REVIEW:", lambda: "You are the architect", self.head,
                                run_id="plan-check-0123456789ab")
        self.assertIsNotNone(res.get("provider"))


class AuthorStageTests(IntegrationBase):
    def test_author_refusal_is_marked_as_the_author_stage(self):
        self.policy = make_policy()
        self.policy["budget"] = dict(self.policy["budget"], monthly_usd_by_agent={"worker": 0})
        c, m, _ = self.conductor("c1", tier_costs=FLAT)
        self.ok(c.create_run({"units": [work_unit("u1")]}, run_id="r1", metadata={"requested_by_agent": "worker"}))
        self.assertFalse(c.assign_unit("r1", "u1")["ok"])
        unit = m.load("r1")["units"]["u1"]
        self.assertEqual(unit["annotations"]["agent_cap"]["stage"], "author")
        self.assertFalse(CMD._review_cap_stop(unit, None))


class PlanReplaceTests(IntegrationBase):
    def test_team_spend_survives_a_replaced_plan(self):
        self.policy = make_policy()
        c, m, _ = self.conductor("c1")
        self.ok(c.create_run({"units": [work_unit("u1")]}, run_id="r1", metadata={"requested_by_agent": "worker"}))
        entry = {"role": "pr_reviewer", "unit_id": "u1", "tier": 1, "cost_usd": 0.3, "at": DEC}
        self.ok(m.record_team_spend("r1", "c1", entry))
        self.ok(c.create_run({"units": [work_unit("u1"), work_unit("u2")]}, run_id="r1", replace=True))
        self.assertEqual(m.load("r1")["metadata"]["team_spend"], [entry])


class DriveCapTests(DriveBase):
    def test_milestone_turn_over_the_cap_stops_the_drive(self):
        drive = self.make(self.units2())
        self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))
        self.c.tier_costs = dict(FLAT)
        self.c.policy["budget"] = dict(self.c.policy["budget"], monthly_usd_by_agent={"worker": 0.5})
        res = drive.go()
        self.assertFalse(res["ok"])
        self.assertEqual(res["data"]["stop"], "agent_monthly_cap_exceeded")
        self.assertIn("architect turn", res["data"]["detail"])
        self.assertEqual((self.calls, self.dispatched), ([], []))


class StewardCapTests(TL.StewardTests):
    """Only the cap test runs here; the inherited steward tests run in their own module."""

    def test_a_refused_steward_keeps_its_lessons_pending(self):
        self.write_steward(["AGENTS.md", ".agents/LESSONS.md"])
        drive = self.make(self.units2(), team=self.team())
        def refuse_steward(role, choice, run_id):
            if role == "steward":
                raise AgentCapRefused("agent_monthly_cap_exceeded", "agent worker monthly cap 1.00 USD")

        drive.step._check_agent_cap = refuse_steward
        res = drive.go()
        self.assertEqual(res["data"]["stop"], "agent_monthly_cap_exceeded")
        learning = self.drive_state()["learning"]
        self.assertEqual(learning["seen"], 0)
        self.assertTrue(drive.steward.pending())
        self.assertNotIn("steward", [r for r, _ in self.calls])
        self.assertEqual(git(self.repo, "branch", "--list", "ecc/r1/practices-*"), "")
        # Once the cap allows it, the next drive runs the same pass.
        del drive.step._check_agent_cap
        res = drive.go()
        self.assertTrue(res["ok"], json.dumps(res, indent=1, default=str)[:3000])
        self.assertEqual(self.drive_state()["learning"]["runs"][0]["status"], "merged")


for _name in [n for n in dir(TL.StewardTests) if n.startswith("test_")]:
    setattr(StewardCapTests, _name, None)


if __name__ == "__main__":
    unittest.main()
