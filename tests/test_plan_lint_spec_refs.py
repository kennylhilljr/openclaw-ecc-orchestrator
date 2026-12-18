"""Work units may cite requirement ids in spec_refs; the plan lint checks them against a spec."""

import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SRC = REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from openclaw_ecc_orchestrator import schemas  # noqa: E402
from openclaw_ecc_orchestrator.runs.plan_lint import lint_plan  # noqa: E402

FIXTURE = REPO_ROOT / "fixtures" / "plans" / "multi-unit.json"
SCRIPT = REPO_ROOT / "scripts" / "plan_lint.py"


def plan_with_refs(refs):
    plan = copy.deepcopy(json.loads(FIXTURE.read_text()))
    plan["units"][0]["spec_refs"] = refs
    return plan


def codes(result):
    return [finding["code"] for finding in result["findings"]]


class SpecRefsSchemaTest(unittest.TestCase):
    def unit(self, refs):
        unit = copy.deepcopy(json.loads(FIXTURE.read_text())["units"][0])
        unit["spec_refs"] = refs
        return unit

    def test_valid_refs_are_accepted(self):
        report = schemas.validate_work_unit(self.unit(["REQ-PLAN-001", "REQ-ORC-012"]))
        self.assertTrue(report.ok, report.errors)

    def test_a_unit_without_spec_refs_is_still_valid(self):
        unit = self.unit([])
        del unit["spec_refs"]
        self.assertTrue(schemas.validate_work_unit(unit).ok)

    def test_malformed_refs_are_rejected(self):
        for refs in (
            ["req-plan-001"],
            ["REQ-PLAN-1"],
            ["REQ-001"],
            [""],
            "REQ-PLAN-001",
            [1],
        ):
            with self.subTest(refs=refs):
                self.assertFalse(schemas.validate_work_unit(self.unit(refs)).ok)

    def test_json_schema_describes_the_field(self):
        props = schemas.json_schemas()["work_unit.schema.json"]["properties"]
        self.assertEqual(
            props["spec_refs"]["items"]["pattern"], schemas.SPEC_REF_PATTERN
        )


class SpecRefsLintTest(unittest.TestCase):
    def test_unknown_ref_is_reported_for_its_unit(self):
        plan = plan_with_refs(["REQ-PLAN-001", "REQ-PLAN-999"])
        result = lint_plan(plan, target_paths=[], spec_ids={"REQ-PLAN-001"})
        hits = [f for f in result["findings"] if f["code"] == "spec.ref_unresolved"]
        self.assertEqual(len(hits), 1)
        self.assertIn("REQ-PLAN-999", hits[0]["message"])
        self.assertEqual(hits[0]["unit_ids"], [plan["units"][0]["id"]])

    def test_known_refs_pass(self):
        plan = plan_with_refs(["REQ-PLAN-001"])
        result = lint_plan(plan, target_paths=[], spec_ids={"REQ-PLAN-001"})
        self.assertNotIn("spec.ref_unresolved", codes(result))

    def test_refs_are_not_checked_without_a_spec(self):
        plan = plan_with_refs(["REQ-NOPE-999"])
        self.assertNotIn("spec.ref_unresolved", codes(lint_plan(plan, target_paths=[])))

    def test_result_is_unchanged_when_no_unit_has_refs(self):
        plan = json.loads(FIXTURE.read_text())
        plain = lint_plan(plan, target_paths=[])
        with_spec = lint_plan(plan, target_paths=[], spec_ids=set())
        self.assertEqual(plain, with_spec)

    def test_exemption_suppresses_the_finding(self):
        plan = plan_with_refs(["REQ-PLAN-999"])
        plan["units"][0]["lint_exemptions"] = [
            {"code": "spec.ref_unresolved", "reason": "spec lands in the next change"}
        ]
        result = lint_plan(plan, target_paths=[], spec_ids=set())
        self.assertNotIn("spec.ref_unresolved", codes(result))


class SpecFlagScriptTest(unittest.TestCase):
    def run_script(self, refs, spec_text):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="plan-lint-spec-"))
        plan_path, spec_path = tmp / "plan.json", tmp / "SPEC.md"
        plan_path.write_text(json.dumps(plan_with_refs(refs)))
        spec_path.write_text(spec_text)
        env = dict(os.environ, HOME=str(tmp))
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(plan_path),
                "--repo",
                str(REPO_ROOT),
                "--spec",
                str(spec_path),
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_script_flags_an_undefined_ref(self):
        result = self.run_script(
            ["REQ-PLAN-009"], "### REQ-PLAN-001 Title\nStatus: planned\n"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("spec.ref_unresolved", result.stdout)

    def test_script_accepts_a_defined_ref(self):
        result = self.run_script(
            ["REQ-PLAN-001"], "### REQ-PLAN-001 Title\nStatus: planned\n"
        )
        self.assertNotIn("spec.ref_unresolved", result.stdout)

    def test_missing_spec_file_is_an_input_error(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="plan-lint-spec-"))
        plan_path = tmp / "plan.json"
        plan_path.write_text(json.dumps(plan_with_refs([])))
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(plan_path),
                "--repo",
                str(REPO_ROOT),
                "--spec",
                str(tmp / "absent.md"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
