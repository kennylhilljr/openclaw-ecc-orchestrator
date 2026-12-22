"""Issue #93: a unit stayed queued_for_merge after the merge queue recorded it
merged (rm-m1f M1-14). The queue saves its history record before the run is
updated; when that update fails, the history is the evidence that
`reconcile_merges` recovers the unit from."""

import copy
import json
import os
import shutil
import unittest
from unittest import mock

try:
    from ._integration import IntegrationBase, exists_cmd, git
    from ._units import work_unit
except ImportError:  # discovered as a top level module
    from _integration import IntegrationBase, exists_cmd, git
    from _units import work_unit

from openclaw_ecc_orchestrator.runs.envelope import check, envelope
from openclaw_ecc_orchestrator.runs.manager import RECONCILED_REASON, RunManager, merge_evidence

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


class Crash(RuntimeError):
    pass


class ReconcileBase(IntegrationBase):
    def setUp(self):
        super().setUp()
        self.c, self.m, _ = self.conductor("c1")
        units = [work_unit("u1", files=["docs/one.md"], commands=[exists_cmd("docs/one.md")]),
                 work_unit("u2", deps=["u1"], files=["docs/two.md"], commands=[exists_cmd("docs/two.md")])]
        self.ok(self.c.create_run({"units": units}, run_id="r1"))
        self.ok(self.drive_to_review(self.c, "r1", "u1", self.argv("write", "docs/one.md=one")))
        req = self.ok(self.review(self.c, "r1", "u1"))["data"]["approval_request"]
        self.approval = self.decide(self.c, req)
        self.ok(self.c.enqueue_merge("r1", "u1", self.approval))
        self.assertEqual(self.unit()["state"], "queued_for_merge")

    def unit(self, uid="u1", manager=None):
        return (manager or self.m).load("r1")["units"][uid]

    def queue_path(self):
        return self.c.queue.state_path

    def history(self):
        return self.c.queue.state()["history"]

    def write_history(self, records):
        with open(self.queue_path()) as fh:
            st = json.load(fh)
        st["history"] = records
        with open(self.queue_path(), "w") as fh:
            json.dump(st, fh)

    def interrupt(self):
        """Process the queue, crashing after the queue saved its history and
        before the run update; then come back as a fresh conductor."""
        with mock.patch.object(RunManager, "complete_merge", side_effect=Crash("killed")):
            with self.assertRaises(Crash):
                self.c.process_merge_queue()
        self.assertEqual(self.unit()["state"], "queued_for_merge")
        self.assertEqual([h["status"] for h in self.history()], ["merged"])
        self.assertEqual(self.c.queue.state()["items"], [])
        self.c, self.m, _ = self.conductor("c1")


