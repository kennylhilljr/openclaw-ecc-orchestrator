"""Every author attempt counts toward the agent's monthly cap in the month it
ran, however it ends: cancelled, stopped by the shared git state guard,
stopped by a runner failure, still running, or never started (issue #98).

Each case first checks that the unit's escalation record holds no attempt,
which is all the tally counted before #98."""

import os
import time
import unittest

from openclaw_ecc_orchestrator.runs.agent_budget import month_key, month_to_date_usd

try:
    from ._integration import IntegrationBase, git
    from ._units import policy, work_unit
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase, git
    from _units import policy, work_unit

TIER_COSTS = {0: 0.4, 1: 0.4, 2: 0.4}


def handoff_script(cost, then):
    """Python source for a runner that writes a handoff reporting `cost`, then runs `then`."""
    return ("import json, os, subprocess, sys, time\n"
            f"json.dump({{'usage': {{'cost_usd': {cost!r}}}}}, open(os.environ['ECC_HANDOFF_PATH'], 'w'))\n"
            + then)


class MonthlyCapAttemptTests(IntegrationBase):
    def start(self, cap=None, **kw):
        if cap is not None:
            self.policy = policy()
            self.policy["budget"] = dict(self.policy["budget"], monthly_usd_by_agent={"worker": cap})
        self.c, self.m, _ = self.conductor("c1", tier_costs=TIER_COSTS, **kw)

    def new_run(self, run_id):
        self.ok(self.c.create_run({"units": [work_unit("u1", files=["a.txt"])]}, run_id=run_id,
                                  metadata={"requested_by_agent": "worker"}))

    def launch(self, run_id, source):
        self.new_run(run_id)
        self.ok(self.c.assign_unit(run_id, "u1"))
        return self.ok(self.c.start_unit(run_id, "u1", [self.argv("x")[0], "-c", source]))

    def counted(self, run_id):
        unit = self.m.load(run_id)["units"]["u1"]
        self.assertFalse(((unit.get("annotations") or {}).get("escalation") or {}).get("attempts"))
        usd, _ = month_to_date_usd([self.m.load(run_id)], "worker", month_key(self.clock()), TIER_COSTS)
        return round(usd, 6)

    def entry(self, run_id):
        [entry] = self.m.load(run_id)["units"]["u1"]["spend"]
        return entry

    def test_cancelled_attempt_counts_its_cost(self):
        self.start()
        started = self.launch("r1", handoff_script(0.7, "time.sleep(60)\n"))
        deadline = time.monotonic() + 30
        while not os.path.exists(started["data"]["handoff_path"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.c.cancel_unit("r1", "u1")
        self.assertEqual(self.m.load("r1")["units"]["u1"]["state"], "cancelled")
        self.assertEqual(self.entry("r1")["reason"], "cancelled")
        self.assertEqual(self.counted("r1"), 0.7)

    def test_shared_git_state_change_counts_its_cost(self):
        def snapshot(repo):
            return {"refs/heads/main": git(repo, "rev-parse", "refs/heads/main")}

        def diff(before, after, allow_refs=()):
            return sorted(k for k in set(before) | set(after)
                          if before.get(k) != after.get(k) and k not in allow_refs)

        self.start(git_state_guard=(snapshot, diff))
        move = ("open('a.txt', 'w').write('x\\n')\n"
                "subprocess.run(['git', 'add', 'a.txt']); subprocess.run(['git', 'commit', '-qm', 'w'])\n"
                "head = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()\n"
                "subprocess.run(['git', 'update-ref', 'refs/heads/main', head])\n")
        self.launch("r1", handoff_script(0.5, move))
        self.assertFalse(self.c.wait_unit("r1", "u1")["ok"])
        unit = self.m.load("r1")["units"]["u1"]
        self.assertEqual((unit["state"], unit["last_reason"]), ("needs_user", "shared_git_state_changed"))
        self.assertEqual(self.entry("r1")["reason"], "shared_git_state_changed")
        self.assertEqual(self.counted("r1"), 0.5)

    def test_stopped_runner_counts_its_cost(self):
        self.start()
        self.launch("r1", handoff_script(0.3, "print('Error: not logged in', flush=True)\nsys.exit(1)\n"))
        self.assertFalse(self.c.wait_unit("r1", "u1")["ok"])
        unit = self.m.load("r1")["units"]["u1"]
        self.assertEqual((unit["state"], unit["last_reason"]), ("needs_user", "runner_auth"))
        self.assertEqual(self.counted("r1"), 0.3)

    def test_running_attempt_counts_for_a_concurrent_drive(self):
        self.start(cap=0.6)
        self.new_run("r-a")
        self.ok(self.c.assign_unit("r-a", "u1"))
        self.assertEqual(self.m.load("r-a")["units"]["u1"]["state"], "assigned")
        self.assertEqual(self.counted("r-a"), 0.4)
        self.new_run("r-b")
        res = self.c.assign_unit("r-b", "u1")
        self.assertFalse(res["ok"])
        unit = self.m.load("r-b")["units"]["u1"]
        self.assertEqual((unit["state"], unit["last_reason"]), ("needs_user", "agent_monthly_cap_exceeded"))

    def test_spawn_failure_counts_zero(self):
        self.start()
        self.new_run("r1")
        self.ok(self.c.assign_unit("r1", "u1"))
        res = self.c.start_unit("r1", "u1", [os.path.join(self.tmp, "no-such-runner")])
        self.assertFalse(res["ok"])
        self.assertEqual(self.m.load("r1")["units"]["u1"]["last_reason"], "spawn_failed")
        entry = self.entry("r1")
        self.assertEqual((entry["reason"], entry["ran"]), ("spawn_failed", False))
        self.assertEqual(self.counted("r1"), 0.0)

    def test_cancel_before_start_counts_zero(self):
        self.start()
        self.new_run("r1")
        self.ok(self.c.assign_unit("r1", "u1"))
        self.ok(self.c.cancel_unit("r1", "u1"))
        entry = self.entry("r1")
        self.assertEqual((entry["reason"], entry["ran"]), ("cancelled_before_start", False))
        self.assertEqual(self.counted("r1"), 0.0)

    def test_cancel_of_a_running_unit_without_its_runner_counts_the_estimate(self):
        self.start()  # e.g. after a conductor restart: the unit is running, no handle is held
        self.new_run("r1")
        self.ok(self.c.assign_unit("r1", "u1"))
        self.ok(self.m.transition("r1", "c1", "u1", "running", reason="test"))
        self.ok(self.c.cancel_unit("r1", "u1"))
        entry = self.entry("r1")
        self.assertEqual((entry["reason"], entry["ran"]), ("cancelled_without_runner", True))
        self.assertEqual(self.counted("r1"), 0.4)

    def test_cancel_of_an_interrupted_unit_closes_its_entry(self):
        self.start()
        self.new_run("r1")
        self.ok(self.c.assign_unit("r1", "u1"))
        self.ok(self.m.transition("r1", "c1", "u1", "running", reason="test"))
        self.ok(self.m.transition("r1", "c1", "u1", "interrupted", reason="test"))
        self.ok(self.c.cancel_unit("r1", "u1"))
        self.assertEqual(self.entry("r1")["reason"], "cancelled_without_runner")
        self.assertEqual(self.counted("r1"), 0.4)

    def test_cancel_leaves_an_already_closed_entry_alone(self):
        self.start()
        self.new_run("r1")
        self.ok(self.c.assign_unit("r1", "u1"))
        self.ok(self.m.end_attempt_spend("r1", "c1", "u1", 1, 0.2, "runner_finished"))
        self.ok(self.m.transition("r1", "c1", "u1", "needs_user", reason="test"))
        before = self.entry("r1")
        self.ok(self.c.cancel_unit("r1", "u1"))
        self.assertEqual(self.entry("r1"), before)
        self.assertEqual(self.counted("r1"), 0.2)


if __name__ == "__main__":
    unittest.main()
