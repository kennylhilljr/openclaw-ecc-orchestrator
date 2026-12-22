"""Runner process supervision.

- argv lists only; the child gets its own session (process group)
- minimal environment: only allowlisted variable names are inherited
- stdout/stderr lines are redacted (stateful, so a multi line private key is
  masked across lines) before reaching the callback or log file
- every ``extra_env`` value is a literal secret for that process's redactor;
  argv is redacted before it is written to status.json or returned
- no wall clock limit by default: with ``health`` set, a monitor thread checks
  the process every ``interval_seconds`` (``process.health``) and cancels the
  group only after ``flat_checks_for_hang`` consecutive checks without any
  progress signal (reason ``hung``); an optional hard ``timeout`` exists but
  is off unless a caller sets it explicitly (discouraged)
- cooperative cancel: SIGTERM to the group, SIGKILL after grace
- leftover group members are killed when the main child exits, so a
  lingering grandchild can neither leak nor hold the pipes open
- on cancel and timeout, descendants that moved to a process group of their
  own (a Codex tool command) are signalled too, before the group: a CLI that
  exits on SIGTERM without reaping them would otherwise orphan them (issue
  #82); they are tracked by pid and start time so a reused pid is never hit
- exit detection: ``os.waitid(WNOWAIT)`` where available, else kqueue
  EVFILT_PROC/NOTE_EXIT (darwin, BSD), else ``Popen.poll()``; a failing
  monitor thread kills the group and records an error, so ``wait()`` always
  returns
- ``wait()`` returns only once a health callback (``on_check``) that is
  still running when the process finishes has returned, so a reader never
  sees the health state of an earlier check on a process that already ended
  (issue #100); a callback that stays stuck is waited for at most
  ``HEALTH_CALLBACK_GRACE`` seconds
- an argv carrying ``RUNNER_TMPDIR_TOKEN`` gets a fresh private folder in its
  place (one per process), removed once the process has finished
"""

import datetime
import json
import os
import queue
from dataclasses import replace as dataclasses_replace
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from ..runs.envelope import SCHEMA_VERSION
from ..runs.fsutil import atomic_write_json
from ..runs.liveness import is_process_alive
from . import health as H
from .redact import Redactor, StreamRedactor, looks_secret_name, redact_argv

DEFAULT_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR")
PS_TIMEOUT = 2.0
MAX_LINE = 65536
READ_CHUNK = 65536
# Longest wait() waits, after the process finished, for a health callback still
# running (issue #100). A callback writes a status annotation and returns in
# milliseconds; the cap only keeps a stuck callback from blocking wait().
HEALTH_CALLBACK_GRACE = 10.0
# Placeholder for a per-attempt temporary folder. Codex writable runs exclude
# /tmp and $TMPDIR from their sandbox and point the agent's TMPDIR here, so an
# attempt cannot write where other processes keep their temporary files
# (issue #76).
RUNNER_TMPDIR_TOKEN = "{ECC_RUNNER_TMPDIR}"


def _options_end(argv):
    """Index of the "--" that ends the options (the prompt follows), else len."""
    return argv.index("--") if "--" in argv else len(argv)


def wants_runner_tmpdir(argv):
    """Whether an option (never the prompt after "--") carries the token."""
    return any(RUNNER_TMPDIR_TOKEN in str(a) for a in argv[:_options_end(argv)])


def fill_runner_tmpdir(argv, folder):
    """``argv`` with ``RUNNER_TMPDIR_TOKEN`` replaced by ``folder`` in the
    options; the prompt after "--" is left as written. A token inside a
    double-quoted TOML string (a Codex ``-c`` value) becomes the folder as an
    escaped string, so any path stays one valid value."""
    argv = [str(a) for a in argv]
    cut = _options_end(argv)
    quoted = '"%s"' % RUNNER_TMPDIR_TOKEN
    return [a.replace(quoted, json.dumps(folder)).replace(RUNNER_TMPDIR_TOKEN, folder) for a in argv[:cut]] \
        + argv[cut:]