class InterruptedTransitionTests(ReconcileBase):
    def test_interrupted_transition_is_recovered_after_restart(self):
        self.interrupt()
        main = git(self.repo, "rev-parse", "main")
        record = self.history()[0]
        # Without reconciliation nothing recovers the unit: the queue is empty.
        self.assertEqual(self.c.process_merge_queue()["data"]["status"], "empty")
        self.assertEqual(self.unit()["state"], "queued_for_merge")

        res = self.ok(self.c.reconcile_merges("r1"))
        self.assertTrue(res["changed"])
        self.assertEqual(res["data"]["reconciled"], ["u1"])
        u1 = self.unit()
        self.assertEqual((u1["state"], u1["last_reason"]), ("merged", RECONCILED_REASON))
        self.assertEqual(u1["history"][-1]["reason"], RECONCILED_REASON)
        merge = u1["annotations"]["merge"]
        self.assertEqual((merge["status"], merge["merged_commit"], merge["reconciled_from_queue"]),
                         ("merged", record["merged_commit"], True))
        # The dependent became ready; no git merge ran again and no approval was used again.
        self.assertEqual(self.unit("u2")["state"], "ready")
        self.assertEqual(git(self.repo, "rev-parse", "main"), main)
        self.assertEqual(self.history(), [record])
        self.assertEqual(self.c.broker.get(self.approval["request_id"])["status"], "consumed")

    def test_reconcile_is_idempotent_and_survives_snapshot_replay(self):
        self.interrupt()
        store = self.m.store
        before = os.path.join(self.tmp, "run-before.json")
        shutil.copyfile(store.snapshot_path("r1"), before)
        self.ok(self.c.reconcile_merges("r1"))
        seq = store.last_seq("r1")
        again = self.ok(self.c.reconcile_merges("r1"))
        self.assertFalse(again["changed"])
        self.assertEqual(again["data"]["reconciled"], [])
        self.assertEqual(store.last_seq("r1"), seq)
        # A crash between the event append and the snapshot write: replay restores it.
        shutil.copyfile(before, store.snapshot_path("r1"))
        _, fresh, _ = self.conductor("c1")
        self.assertEqual(self.unit(manager=fresh)["state"], "merged")
        self.assertEqual(self.unit("u2", manager=fresh)["state"], "ready")
        self.assertFalse(self.ok(self.c.reconcile_merges("r1"))["changed"])

    def test_run_update_failure_is_reported_and_keeps_the_merge_result(self):
        failed = envelope("unit.complete_merge", ok=False, checks=[check("lease_held", False, "lease expired")])
        with mock.patch.object(RunManager, "complete_merge", return_value=failed):
            res = self.c.process_merge_queue()
        self.assertFalse(res["ok"])
        self.assertEqual(res["data"]["status"], "merged")
        self.assertEqual(res["rollback_checkpoint"]["previous_commit"], res["data"]["previous_commit"])
        self.assertIn("run_state_updated", self.failed_checks(res))
        self.assertEqual([a["kind"] for a in res["required_user_actions"]], ["reconcile_run"])
        self.assertEqual(self.unit()["state"], "queued_for_merge")
        self.ok(self.c.reconcile_merges("r1"))
        self.assertEqual(self.unit()["state"], "merged")

    def test_live_merge_records_annotation_and_transition_together(self):
        seq = self.m.store.last_seq("r1")
        res = self.ok(self.c.process_merge_queue())
        u1 = self.unit()
        self.assertEqual((u1["state"], u1["last_reason"]), ("merged", "merge:merged"))
        self.assertEqual(u1["annotations"]["merge"]["merged_commit"], res["data"]["merged_commit"])
        events = self.m.store.read_events("r1", after_seq=seq)
        changed = [e for e in events if e["data"].get("unit_id") == "u1"]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["data"]["unit"]["annotations"]["merge"]["status"], "merged")
        self.assertFalse(self.ok(self.c.reconcile_merges("r1"))["changed"])

    def test_unit_cancelled_while_queued_keeps_the_merge_result(self):
        self.ok(self.m.transition("r1", "c1", "u1", "cancelled", reason="owner"))
        res = self.c.process_merge_queue()
        self.assertFalse(res["ok"])
        self.assertEqual(res["data"]["status"], "merged")
        self.assertIn("run_state_updated", self.failed_checks(res))
        self.assertEqual(res["required_user_actions"], [])
        u1 = self.unit()
        self.assertEqual(u1["state"], "cancelled")
        self.assertEqual(u1["annotations"]["merge"]["merged_commit"], res["data"]["merged_commit"])

    def test_merge_commit_result_is_reconciled(self):
        # main moves after the unit branched, so the queue makes a merge commit.
        with open(os.path.join(self.repo, "OTHER.md"), "w") as fh:
            fh.write("other\n")
        git(self.repo, "add", "OTHER.md")
        git(self.repo, "commit", "-q", "-m", "owner commit")
        self.interrupt()
        record = self.history()[0]
        self.assertNotEqual(record["merged_commit"], record["verified_head"])
        self.ok(self.c.reconcile_merges("r1"))
        self.assertEqual(self.unit()["state"], "merged")

    def test_dry_run_changes_nothing(self):
        self.interrupt()
        seq = self.m.store.last_seq("r1")
        res = self.ok(self.c.reconcile_merges("r1", dry_run=True))
        self.assertEqual((res["changed"], res["data"]["reconciled"]), (False, ["u1"]))
        self.assertEqual(self.unit()["state"], "queued_for_merge")
        self.assertEqual(self.m.store.last_seq("r1"), seq)

    def test_another_conductors_lease_is_refused(self):
        self.interrupt()
        self.clock.t += 3600
        other, _, _ = self.conductor("c2")
        self.ok(other.manager.acquire_lease("r1", "c2"))
        res = self.c.reconcile_merges("r1")
        self.assertFalse(res["ok"])
        self.assertIn("lease_held", self.failed_checks(res))
        self.assertEqual(self.unit()["state"], "queued_for_merge")

    def test_mismatched_evidence_leaves_the_unit_queued(self):
        self.interrupt()
        record = self.history()[0]
        self.write_history([dict(record, verified_head=SHA_C)])
        res = self.ok(self.c.reconcile_merges("r1"))
        self.assertEqual(res["data"]["reconciled"], [])
        self.assertEqual([r["unit_id"] for r in res["data"]["rejected"]], ["u1"])
        self.assertTrue(res["warnings"])
        self.assertEqual(self.unit()["state"], "queued_for_merge")

    def test_queue_for_another_repository_is_refused(self):
        self.interrupt()
        with open(self.queue_path()) as fh:
            st = json.load(fh)
        st["repo"] = os.path.join(self.tmp, "elsewhere")
        with open(self.queue_path(), "w") as fh:
            json.dump(st, fh)
        res = self.c.reconcile_merges("r1")
        self.assertFalse(res["ok"])
        self.assertIn("queue_matches", self.failed_checks(res))
        self.assertEqual(self.unit()["state"], "queued_for_merge")


