"""acceptance.vacuous: acceptance commands that cannot fail are a lint finding.

Also bridges the pytest-style functions in tests/test_plan_lint.py into
unittest: ``scripts/check.sh`` and CI run ``unittest discover``, which found
none of its 18 tests, so they never ran there (regression for that gap).
"""

import copy
import inspect
import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SRC = REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from openclaw_ecc_orchestrator.runs.plan_lint import _vacuous_reason, lint_plan  # noqa: E402

from tests import test_plan_lint as pytest_style  # noqa: E402

FIXTURE = REPO_ROOT / "fixtures" / "plans" / "multi-unit.json"


def plan_with(command):
    plan = copy.deepcopy(json.loads(FIXTURE.read_text()))
    plan["units"][0]["acceptance"]["commands"] = [command]
    return plan


class VacuousReasonTest(unittest.TestCase):
    def test_commands_that_cannot_fail(self):
        for command in ("true", ":", "echo ok", "exit 0", "echo a && echo b",
                        "printf done", "true && true", ""):
            with self.subTest(command=command):
                self.assertIsNotNone(_vacuous_reason(command))

    def test_masked_failures(self):
        for command in ("python3 -m unittest || true", "pytest -q ; true",
                        "make test || :", "npm test || exit 0"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))

    def test_real_commands_pass(self):
        for command in ("python3 -m unittest", "pytest -q tests/test_x.py",
                        "npm test", "python3 -c 'print(1)'",
                        "python3 -m unittest && echo done",
                        "grep -q needle file.txt || echo missing",
                        "test -f docs/x.md", "echo 'a && b' | grep -q b"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_unparseable_is_left_to_the_existing_finding(self):
        self.assertIsNone(_vacuous_reason("echo 'unterminated"))


class VacuousLintTest(unittest.TestCase):
    def test_vacuous_command_is_reported_for_its_unit(self):
        plan = plan_with("true")
        findings = lint_plan(plan, target_paths=[])["findings"]
        hits = [f for f in findings if f["code"] == "acceptance.vacuous"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["unit_ids"], [plan["units"][0]["id"]])

    def test_exemption_with_reason_suppresses_it(self):
        plan = plan_with("true")
        plan["units"][0]["lint_exemptions"] = [
            {"code": "acceptance.vacuous", "reason": "docs-only unit, reviewed by diff"}]
        result = lint_plan(plan, target_paths=[])
        self.assertNotIn("acceptance.vacuous", [f["code"] for f in result["findings"]])
        self.assertEqual(result["exemptions"][0]["code"], "acceptance.vacuous")

    def test_representative_plan_has_no_new_finding(self):
        plan = json.loads(FIXTURE.read_text())
        # Expected findings and digests were recorded from the linter before the
        # REQ-PLAN-002 change. Do not regenerate them just to make this pass.
        cases = (
            (
                ["schemas/work_unit.schema.json", "docs/runtime.md"],
                [],
                "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
            ),
            (
                [],
                [
                    {
                        "code": "acceptance.path_missing",
                        "message": "acceptance path 'docs/runtime.md' does not match the target-tree snapshot",
                        "unit_ids": ["consume-schema"],
                        "paths": ["docs/runtime.md"],
                    },
                    {
                        "code": "acceptance.path_missing",
                        "message": "acceptance path 'schemas/work_unit.schema.json' does not match the target-tree snapshot",
                        "unit_ids": ["generate-schema"],
                        "paths": ["schemas/work_unit.schema.json"],
                    },
                ],
                "5e2bff4a2fe88b0da388127a7daa23bc8c4edf8513c2a342d34d49f1958c0eb3",
            ),
        )
        for target_paths, findings, digest in cases:
            with self.subTest(target_paths=target_paths):
                result = lint_plan(plan, target_paths=target_paths)
                self.assertEqual(result["findings"], findings)
                self.assertEqual(result["finding_digest"], digest)


class PytestStyleBridgeTest(unittest.TestCase):
    """Runs every module-level test_* function of tests/test_plan_lint.py."""

    def test_all_functions_run_under_unittest(self):
        functions = [(name, fn) for name, fn in inspect.getmembers(pytest_style, inspect.isfunction)
                     if name.startswith("test_") and fn.__module__ == pytest_style.__name__]
        self.assertGreaterEqual(len(functions), 18)
        for name, fn in functions:
            with self.subTest(test=name):
                args = []
                for param in inspect.signature(fn).parameters:
                    self.assertEqual(param, "tmp_path", "unsupported pytest fixture %r" % param)
                    args.append(pathlib.Path(tempfile.mkdtemp(prefix="plan-lint-bridge-")))
                fn(*args)


if __name__ == "__main__":
    unittest.main()
