"""Run one command behind the gate."""

import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time

from .state import QueueBusy, StateError

RELEASE = "SCOUT_GATE_RELEASE"            # browser no longer needed; site lock stays
RELEASE_SITE = "SCOUT_GATE_RELEASE_SITE"  # no more requests to the site itself
REFUSED = 75                              # EX_TEMPFAIL: nothing was sent
CODE_KEYS = ("error_code", "failure_code", "reason_code")
MAX_RECORD = 8_000_000


def codes_in(value):
    """Codes from control fields only. Page text that merely quotes a code never counts."""
    if not isinstance(value, dict):
        return []
    found = [value[k].upper() for k in CODE_KEYS if isinstance(value.get(k), str) and value[k]]
    for item in value.get("failures") if isinstance(value.get("failures"), list) else []:
        found += codes_in(item)
    return found


class Records:
    """Pull JSON objects out of a line stream: one per line, or pretty-printed."""

    def __init__(self):
        self.partial = None

    def feed(self, line):
        text = line.rstrip("\r\n")
        if self.partial is not None and text.startswith("{"):
            self.partial = None  # the earlier "{" was stray text
        if self.partial is not None:
            self.partial += text + "\n"
            if text == "}":
                record, self.partial = self.partial, None
                return self._parse(record)
            if len(self.partial) > MAX_RECORD:
                self.partial = None
            return None
        if text == "{":
            self.partial = "{\n"
            return None
        return self._parse(text) if text.startswith("{") else None

    @staticmethod
    def _parse(text):
        try:
            return json.loads(text)
        except ValueError:
            return None


def load_hints():
    with open(os.path.join(os.path.dirname(__file__), "hints.json"), encoding="utf-8") as f:
        return [(re.compile(r["match"]), r["retry"], r["next"]) for r in json.load(f)["rules"]]


def hint(site, code):
    for pattern, retry, step in load_hints():
        if pattern.search(code):
            return {"scout_gate": "FAILURE", "site": site, "code": code, "retry": retry,
                    "next": step.replace("<site>", site)}
    return {"scout_gate": "FAILURE", "site": site, "code": code, "retry": "no",
            "next": "没有这个失败码的说明。把 stderr 原文交给人看。"}


def say(row):
    sys.stderr.write(json.dumps(row, ensure_ascii=False) + "\n")
    sys.stderr.flush()


def kill_group(proc):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        # Wait for the whole group: a grandchild may outlive the command and ignore SIGTERM.
        end = time.monotonic() + 5
        while time.monotonic() < end:
            proc.poll()
            try:
                os.killpg(proc.pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.05)