def unlock_tree(path):
    """Make ``path`` and every folder under it (symlinks never followed)
    readable, writable and searchable by the owner again; a runner may have
    locked one. Missing paths are ignored."""
    if not os.path.isdir(path) or os.path.islink(path):
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    for root, dirs, _files in os.walk(path):
        for name in dirs:
            full = os.path.join(root, name)
            if not os.path.islink(full):
                try:
                    os.chmod(full, 0o700)
                except OSError:
                    pass


def remove_runner_tmpdir(path):
    """Remove a runner's temporary folder, unlocking it first. Returns True
    once the folder is gone."""
    for _ in range(3):
        # Each pass unlocks what the walk can now reach (a folder locked with
        # mode 0 hides its own children until it is unlocked).
        unlock_tree(path)
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.lexists(path):
            return True
    return False


def make_runner_tmpdir(base=None):
    """A fresh private (0700) folder for one runner process, as a real path:
    the Codex sandbox compares resolved paths (macOS /var is /private/var)."""
    return os.path.realpath(tempfile.mkdtemp(prefix="ecc-runner-", dir=base))


def process_table(runner=None):
    """``{pid: (ppid, pgid, start)}`` for every live process, from
    ``ps -A -o pid= -o ppid= -o pgid= -o stat= -o lstart=`` under the C
    locale (macOS, the BSDs and Linux procps); zombies are left out. Returns
    None when ``ps`` cannot be run or fails."""
    runner = runner or subprocess.run
    env = {"LC_ALL": "C", "PATH": os.environ.get("PATH", "/bin:/usr/bin")}
    argv = ["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid=", "-o", "stat=", "-o", "lstart="]
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=PS_TIMEOUT, env=env,
                      stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    table = {}
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if parts[3].startswith(("Z", "X")):
            continue
        table[pid] = (ppid, pgid, " ".join(parts[4:]))
    return table


def descendants(table, roots):
    """Pids in ``table`` below any of ``roots`` (the roots excluded)."""
    children = {}
    for pid, (ppid, _pgid, _start) in table.items():
        children.setdefault(ppid, []).append(pid)
    found, todo = set(), list(roots)
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found and child not in roots:
                found.add(child)
                todo.append(child)
    return found


def pid_gone(pid):
    return not is_process_alive({"pid": pid})


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


def build_env(base_env, allow, extra=None, public=None):
    env = {}
    for name in allow:
        if name in base_env:
            env[name] = base_env[name]
    for source in (public, extra):
        for name, value in (source or {}).items():
            env[str(name)] = str(value)
    return env


class ExitWatcher:
    """Tells whether the main child exited, without reaping it where possible.

    Modes, chosen at construction and degraded on failure:
    ``waitid`` (``os.waitid`` with ``WNOWAIT``), ``kqueue`` (EVFILT_PROC with
    NOTE_EXIT on darwin and BSD), ``poll`` (``Popen.poll()``, which reaps; the
    group is then signalled right away, a small pgid reuse window that the
    other modes avoid).
    """

    WAITID_NAMES = ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")

    def __init__(self, proc):
        self.proc = proc
        self.pid = proc.pid
        self.mode = None
        self.reaped = False
        self._kq = None
        if all(hasattr(os, name) for name in self.WAITID_NAMES):
            self.mode = "waitid"
        else:
            self._fallback()

    def _fallback(self):
        self._close()
        kqueue = getattr(select, "kqueue", None)
        if kqueue is not None and all(hasattr(select, n) for n in (
                "kevent", "KQ_FILTER_PROC", "KQ_NOTE_EXIT", "KQ_EV_ADD", "KQ_EV_ENABLE")):
            try:
                kq = kqueue()
                try:
                    event = select.kevent(self.pid, filter=select.KQ_FILTER_PROC,
                                          flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                                          fflags=select.KQ_NOTE_EXIT)
                    kq.control([event], 0, 0)
                except BaseException:
                    kq.close()
                    raise
                self._kq = kq
                self.mode = "kqueue"
                return
            except ProcessLookupError:
                # Our unreaped child is gone from the process table: it is a zombie.
                self.mode = "exited"
                return
            except (OSError, AttributeError, TypeError, ValueError, NotImplementedError):
                pass
        self.mode = "poll"

    def _close(self):
        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None

    def degrade_to_poll(self):
        self._close()
        if self.mode not in ("exited",):
            self.mode = "poll"

    def exited(self):
        if self.mode == "waitid":
            try:
                info = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return True
            except (NotImplementedError, AttributeError, OSError):
                self._fallback()
                return self.exited()
            return info is not None
        if self.mode == "exited":
            return True
        if self.mode == "kqueue":
            try:
                events = self._kq.control(None, 4, 0)
            except (OSError, AttributeError, TypeError, ValueError):
                self.degrade_to_poll()
                return self.exited()
            if any(getattr(e, "ident", self.pid) == self.pid for e in (events or ())):
                self._close()
                self.mode = "exited"
                return True
            return False
        if self.proc.poll() is not None:
            self.reaped = True
            return True
        return False

    def close(self):
        self._close()


