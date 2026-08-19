from __future__ import annotations

import os
import socket
import subprocess
from unittest import mock

from acceptance.offline_guard import OfflineViolation


def expect_blocked(operation) -> None:
    try:
        operation()
    except OfflineViolation:
        return
    raise AssertionError("offline guard did not block the synthetic probe")


if os.environ.get("ACCEPTANCE_OFFLINE") != "1":
    raise SystemExit("offline mode was not installed")

expect_blocked(lambda: socket.create_connection(("192.0.2.1", 9)))
expect_blocked(lambda: subprocess.run(["SYNTHETIC-NOT-A-COMMAND"], check=False))
assert mock is not None
