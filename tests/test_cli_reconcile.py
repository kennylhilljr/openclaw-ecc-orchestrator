"""`ecc reconcile` (issue #93): rm-m1f M1-14 stayed queued_for_merge while the
merge queue history recorded it merged. The test rebuilds that state in a
temporary directory and repairs it through the CLI."""

import json
import os
import unittest
from unittest import mock

try:
    from . import test_cli_support as S
    from ._units import work_unit
except ImportError:  # discovered as a top level module
    import test_cli_support as S
    from _units import work_unit

from openclaw_ecc_orchestrator.runs.envelope import check, envelope
from openclaw_ecc_orchestrator.runs.manager import RunManager
from openclaw_ecc_orchestrator.runs.store import RunStore


class ReconcileCliTest(S.CliTestBase):
    RUN_ID = "rm-m1f"

    def setUp(self):
        super().setUp()
        self.plan = {"units": [
            work_unit("M1-14", files=["m14.txt"], commands=[S.exists_cmd("m14.txt")]),
            work_unit("M1-15", deps=["M1-14"], files=["m15.txt"], commands=[S.exists_cmd("m15.txt")]),
        ]}
        self.plan_path = self.write_json("plan.json", self.plan)

    def manager(self):
        return RunManager(RunStore(os.path.join(self.state, "runs")))

    def queue_path(self):
        return os.path.join(self.state, "merge-queue.json")

    def queue(self):
        with open(self.queue_path()) as fh:
            return json.load(fh)

    def stuck(self):
        """Merge M1-14 through the CLI while the run update after the queue's
        merge fails, leaving the rm-m1f state the issue describes."""
        head, request_id = self.to_review("M1-14", ("m14.txt=m14",))
        self.ok(self.reviewed(*self.approve_args(request_id)))
        failed = envelope("unit.complete_merge", ok=False, checks=[check("lease_held", False, "lease expired")])
        with mock.patch.object(RunManager, "complete_merge", return_value=failed):
            code, doc = self.cli("merge", "--run-id", self.RUN_ID, "--unit", "M1-14")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.unit("M1-14")["state"], "queued_for_merge")
        record = self.queue()["history"][-1]
        self.assertEqual((record["unit_id"], record["status"], record["verified_head"], record["merged_commit"]),
                         ("M1-14", "merged", head, head))
        return record

    def reconcile(self):
        return self.reviewed("reconcile", "--run-id", self.RUN_ID)

    def test_reconcile_moves_m1_14_to_merged(self):
        record = self.stuck()
        doc = self.ok(self.reconcile())
        self.assertEqual(doc["operation"], "reconcile")
        self.assertEqual(doc["data"]["reconciled"], ["M1-14"])
        self.assertEqual(doc["data"]["plan"]["reconcile"],
                         [{"unit_id": "M1-14", "verified_head": record["verified_head"],
                           "merged_commit": record["merged_commit"]}])
        m14 = self.unit("M1-14")
        self.assertEqual((m14["state"], m14["reason"]), ("merged", "reconciled_from_queue"))
        self.assertEqual(self.unit("M1-15")["state"], "ready")
        self.assertEqual(S.git(self.repo, "rev-parse", "main"), record["merged_commit"])

    def test_repeated_reconcile_changes_nothing(self):
        self.stuck()
        self.ok(self.reconcile())
        before = self.manager().load(self.RUN_ID)["units"]
        doc = self.ok(self.reconcile())
        self.assertFalse(doc["changed"])
        self.assertEqual(doc["data"]["reconciled"], [])
        # Only the gate's lease renewal is written; no unit changes.
        self.assertEqual(self.manager().load(self.RUN_ID)["units"], before)

    def test_dry_run_changes_nothing(self):
        self.stuck()
        before = self.snapshot()
        doc = self.ok(self.cli("reconcile", "--run-id", self.RUN_ID, "--dry-run"))
        self.assertEqual([r["unit_id"] for r in doc["data"]["plan"]["reconcile"]], ["M1-14"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.unit("M1-14")["state"], "queued_for_merge")

    def test_mismatched_evidence_is_reported_and_changes_nothing(self):
        self.stuck()
        st = self.queue()
        st["history"][-1]["verified_head"] = "c" * 40
        with open(self.queue_path(), "w") as fh:
            json.dump(st, fh)
        doc = self.ok(self.reconcile())
        self.assertEqual(doc["data"]["reconciled"], [])
        self.assertEqual([r["unit_id"] for r in doc["data"]["rejected"]], ["M1-14"])
        self.assertEqual(self.unit("M1-14")["state"], "queued_for_merge")

    def test_another_conductors_lease_is_refused(self):
        self.stuck()
        review = self.ok(self.review_plan("reconcile", "--run-id", self.RUN_ID))["data"]["review_id"]
        self.assertTrue(self.manager().transfer_lease(self.RUN_ID, "ecc-cli", "other-conductor")["ok"])
        code, doc = self.cli("reconcile", "--run-id", self.RUN_ID, "--yes", "--review-id", review)
        self.assertNotEqual(code, 0)
        failed = {c["name"]: c["detail"] for c in doc["checks"] if not c["ok"]}
        self.assertIn("other-conductor", failed.get("lease.acquire", ""))
        self.assertEqual(self.unit("M1-14")["state"], "queued_for_merge")


if __name__ == "__main__":
    unittest.main()
