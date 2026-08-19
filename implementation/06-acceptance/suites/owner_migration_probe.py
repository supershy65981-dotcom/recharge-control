from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


def _schema_sha256(connection: sqlite3.Connection) -> str:
    rows = connection.execute(
        "SELECT type, name, tbl_name, COALESCE(sql, '') FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name, tbl_name"
    ).fetchall()
    encoded = "\n".join("\x1f".join(str(value) for value in row) for row in rows)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest().upper()


def _assert_clean(connection: sqlite3.Connection) -> None:
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def _group_01(root: Path, work_root: Path) -> dict[str, object]:
    sys.path.insert(0, str(root))
    from cdk_domain import CdkDomain, SCHEMA_VERSIONS  # type: ignore

    database = work_root / "group-01-migration.sqlite3"
    with CdkDomain(database) as domain:
        domain.initialize()
        domain.initialize()
    connection = sqlite3.connect(database)
    try:
        first_schema = _schema_sha256(connection)
        versions = tuple(
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        )
        assert versions == tuple(sorted(SCHEMA_VERSIONS))
        _assert_clean(connection)
    finally:
        connection.close()

    restored = work_root / "group-01-restored.sqlite3"
    shutil.copyfile(database, restored)
    with CdkDomain(restored) as domain:
        domain.initialize()
    connection = sqlite3.connect(restored)
    try:
        assert _schema_sha256(connection) == first_schema
        assert tuple(
            row[0]
            for row in connection.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ) == versions
        _assert_clean(connection)
    finally:
        connection.close()

    material = (root / "FORWARD_REPAIR.md").read_text(encoding="utf-8")
    assert "append-only repair version" in material
    assert "verified backup" in material
    return {
        "group": "01",
        "owner_declared_migration_versions": list(versions),
        "idempotent_initialize": "PASS",
        "backup_restore": "PASS",
        "forward_repair_material": "PASS",
        "final_schema_sha256": first_schema,
    }


def _group_03(root: Path, work_root: Path) -> dict[str, object]:
    sys.path.insert(0, str(root))
    import order_queue  # type: ignore

    database = work_root / "group-03-migration.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(order_queue._SCHEMA_V1)
        connection.executemany(
            "INSERT INTO order_queue_schema_migrations(version, name, applied_at) "
            "VALUES (?, ?, '2026-08-08T00:00:00.000Z')",
            [(1, "initial_order_queue_domain"), (2, "add_opaque_resource_ref")],
        )
        connection.execute(
            "INSERT INTO processing_orders("
            "processing_order_ref, category, original_global_seq, dispatch_seq, "
            "status, version, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "synthetic-migration-order",
                "plus",
                1,
                1,
                "waiting_resource",
                1,
                "2026-08-08T00:00:00.000Z",
                "2026-08-08T00:00:00.000Z",
            ),
        )
        connection.execute(
            "UPDATE order_queue_sequence SET current_value = 1 "
            "WHERE sequence_name = 'global_dispatch'"
        )
        connection.execute(
            "INSERT INTO order_state_audit("
            "processing_order_ref, request_id, action, from_status, to_status, "
            "old_dispatch_seq, new_dispatch_seq, details_json, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "synthetic-migration-order",
                "synthetic-resource-request",
                "resource_unavailable",
                "queued",
                "waiting_resource",
                1,
                1,
                "{}",
                "2026-08-08T00:00:00.000Z",
            ),
        )
        connection.commit()
        forward = (
            root / "migrations" / "003_add_resource_request_id.forward-repair.sql"
        ).read_text(encoding="utf-8")
        rollback = (
            root / "migrations" / "003_add_resource_request_id.rollback.sql"
        ).read_text(encoding="utf-8")

        connection.executescript(forward)
        first_request = connection.execute(
            "SELECT resource_request_id FROM processing_orders "
            "WHERE processing_order_ref = 'synthetic-migration-order'"
        ).fetchone()[0]
        assert first_request == "synthetic-resource-request"
        assert connection.execute(
            "SELECT COUNT(*) FROM order_queue_schema_migrations WHERE version = 3"
        ).fetchone()[0] == 1
        _assert_clean(connection)

        connection.executescript(rollback)
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(processing_orders)")
        }
        assert "resource_request_id" not in columns
        assert connection.execute(
            "SELECT resource_request_id FROM order_queue_v3_resource_request_rollback "
            "WHERE processing_order_ref = 'synthetic-migration-order'"
        ).fetchone()[0] == first_request
        _assert_clean(connection)

        connection.executescript(forward)
        restored_request = connection.execute(
            "SELECT resource_request_id FROM processing_orders "
            "WHERE processing_order_ref = 'synthetic-migration-order'"
        ).fetchone()[0]
        assert restored_request == first_request
        _assert_clean(connection)
    finally:
        connection.close()

    queue = order_queue.OrderQueue(database)
    queue.migrate()
    queue.migrate()
    connection = sqlite3.connect(database)
    try:
        versions = {
            row[0]
            for row in connection.execute(
                "SELECT version FROM order_queue_schema_migrations"
            )
        }
        assert {1, 2, 3, 4}.issubset(versions)
        _assert_clean(connection)
        final_schema = _schema_sha256(connection)
    finally:
        connection.close()
    return {
        "group": "03",
        "forward_repair": "PASS",
        "rollback": "PASS",
        "embedded_migration": "PASS",
        "final_schema_sha256": final_schema,
    }


