"""Everything that lives in the state directory: locks, queue, breakers, clock, log."""

import contextlib
import fcntl
import json
import math
import os
import re
import time

POLL_S = 0.04
TICKET = re.compile(r"queue-[0-9]{21}-([0-9]+)")


class StateError(Exception):
    """The state on disk cannot be trusted. Callers must refuse to run."""


class QueueBusy(Exception):
    pass


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class Locks:
    """A group of flocks. The OS drops them if the process dies, so none can go stale."""

    def __init__(self):
        self._files = []

    def try_take(self, path, shared=False):
        f = open(path, "a")
        try:
            fcntl.flock(f, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            return False
        self._files.append(f)
        return True

    def release(self):
        while self._files:
            self._files.pop().close()


class State:
    def __init__(self, root):
        self.root = root
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise StateError(f"state directory: {exc}") from exc

    def path(self, name):
        return os.path.join(self.root, name)

    # -- small JSON files -------------------------------------------------
    def _read(self, name):
        try:
            with open(self.path(name), encoding="utf-8") as f:
                value = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise StateError(f"{name}: {exc}") from exc
        if not isinstance(value, dict):
            raise StateError(f"{name}: not an object")
        return value

    @contextlib.contextmanager
    def _update(self, name):
        with open(self.path(name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = self._read(name)
            yield value
            tmp = self.path(f"{name}.tmp-{os.getpid()}")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path(name))

    # -- breakers ---------------------------------------------------------
    def breakers(self):
        out = {}
        for site, entry in self._read("breakers.json").items():
            until = entry.get("until") if isinstance(entry, dict) else None
            if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until):
                raise StateError(f"breakers.json: bad entry for {site}")
            if until > time.time():
                out[site] = entry
        return out

    def trip(self, site, minutes, reason):
        with self._update("breakers.json") as state:
            old = state.get(site) or {}
            until = max(old.get("until", 0), time.time() + minutes * 60)
            state[site] = {"until": until, "reason": reason, "tripped_at": time.time()}

    def reset(self, site):
        with self._update("breakers.json") as state:
            return state.pop(site, None) is not None

    # -- per-site pacing --------------------------------------------------
    def interval_left(self, site, gap):
        last = self._read("clock.json").get(site, 0)
        if isinstance(last, bool) or not isinstance(last, (int, float)) or not math.isfinite(last):
            raise StateError(f"clock.json: bad entry for {site}")
        # A clock that was moved back must not turn into an endless wait.
        return min(gap, max(0, last + gap - time.time()))

    def mark(self, site):
        with self._update("clock.json") as clock:
            clock[site] = time.time()

    # -- queue and locks --------------------------------------------------
    @contextlib.contextmanager
    def _turn(self, check):
        """First come, first served, held only until a browser lock is granted."""
        ticket = f"queue-{time.monotonic_ns():021d}-{os.getpid()}"
        with open(self.path(ticket), "x"):
            pass
        try:
            while True:
                check()
                ahead = False
                for name in sorted(os.listdir(self.root)):
                    match = TICKET.fullmatch(name)
                    if not match:
                        continue
                    if name >= ticket:
                        break
                    if _alive(int(match[1])):
                        ahead = True
                        break
                    with contextlib.suppress(FileNotFoundError):
                        os.remove(self.path(name))
                if not ahead:
                    break
                time.sleep(POLL_S)
            yield
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(self.path(ticket))

    def acquire(self, site, gap, mode, slots, max_wait_s=None):
        """Return (site_lock, browser_lock). The site lock is always taken first."""
        deadline = None if max_wait_s is None else time.monotonic() + max_wait_s

        def check():
            if deadline is not None and time.monotonic() >= deadline:
                raise QueueBusy()

        def wait(locks, name, shared=False):
            while not locks.try_take(self.path(name), shared):
                check()
                time.sleep(POLL_S)

        permit, browser = Locks(), Locks()
        try:
            wait(permit, f"site-{site}.lock")
            delay = self.interval_left(site, gap)
            if deadline is not None and time.monotonic() + delay > deadline:
                raise QueueBusy()
            time.sleep(delay)
            if mode != "site":
                with self._turn(check):
                    if mode == "shared":
                        while not any(browser.try_take(self.path(f"slot-{i}.lock")) for i in range(slots)):
                            check()
                            time.sleep(POLL_S)
                    wait(browser, "browser.lock", shared=mode == "shared")
            return permit, browser
        except BaseException:
            browser.release()
            permit.release()
            raise

    # -- log --------------------------------------------------------------
    def log(self, row):
        with contextlib.suppress(OSError):
            with open(self.path("gate.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def recent(self, count=10):
        try:
            with open(self.path("gate.jsonl"), encoding="utf-8") as f:
                lines = f.readlines()[-count:]
        except FileNotFoundError:
            return []
        rows = []
        for line in lines:
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
        return rows
