from __future__ import annotations

import os
import socket
import subprocess
import threading

from acceptance.offline_guard import OfflineViolation


def expect_blocked(operation) -> None:
    try:
        operation()
    except OfflineViolation:
        return
    raise AssertionError("loopback-only guard allowed a forbidden operation")


if os.environ.get("ACCEPTANCE_OFFLINE") != "1":
    raise SystemExit("offline mode was not installed")
if os.environ.get("ACCEPTANCE_LOOPBACK_ONLY") != "1":
    raise SystemExit("loopback-only mode was not installed")

server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.bind(("127.0.0.1", 0))
server.listen(1)
received: list[bytes] = []


def accept_once() -> None:
    connection, _address = server.accept()
    with connection:
        received.append(connection.recv(4))
        connection.sendall(b"PONG")


thread = threading.Thread(target=accept_once)
thread.start()
try:
    with socket.create_connection(server.getsockname(), timeout=5) as client:
        client.sendall(b"PING")
        assert client.recv(4) == b"PONG"
finally:
    server.close()
    thread.join(timeout=5)

assert not thread.is_alive()
assert received == [b"PING"]
expect_blocked(lambda: socket.create_connection(("192.0.2.1", 9), timeout=1))
expect_blocked(lambda: socket.getaddrinfo("example.invalid", 443))
expect_blocked(lambda: socket.socket().bind(("0.0.0.0", 0)))
expect_blocked(lambda: subprocess.run(["SYNTHETIC-NOT-A-COMMAND"], check=False))
