#!/usr/bin/env python3
"""Forward a published container port to Chromium's loopback-only CDP socket.

Protocol-agnostic, so both the /json endpoints and WebSocket upgrades pass.
"""

import socket
import threading

LISTEN = ("0.0.0.0", 9223)
UPSTREAM = ("127.0.0.1", 9222)


def pipe(source, target):
    # Blocking sockets on purpose: sendall then waits for a slow reader. A
    # non-blocking relay drops the connection on large replies (screenshots).
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, target):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def pump(client):
    try:
        upstream = socket.create_connection(UPSTREAM, timeout=5)
    except OSError:
        client.close()
        return
    upstream.settimeout(None)
    with client, upstream:
        back = threading.Thread(target=pipe, args=(upstream, client), daemon=True)
        back.start()
        pipe(client, upstream)
        back.join()


def main():
    with socket.create_server(LISTEN, backlog=64) as server:
        while True:
            client, _ = server.accept()
            threading.Thread(target=pump, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
