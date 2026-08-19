"""Linux-safe credential files outside the five business tables."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Union


_DOCUMENT_VERSION = 1
_MAX_DOCUMENT_BYTES = 16_384
_KINDS = frozenset(("yika", "cat", "wecom"))
_WECOM_CORP_ID = re.compile(r"ww[A-Za-z0-9_-]{1,126}")
_WECOM_AGENT_ID = re.compile(r"[1-9][0-9]{0,19}")
_WECOM_RECIPIENT = re.compile(r"(?:@all|[A-Za-z0-9_.@-]+(?:\|[A-Za-z0-9_.@-]+)*)")
_PROXY_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.:-]{0,251}[A-Za-z0-9])?")
YIKA_CONNECT_PROXY_HOST = (
    os.environ.get("YIKA_CONNECT_PROXY_HOST", "proxy.invalid").strip().casefold().rstrip(".")
    or "proxy.invalid"
)
_FORBIDDEN_WECOM_PROXIES = frozenset((YIKA_CONNECT_PROXY_HOST,))


class CredentialValidationError(ValueError):
    """A credential document does not match the fixed local contract."""


class CredentialStorageError(RuntimeError):
    """A credential file cannot be handled without weakening protection."""


class CredentialStorageUncertain(CredentialStorageError):
    """The atomic replace completed but its durable result is not confirmed."""


@dataclass(frozen=True, slots=True)
class CredentialStatus:
    kind: str
    configured: bool
    enabled: bool


@dataclass(frozen=True, slots=True, repr=False)
class YikaCredentials:
    key_id: str
    secret: str
    enabled: bool = False

    def __post_init__(self) -> None:
        _secret_text(self.key_id, "YIKA key id", 256)
        _secret_text(self.secret, "YIKA secret", 4096)
        _boolean(self.enabled, "YIKA enabled")


@dataclass(frozen=True, slots=True, repr=False)
class CatCredentials:
    api_key: str
    enabled: bool = False

    def __post_init__(self) -> None:
        _secret_text(self.api_key, "CAT API key", 4096)
        _boolean(self.enabled, "CAT enabled")


@dataclass(frozen=True, slots=True, repr=False)
class WeComCredentials:
    corp_id: str
    agent_id: str
    secret: str
    recipient: str
    proxy_host: str = ""
    proxy_port: int = 0
    enabled: bool = False

    def __post_init__(self) -> None:
        if type(self.corp_id) is not str or _WECOM_CORP_ID.fullmatch(self.corp_id) is None:
            raise CredentialValidationError("WeCom Corp ID is invalid")
        if type(self.agent_id) is not str or _WECOM_AGENT_ID.fullmatch(self.agent_id) is None:
            raise CredentialValidationError("WeCom Agent ID is invalid")
        _secret_text(self.secret, "WeCom secret", 4096)
        if (
            type(self.recipient) is not str
            or len(self.recipient) > 500
            or _WECOM_RECIPIENT.fullmatch(self.recipient) is None
        ):
            raise CredentialValidationError("WeCom recipient is invalid")
        if self.proxy_host:
            if (
                type(self.proxy_host) is not str
                or _PROXY_HOST.fullmatch(self.proxy_host) is None
                or self.proxy_host.casefold() in _FORBIDDEN_WECOM_PROXIES
            ):
                raise CredentialValidationError("WeCom CONNECT proxy is invalid")
            if type(self.proxy_port) is not int or not 1 <= self.proxy_port <= 65535:
                raise CredentialValidationError("WeCom CONNECT proxy port is invalid")
        elif self.proxy_port != 0:
            raise CredentialValidationError("WeCom proxy host is required")
        _boolean(self.enabled, "WeCom enabled")


CredentialDocument = Union[YikaCredentials, CatCredentials, WeComCredentials]


class CredentialStore:
    """Atomic service-user credential files with no database fallback."""

    def __init__(self, directory: str | Path) -> None:
        path = Path(directory)
        if not path.is_absolute():
            raise CredentialStorageError("credential directory must be absolute")
        self._directory = path

    @property
    def directory(self) -> Path:
        return self._directory

    def status(self, kind: str) -> CredentialStatus:
        document = self.load(kind)
        return CredentialStatus(
            _kind(kind),
            configured=document is not None,
            enabled=False if document is None else document.enabled,
        )

    def load(self, kind: str) -> CredentialDocument | None:
        normalized = _kind(kind)
        path = self._path(normalized)
        if not path.exists():
            return None
        self._verify_directory(create=False)
        descriptor = self._open_readonly(path)
        try:
            metadata = os.fstat(descriptor)
            self._verify_private_file(metadata)
            if metadata.st_size <= 0 or metadata.st_size > _MAX_DOCUMENT_BYTES:
                raise CredentialStorageError("credential document size is invalid")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                payload = stream.read(_MAX_DOCUMENT_BYTES + 1)
        finally:
            os.close(descriptor)
        try:
            document = json.loads(payload.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise CredentialStorageError("credential document is invalid") from None
        return _decode(normalized, document)

    def save(self, kind: str, document: CredentialDocument) -> CredentialStatus:
        normalized = _kind(kind)
        _require_document(normalized, document)
        self._verify_directory(create=True)
        destination = self._path(normalized)
        if destination.is_symlink():
            raise CredentialStorageError("credential destination must not be a symlink")
        if destination.exists():
            existing = destination.stat(follow_symlinks=False)
            self._verify_private_file(existing)
        payload = _encode(normalized, document)
        temporary = self._directory / (
            "." + normalized + "." + secrets.token_hex(12) + ".tmp"
        )
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor: int | None = None
        try:
            descriptor = os.open(temporary, flags, 0o600)
            with os.fdopen(descriptor, "wb", closefd=False) as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(descriptor)
            os.close(descriptor)
            descriptor = None
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        except Exception:
            if descriptor is not None:
                os.close(descriptor)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise CredentialStorageError("credential replacement failed") from None
        try:
            self._fsync_directory()
        except Exception:
            raise CredentialStorageUncertain(
                "credential replacement durability is uncertain"
            ) from None
        return CredentialStatus(normalized, True, document.enabled)

    def set_enabled(self, kind: str, enabled: bool) -> CredentialStatus:
        normalized = _kind(kind)
        _boolean(enabled, "credential enabled")
        document = self.load(normalized)
        if document is None:
            raise CredentialStorageError("credential is not configured")
        return self.save(normalized, replace(document, enabled=enabled))

    def _path(self, kind: str) -> Path:
        return self._directory / (kind + ".json")

    def _verify_directory(self, *, create: bool) -> None:
        if self._directory.is_symlink():
            raise CredentialStorageError("credential directory must not be a symlink")
        if not self._directory.exists():
            if not create:
                return
            try:
                self._directory.mkdir(mode=0o700, parents=False, exist_ok=False)
            except OSError:
                raise CredentialStorageError("credential directory is unavailable") from None
        metadata = self._directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
            raise CredentialStorageError("credential path must be a directory")
        if os.name == "posix":
            if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
                raise CredentialStorageError("credential directory permissions are unsafe")

    @staticmethod
    def _open_readonly(path: Path) -> int:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            return os.open(path, flags)
        except OSError:
            raise CredentialStorageError("credential document is unavailable") from None

    @staticmethod
    def _verify_private_file(metadata: os.stat_result) -> None:
        if not stat.S_ISREG(metadata.st_mode):
            raise CredentialStorageError("credential document must be a regular file")
        if os.name == "posix":
            if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
                raise CredentialStorageError("credential document permissions are unsafe")

    def _fsync_directory(self) -> None:
        if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
            return
        descriptor = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _kind(value: object) -> str:
    if type(value) is not str or value not in _KINDS:
        raise CredentialValidationError("credential kind is invalid")
    return value


def _boolean(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise CredentialValidationError(field_name + " must be boolean")
    return value


def _secret_text(value: object, field_name: str, maximum: int) -> str:
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise CredentialValidationError(field_name + " is invalid")
    return value


def _require_document(kind: str, document: object) -> None:
    expected = {
        "yika": YikaCredentials,
        "cat": CatCredentials,
        "wecom": WeComCredentials,
    }[kind]
    if type(document) is not expected:
        raise CredentialValidationError("credential document type is invalid")


def _encode(kind: str, document: CredentialDocument) -> bytes:
    values = asdict(document)
    payload = {"version": _DOCUMENT_VERSION, "kind": kind, **values}
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(encoded) > _MAX_DOCUMENT_BYTES:
        raise CredentialValidationError("credential document is too large")
    return encoded


def _decode(kind: str, value: object) -> CredentialDocument:
    if type(value) is not dict or value.get("version") != _DOCUMENT_VERSION or value.get("kind") != kind:
        raise CredentialStorageError("credential document is invalid")
    fields = dict(value)
    fields.pop("version", None)
    fields.pop("kind", None)
    constructors = {
        "yika": (YikaCredentials, frozenset(("key_id", "secret", "enabled"))),
        "cat": (CatCredentials, frozenset(("api_key", "enabled"))),
        "wecom": (
            WeComCredentials,
            frozenset(
                (
                    "corp_id",
                    "agent_id",
                    "secret",
                    "recipient",
                    "proxy_host",
                    "proxy_port",
                    "enabled",
                )
            ),
        ),
    }
    constructor, expected = constructors[kind]
    if frozenset(fields) != expected:
        raise CredentialStorageError("credential document fields are invalid")
    try:
        return constructor(**fields)
    except (TypeError, CredentialValidationError):
        raise CredentialStorageError("credential document is invalid") from None


__all__ = [
    "CatCredentials",
    "CredentialStatus",
    "CredentialStorageError",
    "CredentialStorageUncertain",
    "CredentialStore",
    "CredentialValidationError",
    "YIKA_CONNECT_PROXY_HOST",
    "WeComCredentials",
    "YikaCredentials",
]