def fake_run(state="queued_for_merge"):
    unit = {"state": state, "workspace": {"branch": "ecc/r1/u1"},
            "annotations": {"verification": {"head": SHA_A}}}
    return {"run_id": "r1", "plan_sha256": "p" * 64, "units": {"u1": unit}}


def good_record(**kw):
    record = {"run_id": "r1", "unit_id": "u1", "status": "merged", "plan_sha256": "p" * 64,
              "branch": "ecc/r1/u1", "verified_head": SHA_A, "branch_tip": SHA_A, "merged_commit": SHA_A,
              "processed_at": "2026-10-28T00:00:00Z"}
    record.update(kw)
    return record


class MergeEvidenceTests(unittest.TestCase):
    def match(self, records, run=None, still=()):
        return merge_evidence(run or fake_run(), records, still)

    def test_legacy_fast_forward_record_matches(self):
        matches, rejected = self.match([good_record()])
        self.assertEqual((sorted(matches), rejected), (["u1"], []))

    def test_merge_commit_may_differ_from_verified_head(self):
        matches, _ = self.match([good_record(merged_commit=SHA_B)])
        self.assertEqual(matches["u1"]["merged_commit"], SHA_B)

    def test_unrelated_records_are_ignored(self):
        for record in (good_record(run_id="r2"), good_record(unit_id="u9"), good_record(status="conflict"),
                       good_record(status="stale")):
            with self.subTest(record=record):
                self.assertEqual(self.match([record]), ({}, []))

    def test_mismatched_or_incomplete_evidence_is_rejected(self):
        bad = {"plan": good_record(plan_sha256="q" * 64), "branch": good_record(branch="other"),
               "head": good_record(verified_head=SHA_B), "no_head": good_record(verified_head=None),
               "no_commit": good_record(merged_commit=None), "short_commit": good_record(merged_commit="abc")}
        for name, record in bad.items():
            with self.subTest(name):
                matches, rejected = self.match([record])
                self.assertEqual(matches, {})
                self.assertEqual([r["unit_id"] for r in rejected], ["u1"])

    def test_unit_without_verified_head_or_branch_is_rejected(self):
        run = fake_run()
        run["units"]["u1"]["annotations"] = {}
        self.assertEqual(self.match([good_record()], run=run)[0], {})
        run = fake_run()
        run["units"]["u1"]["workspace"] = None
        self.assertEqual(self.match([good_record()], run=run)[0], {})

    def test_only_queued_units_are_reconciled(self):
        for state in ("reviewing", "merged", "blocked", "pending"):
            with self.subTest(state):
                self.assertEqual(self.match([good_record()], run=fake_run(state)), ({}, []))

    def test_identical_duplicates_match_once(self):
        matches, rejected = self.match([good_record(), copy.deepcopy(good_record())])
        self.assertEqual((sorted(matches), rejected), (["u1"], []))

    def test_conflicting_records_are_rejected(self):
        matches, rejected = self.match([good_record(), good_record(merged_commit=SHA_B)])
        self.assertEqual(matches, {})
        self.assertIn("conflicting", rejected[0]["reasons"][0])

    def test_one_good_record_among_stale_ones_matches(self):
        matches, _ = self.match([good_record(verified_head=SHA_B), good_record()])
        self.assertEqual(sorted(matches), ["u1"])

    def test_unit_still_in_the_queue_is_rejected(self):
        matches, rejected = self.match([good_record()], still=["u1"])
        self.assertEqual(matches, {})
        self.assertEqual(rejected[0]["unit_id"], "u1")


if __name__ == "__main__":
    unittest.main()
