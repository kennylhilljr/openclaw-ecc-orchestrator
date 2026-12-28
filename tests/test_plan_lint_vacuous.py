"""acceptance.vacuous: acceptance commands that cannot fail are a lint finding.

Also bridges the pytest-style functions in tests/test_plan_lint.py into
unittest: ``scripts/check.sh`` and CI run ``unittest discover``, which found
none of its 18 tests, so they never ran there (regression for that gap).
"""

import copy
import inspect
import json
import pathlib
import shlex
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
                        "make test || :", "npm test || exit 0",
                        "pytest -q ; echo done", "npm test || echo failed",
                        "make test ; printf ok", "pytest | true", "pytest & true",
                        "pytest || (true)", "bash -c 'pytest || true'",
                        "grep -q needle file.txt || echo missing",
                        "pytest ||(true)", "(pytest; true)", "{ pytest; true; }",
                        "pytest &", "pytest ; true ;", "pytest\ntrue",
                        "pytest && echo ok || echo bad",
                        "/bin/sh -c 'pytest; echo done'", "bash -lc 'pytest || true'",
                        "env CI=1 bash -c 'pytest || true'"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))

    def test_real_commands_pass(self):
        for command in ("python3 -m unittest", "pytest -q tests/test_x.py",
                        "npm test", "python3 -c 'print(1)'",
                        "python3 -m unittest && echo done",
                        "test -f docs/x.md", "echo 'a && b' | grep -q b",
                        "cd app && pytest -q", "pytest -q | grep passed",
                        "echo start && pytest", "pytest || exit 1",
                        "pytest || { echo failed; exit 1; }", "pytest; exit $?",
                        "pytest || true; npm test", "(pytest || true) && npm test",
                        "pytest -q 2>&1", "grep -q ';' echo", "pytest -q # || true",
                        "bash -c 'cd app && pytest'",
                        "bash -c 'set -e; pytest; echo done'",
                        "bash -ec 'pytest; echo done'",
                        "bash -c 'set -o pipefail; pytest | true'"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_commands_that_always_fail_say_so(self):
        for command in ("exit 1", "echo x; exit 1", "command exit 1; echo done"):
            with self.subTest(command=command):
                reason = _vacuous_reason(command)
                self.assertIn("always fails and runs no check", reason)
                self.assertNotIn("cannot fail", reason)

    def test_messages_for_flagged_commands_are_unchanged(self):
        for command, reason in (
            ("", "the command is empty"),
            ("# only a comment", "the command is empty"),
            ("pytest -q ; true",
             "a trailing '; true' hides the failure of the command before it"),
            ("make test || :",
             "a trailing '|| :' hides the failure of the command before it"),
            ("npm test || exit 0",
             "a trailing '|| exit 0' hides the failure of the command before it"),
            ("echo a && echo b",
             "every step is a no-op (echo), so the command cannot fail"),
            ("exit 0", "every step is a no-op (exit), so the command cannot fail"),
        ):
            with self.subTest(command=command):
                self.assertEqual(_vacuous_reason(command), reason)

    def test_no_op_behind_a_path_or_wrapper(self):
        for command in ("pytest || /usr/bin/true", "pytest || /bin/true",
                        "pytest || command true", "pytest || builtin true",
                        "pytest || env true", "pytest; /bin/echo done",
                        "pytest || command -p true", "pytest || command -- :",
                        "pytest || builtin echo failed", "pytest || env CI=1 true",
                        "pytest || /usr/bin/env -i -u HOME A=1 /bin/true",
                        "pytest || command env true", "pytest || builtin command true",
                        "pytest || command exit 0", "pytest || builtin exit 0",
                        "bash -c 'pytest || env true'"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command) or "")
        for command in ("pytest || command false", "pytest || /bin/false",
                        "env CI=1 pytest", "command -v pytest", "command -V true",
                        "pytest || /bin/exit 0", "pytest || /bin/:",
                        "pytest || env exit 0", "pytest || env :",
                        "pytest || builtin /bin/true", "pytest || builtin env true",
                        "pytest || env -C sub true", "pytest || command exit 1",
                        "pytest; command exit $?",
                        "pytest; command exit 1; echo done",
                        "cd app && pytest -q"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_wrappers_follow_the_nested_shell(self):
        # dash has no ``builtin``, and ``sh`` or ``ksh`` may not have bash's. zsh's
        # ``command`` runs external programs only. Each of these can fail.
        for command in ("dash -c 'false || builtin true'",
                        "/bin/dash -c 'pytest || builtin exit 0'",
                        "sh -c 'pytest || builtin true'", "ksh -c 'pytest || builtin true'",
                        "dash -c 'pytest || command builtin true'",
                        "env CI=1 dash -c 'pytest || builtin echo x'",
                        "bash -c \"dash -c 'pytest || builtin true'\"",
                        "zsh -c 'pytest || command :'", "zsh -c 'pytest || command exit 0'",
                        "zsh -c 'pytest || command builtin true'"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))
        for command in ("bash -c 'pytest || builtin true'", "zsh -c 'pytest || builtin true'",
                        "dash -c 'pytest || command true'", "zsh -c 'pytest || command true'",
                        "dash -c \"bash -c 'pytest || builtin true'\""):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command) or "")

    def test_only_wrapped_no_op_steps(self):
        for command, step in (("/bin/true", "true"), ("env true", "true"),
                              ("command echo ok", "echo")):
            with self.subTest(command=command):
                self.assertEqual(_vacuous_reason(command),
                                 "every step is a no-op (%s), so the command cannot fail" % step)
        # These were flagged before wrappers were read, so the wording stays.
        for command in ("/bin/true; echo done", "bash -c 'env true; echo done'"):
            with self.subTest(command=command):
                self.assertEqual(
                    _vacuous_reason(command),
                    "the final exit status is always success, which hides the failure of any check")

    def test_exit_that_ends_the_shell_early(self):
        self.assertIsNone(_vacuous_reason("pytest || exit 1; echo done"))
        self.assertIn("hides the failure", _vacuous_reason("exit 0; pytest"))
        self.assertIn("hides the failure", _vacuous_reason("(pytest || exit 1) || true"))

    def test_exit_uses_the_status_just_before_it(self):
        for command in ("pytest; echo done; exit $?", "pytest || true; exit",
                        "pytest | true; exit $?", "pytest && exit $?; exit 0",
                        "pytest & exit $?"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))
        for command in ("pytest; exit $?", "pytest; exit", "pytest || exit",
                        "pytest || exit $?; echo done", "pytest; (exit $?)",
                        "pytest; rc=$?; echo done; exit $rc"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_options_set_on_a_skipped_branch_do_not_apply(self):
        for command in ("bash -c 'true || set -e; pytest; echo done'",
                        "bash -c 'true || set -o pipefail; pytest | true'",
                        "set -e; true && set +e; pytest; echo done",
                        "exit 0; set -e; pytest; echo done"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))
        for command in ("bash -ec 'true || set +e; pytest; echo done'",
                        "bash -o pipefail -c 'true || set +o pipefail; pytest | true'",
                        # The option may be on, so the last step may not run.
                        "test -f x && set -e; pytest; echo done",
                        "test -f x || set -o pipefail; pytest | true"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_errexit_may_be_ignored_on_the_left_of_or(self):
        # The shell ignores errexit there, so the bare exit runs and can fail.
        self.assertIsNone(_vacuous_reason("set -e; { pytest; exit; } || exit 0"))
        self.assertIn("hides the failure", _vacuous_reason("set -e; { pytest; echo x; } || true"))

    def test_errexit_is_ignored_in_tested_operands(self):
        for command in ("bash -ec '{ pytest; echo done; } && true'",
                        "bash -ec '{ pytest; echo done; } || pytest'",
                        "bash -ec '(pytest; echo done) && true'",
                        "bash -ec '{ { pytest; echo a; } && echo b; echo c; } && true'",
                        "(set -e; pytest; echo done) && true",
                        # A failed operand before the last does not end the shell.
                        "bash -ec 'pytest && echo ok; echo done'",
                        "bash -ec '{ pytest && echo ok; }; echo done'"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))
        for command in ("bash -ec '{ pytest; echo done; }; true'",
                        "bash -ec 'true && { pytest; echo done; }'",
                        "bash -ec 'false || { pytest; echo done; }'",
                        "bash -ec '{ pytest; echo done; } && pytest; true'",
                        "bash -ec '(pytest && echo ok); echo done'",
                        # A new shell process does not inherit the context.
                        "bash -ec 'pytest; echo done' && true"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_status_expanded_by_the_outer_shell(self):
        for command in ('pytest; bash -c "echo done; exit $?"',
                        'pytest; bash -c "echo done; exit ${?}"',
                        "pytest; bash -c 'echo done; exit '$?",
                        'pytest; bash -c "bash -c \'echo done; exit $?\'"',
                        'bash -c "pytest; exit \\$?"',
                        "bash -c 'pytest; exit $?'",
                        'pytest; rc=$?; bash -c "echo done; exit $rc"'):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))
        for command in ("pytest; bash -c 'echo done; exit $?'",
                        'pytest; bash -c "echo done; exit \\$?"',
                        'pytest; echo done; bash -c "exit $?"',
                        # Expanded to 0 before the inner shell runs pytest.
                        'bash -c "pytest; exit $?"'):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))

    def test_shell_options_switched_off_on_the_command_line(self):
        for command in ("bash +e -c 'pytest; echo done'", "bash -e +e -c 'pytest; echo done'",
                        "bash +o errexit -c 'pytest; echo done'",
                        "bash -o pipefail +o pipefail -c 'pytest | true'"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))
        for command in ("bash +e -e -c 'pytest; echo done'",
                        "bash +e -o pipefail -c 'pytest | true'"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_exec_and_exiting_traps_are_not_judged(self):
        # exec replaces the shell, so the steps after it never run. A trap
        # handler that exits sets the status itself.
        for command in ("exec pytest; true", "bash -c 'exec pytest; echo done'",
                        "trap 'exit 1' ERR; pytest; echo done",
                        "trap -- 'exit 1' ERR; pytest; echo done",
                        "bash -c \"trap -- 'exit 1' ERR; pytest; echo done\""):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))
        for command in ("exec 2>&1; pytest; true", "trap 'rm -f x' EXIT; pytest; true",
                        "trap -- 'rm -f x' EXIT; pytest; true"):
            with self.subTest(command=command):
                self.assertEqual(_vacuous_reason(command),
                                 "a trailing '; true' hides the failure of the command before it")

    def test_combined_shell_and_group_nesting_is_not_judged(self):
        command = "true"
        for _ in range(5):
            command = "( " * 49 + "bash -c " + shlex.quote(command) + " )" * 49
        self.assertIsNone(_vacuous_reason(command))
        self.assertIn("hides the failure", _vacuous_reason("( " * 20 + "pytest; true" + " )" * 20))

    def test_no_op_message_keeps_the_established_step_names(self):
        for command in ("echo start\nprintf done", "echo start & printf done"):
            with self.subTest(command=command):
                self.assertEqual(_vacuous_reason(command),
                                 "every step is a no-op (echo), so the command cannot fail")
        self.assertIn("hides the failure", _vacuous_reason("echo start\npytest\necho done"))

    def test_apostrophe_inside_double_quotes(self):
        self.assertIn("hides the failure", _vacuous_reason('pytest -k "don\'t" || true ; echo "it\'s"'))

    def test_unsupported_syntax_is_not_judged(self):
        deep = "true"
        for _ in range(8):
            deep = "bash -c %s" % shlex.quote(deep)
        for command in ("if pytest; then true; fi", "! pytest", "cat <<EOF\ntrue\nEOF",
                        "pytest ||", "(pytest; true", "true # don't", deep,
                        "(" + " (" * 500 + "true" + ") " * 500 + ")"):
            with self.subTest(command=command[:60]):
                self.assertIsNone(_vacuous_reason(command))

    def test_masked_failures_after_unsupported_syntax(self):
        for command in ("! grep -rn TODO src || true", "! pytest ; true",
                        "[[ -f x ]] || true", "if pytest; then echo ok; fi; true",
                        "for t in a b; do pytest $t; done; true",
                        "while read x; do pytest $x; done; exit 0",
                        "! pytest || echo x",
                        "(( n > 0 )) || true", "for ((i=0; i<3; i++)); do pytest; done; true",
                        "until pytest; do sleep 1; done; true",
                        "if a; then b; elif c; then d; else e; fi; true",
                        "while read x; do pytest $x; done < list.txt; true",
                        "[[ -f x && ( -d y || a > b ) ]]; true",
                        "f() { pytest; }; f; true", "function f { pytest; }; f || true",
                        "set -e; ! pytest; echo done",
                        "if pytest; then bash -c 'exit 1'; fi; true",
                        # ``exit`` in a subshell ends only that subshell.
                        "if pytest; then (exit 1); fi; true",
                        "for t in a b; do (cd $t && pytest || exit 1); done; true",
                        "if a; then ( (exit 1); exit 2 ); fi; true",
                        "f() (exit 1); f; true",
                        "if a; then (if b; then exit 1; fi); fi; true",
                        "if a; then (for t in b; do exit 1; done); fi; true",
                        "for t in a; do (f() { exit 1; }; f); done; true",
                        "(while b; do set -e; done); true"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command))
        for command in ("! pytest", "[[ -f x ]]", "(( n > 0 ))", "[[ -f x ]] && pytest",
                        "for t in a b; do pytest $t || exit 1; done; true",
                        "if ! pytest; then exit 1; fi; echo done",
                        "exec pytest; true", "trap 'exit 1' ERR; pytest; echo done",
                        "f() { exit 1; }; pytest || f; true",
                        "while read x; do { pytest || exit; }; done; true",
                        "if a; then exec pytest; fi; true",
                        "if a; then set -e; fi; pytest; echo done",
                        "if a; then eval 'exit 1'; fi; true",
                        "if a; then . ./check.sh; fi; true",
                        "! { pytest || exit 1; }; true",
                        "if a; then (exit 1); exit 2; fi; true",
                        "if a; then (if b; then exit 1; fi); exit 2; fi; true",
                        "if a; then ((b); (exit 1)); if c; then exit 1; fi; fi; true",
                        "set -e; for t in a b; do pytest $t; done; true",
                        "if pytest; then echo ok; true", "for t in a; do pytest; true"):
            with self.subTest(command=command):
                self.assertIsNone(_vacuous_reason(command))

    def test_masked_failures_after_case(self):
        for command in ("case x in x) pytest;; esac; true",
                        "case x in x) pytest;; esac || true",
                        "case x in (x|y) pytest;; *) npm test;; esac; echo done",
                        "case $1 in\n  a)\n    pytest\n    ;;\n  *) ;;\nesac\ntrue",
                        "case x in x) pytest; esac; true",
                        "case x in x) pytest;& y) npm test;;& z) esac; true",
                        "case x in esac; true",
                        "case x in x) case y in y) pytest;; esac;; esac; true",
                        "case x in x) (pytest || exit 1);; esac; true",
                        "if a; then case x in x) pytest;; esac; fi; true",
                        "(case x in x) pytest;; esac); true",
                        "bash -c 'case x in x) pytest;; esac; true'"):
            with self.subTest(command=command):
                self.assertIn("hides the failure", _vacuous_reason(command) or "")
        for command in ("case x in x) pytest;; esac", "case x in x) true;; esac",
                        "case x in x) pytest;; esac && echo done",
                        "case x in x) true;; esac && pytest",
                        "case x in x) pytest || exit 1;; esac; true",
                        "case x in x) set -e;; esac; pytest; echo done",
                        "case x in x) eval 'exit 1';; esac; true",
                        "case x in x) source ./check.sh;; esac; true",
                        "case x in x) . ./check.sh;; esac; true",
                        "f() case x in x) exit 1;; esac; f; true",
                        # Not complete ``case`` statements.
                        "case x in x) pytest;; true", "case x in x pytest;; esac; true",
                        "pytest;; true", "[[ x ;; ]]; true"):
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


class RepositoryPlansTest(unittest.TestCase):
    def test_no_repository_plan_command_is_vacuous(self):
        paths = sorted((REPO_ROOT / "docs" / "sdd" / "plans").glob("*.json"))
        self.assertTrue(paths)
        for path in paths:
            for unit in json.loads(path.read_text())["units"]:
                for command in unit["acceptance"]["commands"]:
                    with self.subTest(plan=path.name, unit=unit["id"], command=command):
                        self.assertIsNone(
                            _vacuous_reason(command),
                            "%s unit %s: %r" % (path.name, unit["id"], command))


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
