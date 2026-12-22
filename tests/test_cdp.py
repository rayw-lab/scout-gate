"""cdp.py against a local fake browser (HTTP and WebSocket on one port)."""

import base64
import hashlib
import json
import os
import socket
import socketserver
import struct
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scout_gate import cdp  # noqa: E402


def frame(payload, opcode=1, fin=True):
    size = len(payload)
    first = (0x80 if fin else 0) | opcode
    if size < 126:
        return struct.pack("!BB", first, size) + payload
    if size < 65536:
        return struct.pack("!BBH", first, 126, size) + payload
    return struct.pack("!BBQ", first, 127, size) + payload


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        request = self.rfile.readline().decode().split()
        headers = {}
        while (line := self.rfile.readline().decode().strip()):
            name, _, value = line.partition(":")
            headers[name.lower()] = value.strip()
        if not request:
            return
        method, path = request[0], request[1]
        browser = self.server.browser
        if headers.get("upgrade") == "websocket":
            return self.websocket(headers)
        if path == "/json/list":
            return self.reply(200, [{"id": i, "type": "page"} for i in browser.tabs]
                              + [{"id": "w1", "type": "service_worker"}])
        if path.startswith("/json/new"):
            if method != "PUT":
                return self.reply(405, "use PUT")
            browser.counter += 1
            browser.tabs.append(f"new{browser.counter}")
            return self.reply(200, {"id": browser.tabs[-1]})
        if path.startswith("/json/close/"):
            target = path.rsplit("/", 1)[1]
            browser.closed.append(target)
            browser.tabs.remove(target)
            return self.reply(200, "closing")
        return self.reply(404, "no")

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.wfile.write(f"HTTP/1.1 {status} X\r\nContent-Length: {len(data)}\r\n"
                         "Connection: close\r\n\r\n".encode() + data)

    def websocket(self, headers):
        browser = self.server.browser
        browser.origins.append(headers.get("origin"))
        accept = base64.b64encode(hashlib.sha1(
            (headers["sec-websocket-key"] + cdp._GUID).encode()).digest()).decode()
        # The first frame travels in the same packet as the handshake reply.
        self.wfile.write(f"HTTP/1.1 101 OK\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
                         + frame(json.dumps({"method": "Early.event"}).encode()))
        while True:
            message = self.read_client_frame()
            if message is None or message[0] == 8:
                return
            if message[0] == 10:
                browser.pongs.append(message[1])
                continue
            browser.script(self, json.loads(message[1]))

    def read_client_frame(self):
        head = self.rfile.read(2)
        if len(head) < 2:
            return None
        size = head[1] & 0x7F
        if size == 126:
            size = struct.unpack("!H", self.rfile.read(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", self.rfile.read(8))[0]
        if not head[1] & 0x80:
            self.server.browser.unmasked += 1
            return head[0] & 0x0F, self.rfile.read(size)
        key = self.rfile.read(4)
        return head[0] & 0x0F, cdp._mask(self.rfile.read(size), key)

    def send_json(self, value):
        self.wfile.write(frame(json.dumps(value).encode()))


def echo(handler, message):
    handler.send_json({"id": message["id"], "result": {"result": {"value": message["params"].get("expression")}}})


class FakeBrowser:
    def __init__(self):
        self.tabs, self.closed, self.pongs, self.origins = ["human"], [], [], []
        self.counter = self.unmasked = 0
        self.script = echo
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.browser = self
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class CDPTest(unittest.TestCase):
    def setUp(self):
        self.browser = FakeBrowser()
        self.addCleanup(self.browser.stop)

    def test_lists_pages_only(self):
        self.assertEqual([t["id"] for t in cdp.list_tabs(self.browser.url)], ["human"])

    def test_endpoint_from_environment(self):
        old = os.environ.get("SCOUT_GATE_CDP")
        os.environ["SCOUT_GATE_CDP"] = self.browser.url + "/"
        try:
            self.assertEqual(cdp.endpoint(), self.browser.url)
        finally:
            os.environ.pop("SCOUT_GATE_CDP") if old is None else os.environ.update(SCOUT_GATE_CDP=old)

    def test_closes_only_its_own_tab_even_on_error(self):
        with self.assertRaises(RuntimeError):
            with cdp.new_tab(self.browser.url) as tab:
                own = tab.id
                raise RuntimeError("boom")
        self.assertEqual(self.browser.closed, [own])
        self.assertEqual(self.browser.tabs, ["human"])

    def test_never_closes_the_last_tab(self):
        def script(handler, message):
            handler.server.browser.last_method = message["method"]
            handler.send_json({"id": message["id"], "result": {}})

        self.browser.script = script
        with cdp.new_tab(self.browser.url) as tab:
            self.browser.tabs.remove("human")  # someone closed every other tab
        self.assertEqual(self.browser.closed, [])
        self.assertEqual(self.browser.tabs, [tab.id])
        self.assertEqual(self.browser.last_method, "Page.navigate")

    def test_message_sizes_both_ways(self):
        with cdp.new_tab(self.browser.url) as tab:
            for size in (1, 200, 70_000, 3_000_000):
                self.assertEqual(tab.evaluate("x" * size), "x" * size)
        self.assertEqual(self.browser.unmasked, 0)
        self.assertEqual(self.browser.origins, [None])

    def test_fragments_with_ping_in_between(self):
        def script(handler, message):
            data = json.dumps({"id": message["id"], "result": {"result": {"value": "中文" * 100}}},
                              ensure_ascii=False).encode()
            # Split inside a multi-byte character, ping between the pieces.
            cut = data.index("中".encode()) + 1
            for part in (frame(data[:cut], 1, False), frame(b"hi", 9), frame(data[cut:-3], 0, False),
                         frame(data[-3:], 0, True)):
                handler.wfile.write(part)

        self.browser.script = script
        with cdp.new_tab(self.browser.url) as tab:
            self.assertEqual(tab.evaluate("1"), "中文" * 100)
            tab.evaluate("2")  # the pong has been read by the time this returns
        self.assertEqual(self.browser.pongs[0], b"hi")

    def test_timeout_in_mid_frame_keeps_the_stream_usable(self):
        def script(handler, message):
            data = frame(json.dumps({"id": message["id"], "result": {"result": {"value": message["id"]}}}).encode())
            handler.wfile.write(data[:5])
            time.sleep(0.4)
            handler.wfile.write(data[5:])

        self.browser.script = script
        with cdp.new_tab(self.browser.url) as tab:
            with self.assertRaises(cdp.PageTimeout):
                tab.evaluate("slow", timeout=0.1)
            self.assertEqual(tab.evaluate("again", timeout=5), 2)

    def test_events_do_not_extend_the_deadline(self):
        def script(handler, message):
            try:
                for _ in range(100):
                    handler.send_json({"method": "Noise.event"})
                    time.sleep(0.02)
            except OSError:
                pass

        self.browser.script = script
        started = time.monotonic()
        with cdp.new_tab(self.browser.url) as tab:
            with self.assertRaises(cdp.PageTimeout):
                tab.evaluate("1", timeout=0.2)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_navigate(self):
        def script(handler, message):
            method, reply = message["method"], {}
            if method == "Page.getFrameTree":
                reply = {"frameTree": {"frame": {"id": "F", "loaderId": "old"}}}
            if method == "Page.navigate":
                url = message["params"]["url"]
                if url == "http://down/":
                    reply = {"errorText": "net::ERR_NAME_NOT_RESOLVED"}
                else:
                    handler.send_json({"method": "Network.responseReceived", "params": {
                        "type": "Document", "frameId": "F", "response": {"status": 429}}})
                    reply = {"loaderId": "L", "frameId": "F"}
                    if url == "http://empty/":
                        reply["errorText"] = "net::ERR_HTTP_RESPONSE_CODE_FAILURE"
            handler.send_json({"id": message["id"], "result": reply})
            if method == "Page.navigate" and message["params"]["url"] == "http://ok/":
                handler.send_json({"method": "Page.lifecycleEvent",
                                   "params": {"name": "load", "frameId": "F", "loaderId": "L"}})

        self.browser.script = script
        with cdp.new_tab(self.browser.url) as tab:
            self.assertEqual(tab.navigate("http://ok/", 5), 429)
            self.assertEqual(tab.navigate("http://empty/", 5), 429)
            with self.assertRaises(cdp.NavigationError):
                tab.navigate("http://down/", 5)
            with self.assertRaises(cdp.PageTimeout) as caught:
                tab.navigate("http://never-loads/", 0.3)
            self.assertEqual(caught.exception.status, 429)

    def test_javascript_error(self):
        self.browser.script = lambda h, m: h.send_json(
            {"id": m["id"], "result": {"exceptionDetails": {"text": "Uncaught"}}})
        with cdp.new_tab(self.browser.url) as tab:
            with self.assertRaisesRegex(cdp.CDPError, "Uncaught"):
                tab.evaluate("nope")

    def test_browser_down(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{probe.getsockname()[1]}"
        with self.assertRaises(cdp.BrowserDown) as caught:
            cdp.list_tabs(url)
        self.assertEqual(caught.exception.error_code, "BROWSER_DOWN")
        with self.assertRaises(cdp.BrowserDown):
            with cdp.new_tab(url):
                pass


if __name__ == "__main__":
    unittest.main()
