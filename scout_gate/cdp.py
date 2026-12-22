"""Minimal Chrome DevTools Protocol client, standard library only.

    with cdp.new_tab() as tab:
        status = tab.navigate("https://example.com")
        title = tab.evaluate("document.title")

Only the tab opened here is ever closed.
"""

import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import socket
import struct
import tempfile
import time
from urllib.parse import urlsplit

DEFAULT_ENDPOINT = "http://127.0.0.1:19334"
MAX_MESSAGE = 256 * 1024 * 1024
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_CONT, _TEXT, _BINARY, _CLOSE, _PING, _PONG = 0, 1, 2, 8, 9, 10


class CDPError(Exception):
    error_code = "CDP_ERROR"


class BrowserDown(CDPError):
    """The browser cannot be reached, or went away."""
    error_code = "BROWSER_DOWN"


class PageTimeout(CDPError):
    error_code = "PAGE_TIMEOUT"
    status = None  # HTTP status of the document, if it arrived before the timeout


class NavigationError(CDPError):
    error_code = "NETWORK_ERROR"


def endpoint(value=None):
    return (value or os.environ.get("SCOUT_GATE_CDP") or DEFAULT_ENDPOINT).rstrip("/")


def _address(base):
    parts = urlsplit(base)
    if parts.scheme != "http" or not parts.hostname:
        raise BrowserDown(f"CDP endpoint must look like http://host:port, got {base!r}")
    return parts.hostname, parts.port or 80


def _http(base, method, path, timeout=10):
    # http.client never goes through a proxy, unlike urllib's default opener.
    conn = http.client.HTTPConnection(*_address(base), timeout=timeout)
    try:
        conn.request(method, path)
        response = conn.getresponse()
        body = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise BrowserDown(f"cannot reach the browser at {base}: {exc!r}") from exc
    finally:
        conn.close()
    if response.status != 200:
        raise CDPError(f"{method} {path} -> HTTP {response.status}")
    return body


def list_tabs(base=None):
    """Open page targets (workers and other targets are left out)."""
    rows = json.loads(_http(endpoint(base), "GET", "/json/list"))
    return [row for row in rows if row.get("type") == "page"]


