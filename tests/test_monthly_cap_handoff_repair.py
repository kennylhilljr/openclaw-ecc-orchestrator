"""The handoff repair turn counts toward the agent's monthly cap (issue #104)."""

import os
import unittest

try:
    from ._integration import PY
    from ._units import work_unit
    from .test_team_repair import RepairBase
except ImportError:  # discovered as a top level module
    from _integration import PY
    from _units import work_unit
    from test_team_repair import RepairBase

from openclaw_ecc_orchestrator.runs import repair as R
from openclaw_ecc_orchestrator.runs.agent_budget import month_key, month_to_date_usd

REPAIR = r'''
import subprocess, sys
subprocess.run([sys.executable, {script!r}, "fixhandoff", sys.argv[1]], check=True)
{tail}
'''
COST_LINE = 'print(\'{"type": "result", "total_cost_usd": 0.12}\')'


class HandoffRepairCapTests(RepairBase):
    def make_capped(self, metadata=True, cost=True):
        self.c, self.m, _ = self.conductor("c1", auto_retry=True, handoff_repair_turns=1, tier_costs={0: 0.3})
        u = work_unit("u1", files=self.FILES, commands=[f"{PY} -c pass"],
                      routing={"initial_tier": 0, "maximum_tier": 0})
        self.ok(self.c.create_run({"units": [u]}, run_id="r1",
                                  metadata={"requested_by_agent": "worker"} if metadata else None))
        self.repair_script = os.path.join(self.tmp, "repair.py")
        with open(self.repair_script, "w") as fh:
            fh.write(REPAIR.format(script=self.script, tail=COST_LINE if cost else ""))

    def attempt(self, cap=None):
        self.ok(self.c.assign_unit("r1", "u1"))
        if cap is not None:
            self.c.policy["budget"] = dict(self.c.policy["budget"], monthly_usd_by_agent={"worker": cap})
        self.ok(self.c.start_unit("r1", "u1", [PY, self.script, "badhandoff", "a.txt=1"],
                                  repair_argv=[PY, self.repair_script, R.REPAIR_PROMPT_TOKEN]))
        return self.c.wait_unit("r1", "u1")

    def repair_prompts(self):
        return [n for _, _, names in os.walk(os.path.join(self.state_root, "logs", "r1")) for n in names
                if n.endswith(".handoff.json.prompt")]

    def repair_entries(self):
        spend = (self.m.load("r1").get("metadata") or {}).get("team_spend") or []
        return [e for e in spend if e.get("role") == "handoff_repair"]

    def test_repair_turn_is_recorded_at_its_reported_cost(self):
        self.make_capped()
        self.attempt()
        self.assertEqual(self.unit()["state"], "reviewing")
        self.assertEqual(len(self.repair_prompts()), 1)  # the repair turn ran
        entries = self.repair_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual((entry["cost_usd"], entry["tier"], entry["unit_id"]), (0.12, 0, "u1"))
        self.assertFalse(entry["error"])
        self.assertEqual(entry["at"][:7], month_key(self.clock.t))
        usd, _ = month_to_date_usd([self.m.load("r1")], "worker", month_key(self.clock.t), {})
        self.assertAlmostEqual(usd, 0.12)

    def test_repair_turn_without_a_cost_counts_at_the_tier_estimate(self):
        self.make_capped(cost=False)
        self.attempt()
        self.assertEqual(self.unit()["state"], "reviewing")
        entries = self.repair_entries()
        self.assertEqual([e["cost_usd"] for e in entries], [0.0])
        run = self.m.load("r1")
        with_repair, _ = month_to_date_usd([run], "worker", month_key(self.clock.t), {0: 0.3})
        run["metadata"]["team_spend"] = [e for e in run["metadata"]["team_spend"] if e.get("role") != "handoff_repair"]
        without, _ = month_to_date_usd([run], "worker", month_key(self.clock.t), {0: 0.3})
        self.assertAlmostEqual(with_repair - without, 0.3)

    def test_repair_turn_over_the_cap_is_skipped(self):
        self.make_capped()
        self.attempt(cap=0.1)
        unit = self.unit()
        self.assertEqual(unit["last_reason"], "retry:handoff_invalid")
        record = unit["annotations"]["handoff_repair"]
        self.assertEqual(record["skipped"], "agent_monthly_cap_exceeded")
        self.assertIn("handoff repair turn", record["detail"])
        self.assertEqual(self.repair_prompts(), [])
        self.assertEqual(self.repair_entries(), [])

    def test_repair_turn_that_never_launched_records_no_spend(self):
        self.make_capped()
        self.ok(self.c.assign_unit("r1", "u1"))
        self.ok(self.c.start_unit("r1", "u1", [PY, self.script, "badhandoff", "a.txt=1"],
                                  repair_argv=[os.path.join(self.tmp, "no-such-runner"), R.REPAIR_PROMPT_TOKEN]))
        self.c.wait_unit("r1", "u1")
        record = self.unit()["annotations"]["handoff_repair"]
        self.assertNotIn("skipped", record)
        self.assertTrue(record.get("error"))
        self.assertEqual(self.repair_entries(), [])

    def test_unattributed_run_records_no_spend(self):
        self.make_capped(metadata=False)
        self.attempt()
        self.assertEqual(self.unit()["state"], "reviewing")
        self.assertEqual((self.m.load("r1").get("metadata") or {}).get("team_spend") or [], [])


if __name__ == "__main__":
    unittest.main()