def _group_04(root: Path, work_root: Path) -> dict[str, object]:
    sys.path.insert(0, str(root))
    from card_pool_domain import CardPoolDomain  # type: ignore

    database = work_root / "group-04-migration.sqlite3"
    with CardPoolDomain.open(database) as domain:
        domain.apply_migrations()
    connection = sqlite3.connect(database)
    try:
        first_schema = _schema_sha256(connection)
        first_versions = connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY rowid"
        ).fetchall()
        assert first_versions
        assert all(version and checksum for version, checksum in first_versions)
        _assert_clean(connection)
    finally:
        connection.close()

    with CardPoolDomain.open(database) as domain:
        domain.apply_migrations()
    connection = sqlite3.connect(database)
    try:
        assert _schema_sha256(connection) == first_schema
        assert connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY rowid"
        ).fetchall() == first_versions
        _assert_clean(connection)
    finally:
        connection.close()

    restored = work_root / "group-04-restored.sqlite3"
    shutil.copyfile(database, restored)
    with CardPoolDomain.open(restored) as domain:
        domain.apply_migrations()
    connection = sqlite3.connect(restored)
    try:
        assert _schema_sha256(connection) == first_schema
        _assert_clean(connection)
    finally:
        connection.close()

    material = (root / "migrations" / "FORWARD_REPAIR_DRILL.md").read_text(
        encoding="utf-8"
    )
    assert "append-only `006`" in material
    assert "backup" in material.casefold()
    return {
        "group": "04",
        "migration_sequence": "PASS",
        "idempotent_reapply": "PASS",
        "backup_restore": "PASS",
        "forward_repair_material": "PASS",
        "migration_count": len(first_versions),
        "final_schema_sha256": first_schema,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=("01", "03", "04"), required=True)
    parser.add_argument("--root", required=True)
    arguments = parser.parse_args()

    root = Path(arguments.root).resolve(strict=True)
    work_root = Path(os.environ["ACCEPTANCE_WORK_ROOT"]).resolve(strict=True)
    root.relative_to(work_root)
    with tempfile.TemporaryDirectory(dir=work_root) as value:
        temporary = Path(value)
        if arguments.group == "01":
            result = _group_01(root, temporary)
        elif arguments.group == "03":
            result = _group_03(root, temporary)
        else:
            result = _group_04(root, temporary)
    json.dump(result, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
