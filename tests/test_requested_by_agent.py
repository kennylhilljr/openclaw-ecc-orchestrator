"""`drive --agent` attributes a run to an OpenClaw agent (issue #92)."""

import json
import os
import unittest
from unittest import mock

from openclaw_ecc_orchestrator.cli.config import UsageError
from openclaw_ecc_orchestrator.cli.main import build_parser
from openclaw_ecc_orchestrator.runs.envelope import check, envelope
from openclaw_ecc_orchestrator.runs.manager import RunManager
from openclaw_ecc_orchestrator.team.drive import Drive

try:
    from . import test_cli_support as CS
    from ._integration import IntegrationBase
    from ._units import work_unit
except ImportError:  # discovered as a top level module
    import test_cli_support as CS
    from _integration import IntegrationBase
    from _units import work_unit


class ManagerTests(IntegrationBase):
    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(RunManager, "set_requested_by_agent"))
        self.c, self.m, _ = self.conductor("c1")
        self.ok(self.c.create_run({"units": [work_unit("u1")]}, run_id="r1"))

    def agent(self):
        return self.m.load("r1")["metadata"].get("requested_by_agent")

    def test_set_once(self):
        before = self.m.load("r1")["metadata"]
        self.assertTrue(self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))["changed"])
        self.assertEqual(self.m.load("r1")["metadata"], dict(before, requested_by_agent="worker"))
        self.assertFalse(self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))["changed"])
        res = self.m.set_requested_by_agent("r1", "c1", "architect")
        self.assertIn("requested_by_agent_unchanged", self.failed_checks(res))
        self.assertEqual(self.agent(), "worker")

    def test_refusals_change_nothing(self):
        for conductor, agent in (("c1", "Main"), ("c1", ""), ("c2", "worker")):
            with self.subTest((conductor, agent)):
                self.assertFalse(self.m.set_requested_by_agent("r1", conductor, agent)["ok"])
                self.assertIsNone(self.agent())
        self.assertFalse(self.ok(self.m.set_requested_by_agent("r1", "c1", "worker", dry_run=True))["changed"])
        self.assertIsNone(self.agent())

    def test_survives_event_replay(self):
        self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))
        os.remove(self.m.store.snapshot_path("r1"))
        self.assertEqual(self.agent(), "worker")

    def test_survives_a_replaced_plan(self):
        self.ok(self.m.set_requested_by_agent("r1", "c1", "worker"))
        self.ok(self.c.create_run({"units": [work_unit("u2")]}, run_id="r1", replace=True))
        self.assertEqual(self.agent(), "worker")


class ParserTests(unittest.TestCase):
    def test_agent_option(self):
        try:
            ns = build_parser().parse_args(["drive", "--run-id", "r1", "--agent", "worker"])
        except UsageError as exc:
            self.fail(str(exc))
        self.assertEqual(ns.agent, "worker")
        with self.assertRaisesRegex(UsageError, "invalid agent id"):
            build_parser().parse_args(["drive", "--run-id", "r1", "--agent", "Bad!"])


class DriveCliTests(CS.CliTestBase):
    """The real CLI path with only Drive.go stubbed."""

    def setUp(self):
        super().setUp()
        folder = os.path.join(self.repo, ".orchestration")
        os.makedirs(folder)
        with open(os.path.join(folder, "team.json"), "w") as fh:
            json.dump({"merge_approval": "agents", "roles": {"pr_reviewer": {"class": "standard"}}}, fh)
        CS.git(self.repo, "add", ".orchestration/team.json")
        CS.git(self.repo, "commit", "-q", "-m", "team")
        self.create_run()
        self.seen = []
        patcher = mock.patch.object(Drive, "go", autospec=True, side_effect=self.go)
        patcher.start()
        self.addCleanup(patcher.stop)

    def go(self, _drive):
        self.seen.append(self.agent())
        return envelope("drive", ok=True, changed=False, checks=[check("milestone_complete", True, "stub")])

    def agent(self):
        with open(os.path.join(self.state, "runs", self.RUN_ID, "run.json")) as fh:
            return json.load(fh)["metadata"].get("requested_by_agent")

    def event_types(self):
        with open(os.path.join(self.state, "runs", self.RUN_ID, "events.jsonl")) as fh:
            return [json.loads(line)["type"] for line in fh if line.strip()]

    def args(self, *extra):
        return ("drive", "--run-id", self.RUN_ID, "--max-hours", "1", *extra)

    def failed(self, doc):
        return [c["name"] for c in doc["checks"] if not c["ok"]]

    def test_saved_before_the_drive_starts(self):
        self.ok(self.reviewed(*self.args("--agent", "worker")))
        self.assertEqual(self.seen, ["worker"])
        self.assertIn("run.metadata_updated", self.event_types())
        # A later drive needs no option and stays attributed.
        self.ok(self.reviewed(*self.args()))
        self.assertEqual(self.seen, ["worker", "worker"])

    def test_another_agent_is_refused(self):
        self.ok(self.reviewed(*self.args("--agent", "worker")))
        code, doc = self.cli(*self.args("--agent", "architect"), "--dry-run")
        self.assertNotEqual(code, 0)
        self.assertIn("requested_by_agent_unchanged", self.failed(doc))
        code, _ = self.review_plan(*self.args("--agent", "architect"))
        self.assertNotEqual(code, 0)
        self.assertEqual((self.seen, self.agent()), (["worker"], "worker"))

    def test_dry_run_saves_nothing(self):
        doc = self.ok(self.cli(*self.args("--agent", "worker"), "--dry-run"))
        self.assertEqual(doc["data"]["plan"]["requested_by_agent"], "worker")
        self.assertIsNone(self.agent())
        self.assertNotIn("run.metadata_updated", self.event_types())
        self.assertEqual(self.seen, [])

    def test_failed_write_stops_the_drive(self):
        self.assertTrue(hasattr(RunManager, "set_requested_by_agent"))
        refused = envelope("run.set_requested_by_agent", ok=False, checks=[check("lease_held", False, "simulated")])
        with mock.patch.object(RunManager, "set_requested_by_agent", return_value=refused):
            code, doc = self.reviewed(*self.args("--agent", "worker"))
        self.assertNotEqual(code, 0)
        self.assertIn("lease_held", self.failed(doc))
        self.assertEqual((self.seen, self.agent()), ([], None))

    def test_without_the_option_nothing_is_recorded(self):
        self.ok(self.reviewed(*self.args()))
        self.assertEqual(self.seen, [None])
        self.assertNotIn("run.metadata_updated", self.event_types())


if __name__ == "__main__":
    unittest.main()
