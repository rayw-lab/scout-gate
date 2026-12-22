"""Process-level tests: every case runs the real `python -m scout_gate` with a temp config and state dir."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Every child gets the temp dir as argv[1]. wait() has its own deadline so no child lives forever.
PRELUDE = """
import json, os, signal, subprocess, sys, time
from pathlib import Path
T = Path(sys.argv[1])
def touch(name, text=""):
    tmp = T / (name + ".part")
    tmp.write_text(str(text))
    os.replace(tmp, T / name)
def wait(name, timeout=30):
    end = time.monotonic() + timeout
    while not (T / name).exists():
        if time.monotonic() > end:
            sys.exit(99)
        time.sleep(0.01)
def out(row, **kw):
    print(json.dumps(row, **kw), flush=True)
def say(text):
    print(text, flush=True)
"""

WALL = {"ok": False, "error_code": "LOGIN_REQUIRED"}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class GateCase(unittest.TestCase):
    max_hold_s = 30
    window = None  # how long "still blocked" is watched; scaled to this machine's gate start-up time

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="scout-gate-test-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.state = self.tmp / "state"
        self.config = self.tmp / "config.toml"
        self.write_config(self.max_hold_s)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SCOUT_GATE")}
        self.env.update(SCOUT_GATE_CONFIG=str(self.config), SCOUT_GATE_STATE_DIR=str(self.state),
                        PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        self.procs = []
        self.pid_files = []
        self.addCleanup(self.stop_everything)  # runs before temp.cleanup

    def block_window(self):
        if GateCase.window is None:
            began = time.monotonic()
            self.cli("status")
            GateCase.window = max(0.7, min(4.0, 2 * (time.monotonic() - began)))
        return GateCase.window

    def write_config(self, max_hold_s):
        sites = "".join(f"[sites.{n}]\n" for n in "abcd")
        self.config.write_text(f"[gate]\nshared_slots = 2\nmax_hold_s = {max_hold_s}\n"
                               '[defaults]\nmin_interval_s = 0\ntrip_minutes = 5\n'
                               'trip_codes = ["LOGIN_REQUIRED", "VERIFY_CHALLENGE"]\n'
                               f"{sites}[sites.paced]\nmin_interval_s = 1.5\n")

    def kill_recorded_pids(self):
        # Pids that our own children recorded: kill leftovers so a failing test leaks nothing.
        for path in self.tmp.glob("*pid"):
            pid = int(path.read_text())
            if alive(pid):
                os.kill(pid, signal.SIGKILL)

    def stop_everything(self):
        self.kill_recorded_pids()  # first, so a gate stuck on a child's pipe can exit
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        self.kill_recorded_pids()
        for p in self.procs:
            for stream in (p.stdout, p.stderr):
                if stream and not stream.closed:
                    stream.close()

    # -- helpers ----------------------------------------------------------
    def argv(self, *args):
        return [sys.executable, "-m", "scout_gate", *args]

    def start(self, site, body, mode=None, max_wait=None, extra=(), env=None):
        args = ["run", "--site", site]
        if mode:
            args += ["--mode", mode]
        if max_wait is not None:
            args += ["--max-wait", str(max_wait)]
        args += ["--", sys.executable, "-c", PRELUDE + body, str(self.tmp), *extra]
        return self.spawn(args, env)

    def spawn(self, args, env=None):
        p = subprocess.Popen(self.argv(*args), cwd=self.tmp, env={**self.env, **(env or {})},
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def finish(self, p, timeout=15):
        stdout, stderr = p.communicate(timeout=timeout)
        return p.returncode, stdout, stderr

    def run_child(self, site, body, **kw):
        return self.finish(self.start(site, body, **kw))

    def cli(self, *args):
        return self.finish(self.spawn(list(args)))

    def marker(self, name):
        return (self.tmp / name).exists()

    def touch(self, name):
        (self.tmp / name).write_text("")

    def until(self, predicate, what, timeout=10, proc=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return
            if proc is not None and proc.poll() is not None and not predicate():
                self.fail(f"gate exited {proc.returncode} before {what}: {proc.stderr.read()}")
            time.sleep(0.01)
        self.fail(f"timed out waiting for {what}")

    def wait_marker(self, name, proc=None):
        self.until(lambda: self.marker(name), f"marker {name}", proc=proc)

    def queued(self):
        return len(list(self.state.glob("queue-*")))

    def holder(self, site, name, mode=None, before="", after=""):
        """A child that signals <name>.up, then holds until <name>.go exists."""
        p = self.start(site, f'{before}\ntouch("{name}.up"); wait("{name}.go")\n{after}', mode=mode)
        self.wait_marker(f"{name}.up", p)
        return p

    def assert_still_blocked(self, marker, seconds=None):
        # A negative check needs a window long enough for a second gate to start and try the lock.
        time.sleep(seconds or self.block_window())
        self.assertFalse(self.marker(marker), f"{marker} ran while it should be blocked")

    def stopped(self):
        rc, stdout, stderr = self.cli("status")
        self.assertEqual(rc, 0, stderr)
        return json.loads(stdout)["stopped"]

    def log_rows(self):
        path = self.state / "gate.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def assert_refused(self, site, marker="never"):
        rc, _, stderr = self.run_child(site, f'touch("{marker}")')
        self.assertEqual(rc, 75, stderr)
        self.assertFalse(self.marker(marker))
        self.assertIn("SITE_COOLDOWN", stderr)


class LockingTest(GateCase):
    def test_same_site_is_serial(self):
        for mode in ("shared", "site", "exclusive"):
            with self.subTest(mode=mode):
                a = self.holder("a", f"{mode}1", mode=mode)
                b = self.start("a", f'touch("{mode}2")', mode=mode)
                self.assert_still_blocked(f"{mode}2")
                self.touch(f"{mode}1.go")
                self.assertEqual(self.finish(a)[0], 0)
                self.assertEqual(self.finish(b)[0], 0)
                self.assertTrue(self.marker(f"{mode}2"))

    def test_shared_runs_in_parallel_up_to_the_slot_count(self):
        a = self.holder("a", "a", mode="shared")
        b = self.holder("b", "b", mode="shared")  # up while a still holds
        c = self.start("c", 'touch("c")', mode="shared")
        self.until(lambda: self.queued() == 1, "c in the queue", proc=c)
        self.assert_still_blocked("c", 0.4)
        self.touch("a.go")
        self.wait_marker("c", c)
        self.assertIsNone(b.poll())
        self.touch("b.go")
        self.assertEqual([self.finish(p)[0] for p in (a, b, c)], [0, 0, 0])

    def test_exclusive_and_shared_exclude_each_other(self):
        for first, second in (("exclusive", "shared"), ("shared", "exclusive"), ("exclusive", "exclusive")):
            with self.subTest(first=first, second=second):
                tag = f"{first}-{second}"
                a = self.holder("a", tag, mode=first)
                b = self.start("b", f'touch("{tag}.b")', mode=second)
                self.until(lambda: self.queued() == 1, "second in the queue", proc=b)
                self.assert_still_blocked(f"{tag}.b", 0.4)
                self.touch(f"{tag}.go")
                self.assertEqual((self.finish(a)[0], self.finish(b)[0]), (0, 0))
                self.assertTrue(self.marker(f"{tag}.b"))

    def test_site_mode_takes_no_browser_lock(self):
        a = self.holder("a", "a", mode="exclusive")
        self.assertEqual(self.run_child("b", 'touch("b")', mode="site")[0], 0)
        self.assertIsNone(a.poll())
        c = self.holder("c", "c", mode="site")
        self.touch("a.go")
        self.assertEqual(self.finish(a)[0], 0)
        self.assertEqual(self.run_child("d", 'touch("d")', mode="exclusive")[0], 0)
        self.assertIsNone(c.poll())
        self.touch("c.go")
        self.assertEqual(self.finish(c)[0], 0)

    def test_minimum_interval_between_commands_on_one_site(self):
        self.assertEqual(self.run_child("paced", 'touch("end1", time.time())')[0], 0)
        self.assertEqual(self.run_child("paced", 'touch("start2", time.time())')[0], 0)
        gap = float((self.tmp / "start2").read_text()) - float((self.tmp / "end1").read_text())
        self.assertGreaterEqual(gap, 1.45)

    def test_max_wait_gives_75_and_never_runs_the_child(self):
        a = self.holder("a", "a")
        for site in ("a", "b"):  # blocked on the site lock, then on the browser lock
            with self.subTest(site=site):
                rc, _, stderr = self.run_child(site, 'touch("ran")', max_wait=0.3)
                self.assertEqual(rc, 75, stderr)
                self.assertIn("QUEUE_BUSY", stderr)
                self.assertFalse(self.marker("ran"))
        self.assertEqual(self.queued(), 0)
        self.touch("a.go")
        self.assertEqual(self.finish(a)[0], 0)

    def test_max_wait_covers_the_pacing_delay(self):
        self.assertEqual(self.run_child("paced", "pass")[0], 0)
        rc, _, stderr = self.run_child("paced", 'touch("ran")', max_wait=0.2)
        self.assertEqual(rc, 75, stderr)
        self.assertFalse(self.marker("ran"))


class TripTest(GateCase):
    def test_every_record_shape_stops_the_site(self):
        nested = {"ok": True, "failures": [{"id": 1, "failures": [{"reason_code": "verify_challenge"}]}]}
        shapes = {
            "one line": f"out({WALL!r})",
            "indented": f"out({WALL!r}, indent=2)",
            "stderr": f"print(json.dumps({WALL!r}), file=sys.stderr)",
            "stderr indented": f"print(json.dumps({WALL!r}, indent=4), file=sys.stderr)",
            "failures list": f"out({nested!r})",
        }
        for name, body in shapes.items():
            with self.subTest(shape=name):
                (self.state / "breakers.json").unlink(missing_ok=True)
                rc, _, stderr = self.run_child("a", body)
                self.assertEqual(rc, 0, stderr)
                self.assertIn("SITE_STOPPED", stderr)
                self.assertIn("a", self.stopped())
                self.assert_refused("a")

    def test_stop_is_per_site_and_reset_reopens(self):
        self.run_child("a", f"out({WALL!r})")
        self.assert_refused("a")
        self.assertEqual(self.run_child("b", "pass")[0], 0)
        rc, stdout, stderr = self.cli("reset", "a")
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(json.loads(stdout)["was_stopped"])
        self.assertEqual(self.run_child("a", 'touch("again")')[0], 0)
        self.assertTrue(self.marker("again"))

    def test_manual_trip(self):
        rc, _, stderr = self.cli("trip", "a", "5", "by hand")
        self.assertEqual(rc, 0, stderr)
        self.assert_refused("a")

    def test_command_queued_on_the_same_site_does_not_run(self):
        a = self.holder("a", "a", after=f"out({WALL!r})")
        b = self.start("a", 'touch("b")')
        self.assert_still_blocked("b")  # also lets b pass its first admission check
        self.touch("a.go")
        self.finish(a)
        rc, _, stderr = self.finish(b)
        self.assertEqual(rc, 75, stderr)
        self.assertFalse(self.marker("b"))

    def test_command_in_the_browser_queue_does_not_run(self):
        a = self.holder("a", "a")
        b = self.start("b", 'touch("b")')
        self.until(lambda: self.queued() == 1, "b in the queue", proc=b)
        self.assertEqual(self.cli("trip", "b", "5", "while queued")[0], 0)
        self.touch("a.go")
        self.finish(a)
        rc, _, stderr = self.finish(b)
        self.assertEqual(rc, 75, stderr)
        self.assertFalse(self.marker("b"))

    def test_quoted_codes_in_content_do_not_stop(self):
        body = f"""