def _mask(data, key):
    size = len(data)
    pad = (key * (size // 4 + 1))[:size]
    return (int.from_bytes(data, "little") ^ int.from_bytes(pad, "little")).to_bytes(size, "little")


class WebSocket:
    """Client side of RFC 6455, just enough for CDP."""

    def __init__(self, host, port, path, timeout=10):
        self._buffer = bytearray()
        self._parts = []
        self._parts_size = 0
        try:
            self.sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise BrowserDown(f"cannot connect to {host}:{port}: {exc}") from exc
        try:
            self._handshake(host, port, path, time.monotonic() + timeout)
        except BaseException:
            self.sock.close()
            raise

    def _handshake(self, host, port, path, deadline):
        key = base64.b64encode(os.urandom(16)).decode()
        # No Origin header: Chrome rejects unknown origins on this socket.
        self._send_raw((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n").encode(), deadline)
        while (end := self._buffer.find(b"\r\n\r\n")) < 0:
            if len(self._buffer) > 65536:
                raise CDPError("WebSocket handshake reply is too long")
            self._receive(deadline)
        head = self._buffer[:end].decode("latin-1").split("\r\n")
        del self._buffer[:end + 4]  # anything after this is already frame data
        headers = {name.strip().lower(): value.strip()
                   for name, _, value in (line.partition(":") for line in head[1:])}
        accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        if head[0].split()[1:2] != ["101"] or headers.get("sec-websocket-accept") != accept:
            raise CDPError(f"WebSocket handshake failed: {head[0]}")

    def _remaining(self, deadline):
        left = deadline - time.monotonic()
        if left <= 0:
            raise PageTimeout("timed out waiting for the browser")
        return left

    def _receive(self, deadline):
        self.sock.settimeout(self._remaining(deadline))
        try:
            data = self.sock.recv(1 << 20)
        except TimeoutError as exc:
            raise PageTimeout("timed out waiting for the browser") from exc
        except OSError as exc:
            raise BrowserDown(f"connection to the browser failed: {exc}") from exc
        if not data:
            raise BrowserDown("the browser closed the connection")
        self._buffer += data

    def _send_raw(self, data, deadline):
        self.sock.settimeout(self._remaining(deadline))
        try:
            self.sock.sendall(data)
        except TimeoutError as exc:
            raise PageTimeout("timed out sending to the browser") from exc
        except OSError as exc:
            raise BrowserDown(f"connection to the browser failed: {exc}") from exc

    def _send_frame(self, opcode, payload, deadline):
        size = len(payload)
        if size < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
        elif size < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
        key = os.urandom(4)
        self._send_raw(header + key + _mask(payload, key), deadline)

    def send(self, text, deadline):
        self._send_frame(_TEXT, text.encode(), deadline)

    def _read_frame(self, deadline):
        # Nothing is consumed until the whole frame is here, so a timeout
        # leaves the stream usable.
        def need(count):
            while len(self._buffer) < count:
                self._receive(deadline)

        need(2)
        first, second = self._buffer[0], self._buffer[1]
        size, start = second & 0x7F, 2
        if size == 126:
            need(4)
            size, start = struct.unpack_from("!H", self._buffer, 2)[0], 4
        elif size == 127:
            need(10)
            size, start = struct.unpack_from("!Q", self._buffer, 2)[0], 10
        if size > MAX_MESSAGE:
            raise CDPError(f"message of {size} bytes is too large")
        masked = second & 0x80
        if masked:
            start += 4
        need(start + size)
        payload = bytes(self._buffer[start:start + size])
        if masked:
            payload = _mask(payload, bytes(self._buffer[start - 4:start]))
        del self._buffer[:start + size]
        return bool(first & 0x80), first & 0x0F, payload

    def recv(self, deadline):
        """Next whole text message, answering pings along the way."""
        while True:
            fin, opcode, payload = self._read_frame(deadline)
            if opcode == _PING:
                self._send_frame(_PONG, payload, deadline)
            elif opcode == _CLOSE:
                raise BrowserDown("the browser closed the WebSocket")
            elif opcode in (_CONT, _TEXT, _BINARY):
                self._parts.append(payload)
                self._parts_size += len(payload)
                if self._parts_size > MAX_MESSAGE:
                    raise CDPError("message is too large")
                if fin:
                    message, self._parts, self._parts_size = b"".join(self._parts), [], 0
                    return message.decode("utf-8", "replace")

    def close(self):
        with contextlib.suppress(CDPError):
            self._send_frame(_CLOSE, struct.pack("!H", 1000), time.monotonic() + 1)
        self.sock.close()


class Tab:
    def __init__(self, target_id, socket_):
        self.id = target_id
        self._ws = socket_
        self._next_id = 0
        self._loaded = set()     # (frameId, loaderId) that fired "load"
        self._statuses = []      # (frameId, HTTP status) of document responses

    def _send(self, method, params, deadline):
        self._next_id += 1
        self._ws.send(json.dumps({"id": self._next_id, "method": method, "params": params}), deadline)
        return self._next_id

    def _read(self, deadline):
        """Read one message, noting the events we care about."""
        message = json.loads(self._ws.recv(deadline))
        method, params = message.get("method"), message.get("params", {})
        if method == "Page.lifecycleEvent" and params.get("name") == "load":
            self._loaded.add((params.get("frameId"), params.get("loaderId")))
        elif method == "Network.responseReceived" and params.get("type") == "Document":
            self._statuses.append((params.get("frameId"), params["response"]["status"]))
        elif method == "Page.javascriptDialogOpening":
            # A dialog blocks the page; dismiss it (only ever our own tab).
            self._send("Page.handleJavaScriptDialog", {"accept": False}, deadline)
        elif method == "Inspector.targetCrashed":
            raise CDPError("the page crashed")
        return message

    def call(self, method, params=None, timeout=30, deadline=None):
        deadline = deadline or time.monotonic() + timeout
        wanted = self._send(method, params or {}, deadline)
        while True:
            message = self._read(deadline)
            if message.get("id") == wanted:
                if "error" in message:
                    raise CDPError(f"{method}: {message['error'].get('message')}")
                return message.get("result", {})

    def navigate(self, url, timeout=30):
        """Load url and wait for its load event. Returns the document's HTTP
        status, or None when there is none (data:, same-page anchors)."""
        deadline = time.monotonic() + timeout
        self.call("Page.enable", deadline=deadline)
        self.call("Network.enable", deadline=deadline)
        self.call("Page.setLifecycleEventsEnabled", {"enabled": True}, deadline=deadline)
        frame = self.call("Page.getFrameTree", deadline=deadline)["frameTree"]["frame"]
        self._loaded.clear()
        self._statuses.clear()

        def status():
            return next((code for owner, code in reversed(self._statuses) if owner == frame["id"]), None)

        try:
            result = self.call("Page.navigate", {"url": url}, deadline=deadline)
            if result.get("errorText"):
                # An error status with an empty body is reported as a net error.
                if (status() or 0) >= 400:
                    return status()
                raise NavigationError(f"{result['errorText']}: {url}")
            if result.get("loaderId"):  # absent for same-document navigation
                # Any new document counts: a script may redirect before "load".
                while not any(owner == frame["id"] and loader != frame.get("loaderId")
                              for owner, loader in self._loaded):
                    self._read(deadline)
        except PageTimeout as exc:
            exc.status = status()
            raise
        return status()

    def evaluate(self, expression, timeout=30):
        """Run JavaScript, awaiting promises; the value must be JSON-serialisable."""
        result = self.call("Runtime.evaluate",
                           {"expression": expression, "returnByValue": True, "awaitPromise": True}, timeout)
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text")
            raise CDPError(f"JavaScript error: {text}")
        return result["result"].get("value")


@contextlib.contextmanager
def _close_lock(base):
    # Two processes closing at once must not both think another tab remains.
    host, port = _address(base)
    path = os.path.join(tempfile.gettempdir(), f"scout-gate-cdp-{os.getuid()}-{port}.lock")
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _close_own(base, target_id):
    """Close the tab we opened, unless it is the last one (Chrome would exit)."""
    with _close_lock(base):
        ids = [row["id"] for row in list_tabs(base)]
        if target_id not in ids:
            return
        if len(ids) == 1:
            with contextlib.closing(_attach(base, target_id)) as socket_:
                Tab(target_id, socket_).call("Page.navigate", {"url": "about:blank"}, timeout=5)
            return
        _http(base, "GET", f"/json/close/{target_id}")
        for _ in range(40):  # closing is asynchronous
            if target_id not in [row["id"] for row in list_tabs(base)]:
                return
            time.sleep(0.05)


def _attach(base, target_id):
    # Built from our endpoint: the URL Chrome advertises may not be reachable
    # from outside its container.
    return WebSocket(*_address(base), f"/devtools/page/{target_id}")


@contextlib.contextmanager
def new_tab(base=None):
    """Open a blank tab; on exit close that tab and no other."""
    base = endpoint(base)
    target_id = json.loads(_http(base, "PUT", "/json/new?about:blank"))["id"]
    socket_ = None
    try:
        socket_ = _attach(base, target_id)
        yield Tab(target_id, socket_)
    finally:
        if socket_:
            socket_.close()
        # Cleanup must not hide the error that got us here.
        with contextlib.suppress(CDPError):
            _close_own(base, target_id)
