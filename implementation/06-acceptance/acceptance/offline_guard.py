from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
from typing import Any, NoReturn


class OfflineViolation(RuntimeError):
    pass


def _blocked(operation: str) -> NoReturn:
    raise OfflineViolation(f"offline acceptance blocked operation: {operation}")


_OriginalSocket = socket.socket
_OriginalCreateConnection = socket.create_connection
_OriginalGetAddrInfo = socket.getaddrinfo


def _loopback_enabled() -> bool:
    return os.environ.get("ACCEPTANCE_LOOPBACK_ONLY") == "1"


def _loopback_host(host: object) -> str:
    if isinstance(host, bytes):
        try:
            host = host.decode("ascii", errors="strict")
        except UnicodeError:
            _blocked("non-ascii network host")
    if not isinstance(host, str):
        _blocked("non-numeric network host")
    normalized = host.strip("[]").split("%", 1)[0]
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        _blocked("dns or non-numeric network host")
    if not address.is_loopback:
        _blocked("non-loopback network host")
    return normalized


def _require_loopback(address: object, operation: str) -> None:
    if not _loopback_enabled():
        _blocked(operation)
    if not isinstance(address, tuple) or len(address) < 2:
        _blocked(operation)
    _loopback_host(address[0])


class _OfflineSocket(_OriginalSocket):
    def bind(self, address: object) -> None:
        _require_loopback(address, "socket.bind")
        super().bind(address)  # type: ignore[arg-type]

    def connect(self, address: object) -> None:
        _require_loopback(address, "socket.connect")
        super().connect(address)  # type: ignore[arg-type]

    def connect_ex(self, address: object) -> int:
        _require_loopback(address, "socket.connect_ex")
        return super().connect_ex(address)  # type: ignore[arg-type]

    def sendto(self, *args: object, **kwargs: object) -> int:
        if not args:
            _blocked("socket.sendto")
        _require_loopback(args[-1], "socket.sendto")
        return super().sendto(*args, **kwargs)  # type: ignore[misc]


def _offline_create_connection(
    address: tuple[Any, ...], *args: object, **kwargs: object
) -> _OriginalSocket:
    _require_loopback(address, "socket.create_connection")
    return _OriginalCreateConnection(address, *args, **kwargs)


def _offline_getaddrinfo(
    host: object, port: object, *args: object, **kwargs: object
) -> list[tuple[Any, ...]]:
    normalized = _loopback_host(host) if _loopback_enabled() else _blocked("socket.getaddrinfo")
    return _OriginalGetAddrInfo(normalized, port, *args, **kwargs)


def _offline_gethostbyname(host: object) -> str:
    return _loopback_host(host) if _loopback_enabled() else _blocked("socket.gethostbyname")


def _offline_gethostbyname_ex(host: object) -> tuple[str, list[str], list[str]]:
    normalized = (
        _loopback_host(host)
        if _loopback_enabled()
        else _blocked("socket.gethostbyname_ex")
    )
    return normalized, [], [normalized]


def _offline_gethostbyaddr(host: object) -> tuple[str, list[str], list[str]]:
    normalized = (
        _loopback_host(host)
        if _loopback_enabled()
        else _blocked("socket.gethostbyaddr")
    )
    return normalized, [], [normalized]


_OriginalPopen = subprocess.Popen


class _OfflinePopen(_OriginalPopen):
    """Preserve Popen as a type so standard-library subclasses still import."""

    def __init__(self, *args: object, **kwargs: object) -> NoReturn:
        _blocked("subprocess.Popen")


def install() -> None:
    """Install process-local network and child-process guards.

    This is defense in depth for Python acceptance adapters. Native binaries still
    require an externally provided network-disabled sandbox and are never started
    by this framework.
    """

    if os.environ.get("ACCEPTANCE_OFFLINE") != "1":
        return
    if getattr(socket, "_acceptance_offline_installed", False):
        return

    socket.socket = _OfflineSocket  # type: ignore[assignment]
    socket.create_connection = _offline_create_connection  # type: ignore[assignment]
    socket.getaddrinfo = _offline_getaddrinfo  # type: ignore[assignment]
    socket.gethostbyname = _offline_gethostbyname  # type: ignore[assignment]
    socket.gethostbyname_ex = _offline_gethostbyname_ex  # type: ignore[assignment]
    socket.gethostbyaddr = _offline_gethostbyaddr  # type: ignore[assignment]
    subprocess.Popen = _OfflinePopen
    subprocess.run = lambda *a, **k: _blocked("subprocess.run")  # type: ignore[assignment]
    subprocess.call = lambda *a, **k: _blocked("subprocess.call")  # type: ignore[assignment]
    subprocess.check_call = lambda *a, **k: _blocked("subprocess.check_call")  # type: ignore[assignment]
    subprocess.check_output = lambda *a, **k: _blocked("subprocess.check_output")  # type: ignore[assignment]
    os.system = lambda *a, **k: _blocked("os.system")  # type: ignore[assignment]
    os.popen = lambda *a, **k: _blocked("os.popen")  # type: ignore[assignment]
    setattr(socket, "_acceptance_offline_installed", True)