out({{"ok": True, "text": "LOGIN_REQUIRED", "title": 'error_code: "LOGIN_REQUIRED"'}})
out({{"ok": True, "data": {{"error_code": "LOGIN_REQUIRED"}}, "items": [{WALL!r}]}})
out({{"ok": True, "text": json.dumps({WALL!r}, indent=2)}}, indent=2)
say("LOGIN_REQUIRED"); say("note: " + json.dumps({WALL!r}))
"""
        rc, _, stderr = self.run_child("a", body)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(self.stopped(), {})

    def test_stray_brace_line_does_not_hide_a_later_wall(self):
        self.run_child("a", f'say("{{"); out({WALL!r})')
        self.assertIn("a", self.stopped())


class ReleaseTest(GateCase):
    def test_release_frees_the_browser_only(self):
        a = self.holder("a", "a", before='say("SCOUT_GATE_RELEASE")')
        self.assertEqual(self.run_child("b", "pass")[0], 0)
        c = self.start("a", 'touch("same")')
        self.assert_still_blocked("same")
        self.touch("a.go")
        rc, stdout, _ = self.finish(a)
        self.assertEqual((rc, stdout), (0, ""))  # the marker line is swallowed
        self.assertEqual(self.finish(c)[0], 0)

    def test_release_site_frees_browser_and_site(self):
        a = self.holder("a", "a", before='say("SCOUT_GATE_RELEASE_SITE")')
        self.assertEqual(self.run_child("a", 'touch("same")', max_wait=5)[0], 0)
        self.assertEqual(self.run_child("b", "pass", max_wait=5)[0], 0)
        self.assertIsNone(a.poll())
        self.touch("a.go")
        rc, stdout, _ = self.finish(a)
        self.assertEqual((rc, stdout), (0, ""))

    def test_marker_after_a_wall_keeps_the_site(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                self.cli("reset", "a")
                after = (f'print(json.dumps({WALL!r}), file=sys.{stream}, flush=True); '
                         f'say("SCOUT_GATE_RELEASE_SITE"); touch("{stream}.marked"); wait("{stream}.end")')
                a = self.holder("a", stream, after=after)
                # b queues on the site lock before the wall, so only that lock can keep it waiting:
                # once released it would be refused and exit at once.
                b = self.start("a", 'touch("ran")')
                self.assert_still_blocked("ran")
                self.touch(f"{stream}.go")
                self.wait_marker(f"{stream}.marked", a)
                time.sleep(self.block_window())
                released = b.poll() is not None
                self.touch(f"{stream}.end")
                self.finish(a)
                self.assertEqual(self.finish(b)[0], 75)
                self.assertFalse(self.marker("ran"))
                self.assertFalse(released, "site lock was released after a wall")

    def test_wall_after_release_stops_at_once(self):
        for mark in ("SCOUT_GATE_RELEASE", "SCOUT_GATE_RELEASE_SITE"):
            with self.subTest(mark=mark):
                self.cli("reset", "a")
                a = self.holder("a", mark, before=f'say("{mark}"); out({WALL!r})')
                self.until(lambda: "a" in self.stopped(), "stop while the command is still running")
                self.assertIsNone(a.poll())
                self.touch(f"{mark}.go")
                self.finish(a)


class ExitTest(GateCase):
    def test_exit_code_is_passed_through(self):
        for code in (0, 1, 7, 255):
            with self.subTest(code=code):
                self.assertEqual(self.run_child("a", f"sys.exit({code})")[0], code)
        rc = self.run_child("a", "os.kill(os.getpid(), signal.SIGKILL)")[0]
        self.assertEqual(rc, 128 + signal.SIGKILL)

    def test_output_is_passed_through(self):
        rc, stdout, stderr = self.run_child("a", 'say("to out"); print("to err", file=sys.stderr)')
        self.assertEqual((rc, stdout), (0, "to out\n"))
        self.assertIn("to err", stderr)

    def test_missing_command(self):
        rc, _, stderr = self.cli("run", "--site", "a", "--", str(self.tmp / "no-such-program"))
        self.assertEqual(rc, 127)
        self.assertIn("COMMAND_NOT_FOUND", stderr)
        self.assertEqual(self.run_child("a", "pass", max_wait=5)[0], 0)

    def test_sigterm_kills_the_group_and_logs_one_line(self):
        body = """
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
touch("child.pid", os.getpid()); touch("grand.pid", g.pid); touch("up"); time.sleep(60)
"""
        p = self.start("a", body)
        self.wait_marker("up", p)
        p.terminate()
        rc, _, stderr = self.finish(p)
        self.assertEqual(rc, 128 + signal.SIGTERM, stderr)
        for name in ("child.pid", "grand.pid"):
            pid = int((self.tmp / name).read_text())
            self.until(lambda: not alive(pid), f"{name} gone", timeout=5)
        rows = self.log_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["killed"], "INTERRUPTED")

    def test_sigterm_reaches_a_grandchild_that_ignores_it(self):
        p = self.start("a", """
