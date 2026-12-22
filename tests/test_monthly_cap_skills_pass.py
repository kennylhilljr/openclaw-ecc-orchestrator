"""The skills pass counts toward the agent's monthly cap (issue #104)."""

import os
import unittest

try:
    from ._integration import PY
    from ._units import work_unit
    from .test_team_drive import DriveBase
    from .test_team_review import CATALOG, CERTIFIED
except ImportError:  # discovered as a top level module
    from _integration import PY
    from _units import work_unit
    from test_team_drive import DriveBase
    from test_team_review import CATALOG, CERTIFIED

from openclaw_ecc_orchestrator.runs.agent_budget import month_key, month_to_date_usd

SKILLS = ("import subprocess\n"
          "open('a.txt', 'a').write('simplified\\n')\n"
          "subprocess.run(['git', 'commit', '-qam', 'Skills pass: simplify'], check=True)\n"
          "print('{\"type\": \"result\", \"total_cost_usd\": 0.07}')\n")


class SkillsPassCapTests(DriveBase):
    def start(self, metadata=True, cap=None, argv=None):
        script = os.path.join(self.tmp, "skills.py")
        with open(script, "w") as fh:
            fh.write(SKILLS)
        c, m, _ = self.conductor("c1", certified_runners=CERTIFIED, catalog=CATALOG, auto_retry=True,
                                 policy=self.policy, skills_pass={"runner": "claude"},
                                 skills_pass_argv=argv or (lambda prompt, path: [PY, script]),
                                 tier_costs={0: 0.3, 1: 0.3, 2: 0.3})
        self.ok(c.create_run({"units": [work_unit("alpha", files=["a.txt"], commands=[f"{PY} -c pass"])]},
                             run_id="r1", metadata={"requested_by_agent": "worker"} if metadata else None))
        self.ok(c.assign_unit("r1", "alpha"))
        if cap is not None:
            c.policy["budget"] = dict(c.policy["budget"], monthly_usd_by_agent={"worker": cap})
        self.assertNotEqual(m.load("r1")["units"]["alpha"]["routing"]["runner"], "claude")
        self.ok(c.start_unit("r1", "alpha", self.argv("write", "a.txt=alpha")))
        c.wait_unit("r1", "alpha")
        return m

    @staticmethod
    def entries(run):
        return [e for e in (run.get("metadata") or {}).get("team_spend") or [] if e.get("role") == "skills_pass"]

    def test_skills_pass_is_recorded_at_its_reported_cost(self):
        m = self.start()
        run = m.load("r1")
        unit = run["units"]["alpha"]
        self.assertEqual(unit["state"], "reviewing")
        self.assertEqual(unit["annotations"]["skills_pass"]["status"], "ran")
        entries = self.entries(run)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual((entry["provider"], entry["cost_usd"], entry["unit_id"], entry["tier"]),
                         ("claude", 0.07, "alpha", unit["routing"]["tier"]))
        self.assertFalse(entry["error"])
        self.assertEqual(entry["at"][:7], month_key(self.clock.t))
        with_pass, _ = month_to_date_usd([run], "worker", month_key(self.clock.t), {})
        run["metadata"]["team_spend"] = [e for e in run["metadata"]["team_spend"] if e.get("role") != "skills_pass"]
        without, _ = month_to_date_usd([run], "worker", month_key(self.clock.t), {})
        self.assertAlmostEqual(with_pass - without, 0.07)

    def test_skills_pass_over_the_cap_is_skipped(self):
        m = self.start(cap=0.1, argv=lambda prompt, path: self.fail("the skills pass should not run"))
        run = m.load("r1")
        record = run["units"]["alpha"]["annotations"]["skills_pass"]
        self.assertEqual(record["status"], "skipped: agent_monthly_cap_exceeded")
        self.assertIn("skills pass", record["detail"])
        self.assertEqual(self.entries(run), [])

    def test_skills_pass_that_never_launched_records_no_spend(self):
        missing = os.path.join(self.tmp, "no-such-runner")
        m = self.start(argv=lambda prompt, path: [missing])
        run = m.load("r1")
        self.assertTrue(run["units"]["alpha"]["annotations"]["skills_pass"]["status"].startswith("exit "))
        self.assertEqual(self.entries(run), [])

    def test_unattributed_run_records_no_spend(self):
        m = self.start(metadata=False)
        run = m.load("r1")
        self.assertEqual(run["units"]["alpha"]["annotations"]["skills_pass"]["status"], "ran")
        self.assertEqual((run.get("metadata") or {}).get("team_spend") or [], [])


if __name__ == "__main__":
    unittest.main()
