import json
import os
import sys
import tempfile
import threading
import time
import unittest

from unittest import mock

from openclaw_ecc_orchestrator.process import supervisor as supervisor_module
from openclaw_ecc_orchestrator.process.supervisor import (RUNNER_TMPDIR_TOKEN, Supervisor, fill_runner_tmpdir,
                                                          pid_gone, remove_runner_tmpdir)

try:
    from ._ps import ps_permitted
except ImportError:  # discovered as a top level module
    from _ps import ps_permitted

PY = sys.executable


def wait_for_file(path, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path) as fh:
                return fh.read().strip()
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.log = os.path.join(self.tmp, "logs", "run.log")
        self.base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "UNRELATED_SECRET_TOKEN": "leakme-123456",  # gitleaks:allow
                         "KEEP_ME": "1", "MY_API_KEY": "allowed-secret-value-987"}
        self.sup = Supervisor(base_env=self.base_env, grace=0.5)

    def tearDown(self):
        self._tmp.cleanup()

    def test_runner_tmpdir_token_gets_a_private_folder_removed_afterwards(self):
        """Issue #76: a Codex writable run gets its own TMPDIR folder per attempt instead of the shared one."""
        code = ("import os, sys; d = sys.argv[1]; open(os.path.join(d, 'f'), 'w').write('x'); "
                "print(d, oct(os.stat(d).st_mode & 0o777), os.path.isfile(os.path.join(d, 'f')))")
        lines = []
        res = self.sup.run([PY, "-c", code, RUNNER_TMPDIR_TOKEN], cwd=self.tmp, on_line=lambda s, l: lines.append(l))
        self.assertEqual(res["exit_code"], 0, res)
        folder, mode, wrote = lines[-1].split()
        self.assertNotIn(RUNNER_TMPDIR_TOKEN, folder)
        self.assertEqual((mode, wrote), ("0o700", "True"))
        self.assertTrue(os.path.basename(folder).startswith("ecc-runner-"))
        self.assertEqual(folder, os.path.realpath(folder))
        self.assertFalse(os.path.exists(folder), "the folder outlived its process")
        second = []
        self.sup.run([PY, "-c", code, RUNNER_TMPDIR_TOKEN], cwd=self.tmp, on_line=lambda s, l: second.append(l))
        self.assertNotEqual(second[-1].split()[0], folder)

    def test_no_tmpdir_without_the_token(self):
        handle = self.sup.start([PY, "-c", "pass"], cwd=self.tmp)
        handle.wait()
        self.assertIsNone(handle.tmpdir)

    def test_the_prompt_after_the_end_of_options_is_never_rewritten(self):
        prompt = "explain the literal %s placeholder" % RUNNER_TMPDIR_TOKEN
        self.assertEqual(fill_runner_tmpdir(["x", RUNNER_TMPDIR_TOKEN, "--", prompt], "/t"), ["x", "/t", "--", prompt])
        lines = []
        handle = self.sup.start([PY, "-c", "import sys; print(sys.argv[2])", "--", prompt], cwd=self.tmp,
                                on_line=lambda s, l: lines.append(l))
        handle.wait()
        self.assertIsNone(handle.tmpdir)
        self.assertEqual(lines[-1], prompt)

    def test_a_locked_folder_inside_the_tmpdir_is_still_removed(self):
        code = ("import os, sys; d = os.path.join(sys.argv[1], 'a', 'b'); os.makedirs(d); "
                "open(os.path.join(d, 'f'), 'w').write('x'); os.chmod(os.path.dirname(d), 0); print(sys.argv[1])")
        lines = []
        res = self.sup.run([PY, "-c", code, RUNNER_TMPDIR_TOKEN], cwd=self.tmp, on_line=lambda s, l: lines.append(l))
        self.assertEqual(res["exit_code"], 0, res)
        self.assertFalse(os.path.exists(lines[-1]))
        self.assertNotIn("tmpdir_left", res)

    def test_a_locked_tmpdir_itself_is_still_removed(self):
        code = "import os, sys; os.makedirs(os.path.join(sys.argv[1], 'a')); os.chmod(sys.argv[1], 0); print(sys.argv[1])"
        lines = []
        res = self.sup.run([PY, "-c", code, RUNNER_TMPDIR_TOKEN], cwd=self.tmp, on_line=lambda s, l: lines.append(l))
        self.assertEqual(res["exit_code"], 0, res)
        self.assertIsNone(res["error"])
        self.assertFalse(os.path.exists(lines[-1]))

    def test_a_folder_that_cannot_be_removed_is_reported(self):
        with mock.patch.object(supervisor_module, "remove_runner_tmpdir", return_value=False):
            res = self.sup.run([PY, "-c", "pass", RUNNER_TMPDIR_TOKEN], cwd=self.tmp, log_path=self.log)
        self.assertEqual(res["exit_code"], 0)
        with open(self.log) as fh:
            self.assertIn("could not remove the runner temporary folder " + res["tmpdir_left"], fh.read())
        self.assertTrue(res["tmpdir_left"].startswith(os.path.realpath(tempfile.gettempdir())))
        self.assertTrue(remove_runner_tmpdir(res["tmpdir_left"]))

    def test_minimal_allowlisted_env(self):
        code = "import os, json; print(json.dumps(sorted(os.environ)))"
        lines = []
        res = self.sup.run([PY, "-c", code], cwd=self.tmp, env_allow=["KEEP_ME"],
                           on_line=lambda s, l: lines.append(l))
        self.assertEqual(res["exit_code"], 0, res)
        names = json.loads(lines[0])
        self.assertIn("KEEP_ME", names)
        self.assertIn("PATH", names)
        self.assertNotIn("UNRELATED_SECRET_TOKEN", names)
        self.assertNotIn("MY_API_KEY", names)

    def test_streams_to_callback_and_log_with_redaction(self):
        code = (
            "import os, sys\n"
            "print('hello out')\n"
            "print('oops err', file=sys.stderr)\n"
            "print('token=abcdef123456')\n"  # gitleaks:allow
            "print('value is ' + os.environ['MY_API_KEY'])\n"
        )
        seen = []
        res = self.sup.run([PY, "-c", code], cwd=self.tmp, env_allow=["MY_API_KEY"], log_path=self.log,
                           on_line=lambda s, l: seen.append((s, l)))
        self.assertEqual(res["exit_code"], 0)
        self.assertIn(("stdout", "hello out"), seen)
        self.assertIn(("stderr", "oops err"), seen)
        with open(self.log) as fh:
            log = fh.read()
        for secret in ("abcdef123456", "allowed-secret-value-987"):
            self.assertNotIn(secret, log)
            self.assertNotIn(secret, " ".join(l for _, l in seen))
        self.assertIn("[stdout] hello out", log)
        self.assertIn("[stderr] oops err", log)

    def test_exit_status_record(self):
        status = os.path.join(self.tmp, "status.json")
        res = self.sup.run([PY, "-c", "import sys; sys.exit(3)"], cwd=self.tmp, status_path=status)
        self.assertEqual(res["exit_code"], 3)
        self.assertFalse(res["timed_out"])
        with open(status) as fh:
            rec = json.load(fh)
        self.assertEqual(rec["schema_version"], "1.0")
        self.assertEqual(rec["exit_code"], 3)
        self.assertEqual(rec["argv"][0], PY)

    def test_cwd(self):
        out = []
        self.sup.run([PY, "-c", "import os; print(os.getcwd())"], cwd=self.tmp, on_line=lambda s, l: out.append(l))
        self.assertEqual(os.path.realpath(out[0]), os.path.realpath(self.tmp))

    def test_rejects_shell_string(self):
        with self.assertRaises(TypeError):
            self.sup.run("echo hi", cwd=self.tmp)

    def test_spawn_failure_reported(self):
        res = self.sup.run(["/nonexistent/binary-xyz"], cwd=self.tmp)
        self.assertIsNone(res["exit_code"])
        self.assertTrue(res["error"])

    def test_hard_timeout(self):
        t0 = time.monotonic()
        res = self.sup.run([PY, "-c", "import time; time.sleep(30)"], cwd=self.tmp, timeout=0.5)
        self.assertTrue(res["timed_out"])
        self.assertIsNone(res["exit_code"])
        self.assertLess(time.monotonic() - t0, 10)

    def test_cooperative_cancel(self):
        code = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *a: (print('bye', flush=True), sys.exit(0)))\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        ready = threading.Event()
        handle = self.sup.start([PY, "-c", code], cwd=self.tmp,
                                on_line=lambda s, l: ready.set() if l == "ready" else None)
        self.assertTrue(ready.wait(5))
        handle.cancel("user asked")
        res = handle.wait(10)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["cancel_reason"], "user asked")
        self.assertFalse(res["escalated_to_kill"])
        self.assertEqual(res["exit_code"], 0)

    def test_cancel_escalates_when_sigterm_ignored(self):
        code = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "while True: time.sleep(0.1)\n"
        )
        ready = threading.Event()
        handle = self.sup.start([PY, "-c", code], cwd=self.tmp,
                                on_line=lambda s, l: ready.set() if l == "ready" else None)
        self.assertTrue(ready.wait(5))
        handle.cancel()
        res = handle.wait(10)
        self.assertTrue(res["cancelled"])
        self.assertTrue(res["escalated_to_kill"])
        self.assertEqual(res["signal"], 9)
        self.assertTrue(pid_gone(handle.pid))

    def test_cancel_kills_grandchild(self):
        gc_file = os.path.join(self.tmp, "gc.pid")
        code = (
            "import subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"open({gc_file!r}, 'w').write(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        handle = self.sup.start([PY, "-c", code], cwd=self.tmp)
        gc_pid = int(wait_for_file(gc_file))
        handle.cancel()
        res = handle.wait(10)
        self.assertTrue(res["cancelled"])
        deadline = time.monotonic() + 5
        while not pid_gone(gc_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_gone(gc_pid))

    def _start_with_stray(self, stray_code, parent_on_term, **start):
        """A parent that starts ``stray_code`` in a session (process group) of
        its own, like Codex 0.169.1 runs a tool command, and handles SIGTERM
        with ``parent_on_term``."""
        stray_file = os.path.join(self.tmp, "stray.pid")
        code = (
            "import signal, subprocess, sys, time\n"
            f"p = subprocess.Popen([sys.executable, '-c', {stray_code!r}], start_new_session=True)\n"
            f"open({stray_file!r}, 'w').write(str(p.pid))\n"
            f"signal.signal(signal.SIGTERM, {parent_on_term})\n"
            "time.sleep(60)\n"
        )
        handle = self.sup.start([PY, "-c", code], cwd=self.tmp, **start)
        stray = int(wait_for_file(stray_file))
        self.addCleanup(self._kill_quietly, stray)
        return handle, stray

    @staticmethod
    def _kill_quietly(pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass

    def _assert_gone(self, pid):
        deadline = time.monotonic() + 5
        while not pid_gone(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_gone(pid), "stray process outlived the attempt")

    @unittest.skipUnless(ps_permitted(), "ps is not permitted in this sandbox")
    def test_cancel_kills_a_descendant_in_its_own_process_group(self):
        # Issue #82: the CLI exits on SIGTERM without reaping its tool command.
        handle, stray = self._start_with_stray("import time; time.sleep(60)", "lambda *a: sys.exit(0)")
        handle.cancel()
        res = handle.wait(10)
        self.assertTrue(res["cancelled"])
        self.assertGreaterEqual(res["strays_signalled"], 1)
        self.assertFalse(res["strays_unchecked"])
        self._assert_gone(stray)

    @unittest.skipUnless(ps_permitted(), "ps is not permitted in this sandbox")
    def test_timeout_kills_a_descendant_in_its_own_process_group(self):
        handle, stray = self._start_with_stray("import time; time.sleep(60)", "lambda *a: sys.exit(0)",
                                               timeout=3)
        res = handle.wait(10)
        self.assertTrue(res["timed_out"])
        self._assert_gone(stray)

    @unittest.skipUnless(ps_permitted(), "ps is not permitted in this sandbox")
    def test_stray_that_ignores_sigterm_is_killed_when_the_cli_exits(self):
        handle, stray = self._start_with_stray(
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
            "lambda *a: sys.exit(0)")
        handle.cancel()
        res = handle.wait(10)
        self.assertFalse(res["escalated_to_kill"])
        self._assert_gone(stray)

    @unittest.skipUnless(ps_permitted(), "ps is not permitted in this sandbox")
    def test_stray_is_killed_on_escalation(self):
        handle, stray = self._start_with_stray(
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
            "signal.SIG_IGN")
        handle.cancel()
        res = handle.wait(10)
        self.assertTrue(res["escalated_to_kill"])
        self._assert_gone(stray)

    @unittest.skipUnless(ps_permitted(), "ps is not permitted in this sandbox")
    def test_a_stray_forked_after_the_first_signal_is_followed(self):
        # The stray starts its own child when it gets SIGTERM; that child is
        # still signalled on escalation (the CLI ignores SIGTERM here).
        child_file = os.path.join(self.tmp, "late.pid")
        stray_code = (
            "import signal, subprocess, sys, time\n"
            "def term(*a):\n"
            "    p = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"    open({child_file!r}, 'w').write(str(p.pid))\n"
            "signal.signal(signal.SIGTERM, term)\n"
            "while True: time.sleep(0.1)\n"
        )
        handle, stray = self._start_with_stray(stray_code, "signal.SIG_IGN")
        handle.cancel()
        handle.wait(10)
        late = int(wait_for_file(child_file))
        self.addCleanup(self._kill_quietly, late)
        self._assert_gone(stray)
        self._assert_gone(late)

    def test_signal_strays_skips_a_reused_pid_and_survives_ps_failure(self):
        handle = self.sup.start([PY, "-c", "pass"], cwd=self.tmp)
        handle.wait(10)
        me = handle.pid
        tables = iter([
            {me: (1, me, "t0"), 900001: (me, 900001, "a"), 900002: (me, me, "b")},
            {900001: (1, 900001, "reused")},
            None,
        ])
        handle._process_table = lambda: next(tables)
        killed = []
        with mock.patch.object(supervisor_module.os, "kill", lambda pid, sig: killed.append((pid, sig))):
            handle._signal_strays(15)  # 900002 shares the group: left to killpg
            self.assertEqual(killed, [(900001, 15)])
            killed.clear()
            handle._signal_strays(9)  # same pid, new start time: another process
            self.assertEqual(killed, [])
            self.assertFalse(handle._strays_unchecked)
            handle._signal_strays(9)  # ps failed: nothing signalled, no error
            self.assertEqual(killed, [])
            self.assertTrue(handle._strays_unchecked)

    def test_process_table_parses_ps_and_skips_zombies(self):
        out = ("    1     0     1 Ss   Tue Dec 15 21:09:15 2026\n"
               "  200     1   200 S    Tue Dec 15 21:10:00 2026\n"
               "  201   200   201 Z    Tue Dec 15 21:10:01 2026\n"
               "  202   200   200 R+   Tue Dec 15 21:10:02 2026\n")
        fake = lambda *a, **k: mock.Mock(returncode=0, stdout=out)
        table = supervisor_module.process_table(runner=fake)
        self.assertEqual(sorted(table), [1, 200, 202])
        self.assertEqual(table[202], (200, 200, "Tue Dec 15 21:10:02 2026"))
        self.assertEqual(supervisor_module.descendants(table, {1}), {200, 202})
        self.assertIsNone(supervisor_module.process_table(runner=lambda *a, **k: mock.Mock(returncode=1, stdout="")))

    def test_lingering_grandchild_does_not_hang_wait(self):
        gc_file = os.path.join(self.tmp, "gc2.pid")
        code = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({gc_file!r}, 'w').write(str(p.pid))\n"
            "print('parent done')\n"
        )
        t0 = time.monotonic()
        res = self.sup.run([PY, "-c", code], cwd=self.tmp, timeout=20)
        self.assertEqual(res["exit_code"], 0)
        self.assertLess(time.monotonic() - t0, 10)
        gc_pid = int(wait_for_file(gc_file))
        deadline = time.monotonic() + 5
        while not pid_gone(gc_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(pid_gone(gc_pid))

    def test_on_start_reports_pid(self):
        pids = []
        res = self.sup.run([PY, "-c", "pass"], cwd=self.tmp, on_start=pids.append)
        self.assertEqual(pids, [res["pid"]])


if __name__ == "__main__":
    unittest.main()