class ProcessHandle:
    def __init__(self, argv, cwd, env, redactor, on_line, log_path, status_path, timeout, grace, clock, on_start,
                 health=None, parse_stdout=None):
        self.argv = list(argv)
        self.parse_stdout = parse_stdout
        self._raw_stdout = [] if parse_stdout else None
        self.cwd = cwd
        self._env = env
        self.redactor = redactor
        self.on_line = on_line
        self.log_path = log_path
        self.status_path = status_path
        self.timeout = timeout
        self.grace = grace
        self.clock = clock
        self.on_start = on_start
        self.pid = None
        self._proc = None
        self._cancel = threading.Event()
        self._cancel_reason = None
        self._done = threading.Event()
        self._done_at = None  # monotonic time _done was set
        self._result = None
        self._thread = None
        self._watcher = None
        self._fail_lock = threading.Lock()
        self.health = health
        self._bytes = {"stdout": 0, "stderr": 0}
        self._events = 0
        self._health_monitor = None
        self._health_thread = None
        self._health_errors = 0
        self._hung = None
        self.tmpdir = None  # the RUNNER_TMPDIR_TOKEN folder, removed in _finish
        self._strays = {}  # pid -> ps start time of descendants outside our group
        self._strays_signalled = 0
        self._strays_unchecked = False  # a needed ``ps`` read failed
        self._process_table = process_table  # replaced in tests

    # == lifecycle ==
    def _start(self):
        self._started_wall = self.clock()
        self._started_mono = time.monotonic()
        try:
            self._proc = subprocess.Popen(
                self.argv, cwd=self.cwd, env=self._env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            self._finish(exit_code=None, sig=None, error=f"spawn_failed: {exc.__class__.__name__}: {exc.strerror or 'error'}")
            return self
        self.pid = self._proc.pid
        if self.on_start:
            try:
                self.on_start(self.pid)
            except Exception:
                pass
        self._thread = threading.Thread(target=self._monitor, name=f"supervise-{self.pid}", daemon=True)
        self._thread.start()
        if self.health is not None:
            self._health_thread = threading.Thread(target=self._health_loop, name=f"health-{self.pid}",
                                                   daemon=True)
            self._health_thread.start()
        return self

    def cancel(self, reason="cancelled"):
        if self._cancel_reason is None:
            self._cancel_reason = reason
        self._cancel.set()

    def wait(self, timeout=None):
        """Block until the process is finished; ``timeout`` (seconds) raises
        TimeoutError. Never blocks forever on a dead monitor thread."""
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        while not self._done.is_set():
            step = 0.5
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("process still running")
                step = min(step, remaining)
            if self._done.wait(step):
                break
            thread = self._thread
            if thread is not None and not thread.is_alive() and not self._done.is_set():
                self._fail_safe(RuntimeError("monitor thread ended without a result"))
        self._await_health_callback(deadline)
        return self._result

    def _await_health_callback(self, deadline):
        """Wait for a health check still in flight once the process is done:
        the hung check cancels the process before its ``on_check`` writes the
        final health state, so without this a caller could read the state of
        the previous check (issue #100). Waits at most HEALTH_CALLBACK_GRACE
        seconds after the process finished; within that window a ``deadline``
        that runs out first raises TimeoutError, so a retry waits again."""
        thread = self._health_thread
        if thread is None or thread is threading.current_thread() or not thread.is_alive():
            return
        limit = (self._done_at if self._done_at is not None else time.monotonic()) + HEALTH_CALLBACK_GRACE
        end = limit if deadline is None else min(limit, deadline)
        thread.join(max(0.0, end - time.monotonic()))
        if thread.is_alive() and deadline is not None and deadline < limit:
            raise TimeoutError("health callback still running")

    @property
    def result(self):
        return self._result

    def activity(self):
        """Output counters so far: bytes on both streams and parsed events."""
        return {"bytes": self._bytes["stdout"] + self._bytes["stderr"], "stdout_bytes": self._bytes["stdout"],
                "stderr_bytes": self._bytes["stderr"], "events": self._events}

    def elapsed(self):
        return time.monotonic() - self._started_mono

    @property
    def health_state(self):
        monitor = self._health_monitor
        return monitor.state if monitor is not None else None

    # == health ==
    def _health_loop(self):
        cfg = self.health
        try:
            sampler = H.process_sampler(self.pid, self.activity, cfg, clock=self.clock)
            monitor = H.HealthMonitor(cfg.settings, sampler, clock=self.clock)
            monitor.start()
            self._health_monitor = monitor
        except Exception:  # noqa: BLE001 - monitoring must never harm the process
            self._health_errors += 1
            return
        interval = float(cfg.settings.interval_seconds)
        while not self._done.wait(interval):
            if self._cancel.is_set():
                return
            try:
                result = monitor.check()
            except Exception:  # noqa: BLE001 - an unreadable check is indeterminate
                self._health_errors += 1
                continue
            result = dataclasses_replace(result, elapsed_seconds=round(self.elapsed(), 3))
            if result.hung and not self._done.is_set():
                self._hung = result.evidence
                self.cancel("hung")
            if cfg.on_check is not None:
                try:
                    cfg.on_check(result)
                except Exception:  # noqa: BLE001
                    pass
            if result.hung:
                return

    def _health_summary(self):
        if self.health is None:
            return None
        monitor = self._health_monitor
        last = monitor.last if monitor is not None else None
        return {"state": monitor.state if monitor is not None else None,
                "checks": monitor.checks if monitor is not None else 0,
                "flat_checks": monitor.flat_checks if monitor is not None else 0,
                "interval_seconds": self.health.settings.interval_seconds,
                "flat_checks_for_hang": self.health.settings.flat_checks_for_hang,
                "errors": self._health_errors,
                "last_check": dict(last.evidence) if last is not None else None}

    # == internals ==
    def _exit_probe(self):
        return self._watcher.exited()

    def _signal_group(self, sig):
        try:
            os.killpg(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _signal_strays(self, sig):
        """Signal the descendants that left our process group (issue #82).

        Each call rereads the process table, adds the current descendants of
        the main child that sit outside its group and everything now below a
        tracked stray (it may have forked, or been reparented once the main
        child exited), then signals every tracked pid whose start time still
        matches. Best effort: a failing ``ps`` signals nothing new."""
        table = self._process_table()
        if table is None:
            self._strays_unchecked = True
            return
        for pid in list(self._strays):
            entry = table.get(pid)
            if entry is None or entry[2] != self._strays[pid]:
                del self._strays[pid]
        found = {pid for pid in descendants(table, {self.pid}) if table[pid][1] != self.pid}
        found |= descendants(table, set(self._strays))
        for pid in found:
            if table[pid][1] != self.pid:
                self._strays.setdefault(pid, table[pid][2])
        for pid in list(self._strays):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                del self._strays[pid]
        self._strays_signalled = max(self._strays_signalled, len(self._strays))

    def _reader(self, stream, name, q):
        """Read in chunks so bytes are counted as they arrive, even without a
        newline (progress bars); split into lines of at most MAX_LINE bytes."""
        buf = b""
        read = getattr(stream, "read1", stream.read)
        try:
            while True:
                chunk = read(READ_CHUNK)
                if not chunk:
                    break
                self._bytes[name] += len(chunk)
                buf += chunk
                while True:
                    cut = buf.find(b"\n")
                    if cut < 0 or cut >= MAX_LINE:
                        if len(buf) >= MAX_LINE:
                            cut = MAX_LINE
                            piece, buf = buf[:cut], buf[cut:]
                        else:
                            break
                    else:
                        piece, buf = buf[:cut + 1], buf[cut + 1:]
                    self._emit_line(q, name, piece)
            if buf:
                self._emit_line(q, name, buf)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            q.put((name, None))

    def _emit_line(self, q, name, raw):
        text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        stripped = text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            self._events += 1
        q.put((name, text))

    def _monitor(self):
        try:
            self._watcher = ExitWatcher(self._proc)
            self._monitor_loop()
        except BaseException as exc:  # noqa: BLE001 - must always produce a result
            self._fail_safe(exc)
        finally:
            watcher = getattr(self, "_watcher", None)
            if watcher is not None:
                watcher.close()

    def _fail_safe(self, exc):
        """Monitor failure: kill the group, reap, and record an error result."""
        with self._fail_lock:
            if self._done.is_set():
                return
            self._signal_group(signal.SIGKILL)
            if self._strays:
                try:
                    self._signal_strays(signal.SIGKILL)
                except Exception:  # noqa: BLE001 - the result must still be recorded
                    self._strays_unchecked = True
            returncode = None
            try:
                returncode = self._proc.wait(timeout=max(self.grace, 1.0))
            except Exception:  # noqa: BLE001
                pass
            detail = self.redactor.redact(str(exc))[:200]
            error = f"monitor_failed: {type(exc).__name__}: {detail}"
            exit_code = returncode if returncode is not None and returncode >= 0 else None
            sig = -returncode if returncode is not None and returncode < 0 else None
            try:
                self._finish(exit_code=exit_code, sig=sig, error=error)
            except BaseException:  # noqa: BLE001
                self._result = {"schema_version": SCHEMA_VERSION, "pid": self.pid, "exit_code": exit_code,
                                "signal": sig, "timed_out": False, "cancelled": False, "error": error,
                                "argv": redact_argv(self.argv, self.redactor), "lines": {"stdout": 0, "stderr": 0}}
                self._done_at = time.monotonic()
                self._done.set()

    def _monitor_loop(self):
        q = queue.Queue()
        readers = [
            threading.Thread(target=self._reader, args=(self._proc.stdout, "stdout", q), daemon=True),
            threading.Thread(target=self._reader, args=(self._proc.stderr, "stderr", q), daemon=True),
        ]
        for t in readers:
            t.start()
        log = None
        if self.log_path:
            os.makedirs(os.path.dirname(os.path.abspath(self.log_path)), exist_ok=True)
            log = open(self.log_path, "a", encoding="utf-8")
        counts = {"stdout": 0, "stderr": 0}
        streams = {"stdout": StreamRedactor(self.redactor), "stderr": StreamRedactor(self.redactor)}
        open_streams = 2
        streams_closed_at = None
        deadline = self._started_mono + self.timeout if self.timeout else None
        timed_out = cancelled = escalated = False
        kill_at = None
        exited_at = None
        group_reaped = False
        try:
            while True:
                try:
                    name, line = q.get(timeout=0.05)
                    if line is None:
                        open_streams -= 1
                        if open_streams == 0:
                            streams_closed_at = time.monotonic()
                    else:
                        counts[name] += 1
                        if name == "stdout" and self._raw_stdout is not None:
                            self._raw_stdout.append(line)
                        clean = streams[name].feed(line)
                        if log:
                            log.write(f"[{name}] {clean}\n")
                            log.flush()
                        if self.on_line:
                            try:
                                self.on_line(name, clean)
                            except Exception:
                                pass
                except queue.Empty:
                    pass
                now = time.monotonic()
                if (self._watcher.mode == "kqueue" and streams_closed_at is not None
                        and now - streams_closed_at > 1.0):
                    # Safety net: a NOTE_EXIT that never fires must not stall us.
                    self._watcher.degrade_to_poll()
                exited = self._exit_probe()
                if exited and not group_reaped:
                    # The main child is a zombie, so its pgid cannot be reused yet.
                    self._signal_group(signal.SIGKILL)
                    if kill_at is not None:
                        # Cancelled or timed out: strays found then must not outlive it.
                        self._signal_strays(signal.SIGKILL)
                    group_reaped = True
                    exited_at = now
                if exited and (open_streams == 0 or now - exited_at > 2.0):
                    break
                if not exited:
                    if kill_at is None:
                        if self._cancel.is_set():
                            cancelled = True
                        elif deadline is not None and now >= deadline:
                            timed_out = True
                        if cancelled or timed_out:
                            # Strays first: once the CLI exits they are reparented
                            # away and no longer show up as its descendants.
                            self._signal_strays(signal.SIGTERM)
                            self._signal_group(signal.SIGTERM)
                            kill_at = now + self.grace
                    elif now >= kill_at and not escalated:
                        escalated = True
                        self._signal_strays(signal.SIGKILL)
                        self._signal_group(signal.SIGKILL)
            returncode = self._proc.wait()
            # Drain anything still buffered.
            while True:
                try:
                    name, line = q.get_nowait()
                except queue.Empty:
                    break
                if line is not None:
                    counts[name] += 1
                    if name == "stdout" and self._raw_stdout is not None:
                        self._raw_stdout.append(line)
                    clean = streams[name].feed(line)
                    if log:
                        log.write(f"[{name}] {clean}\n")
                    if self.on_line:
                        try:
                            self.on_line(name, clean)
                        except Exception:
                            pass
        finally:
            # Readers close their own stream at EOF. Closing here could block on
            # the buffer lock of a reader still inside readline().
            if log:
                log.close()
        exit_code = returncode if returncode >= 0 else None
        sig = -returncode if returncode < 0 else None
        if timed_out:
            exit_code = None if sig else exit_code
        self._finish(exit_code=exit_code, sig=sig, timed_out=timed_out, cancelled=cancelled,
                     escalated=escalated, counts=counts)

    def _finish(self, exit_code, sig, error=None, timed_out=False, cancelled=False, escalated=False, counts=None):
        if self._done.is_set():
            return
        tmpdir_left = None
        if self.tmpdir and not remove_runner_tmpdir(self.tmpdir):
            tmpdir_left = self.tmpdir
        ended = self.clock()
        hung = self._hung is not None and cancelled
        result = {
            "schema_version": SCHEMA_VERSION,
            "argv": redact_argv(self.argv, self.redactor),
            "cwd": self.redactor.redact(self.cwd) if isinstance(self.cwd, str) else self.cwd,
            "pid": self.pid,
            "started_at": _iso(self._started_wall),
            "ended_at": _iso(ended),
            "duration_s": round(time.monotonic() - self._started_mono, 3),
            "exit_code": exit_code,
            "signal": sig,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "cancel_reason": self._cancel_reason if cancelled else None,
            "escalated_to_kill": escalated,
            "strays_signalled": self._strays_signalled,
            "strays_unchecked": self._strays_unchecked,
            "error": self.redactor.redact(error) if error else error,
            "log_path": self.log_path,
            "lines": counts or {"stdout": 0, "stderr": 0},
            "bytes": dict(self._bytes),
            "hung": hung,
            "health": self._health_summary(),
        }
        if timed_out:
            result["exit_code"] = None
        if tmpdir_left:
            # Reported in the result, status.json and the log, not fatal: the
            # run's own outcome stands.
            result["tmpdir_left"] = tmpdir_left
            if self.log_path:
                try:
                    with open(self.log_path, "a", encoding="utf-8") as log:
                        log.write(f"[supervisor] could not remove the runner temporary folder {tmpdir_left}\n")
                except OSError:
                    pass
        if self.status_path:
            try:
                atomic_write_json(self.status_path, result)
            except OSError as exc:
                result["error"] = (result["error"] or "") + " status_write_failed: " + self.redactor.redact(
                    f"{type(exc).__name__}: {exc.strerror or exc}")
        if self.parse_stdout:
            result["parsed"] = self._parsed()  # in memory only, not in status.json
        self._result = result
        self._done_at = time.monotonic()
        self._done.set()

    def _parsed(self):
        """``parse_stdout`` applied to the raw stdout, which never leaves this
        handle; string values are redacted with this process's redactor. The
        log is redacted line by line, and masking can break a JSON line that a
        parser would read (live findings rm-m0b, rm-m0d, rm-m0f)."""
        raw, self._raw_stdout = "\n".join(self._raw_stdout or []), None
        try:
            parsed = self.parse_stdout(raw)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            return {}
        return {k: self.redactor.redact(v) if isinstance(v, str) else v for k, v in parsed.items()}


class Supervisor:
    def __init__(self, env_allow=(), base_env=None, redactor=None, clock=time.time, grace=5.0):
        self.env_allow = tuple(env_allow)
        self.base_env = dict(os.environ if base_env is None else base_env)
        self.redactor = redactor or Redactor()
        self.clock = clock
        self.grace = float(grace)

    def start(self, argv, cwd, *, env_allow=(), extra_env=None, public_env=None, on_line=None, log_path=None,
              status_path=None, timeout=None, grace=None, on_start=None, health=None, parse_stdout=None):
        """Start ``argv`` in ``cwd``.

        ``extra_env`` values are secrets: every value is registered with this
        process's redactor whatever the variable name. ``public_env`` values
        (for example a per unit TMPDIR) are set without being treated as secrets.
        ``health`` (a ``process.health.HealthConfig``) enables hang detection;
        ``timeout`` is an optional hard wall clock ceiling, off by default.
        ``parse_stdout(raw) -> dict`` reads the unredacted stdout once the
        process ends; the result's ``parsed`` holds its redacted string values.
        ``RUNNER_TMPDIR_TOKEN`` in ``argv`` becomes a fresh folder for this
        process (``handle.tmpdir``), removed when it finishes.
        """
        if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)) or not argv:
            raise TypeError("argv must be a non-empty list of strings (no shell strings)")
        if not all(isinstance(a, str) for a in argv):
            raise TypeError("argv entries must be strings")
        allow = tuple(dict.fromkeys(DEFAULT_ENV_ALLOW + self.env_allow + tuple(env_allow)))
        env = build_env(self.base_env, allow, extra_env, public_env)
        if hasattr(self.redactor, "copy"):
            redactor = self.redactor.copy()
        else:
            redactor = Redactor(getattr(self.redactor, "_secrets", ()), getattr(self.redactor, "patterns", None))
        for name, value in env.items():
            if looks_secret_name(name):
                redactor.add_secret(value)
        for value in (extra_env or {}).values():
            redactor.add_secret(str(value))
        tmpdir = None
        if wants_runner_tmpdir(argv):
            tmpdir = make_runner_tmpdir()
            argv = fill_runner_tmpdir(argv, tmpdir)
        handle = ProcessHandle(argv, cwd, env, redactor, on_line, log_path, status_path, timeout,
                               self.grace if grace is None else float(grace), self.clock, on_start, health=health,
                               parse_stdout=parse_stdout)
        handle.tmpdir = tmpdir
        return handle._start()

    def run(self, argv, cwd, **kwargs):
        return self.start(argv, cwd, **kwargs).wait()