g = subprocess.Popen([sys.executable, "-c",
    "import signal,time,pathlib,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path(sys.argv[1]).touch(); time.sleep(40)", str(T / "armed")])
touch("grand.pid", g.pid); wait("armed"); touch("up"); time.sleep(60)
""")
        self.wait_marker("up", p)
        p.terminate()
        try:
            self.finish(p, timeout=12)
        except subprocess.TimeoutExpired:
            self.fail("gate did not exit 12 s after SIGTERM")
        pid = int((self.tmp / "grand.pid").read_text())
        self.until(lambda: not alive(pid), "grandchild gone", timeout=3)
        self.assertEqual(len(self.log_rows()), 1)

    def test_closed_stdout_does_not_orphan_the_child(self):
        # Like `scout-gate run ... | head -1`: the lock must not be freed while the child lives on.
        body = 'touch("child.pid", os.getpid()); say("1"); wait("go"); say("2"); time.sleep(60)'
        p = self.start("a", body)
        self.assertEqual(p.stdout.readline(), "1\n")
        p.stdout.close()
        self.touch("go")
        pid = int((self.tmp / "child.pid").read_text())
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return  # still running and still holding the lock is also safe
        self.until(lambda: not alive(pid), "child to die with the gate", timeout=3)


class HoldCapTest(GateCase):
    max_hold_s = 3  # long enough for children to arm their signal handlers on a loaded machine

    def check_capped(self, body, expect_rc=124):
        p = self.start("a", body)
        try:
            rc, _, stderr = self.finish(p, timeout=15)
        except subprocess.TimeoutExpired:
            self.fail("gate still holds the browser 15 s into a 3 s max_hold_s")
        self.assertEqual(rc, expect_rc, stderr)
        for path in self.tmp.glob("*.pid"):
            pid = int(path.read_text())
            self.until(lambda: not alive(pid), f"{path.name} gone", timeout=3)
        return stderr

    def test_over_the_cap_returns_124(self):
        stderr = self.check_capped('touch("child.pid", os.getpid()); time.sleep(60)')
        self.assertIn("HOLD_CAP", stderr)
        self.assertEqual(self.log_rows()[-1]["rc"], 124)

    def test_cap_kills_a_child_that_ignores_sigterm(self):
        self.check_capped('signal.signal(signal.SIGTERM, signal.SIG_IGN); touch("armed"); '
                          'touch("child.pid", os.getpid()); time.sleep(60)')
        self.assertTrue(self.marker("armed"))

    def test_cap_reaches_a_grandchild_that_ignores_sigterm(self):
        # The direct child dies on SIGTERM; its helper does not and keeps stdout open.
        self.check_capped("""
