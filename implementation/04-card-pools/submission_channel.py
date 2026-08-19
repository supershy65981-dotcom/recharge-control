"""Small persisted on/off gate for the public customer submission channel.

The state is non-sensitive and lives beside, but not inside, the credential
documents.  It deliberately owns no database object and performs no network
I/O.  A missing document preserves the pre-gate production behaviour (open),
while every malformed or unsafe document fails closed.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
import threading
from pathlib import Path


_DOCUMENT_VERSION = 1
_DOCUMENT_KIND = "customer_submission"
_DOCUMENT_NAME = "customer_submission.json"
_MAX_DOCUMENT_BYTES = 256


class SubmissionChannelStorageError(RuntimeError):
    """The channel state could not be replaced without weakening safety."""


class SubmissionChannelStore:
    """Atomic single-file state stored in the existing private config directory."""

    def __init__(self, directory: str | Path) -> None:
        path = Path(directory)
        if not path.is_absolute():
            raise SubmissionChannelStorageError("channel directory must be absolute")
        self._directory = path

    @property
    def path(self) -> Path:
        return self._directory / _DOCUMENT_NAME

    def load(self) -> bool:
        """Return the effective state; only a genuinely absent file defaults open."""

        try:
            if self._directory.exists() or self._directory.is_symlink():
                self._verify_directory(create=False)
            destination = self.path
            if destination.is_symlink():
                return False
            if not destination.exists():
                return True
            descriptor = self._open_readonly(destination)
            try:
                metadata = os.fstat(descriptor)
                self._verify_private_file(metadata)
                if metadata.st_size <= 0 or metadata.st_size > _MAX_DOCUMENT_BYTES:
                    return False
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    payload = stream.read(_MAX_DOCUMENT_BYTES + 1)
            finally:
                os.close(descriptor)
            if len(payload) > _MAX_DOCUMENT_BYTES:
                return False
            document = json.loads(payload.decode("utf-8", errors="strict"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, SubmissionChannelStorageError):
            return False
        return _decode(document)

    def save(self, enabled: bool) -> bool:
        """Durably replace the state before reporting the new effective value."""

        if type(enabled) is not bool:
            raise TypeError("channel enabled state must be boolean")
        try:
            self._verify_directory(create=True)
            destination = self.path
            if destination.is_symlink():
                raise SubmissionChannelStorageError(
                    "channel destination must not be a symlink"
                )
            if destination.exists():
                self._verify_private_file(destination.stat(follow_symlinks=False))
            payload = _encode(enabled)
            temporary = self._directory / (
                ".customer_submission." + secrets.token_hex(12) + ".tmp"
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
                raise
            self._fsync_directory()
        except (OSError, SubmissionChannelStorageError):
            raise SubmissionChannelStorageError(
                "channel state replacement failed"
            ) from None
        return enabled

    def _verify_directory(self, *, create: bool) -> None:
        if self._directory.is_symlink():
            raise SubmissionChannelStorageError("channel directory must not be a symlink")
        if not self._directory.exists():
            if not create:
                return
            try:
                self._directory.mkdir(mode=0o700, parents=False, exist_ok=False)
            except OSError:
                raise SubmissionChannelStorageError(
                    "channel directory is unavailable"
                ) from None
        metadata = self._directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(metadata.st_mode):
            raise SubmissionChannelStorageError("channel path must be a directory")
        if os.name == "posix" and (
            metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise SubmissionChannelStorageError(
                "channel directory permissions are unsafe"
            )

    @staticmethod
    def _verify_private_file(metadata: os.stat_result) -> None:
        if not stat.S_ISREG(metadata.st_mode):
            raise SubmissionChannelStorageError("channel document must be a regular file")
        if os.name == "posix" and (
            metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise SubmissionChannelStorageError(
                "channel document permissions are unsafe"
            )

    @staticmethod
    def _open_readonly(path: Path) -> int:
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        return os.open(path, flags)

    def _fsync_directory(self) -> None:
        if os.name != "posix" or not hasattr(os, "O_DIRECTORY"):
            return
        descriptor = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class PersistentSubmissionChannel:
    """One process-local view whose changes become visible only after persistence."""

    def __init__(self, store: SubmissionChannelStore) -> None:
        if not isinstance(store, SubmissionChannelStore):
            raise TypeError("a submission channel store is required")
        self._store = store
        self._enabled = store.load()
        self._lock = threading.Lock()

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        if type(enabled) is not bool:
            raise TypeError("channel enabled state must be boolean")
        with self._lock:
            try:
                persisted = self._store.save(enabled)
                if type(persisted) is not bool or persisted is not enabled:
                    raise SubmissionChannelStorageError(
                        "channel state replacement was not confirmed"
                    )
            except Exception:
                # An atomic replace can succeed before its directory fsync reports
                # failure.  The durable state is then uncertain, so keeping an old
                # in-memory `True` would reopen the public channel until restart.
                self._enabled = False
                raise
            self._enabled = persisted
            return self._enabled

    def __repr__(self) -> str:
        return f"PersistentSubmissionChannel(enabled={self.is_enabled()!r})"


def _encode(enabled: bool) -> bytes:
    payload = {
        "version": _DOCUMENT_VERSION,
        "kind": _DOCUMENT_KIND,
        "enabled": enabled,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    if len(encoded) > _MAX_DOCUMENT_BYTES:
        raise SubmissionChannelStorageError("channel document is too large")
    return encoded


def _decode(document: object) -> bool:
    if (
        type(document) is not dict
        or frozenset(document) != frozenset(("version", "kind", "enabled"))
        or type(document.get("version")) is not int
        or document.get("version") != _DOCUMENT_VERSION
        or type(document.get("kind")) is not str
        or document.get("kind") != _DOCUMENT_KIND
        or type(document.get("enabled")) is not bool
    ):
        return False
    return document["enabled"]


__all__ = [
    "PersistentSubmissionChannel",
    "SubmissionChannelStorageError",
    "SubmissionChannelStore",
]
