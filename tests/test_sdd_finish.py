"""Tests for scripts/sdd_finish.py: dry run by default, no merges, guarded plist edits."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "sdd_finish.py"
spec = importlib.util.spec_from_file_location("sdd_finish", SCRIPT)
sdd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sdd)


class FakeRunner(sdd.Runner):
    """A Runner whose read-only commands answer from a table and never touch the system."""

    def __init__(self, apply, answers=None):
        super().__init__(apply)
        self.answers = answers or {}
        self.executed = []

    def run(self, args, mutating=False):
        args = [str(a) for a in args]
        self.log.append((args, mutating))
        if mutating and not self.apply:
            return subprocess.CompletedProcess(args, 0, "", "")
        self.executed.append(args)
        for needle, (code, out) in self.answers.items():
            if needle in " ".join(args):
                return subprocess.CompletedProcess(args, code, out, "")
        return subprocess.CompletedProcess(args, 0, "", "")


def run_main(argv, runner):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = sdd.main(argv, runner=runner)
    return code, buf.getvalue()


def make_worktrees(root, names):
    for name in names:
        rel = sdd.REPOS[name][1]
        (pathlib.Path(root) / name / rel).mkdir(parents=True)


class DryRunTest(unittest.TestCase):
    def test_push_dry_run_executes_no_push(self):
        with tempfile.TemporaryDirectory() as root:
            make_worktrees(root, ["ecc-customization"])
            runner = FakeRunner(False, {"rev-parse": (0, "abc123\n")})
            code, out = run_main(["push", "--root", root], runner)
        self.assertEqual(code, 0)
        self.assertIn("Dry run", out)
        self.assertFalse([a for a in runner.executed if "push" in a])
        self.assertTrue([a for a, m in runner.log if m and "push" in a])

    def test_unreviewed_repo_is_skipped_without_flag(self):
        with tempfile.TemporaryDirectory() as root:
            make_worktrees(root, ["agent-control-plane-infra"])
            runner = FakeRunner(False, {"rev-parse": (0, "abc123\n")})
            _, out = run_main(["push", "--root", root], runner)
            self.assertIn("never reviewed", out)
            self.assertFalse([a for a, m in runner.log if m])
            runner = FakeRunner(False, {"rev-parse": (0, "abc123\n")})
            run_main(["push", "--root", root, "--include-unreviewed"], runner)
            self.assertTrue([a for a, m in runner.log if m])

    def test_bad_command_exits_two(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(sdd.main(["nonsense"]), 2)

    def test_no_command_merges_or_force_pushes(self):
        text = SCRIPT.read_text()
        self.assertNotIn("--force", text)
        self.assertNotIn('"pr", "merge"', text)
        self.assertNotIn("--squash", text)


class PushRefusalTest(unittest.TestCase):
    def test_workflow_scope_rejection_gives_the_fix(self):
        with tempfile.TemporaryDirectory() as root:
            make_worktrees(root, ["ecc-customization"])
            runner = FakeRunner(True, {"rev-parse": (0, "abc123\n")})
            real = runner.run

            def run(args, mutating=False):
                if mutating and "push" in args:
                    return subprocess.CompletedProcess(
                        args, 1, "", "refusing to allow a GitHub App to update workflow"
                    )
                return real(args, mutating)

            runner.run = run
            code, out = run_main(["push", "--apply", "--root", root], runner)
        self.assertEqual(code, 1)
        self.assertIn("gh auth refresh -s workflow", out)


class HourlyGuardTest(unittest.TestCase):
    def test_refuses_when_queue_job_is_not_loaded(self):
        with tempfile.TemporaryDirectory() as home:
            agents = pathlib.Path(home) / "Library" / "LaunchAgents"
            agents.mkdir(parents=True)
            label = "com.kennylhilljr.prbot-watch"
            (agents / (label + ".plist")).write_text("<plist/>")
            answers = {"StartInterval": (0, "300\n"), "launchctl print": (113, "")}
            runner = FakeRunner(True, answers)
            with mock.patch.object(
                pathlib.Path, "home", return_value=pathlib.Path(home)
            ):
                code, out = run_main(["launchd-hourly", "--apply"], runner)
        self.assertEqual(code, 1)
        self.assertIn("refused", out)
        self.assertFalse([a for a in runner.executed if "-replace" in a])


if __name__ == "__main__":
    unittest.main()