class Run:
    def __init__(self, config, state, site, mode, command, max_wait_s=None):
        self.config, self.state, self.site, self.mode = config, state, site, mode
        self.command, self.max_wait_s = command, max_wait_s
        self.guard = threading.RLock()
        self.codes, self.tripped, self.trip_error = [], None, None
        self.browser_released = self.site_released = None
        self.killed = None
        self.drained = False  # the command's stdout has reached its end
        self.started = time.time()

    # -- refusing ---------------------------------------------------------
    def _refuse(self, code, **extra):
        say({**hint(self.site.name, code), **extra})
        self._log(REFUSED, refused=code)
        return REFUSED

    def _cooling(self):
        entry = self.state.breakers().get(self.site.name)
        if not entry:
            return None
        until = time.strftime("%F %T", time.localtime(entry["until"]))
        return self._refuse("SITE_COOLDOWN", reason=entry.get("reason"), until=until)

    def _log(self, rc, **extra):
        tag = (os.environ.get("SCOUT_GATE_TAG") or "")[:64] or None
        # Arguments may hold search terms, URLs or paths, so only the program name is kept.
        self.state.log({"at": time.strftime("%F %T"), "tag": tag, "site": self.site.name, "mode": self.mode,
                        "program": os.path.basename(self.command[0]), "rc": rc,
                        "total_s": round(time.time() - self.started, 3), **extra})

    # -- stopping the site --------------------------------------------------
    def _trip_if_needed(self):
        hit = next((c for c in self.codes if c in self.site.trip_codes), None)
        if not hit or self.tripped or self.trip_error:
            return bool(hit)
        try:
            self.state.trip(self.site.name, self.site.trip_minutes, hit)
            self.tripped = hit
            say({"scout_gate": "SITE_STOPPED", "site": self.site.name, "reason": hit, "minutes": self.site.trip_minutes})
        except (StateError, OSError) as exc:
            self.trip_error = str(exc)
            say({**hint(self.site.name, "TRIP_FAILED"), "detail": self.trip_error})
        return True

    def _saw(self, record):
        found = codes_in(record)
        if found:
            with self.guard:
                self.codes += found
                self._trip_if_needed()

    def _release_browser(self):
        with self.guard:
            if self.browser_released is None:
                self.browser_released = time.time()
                self.browser.release()

    def _release_site(self):
        with self.guard:
            # A site that just hit a wall keeps its lock until the command ends.
            if self.site_released is not None or any(c in self.site.trip_codes for c in self.codes):
                return
            try:
                self.state.mark(self.site.name)
            except (StateError, OSError):
                return
            self.site_released = time.time()
            self.permit.release()

    # -- the command itself -------------------------------------------------
    def _settle_stderr(self, proc, reader):
        """A wall printed to stderr just before a marker on stdout must be seen first."""
        quiet = 0
        for _ in range(40):
            try:
                pending = reader.is_alive() and bool(select.select([proc.stderr], [], [], 0)[0])
            except (OSError, ValueError):
                return
            quiet = 0 if pending else quiet + 1
            if quiet >= 2:
                return
            time.sleep(0.05)

    def _watchdog(self, proc):
        deadline = time.monotonic() + self.config.max_hold_s
        while not self.drained and self.browser_released is None:
            if time.monotonic() >= deadline:
                self.killed = "HOLD_CAP"
                kill_group(proc)
                return
            time.sleep(0.1)

    def _spawn(self):
        env = {**os.environ, "SCOUT_GATE": "1", "SCOUT_GATE_SITE": self.site.name}
        try:
            proc = subprocess.Popen(self.command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True)
        except OSError:
            self.codes.append("COMMAND_NOT_FOUND")
            return 127

        def interrupted(_signum, _frame):
            self.killed = "INTERRUPTED"
            kill_group(proc)

        previous = {s: signal.signal(s, interrupted) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}

        def pump_err():
            records = Records()
            for raw in proc.stderr:
                sys.stderr.buffer.write(raw)
                sys.stderr.buffer.flush()
                self._saw(records.feed(raw.decode("utf-8", "replace")))

        reader = threading.Thread(target=pump_err, daemon=True)
        reader.start()
        if self.mode != "site":
            threading.Thread(target=self._watchdog, args=(proc,), daemon=True).start()
        try:
            records = Records()
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace")
                mark = line.strip()
                if mark in (RELEASE, RELEASE_SITE):
                    self._release_browser()
                    if mark == RELEASE_SITE:
                        self._settle_stderr(proc, reader)
                        self._release_site()
                    continue
                self._saw(records.feed(line))
                sys.stdout.buffer.write(raw)  # bytes go through untouched
                sys.stdout.buffer.flush()
            self.drained = True
            rc = proc.wait()
            reader.join(timeout=5)
        except BrokenPipeError:
            # Whoever read our output has gone (for example `| head -1`).
            self.killed = "INTERRUPTED"
            kill_group(proc)
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            rc = 141
        except BaseException:
            kill_group(proc)
            raise
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)
        if self.killed == "HOLD_CAP":
            return 124
        return 128 - rc if rc < 0 else rc

    def execute(self):
        if self._cooling():
            return REFUSED
        try:
            self.permit, self.browser = self.state.acquire(
                self.site.name, self.site.min_interval_s, self.mode, self.config.shared_slots, self.max_wait_s)
        except QueueBusy:
            return self._refuse("QUEUE_BUSY")
        waited = time.time() - self.started
        begun = time.time()
        rc = 1
        try:
            # Someone ahead of us in the queue may have hit a wall while we waited.
            if self._cooling():
                return REFUSED
            rc = self._spawn()
        finally:
            self._release_browser()
            if self.site_released is None:
                try:
                    self.state.mark(self.site.name)
                except (StateError, OSError) as exc:
                    self.trip_error = self.trip_error or str(exc)
                self.permit.release()
        ended = time.time()
        if rc:
            # The code that stopped the site explains the failure better than any other.
            code = self.killed or self.tripped or (self.codes[0] if self.codes else "NO_CODE")
            say(hint(self.site.name, code))
        self._log(rc, waited_s=round(waited, 3), browser_s=round(self.browser_released - begun, 3),
                  site_s=round((self.site_released or ended) - begun, 3), codes=sorted(set(self.codes)),
                  tripped=self.tripped, killed=self.killed, state_error=self.trip_error)
        # The command succeeded but the state was not written: do not report success.
        return rc or (REFUSED if self.trip_error else 0)
