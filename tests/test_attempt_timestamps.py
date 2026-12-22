"""Every new escalation attempt records when it finished (issue #92)."""

import dataclasses
import unittest

from openclaw_ecc_orchestrator.routing.classify import classify
from openclaw_ecc_orchestrator.routing.escalation import AttemptOutcome, EscalationController, replay
from openclaw_ecc_orchestrator.runs.store import iso

try:
    from ._integration import IntegrationBase, exists_cmd
    from ._units import policy, work_unit
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase, exists_cmd
    from _units import policy, work_unit

AT = "2026-12-01T00:00:00+00:00"


def controller():
    unit = work_unit("u1", files=["docs/readme.md"])
    return EscalationController(unit, classify(unit, policy()), policy=policy())


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.assertIn("at", {f.name for f in dataclasses.fields(AttemptOutcome)})

    def test_at_is_recorded(self):
        c = controller()
        c.record(AttemptOutcome(passed=False, objective_failure=True, at=AT))
        self.assertEqual(c.to_record()["attempts"][0]["at"], AT)

    def test_no_at_leaves_no_key(self):
        c = controller()
        c.record(AttemptOutcome(passed=False, objective_failure=True))
        self.assertNotIn("at", c.to_record()["attempts"][0])

    def test_replay_keeps_at(self):
        c = replay(controller(), [{"passed": False, "objective_failure": True, "at": AT},
                                  {"passed": False, "objective_failure": True}])
        attempts = c.to_record()["attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0]["at"], AT)
        self.assertNotIn("at", attempts[1])


class ConductorTests(IntegrationBase):
    def test_finished_attempt_carries_the_clock(self):
        c, m, _ = self.conductor("c1")
        unit = work_unit("u1", files=["docs/readme.md"], commands=[exists_cmd("docs/readme.md")])
        self.ok(c.create_run({"units": [unit]}, run_id="r1"))
        self.ok(c.assign_unit("r1", "u1"))
        self.ok(c.start_unit("r1", "u1", self.argv("write", "docs/readme.md=hi")))
        self.ok(c.wait_unit("r1", "u1"))
        attempt = m.load("r1")["units"]["u1"]["annotations"]["escalation"]["attempts"][-1]
        self.assertEqual(attempt.get("at"), iso(self.clock.t))


if __name__ == "__main__":
    unittest.main()
