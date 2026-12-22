"""RunManager keeps one dated spend entry per author attempt (issue #98)."""

import unittest

try:
    from ._integration import IntegrationBase
    from ._units import work_unit
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase
    from _units import work_unit


class AttemptSpendTests(IntegrationBase):
    def setUp(self):
        super().setUp()
        self.c, self.m, _ = self.conductor("c1")
        self.ok(self.c.create_run({"units": [work_unit("u1")]}, run_id="r1"))
        self.ok(self.c.assign_unit("r1", "u1"))

    def spend(self):
        return self.m.load("r1")["units"]["u1"]["spend"]

    def test_assignment_opens_a_dated_entry(self):
        unit = self.m.load("r1")["units"]["u1"]
        [entry] = unit["spend"]
        self.assertEqual(entry["attempt"], 1)
        self.assertEqual(entry["tier"], unit["routing"]["tier"])
        self.assertEqual(entry["runner"], unit["routing"]["runner"])
        self.assertRegex(entry["at"], r"^\d{4}-\d{2}-\d{2}T")
        self.assertEqual((entry["ended_at"], entry["cost_usd"], entry["reason"], entry["ran"]),
                         (None, None, None, None))

    def test_end_closes_the_entry_once(self):
        res = self.ok(self.m.end_attempt_spend("r1", "c1", "u1", 1, 0.42, "runner_finished"))
        self.assertTrue(res["data"]["ended"])
        [entry] = self.spend()
        self.assertEqual((entry["cost_usd"], entry["reason"], entry["ran"]), (0.42, "runner_finished", True))
        self.assertIsNotNone(entry["ended_at"])
        res = self.ok(self.m.end_attempt_spend("r1", "c1", "u1", 1, 9.0, "cancelled", ran=False))
        self.assertFalse(res["data"]["ended"])
        self.assertFalse(res["changed"])
        self.assertEqual(self.spend(), [entry])

    def test_unknown_attempt_changes_nothing(self):
        before = self.spend()
        res = self.ok(self.m.end_attempt_spend("r1", "c1", "u1", 7, 1.0, "runner_finished"))
        self.assertFalse(res["data"]["ended"])
        self.assertEqual(self.spend(), before)

    def test_negative_cost_is_refused(self):
        res = self.m.end_attempt_spend("r1", "c1", "u1", 1, -0.1, "runner_finished")
        self.assertFalse(res["ok"])
        self.assertIsNone(self.spend()[0]["ended_at"])

    def test_unit_without_entries_is_left_alone(self):
        self.ok(self.c.create_run({"units": [work_unit("u1")]}, run_id="r-old"))
        res = self.ok(self.m.end_attempt_spend("r-old", "c1", "u1", 1, 1.0, "runner_finished"))
        self.assertFalse(res["data"]["ended"])
        self.assertNotIn("spend", self.m.load("r-old")["units"]["u1"])

    def reassign(self):
        self.ok(self.m.transition("r1", "c1", "u1", "needs_user", reason="test"))
        self.ok(self.m.reassign_unit("r1", "c1", "u1", "claude", "retry"))
        return self.spend()

    def test_next_attempt_closes_an_entry_whose_runner_never_started(self):
        first, second = self.reassign()
        self.assertEqual((first["reason"], first["ran"], first["cost_usd"]), ("superseded", False, 0.0))
        self.assertEqual((second["attempt"], second["ended_at"]), (2, None))

    def test_next_attempt_closes_an_entry_whose_runner_started(self):
        self.ok(self.m.record_process("r1", "c1", "u1", {"pid": 4242, "start_token": "t", "conductor_id": "c1"}))
        self.assertIsNotNone(self.spend()[0]["started_at"])
        first, _ = self.reassign()
        self.assertEqual((first["reason"], first["ran"]), ("superseded", True))


if __name__ == "__main__":
    unittest.main()
