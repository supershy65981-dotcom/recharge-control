from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from .constants import ROOT
from .guards import BoundaryViolation, ensure_within, has_reparse_component


FORBIDDEN_SQL = re.compile(
    r"\b(ATTACH|DETACH)\b|\bVACUUM\s+INTO\b|\bload_extension\b|"
    r"\bPRAGMA\s+(?:writable_schema|temp_store_directory|data_store_directory)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class MigrationRehearsal:
    name: str
    status: str
    first_schema_sha256: str | None
    reapplied_schema_sha256: str | None
    recovered_schema_sha256: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_sql(path: Path, roots: Sequence[Path]) -> str:
    safe = ensure_within(path, roots)
    owner_root = next(
        root for root in roots if _is_within(safe, root.resolve(strict=True))
    )
    if safe.suffix.casefold() != ".sql":
        raise BoundaryViolation("migration rehearsal accepts SQLite SQL only")
    if has_reparse_component(safe, owner_root):
        raise BoundaryViolation("migration SQL cannot be linked")
    if safe.stat().st_size > 2 * 1024 * 1024:
        raise BoundaryViolation("migration SQL exceeds 2 MiB")
    value = safe.read_text(encoding="utf-8", errors="strict")
    if FORBIDDEN_SQL.search(value):
        raise BoundaryViolation("migration SQL contains a forbidden filesystem primitive")
    return value


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _schema_sha256(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name, tbl_name"
    ).fetchall()
    encoded = "\n".join("\x1f".join(str(value) for value in row) for row in rows)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest().upper()


def rehearse_sqlite_pair(
    name: str,
    up_path: Path,
    down_path: Path | None,
    *,
    approved_roots: Sequence[Path],
    work_root: Path | None = None,
) -> MigrationRehearsal:
    """Exercise a declared pair only against a new 06-local SQLite database."""

    if down_path is None:
        return MigrationRehearsal(
            name,
            "PENDING",
            None,
            None,
            None,
            "owner-approved reverse SQL or forward-repair executable is absent",
        )
    up_sql = _read_sql(up_path, approved_roots)
    down_sql = _read_sql(down_path, approved_roots)
    work_root = (work_root or ROOT / ".work").resolve(strict=True)
    if not _is_within(work_root, ROOT.resolve(strict=True)):
        raise BoundaryViolation("migration work root must remain inside 06")
    database_path = work_root / f"migration-{uuid.uuid4().hex}.sqlite3"
    if database_path.exists():
        raise BoundaryViolation("migration database must not pre-exist")

    connection: sqlite3.Connection | None = None
    first = reapplied = recovered = None
    try:
        connection = sqlite3.connect(database_path)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(up_sql)
        first = _schema_sha256(connection)
        connection.executescript(up_sql)
        reapplied = _schema_sha256(connection)
        if first != reapplied:
            return MigrationRehearsal(
                name,
                "FAIL",
                first,
                reapplied,
                None,
                "forward migration is not schema-idempotent",
            )
        connection.executescript(down_sql)
        connection.executescript(up_sql)
        recovered = _schema_sha256(connection)
        status = "PASS" if recovered == first else "FAIL"
        detail = (
            "forward, reapply, recovery, and reapply schemas agree"
            if status == "PASS"
            else "recovered schema differs from the first forward schema"
        )
        return MigrationRehearsal(name, status, first, reapplied, recovered, detail)
    except (OSError, UnicodeError, sqlite3.DatabaseError) as exc:
        return MigrationRehearsal(
            name,
            "FAIL",
            first,
            reapplied,
            recovered,
            f"isolated SQLite rehearsal failed: {type(exc).__name__}",
        )
    finally:
        if connection is not None:
            connection.close()
        database_path.unlink(missing_ok=True)
