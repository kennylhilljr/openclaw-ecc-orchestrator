"""scripts/spec_lint.py: requirement ids, EARS statements and Verify anchors."""

import contextlib
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "spec_lint", REPO_ROOT / "scripts" / "spec_lint.py"
)
spec_lint = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(spec_lint)

GOOD = """# Spec

### REQ-PLAN-001 Vacuous acceptance is rejected
Status: implemented
Repo: openclaw-ecc-orchestrator
Verify: tests/test_x.py::XTest.test_one
When a unit lists a command that cannot fail, the lint shall report it.

### REQ-PLAN-002 Later work
Status: planned
Repo: issue-worker-bots
Unit: IWB-01
The bot shall record how long a pull request waited.

### REQ-OPS-001 Operator step
Status: manual
Repo: ecc-customization
Evidence: docs/sdd/RECOMMENDATIONS.md
Where a plist is installed, the installer shall render it from a template.
"""


class SpecLintTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="spec-lint-"))
        (self.tmp / "tests").mkdir()
        (self.tmp / "tests" / "test_x.py").write_text(
            "class XTest:\n    def test_one(self):\n        pass\n\ndef test_free():\n    pass\n"
        )

    def codes(self, text):
        return [f["code"] for f in spec_lint.lint(text, self.tmp)[1]]

    def test_good_spec_is_clean(self):
        reqs, findings = spec_lint.lint(GOOD, self.tmp)
        self.assertEqual(findings, [])
        self.assertEqual(
            [r["id"] for r in reqs], ["REQ-PLAN-001", "REQ-PLAN-002", "REQ-OPS-001"]
        )

    def test_duplicate_id(self):
        self.assertIn(
            "spec.duplicate_id", self.codes(GOOD + "\n" + GOOD.split("\n\n", 1)[1])
        )

    def test_unresolved_anchor_cases(self):
        for anchor in (
            "tests/missing.py::XTest",
            "tests/test_x.py::Nope",
            "tests/test_x.py::XTest.test_missing",
            "not-an-anchor",
        ):
            with self.subTest(anchor=anchor):
                text = GOOD.replace("tests/test_x.py::XTest.test_one", anchor)
                self.assertIn("spec.verify_unresolved", self.codes(text))

    def test_function_anchor_resolves(self):
        text = GOOD.replace(
            "tests/test_x.py::XTest.test_one", "tests/test_x.py::test_free"
        )
        self.assertEqual(self.codes(text), [])

    def test_missing_fields(self):
        self.assertIn(
            "spec.verify_missing",
            self.codes(GOOD.replace("Verify: tests/test_x.py::XTest.test_one\n", "")),
        )
        self.assertIn(
            "spec.unit_missing", self.codes(GOOD.replace("Unit: IWB-01\n", ""))
        )
        self.assertIn(
            "spec.evidence_missing",
            self.codes(GOOD.replace("Evidence: docs/sdd/RECOMMENDATIONS.md\n", "")),
        )
        self.assertIn(
            "spec.repo", self.codes(GOOD.replace("Repo: ecc-customization\n", ""))
        )

    def test_statement_must_be_ears_with_shall(self):
        self.assertIn(
            "spec.statement", self.codes(GOOD.replace("shall record", "records"))
        )

    def test_bad_status_and_bad_id(self):
        self.assertIn(
            "spec.status", self.codes(GOOD.replace("Status: manual", "Status: done"))
        )
        self.assertIn("spec.bad_id", self.codes(GOOD + "\n### REQ-lower-1 x\n"))

    def test_dangling_reference(self):
        self.assertIn(
            "spec.dangling_ref", self.codes(GOOD + "\nSee REQ-NOPE-009 for more.\n")
        )

    def test_planned_unit_must_exist_when_plans_folder_is_present(self):
        plans = self.tmp / "docs" / "sdd" / "plans"
        plans.mkdir(parents=True)
        (plans / "p.json").write_text('{"units": [{"id": "IWB-01"}]}')
        self.assertEqual(self.codes(GOOD), [])
        self.assertIn("spec.unit_unknown", self.codes(GOOD.replace("IWB-01", "IWB-99")))

    def test_matrix_lists_every_requirement(self):
        table = spec_lint.matrix(spec_lint.lint(GOOD, self.tmp)[0])
        for rid in ("REQ-PLAN-001", "REQ-PLAN-002", "REQ-OPS-001"):
            self.assertIn(rid, table)

    def test_repository_spec_is_clean(self):
        spec = REPO_ROOT / "docs" / "sdd" / "SPEC.md"
        self.assertTrue(spec.is_file(), "docs/sdd/SPEC.md is missing")
        _, findings = spec_lint.lint(spec.read_text(encoding="utf-8"), REPO_ROOT)
        self.assertEqual(findings, [])

    def test_repository_plans_cite_only_defined_requirements(self):
        spec_text = (REPO_ROOT / "docs" / "sdd" / "SPEC.md").read_text(encoding="utf-8")
        reqs, _ = spec_lint.parse(spec_text)
        defined = {r["id"] for r in reqs}
        planned = {r["id"]: r["fields"]["Unit"] for r in reqs
                   if r["fields"].get("Status") == ["planned"]}
        cited = {}
        for plan in sorted((REPO_ROOT / "docs" / "sdd" / "plans").glob("*.json")):
            for unit in json.loads(plan.read_text(encoding="utf-8"))["units"]:
                for ref in unit.get("spec_refs", []):
                    self.assertIn(ref, defined, "%s cites %s" % (unit["id"], ref))
                    cited.setdefault(ref, set()).add(unit["id"])
        for rid, units in planned.items():
            for unit in units:
                self.assertIn(unit, cited.get(rid, set()), "%s does not cite %s" % (unit, rid))

    def test_cli_exit_codes(self):
        bad = self.tmp / "bad.md"
        bad.write_text("### REQ-A-001 x\nStatus: nope\n")
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(spec_lint.main([str(bad), "--root", str(self.tmp)]), 1)
            self.assertEqual(spec_lint.main([str(self.tmp / "absent.md")]), 2)


if __name__ == "__main__":
    unittest.main()