g = subprocess.Popen([sys.executable, "-c",
    "import signal,time,pathlib,sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "pathlib.Path(sys.argv[1]).touch(); time.sleep(40)", str(T / "armed")])
touch("grand.pid", g.pid); wait("armed"); time.sleep(60)
""")
        self.assertTrue(self.marker("armed"))

    def test_cap_applies_when_a_background_process_keeps_stdout(self):
        # The direct child exits at once, so only the pipe keeps the gate (and the browser lock) busy.
        p = self.start("a", 'g = subprocess.Popen(["sleep", "40"]); touch("grand.pid", g.pid)')
        self.wait_marker("grand.pid", p)
        rc, _, stderr = self.run_child("b", "pass", max_wait=7)
        self.assertEqual(rc, 0, "browser lock still held long after max_hold_s: " + stderr)

    def test_released_browser_is_not_capped(self):
        rc, _, stderr = self.run_child("a", 'say("SCOUT_GATE_RELEASE"); time.sleep(3.6)')
        self.assertEqual(rc, 0, stderr)


class RefusalTest(GateCase):
    def test_corrupt_state_refuses_and_keeps_the_file(self):
        self.state.mkdir()
        cases = {"breakers.json": ("{", "[]", '{"a": {"until": "soon"}}', '{"a": 1}'),
                 "clock.json": ("{", '{"a": "x"}')}
        for name, contents in cases.items():
            for text in contents:
                with self.subTest(file=name, text=text):
                    (self.state / name).write_text(text)
                    rc, _, stderr = self.run_child("a", 'touch("ran")')
                    self.assertEqual(rc, 75, stderr)
                    self.assertIn("STATE_CORRUPT", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse(self.marker("ran"))
                    self.assertEqual((self.state / name).read_text(), text)
                    (self.state / name).unlink()

    def test_trip_that_cannot_be_written_is_not_success(self):
        path = self.state / "breakers.json"
        for exit_code, expected in ((0, 75), (7, 7)):
            with self.subTest(exit_code=exit_code):
                body = f'Path({str(path)!r}).write_text("{{"); out({WALL!r}); sys.exit({exit_code})'
                rc, _, stderr = self.run_child("a", body)
                self.assertEqual(rc, expected, stderr)
                self.assertIn("TRIP_FAILED", stderr)
                self.assertEqual(path.read_text(), "{")
                self.assertTrue(self.log_rows()[-1]["state_error"])
                path.unlink()

    def test_unknown_site(self):
        rc, _, stderr = self.run_child("nope", 'touch("ran")')
        self.assertEqual(rc, 2)
        self.assertIn("SITE_UNKNOWN", stderr)
        self.assertFalse(self.marker("ran"))

    def test_nested_call(self):
        inner = [*self.argv("run", "--site", "b", "--", sys.executable, "-c", "open('ran', 'w')")]
        rc, _, stderr = self.run_child("a", f"sys.exit(subprocess.run({inner!r}, timeout=20).returncode)")
        self.assertEqual(rc, 2, stderr)
        self.assertIn("NESTED_GATE", stderr)
        self.assertFalse(self.marker("ran"))

    def test_log_holds_no_arguments(self):
        secrets = ["SECRET-QUERY", "https://example.invalid/private?t=abc", "/some/private/path"]
        self.assertEqual(self.run_child("a", "pass", extra=secrets)[0], 0)
        a = self.holder("a", "a")
        self.run_child("a", "pass", extra=secrets, max_wait=0.2)  # refusal rows too
        self.touch("a.go")
        self.finish(a)
        self.cli("trip", "a", "5", "x")
        self.run_child("a", "pass", extra=secrets)
        text = (self.state / "gate.jsonl").read_text()
        self.assertEqual(len(text.splitlines()), 4)
        for needle in (*secrets, "SECRET", "import json", str(self.tmp)):
            self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
