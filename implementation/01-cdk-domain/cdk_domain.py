from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, TypeAlias


CATEGORIES = ("plus", "pro_5x", "pro_20x")
STATUSES = ("available", "locked", "issued", "submitted", "redeemed", "disabled")
SCHEMA_VERSIONS = ("001_cdk_domain", "002_cdk_domain_hardening")
TimeInput: TypeAlias = datetime | int | float


class CdkDomainError(Exception):
    """Base exception for expected domain failures."""


class InvalidCategory(CdkDomainError):
    pass


class InvalidStatus(CdkDomainError):
    pass


class InvalidCode(CdkDomainError):
    pass


class InvalidDeadline(CdkDomainError):
    pass


class DuplicateCode(CdkDomainError):
    pass


class CdkNotFound(CdkDomainError):
    pass


class OrderNotFound(CdkDomainError):
    pass


class OutOfStock(CdkDomainError):
    pass


class InvalidState(CdkDomainError):
    pass


class IdempotencyConflict(CdkDomainError):
    pass


class LockNotExpired(CdkDomainError):
    pass


class SchemaConflict(CdkDomainError):
    pass


@dataclass(frozen=True, slots=True)
class CdkListItem:
    id: int
    category: str
    status: str
    origin: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class LockResult:
    store_order_ref: str
    cdk_id: int
    category: str
    lock_state: str
    cdk_status: str
    lock_deadline: str


@dataclass(frozen=True, slots=True)
class IssueResult:
    store_order_ref: str
    cdk_id: int
    category: str
    status: str
    code: str
    issued_at: str


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    processing_order_ref: str
    cdk_id: int
    category: str
    status: str
    submitted_at: str


@dataclass(frozen=True, slots=True)
class RedemptionResult:
    processing_order_ref: str
    cdk_id: int
    category: str
    status: str
    redeemed_at: str


@dataclass(frozen=True, slots=True)
class InventoryDTO:
    category: str
    available: int
    locked: int
    issued: int
    submitted: int
    redeemed: int
    disabled: int
    total: int


@dataclass(frozen=True, slots=True)
class PageDTO:
    items: tuple[CdkListItem, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class _SchemaBlueprint:
    objects: dict[tuple[str, str], str]
    columns: dict[str, tuple[tuple[object, ...], ...]]
    unique_indexes: dict[str, tuple[tuple[object, ...], ...]]
    foreign_keys: dict[str, tuple[tuple[object, ...], ...]]
    tables: tuple[str, ...]
    trigger_tables: dict[str, str]


def _normalize_code(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidCode("CDK must be a string")
    normalized = value.strip()
    if not normalized:
        raise InvalidCode("CDK must not be empty")
    if "\x00" in normalized:
        raise InvalidCode("CDK must not contain NUL")
    return normalized


def _validate_category(category: str) -> str:
    if category not in CATEGORIES:
        raise InvalidCategory(f"unsupported category: {category!r}")
    return category


def _validate_status(status: str | None) -> str | None:
    if status is not None and status not in STATUSES:
        raise InvalidStatus(f"unsupported status: {status!r}")
    return status


def _require_ref(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _as_utc(value: TimeInput | None = None) -> datetime:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    result = value or datetime.now(timezone.utc)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return result.astimezone(timezone.utc)


def _timestamp(value: TimeInput | None = None) -> str:
    return _as_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


class CdkDomain:
    """SQLite-backed CDK lifecycle domain with no network or browser dependencies."""

    def __init__(self, db_path: str | Path, *, timeout_seconds: float = 5.0) -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(
            self.db_path,
            timeout=timeout_seconds,
            isolation_level=None,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA recursive_triggers = ON")
        self._connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")

    def __enter__(self) -> CdkDomain:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        self._connection.close()

    def initialize(self) -> None:
        migration_path = Path(__file__).with_name("migration.sql")
        migration_sql = migration_path.read_text(encoding="utf-8")
        if self._connection.in_transaction:
            raise CdkDomainError("cannot initialize during an active transaction")

        expected_schema = self._expected_schema(migration_sql)
        try:
            self._connection.executescript(migration_sql)
            self._validate_schema(expected_schema)
            self._backfill_operation_results()
            self._validate_operation_results()

            applied_at = _timestamp()
            for version in SCHEMA_VERSIONS:
                self._connection.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at)
                    SELECT ?, ?
                    WHERE NOT EXISTS (
                        SELECT 1 FROM schema_migrations
                        WHERE version = ? COLLATE BINARY
                    )
                    """,
                    (version, applied_at, version),
                )
            self._connection.commit()
        except BaseException:
            self._rollback_active_transaction()
            raise

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._connection.commit()
        except BaseException:
            self._rollback_active_transaction()
            raise

    def _rollback_active_transaction(self) -> None:
        if self._connection.in_transaction:
            self._connection.rollback()

    @classmethod
    def _expected_schema(cls, migration_sql: str) -> _SchemaBlueprint:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA recursive_triggers = ON")
        try:
            connection.executescript(migration_sql)
            return cls._schema_blueprint(connection)
        finally:
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    @classmethod
    def _schema_blueprint(
        cls,
        connection: sqlite3.Connection,
        table_names: tuple[str, ...] | None = None,
    ) -> _SchemaBlueprint:
        schema_rows = connection.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_schema
            WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL
            """
        ).fetchall()
        objects = {
            (str(row["type"]), str(row["name"])): cls._normalize_schema_sql(
                str(row["sql"])
            )
            for row in schema_rows
        }
        if table_names is None:
            tables = tuple(
                sorted(
                    str(row["name"])
                    for row in schema_rows
                    if row["type"] == "table"
                )
            )
        else:
            tables = table_names

        columns: dict[str, tuple[tuple[object, ...], ...]] = {}
        unique_indexes: dict[str, tuple[tuple[object, ...], ...]] = {}
        foreign_keys: dict[str, tuple[tuple[object, ...], ...]] = {}
        for table in tables:
            quoted = cls._quote_identifier(table)
            columns[table] = tuple(
                tuple(row)[1:]
                for row in connection.execute(f"PRAGMA table_info({quoted})")
            )

            unique_entries: list[tuple[object, ...]] = []
            for index in connection.execute(f"PRAGMA index_list({quoted})"):
                if not int(index["unique"]):
                    continue
                index_name = str(index["name"])
                quoted_index = cls._quote_identifier(index_name)
                index_columns = tuple(
                    str(row["name"])
                    for row in connection.execute(
                        f"PRAGMA index_info({quoted_index})"
                    )
                )
                unique_entries.append(
                    (
                        index_columns,
                        str(index["origin"]),
                        int(index["partial"]),
                    )
                )
            unique_indexes[table] = tuple(sorted(unique_entries, key=repr))
            foreign_keys[table] = tuple(
                tuple(row)
                for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")
            )

        trigger_tables = {
            str(row["name"]): str(row["tbl_name"])
            for row in schema_rows
            if row["type"] == "trigger"
        }
        return _SchemaBlueprint(
            objects,
            columns,
            unique_indexes,
            foreign_keys,
            tables,
            trigger_tables,
        )

    @staticmethod
    def _normalize_schema_sql(sql: str) -> str:
        normalized: list[str] = []
        quote_end: str | None = None
        index = 0
        while index < len(sql):
            character = sql[index]
            if quote_end is not None:
                normalized.append(character)
                if character == quote_end:
                    if (
                        quote_end in {"'", '"', "`"}
                        and index + 1 < len(sql)
                        and sql[index + 1] == quote_end
                    ):
                        normalized.append(sql[index + 1])
                        index += 1
                    else:
                        quote_end = None
            elif character.isspace():
                pass
            elif character == "[":
                normalized.append(character)
                quote_end = "]"
            elif character in {"'", '"', "`"}:
                normalized.append(character)
                quote_end = character
            else:
                normalized.append(character.casefold())
            index += 1
        return "".join(normalized)

    @staticmethod
    def _quote_identifier(identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    def _validate_schema(self, expected: _SchemaBlueprint) -> None:
        actual = self._schema_blueprint(self._connection, expected.tables)
        for key, expected_sql in expected.objects.items():
            if actual.objects.get(key) != expected_sql:
                object_type, name = key
                raise SchemaConflict(
                    f"incompatible {object_type} definition: {name}"
                )

        expected_triggers = {
            name for object_type, name in expected.objects if object_type == "trigger"
        }
        for name, table in actual.trigger_tables.items():
            if table in expected.tables and name not in expected_triggers:
                raise SchemaConflict(f"unexpected trigger on CDK schema: {name}")

        for table in expected.tables:
            if actual.columns[table] != expected.columns[table]:
                raise SchemaConflict(f"incompatible columns: {table}")
            if actual.unique_indexes[table] != expected.unique_indexes[table]:
                raise SchemaConflict(f"incompatible unique constraints: {table}")
            if actual.foreign_keys[table] != expected.foreign_keys[table]:
                raise SchemaConflict(f"incompatible foreign keys: {table}")

        categories = tuple(
            (str(row["category"]), int(row["ordinal"]))
            for row in self._connection.execute(
                "SELECT category, ordinal FROM cdk_categories ORDER BY ordinal"
            )
        )
        if categories != tuple((category, index + 1) for index, category in enumerate(CATEGORIES)):
            raise SchemaConflict("fixed CDK categories do not match the canonical schema")

        migration_versions = {
            str(row["version"])
            for row in self._connection.execute(
                "SELECT version FROM schema_migrations"
            )
        }
        unknown_versions = migration_versions.difference(SCHEMA_VERSIONS)
        if unknown_versions:
            raise SchemaConflict("database contains an unsupported migration version")

        for table in expected.tables:
            quoted = self._quote_identifier(table)
            if self._connection.execute(
                f"PRAGMA foreign_key_check({quoted})"
            ).fetchone() is not None:
                raise SchemaConflict(f"foreign key violation in CDK table: {table}")

        seen_casefolds: set[str] = set()
        for row in self._connection.execute(
            "SELECT code, code_casefold FROM cdk_codes"
        ):
            code = str(row["code"])
            code_casefold = str(row["code_casefold"])
            if code.strip() != code or not code or "\x00" in code:
                raise SchemaConflict("stored CDK normalization invariant is violated")
            if code.casefold() != code_casefold or code_casefold in seen_casefolds:
                raise SchemaConflict("stored CDK case-fold invariant is violated")
            seen_casefolds.add(code_casefold)

        if int(self._connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
            raise CdkDomainError("SQLite foreign-key enforcement is disabled")
        if int(self._connection.execute("PRAGMA recursive_triggers").fetchone()[0]) != 1:
            raise CdkDomainError("SQLite recursive trigger enforcement is disabled")

    def _operation_result_source_rows(self) -> tuple[sqlite3.Row, ...]:
        inconsistent = self._connection.execute(
            """
            SELECT 1
            FROM store_order_locks
            WHERE (issue_idempotency_key IS NULL) <> (issued_at IS NULL)
               OR (release_idempotency_key IS NULL) <> (released_at IS NULL)
               OR (
                   issue_idempotency_key IS NOT NULL AND
                   release_idempotency_key IS NOT NULL
               )
            LIMIT 1
            """
        ).fetchone()
        if inconsistent is not None:
            raise SchemaConflict("store order operation history is inconsistent")

        return tuple(
            self._connection.execute(
                """
                SELECT
                    'issue' AS operation,
                    lock.store_order_ref,
                    lock.issue_idempotency_key AS idempotency_key,
                    lock.cdk_id,
                    lock.category,
                    'issued' AS lock_state,
                    'issued' AS cdk_status,
                    lock.lock_deadline,
                    code.code,
                    lock.issued_at AS completed_at
                FROM store_order_locks AS lock
                JOIN cdk_codes AS code ON code.id = lock.cdk_id
                WHERE lock.issue_idempotency_key IS NOT NULL

                UNION ALL

                SELECT
                    'release' AS operation,
                    lock.store_order_ref,
                    lock.release_idempotency_key AS idempotency_key,
                    lock.cdk_id,
                    lock.category,
                    'released' AS lock_state,
                    'available' AS cdk_status,
                    lock.lock_deadline,
                    NULL AS code,
                    lock.released_at AS completed_at
                FROM store_order_locks AS lock
                WHERE lock.release_idempotency_key IS NOT NULL

                ORDER BY operation, store_order_ref
                """
            )
        )

    @staticmethod
    def _operation_result_values(row: sqlite3.Row) -> tuple[object, ...]:
        return (
            row["operation"],
            row["store_order_ref"],
            row["idempotency_key"],
            row["cdk_id"],
            row["category"],
            row["lock_state"],
            row["cdk_status"],
            row["lock_deadline"],
            row["code"],
            row["completed_at"],
        )

    def _insert_operation_result_values(self, values: tuple[object, ...]) -> None:
        self._connection.execute(
            """
            INSERT INTO store_order_operation_results (
                operation, store_order_ref, idempotency_key, cdk_id, category,
                lock_state, cdk_status, lock_deadline, code, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )

    def _backfill_operation_results(self) -> None:
        existing = {
            (str(row["operation"]), str(row["store_order_ref"]))
            for row in self._connection.execute(
                "SELECT operation, store_order_ref FROM store_order_operation_results"
            )
        }
        try:
            for row in self._operation_result_source_rows():
                key = (str(row["operation"]), str(row["store_order_ref"]))
                if key not in existing:
                    self._insert_operation_result_values(
                        self._operation_result_values(row)
                    )
        except sqlite3.IntegrityError as exc:
            raise SchemaConflict("operation result backfill conflicts with stored data") from exc

    def _validate_operation_results(self) -> None:
        expected = {
            (str(row["operation"]), str(row["store_order_ref"])):
                self._operation_result_values(row)
            for row in self._operation_result_source_rows()
        }
        actual = {
            (str(row["operation"]), str(row["store_order_ref"])):
                self._operation_result_values(row)
            for row in self._connection.execute(
                """
                SELECT
                    operation, store_order_ref, idempotency_key, cdk_id,
                    category, lock_state, cdk_status, lock_deadline, code,
                    completed_at
                FROM store_order_operation_results
                """
            )
        }
        if actual != expected:
            raise SchemaConflict("immutable operation results do not match order history")

    def create_codes(
        self,
        category: str,
        codes: Iterable[str],
        now: TimeInput | None = None,
    ) -> tuple[CdkListItem, ...]:
        category = _validate_category(category)
        normalized_codes = tuple(_normalize_code(code) for code in codes)
        if not normalized_codes:
            raise InvalidCode("at least one CDK is required")
        created_at = _timestamp(now)
        created: list[CdkListItem] = []

        try:
            with self._transaction():
                for code in normalized_codes:
                    cursor = self._connection.execute(
                        """
                        INSERT INTO cdk_codes (
                            code, code_casefold, category, status, origin,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, 'available', 'generated', ?, ?)
                        """,
                        (code, code.casefold(), category, created_at, created_at),
                    )
                    cdk_id = int(cursor.lastrowid)
                    self._insert_event(
                        cdk_id,
                        "created",
                        None,
                        "available",
                        created_at,
                    )
                    created.append(
                        CdkListItem(
                            cdk_id,
                            category,
                            "available",
                            "generated",
                            created_at,
                            created_at,
                        )
                    )
        except sqlite3.IntegrityError as exc:
            if (
                "cdk_codes.code" in str(exc)
                or "cdk identity cannot be replaced" in str(exc)
            ):
                raise DuplicateCode("CDK or case-only variant already exists") from exc
            raise CdkDomainError(str(exc)) from exc
        return tuple(created)

    def import_legacy_disabled(
        self,
        records: Iterable[tuple[str, str, str]],
        now: TimeInput | None = None,
    ) -> tuple[CdkListItem, ...]:
        """Import caller-supplied legacy identities without reading another data source."""

        prepared = tuple(
            (
                _require_ref(legacy_ref, "legacy_ref"),
                _normalize_code(code),
                _validate_category(category),
            )
            for legacy_ref, code, category in records
        )
        created_at = _timestamp(now)
        imported: list[CdkListItem] = []

        try:
            with self._transaction():
                for legacy_ref, code, category in prepared:
                    existing = self._connection.execute(
                        "SELECT * FROM cdk_codes WHERE legacy_ref = ?",
                        (legacy_ref,),
                    ).fetchone()
                    if existing is not None:
                        if (
                            existing["code"] != code
                            or existing["category"] != category
                            or existing["origin"] != "legacy"
                            or existing["status"] != "disabled"
                        ):
                            raise IdempotencyConflict(
                                "legacy_ref was already used with different data"
                            )
                        imported.append(self._row_to_item(existing))
                        continue

                    cursor = self._connection.execute(
                        """
                        INSERT INTO cdk_codes (
                            code, code_casefold, category, status, origin,
                            legacy_ref, created_at, updated_at
                        ) VALUES (?, ?, ?, 'disabled', 'legacy', ?, ?, ?)
                        """,
                        (
                            code,
                            code.casefold(),
                            category,
                            legacy_ref,
                            created_at,
                            created_at,
                        ),
                    )
                    cdk_id = int(cursor.lastrowid)
                    self._insert_event(
                        cdk_id,
                        "legacy_import",
                        None,
                        "disabled",
                        created_at,
                        reference=legacy_ref,
                    )
                    row = self._connection.execute(
                        "SELECT * FROM cdk_codes WHERE id = ?", (cdk_id,)
                    ).fetchone()
                    imported.append(self._row_to_item(row))
        except sqlite3.IntegrityError as exc:
            if (
                "cdk_codes.code" in str(exc)
                or "cdk identity cannot be replaced" in str(exc)
            ):
                raise DuplicateCode("legacy CDK or case-only variant already exists") from exc
            raise CdkDomainError(str(exc)) from exc
        return tuple(imported)

    def lock_for_store_order(
        self,
        store_order_ref: str,
        category: str,
        lock_deadline: TimeInput,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> LockResult:
        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        category = _validate_category(category)
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        current_time = _as_utc(now)
        deadline = _as_utc(lock_deadline)
        if deadline <= current_time:
            raise InvalidDeadline("lock_deadline must be in the future")
        now_value = _timestamp(current_time)
        deadline_value = _timestamp(deadline)

        with self._transaction():
            existing = self._connection.execute(
                """
                SELECT l.*, c.status AS cdk_status
                FROM store_order_locks AS l
                JOIN cdk_codes AS c ON c.id = l.cdk_id
                WHERE l.store_order_ref = ?
                """,
                (store_order_ref,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["lock_idempotency_key"] != idempotency_key
                    or existing["category"] != category
                    or existing["lock_deadline"] != deadline_value
                ):
                    raise IdempotencyConflict(
                        "store order already has a different lock request"
                    )
                return LockResult(
                    str(existing["store_order_ref"]),
                    int(existing["cdk_id"]),
                    str(existing["category"]),
                    "locked",
                    "locked",
                    str(existing["lock_deadline"]),
                )

            key_owner = self._connection.execute(
                "SELECT store_order_ref FROM store_order_locks WHERE lock_idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if key_owner is not None:
                raise IdempotencyConflict("lock idempotency key is already in use")

            cdk = self._connection.execute(
                """
                SELECT id FROM cdk_codes
                WHERE category = ? AND status = 'available'
                ORDER BY id
                LIMIT 1
                """,
                (category,),
            ).fetchone()
            if cdk is None:
                raise OutOfStock(f"no available CDK in category {category}")
            cdk_id = int(cdk["id"])

            updated = self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'locked', updated_at = ?, version = version + 1
                WHERE id = ? AND status = 'available'
                """,
                (now_value, cdk_id),
            )
            if updated.rowcount != 1:
                raise OutOfStock(f"no available CDK in category {category}")

            self._connection.execute(
                """
                INSERT INTO store_order_locks (
                    store_order_ref, cdk_id, category, lock_state,
                    lock_deadline, lock_idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, 'locked', ?, ?, ?, ?)
                """,
                (
                    store_order_ref,
                    cdk_id,
                    category,
                    deadline_value,
                    idempotency_key,
                    now_value,
                    now_value,
                ),
            )
            self._insert_event(
                cdk_id,
                "locked",
                "available",
                "locked",
                now_value,
                store_order_ref=store_order_ref,
            )
            return LockResult(
                store_order_ref,
                cdk_id,
                category,
                "locked",
                "locked",
                deadline_value,
            )

    def issue_for_paid_order(
        self,
        store_order_ref: str,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> IssueResult:
        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        now_value = _timestamp(now)

        with self._transaction():
            snapshot = self._operation_result_by(
                "issue", "store_order_ref", store_order_ref
            )
            if snapshot is not None:
                if snapshot["idempotency_key"] != idempotency_key:
                    raise IdempotencyConflict(
                        "store order was issued with a different idempotency key"
                    )
                return self._row_to_issue_snapshot(snapshot)

            key_owner = self._operation_result_by(
                "issue", "idempotency_key", idempotency_key
            )
            if key_owner is not None:
                raise IdempotencyConflict("issue idempotency key is already in use")

            row = self._store_order_row(store_order_ref)
            if row is None:
                raise OrderNotFound("store order lock does not exist")
            if row["issue_idempotency_key"] is not None:
                raise SchemaConflict("issued store order is missing its result snapshot")
            if row["lock_state"] != "locked" or row["cdk_status"] != "locked":
                raise InvalidState("only a locked CDK can be issued")
            if self._idempotency_in_use("issue_idempotency_key", idempotency_key):
                raise IdempotencyConflict("issue idempotency key is already in use")

            cdk_updated = self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'issued', updated_at = ?, version = version + 1
                WHERE id = ? AND status = 'locked'
                """,
                (now_value, row["cdk_id"]),
            )
            lock_updated = self._connection.execute(
                """
                UPDATE store_order_locks
                SET lock_state = 'issued', issue_idempotency_key = ?,
                    issued_at = ?, updated_at = ?
                WHERE store_order_ref = ?
                """,
                (idempotency_key, now_value, now_value, store_order_ref),
            )
            if cdk_updated.rowcount != 1 or lock_updated.rowcount != 1:
                raise InvalidState("locked CDK changed before it could be issued")

            self._insert_operation_result_values(
                (
                    "issue",
                    store_order_ref,
                    idempotency_key,
                    int(row["cdk_id"]),
                    str(row["category"]),
                    "issued",
                    "issued",
                    str(row["lock_deadline"]),
                    str(row["code"]),
                    now_value,
                )
            )
            self._insert_event(
                int(row["cdk_id"]),
                "issued",
                "locked",
                "issued",
                now_value,
                store_order_ref=store_order_ref,
            )
            issued = self._operation_result_by(
                "issue", "store_order_ref", store_order_ref
            )
            if issued is None:
                raise SchemaConflict("issued result snapshot was not recorded")
            return self._row_to_issue_snapshot(issued)

    def release_for_unpaid_timeout(
        self,
        store_order_ref: str,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> LockResult:
        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        current_time = _as_utc(now)
        now_value = _timestamp(current_time)

        with self._transaction():
            snapshot = self._operation_result_by(
                "release", "store_order_ref", store_order_ref
            )
            if snapshot is not None:
                if snapshot["idempotency_key"] != idempotency_key:
                    raise IdempotencyConflict(
                        "store order was released with a different idempotency key"
                    )
                return self._row_to_release_snapshot(snapshot)

            key_owner = self._operation_result_by(
                "release", "idempotency_key", idempotency_key
            )
            if key_owner is not None:
                raise IdempotencyConflict("release idempotency key is already in use")

            row = self._store_order_row(store_order_ref)
            if row is None:
                raise OrderNotFound("store order lock does not exist")
            if row["release_idempotency_key"] is not None:
                raise SchemaConflict("released store order is missing its result snapshot")
            if row["lock_state"] != "locked" or row["cdk_status"] != "locked":
                raise InvalidState("only a locked CDK can be released")
            if current_time < _parse_timestamp(row["lock_deadline"]):
                raise LockNotExpired("the lock deadline has not been reached")
            if self._idempotency_in_use("release_idempotency_key", idempotency_key):
                raise IdempotencyConflict("release idempotency key is already in use")

            cdk_updated = self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'available', updated_at = ?, version = version + 1
                WHERE id = ? AND status = 'locked'
                """,
                (now_value, row["cdk_id"]),
            )
            lock_updated = self._connection.execute(
                """
                UPDATE store_order_locks
                SET lock_state = 'released', release_idempotency_key = ?,
                    released_at = ?, updated_at = ?
                WHERE store_order_ref = ?
                """,
                (idempotency_key, now_value, now_value, store_order_ref),
            )
            if cdk_updated.rowcount != 1 or lock_updated.rowcount != 1:
                raise InvalidState("locked CDK changed before it could be released")

            self._insert_operation_result_values(
                (
                    "release",
                    store_order_ref,
                    idempotency_key,
                    int(row["cdk_id"]),
                    str(row["category"]),
                    "released",
                    "available",
                    str(row["lock_deadline"]),
                    None,
                    now_value,
                )
            )
            self._insert_event(
                int(row["cdk_id"]),
                "released",
                "locked",
                "available",
                now_value,
                store_order_ref=store_order_ref,
            )
            released = self._operation_result_by(
                "release", "store_order_ref", store_order_ref
            )
            if released is None:
                raise SchemaConflict("released result snapshot was not recorded")
            return self._row_to_release_snapshot(released)

    def submit(
        self,
        raw_cdk: str,
        processing_order_ref: str,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> SubmissionResult:
        code = _normalize_code(raw_cdk)
        processing_order_ref = _require_ref(
            processing_order_ref, "processing_order_ref"
        )
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        now_value = _timestamp(now)

        with self._transaction():
            by_key = self._submission_by("submit_idempotency_key", idempotency_key)
            if by_key is not None:
                if (
                    by_key["processing_order_ref"] != processing_order_ref
                    or by_key["code"] != code
                ):
                    raise IdempotencyConflict(
                        "submit idempotency key was used with different input"
                    )
                return self._row_to_submission(by_key)

            existing_order = self._submission_by(
                "processing_order_ref", processing_order_ref
            )
            if existing_order is not None:
                raise IdempotencyConflict(
                    "processing order is already bound to a CDK"
                )

            cdk = self._connection.execute(
                "SELECT * FROM cdk_codes WHERE code = ? COLLATE BINARY",
                (code,),
            ).fetchone()
            if cdk is None:
                raise CdkNotFound("CDK was not found")
            if cdk["status"] != "issued":
                raise InvalidState("only an issued CDK can be submitted")

            try:
                self._connection.execute(
                    """
                    INSERT INTO processing_submissions (
                        processing_order_ref, cdk_id, submit_idempotency_key,
                        submitted_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        processing_order_ref,
                        cdk["id"],
                        idempotency_key,
                        now_value,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise IdempotencyConflict("CDK or request is already bound") from exc

            self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'submitted', updated_at = ?, version = version + 1
                WHERE id = ? AND status = 'issued'
                """,
                (now_value, cdk["id"]),
            )
            self._insert_event(
                int(cdk["id"]),
                "submitted",
                "issued",
                "submitted",
                now_value,
                processing_order_ref=processing_order_ref,
            )
            submitted = self._submission_by(
                "processing_order_ref", processing_order_ref
            )
            return self._row_to_submission(submitted)

    def redeem(
        self,
        processing_order_ref: str,
        success_fact_ref: str,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> RedemptionResult:
        processing_order_ref = _require_ref(
            processing_order_ref, "processing_order_ref"
        )
        success_fact_ref = _require_ref(success_fact_ref, "success_fact_ref")
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        now_value = _timestamp(now)

        with self._transaction():
            by_key = self._submission_by("redeem_idempotency_key", idempotency_key)
            if by_key is not None and by_key["processing_order_ref"] != processing_order_ref:
                raise IdempotencyConflict(
                    "redeem idempotency key is already in use"
                )

            row = self._submission_by("processing_order_ref", processing_order_ref)
            if row is None:
                raise OrderNotFound("processing order submission does not exist")
            if row["cdk_status"] == "redeemed":
                if (
                    row["redeem_idempotency_key"] == idempotency_key
                    and row["success_fact_ref"] == success_fact_ref
                ):
                    return self._row_to_redemption(row)
                raise IdempotencyConflict(
                    "processing order was redeemed with different input"
                )
            if row["cdk_status"] != "submitted":
                raise InvalidState("only a submitted CDK can be redeemed")

            fact_owner = self._submission_by("success_fact_ref", success_fact_ref)
            if fact_owner is not None:
                raise IdempotencyConflict("success fact is already in use")

            self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'redeemed', updated_at = ?, version = version + 1
                WHERE id = ? AND status = 'submitted'
                """,
                (now_value, row["cdk_id"]),
            )
            self._connection.execute(
                """
                UPDATE processing_submissions
                SET success_fact_ref = ?, redeem_idempotency_key = ?, redeemed_at = ?
                WHERE processing_order_ref = ?
                """,
                (
                    success_fact_ref,
                    idempotency_key,
                    now_value,
                    processing_order_ref,
                ),
            )
            self._insert_event(
                int(row["cdk_id"]),
                "redeemed",
                "submitted",
                "redeemed",
                now_value,
                processing_order_ref=processing_order_ref,
                reference=success_fact_ref,
            )
            redeemed = self._submission_by(
                "processing_order_ref", processing_order_ref
            )
            return self._row_to_redemption(redeemed)

    def disable(
        self,
        cdk_id: int,
        reason: str,
        idempotency_key: str,
        now: TimeInput | None = None,
    ) -> CdkListItem:
        if not isinstance(cdk_id, int) or cdk_id <= 0:
            raise ValueError("cdk_id must be a positive integer")
        reason = _require_ref(reason, "reason")
        idempotency_key = _require_ref(idempotency_key, "idempotency_key")
        now_value = _timestamp(now)

        with self._transaction():
            by_key = self._connection.execute(
                "SELECT * FROM cdk_disables WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if by_key is not None and int(by_key["cdk_id"]) != cdk_id:
                raise IdempotencyConflict("disable idempotency key is already in use")

            cdk = self._connection.execute(
                "SELECT * FROM cdk_codes WHERE id = ?", (cdk_id,)
            ).fetchone()
            if cdk is None:
                raise CdkNotFound("CDK was not found")
            if cdk["status"] == "disabled":
                if by_key is not None and by_key["reason"] == reason:
                    return self._row_to_item(cdk)
                if by_key is not None:
                    raise IdempotencyConflict(
                        "disable idempotency key was used with a different reason"
                    )
                raise InvalidState("CDK is already disabled")
            if cdk["status"] == "redeemed":
                raise InvalidState("a redeemed CDK cannot be disabled")

            self._connection.execute(
                """
                INSERT INTO cdk_disables (cdk_id, reason, idempotency_key, disabled_at)
                VALUES (?, ?, ?, ?)
                """,
                (cdk_id, reason, idempotency_key, now_value),
            )
            self._connection.execute(
                """
                UPDATE cdk_codes
                SET status = 'disabled', updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (now_value, cdk_id),
            )
            self._connection.execute(
                """
                UPDATE store_order_locks
                SET lock_state = 'disabled', updated_at = ?
                WHERE cdk_id = ? AND lock_state IN ('locked', 'issued')
                """,
                (now_value, cdk_id),
            )
            self._insert_event(
                cdk_id,
                "disabled",
                str(cdk["status"]),
                "disabled",
                now_value,
                reference=reason,
            )
            disabled = self._connection.execute(
                "SELECT * FROM cdk_codes WHERE id = ?", (cdk_id,)
            ).fetchone()
            return self._row_to_item(disabled)

    def inventory(self, category: str | None = None) -> tuple[InventoryDTO, ...]:
        if category is not None:
            _validate_category(category)
            rows = self._connection.execute(
                "SELECT * FROM cdk_inventory WHERE category = ?", (category,)
            ).fetchall()
        else:
            rows = self._connection.execute(
                """
                SELECT * FROM cdk_inventory
                ORDER BY CASE category
                    WHEN 'plus' THEN 1
                    WHEN 'pro_5x' THEN 2
                    WHEN 'pro_20x' THEN 3
                END
                """
            ).fetchall()
        return tuple(
            InventoryDTO(
                row["category"],
                int(row["available"]),
                int(row["locked"]),
                int(row["issued"]),
                int(row["submitted"]),
                int(row["redeemed"]),
                int(row["disabled"]),
                int(row["total"]),
            )
            for row in rows
        )

    def category_page(
        self,
        category: str,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> PageDTO:
        return self._page(_validate_category(category), status, limit, offset)

    def all_page(
        self,
        category: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> PageDTO:
        if category is not None:
            _validate_category(category)
        return self._page(category, status, limit, offset)

    def _page(
        self,
        category: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> PageDTO:
        _validate_status(status)
        if not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be zero or greater")

        predicates: list[str] = []
        parameters: list[object] = []
        if category is not None:
            predicates.append("category = ?")
            parameters.append(category)
        if status is not None:
            predicates.append("status = ?")
            parameters.append(status)
        where = f" WHERE {' AND '.join(predicates)}" if predicates else ""

        rows = self._connection.execute(
            f"""
            WITH filtered AS (
                SELECT id, category, status, origin, created_at, updated_at
                FROM cdk_codes{where}
            ),
            page_rows AS (
                SELECT *
                FROM filtered
                ORDER BY id
                LIMIT ? OFFSET ?
            ),
            counted AS (
                SELECT COUNT(*) AS total FROM filtered
            )
            SELECT
                page_rows.id,
                page_rows.category,
                page_rows.status,
                page_rows.origin,
                page_rows.created_at,
                page_rows.updated_at,
                counted.total
            FROM counted
            LEFT JOIN page_rows ON 1 = 1
            ORDER BY page_rows.id
            """,
            [*parameters, limit, offset],
        ).fetchall()
        total = int(rows[0]["total"])
        return PageDTO(
            tuple(self._row_to_item(row) for row in rows if row["id"] is not None),
            total,
            limit,
            offset,
        )

    def _store_order_row(self, store_order_ref: str) -> sqlite3.Row | None:
        return self._connection.execute(
            """
            SELECT l.*, c.code, c.status AS cdk_status
            FROM store_order_locks AS l
            JOIN cdk_codes AS c ON c.id = l.cdk_id
            WHERE l.store_order_ref = ?
            """,
            (store_order_ref,),
        ).fetchone()

    def _operation_result_by(
        self,
        operation: str,
        column: str,
        value: str,
    ) -> sqlite3.Row | None:
        if operation not in {"issue", "release"}:
            raise ValueError("unsupported store operation")
        if column not in {"store_order_ref", "idempotency_key"}:
            raise ValueError("unsupported operation result lookup")
        return self._connection.execute(
            f"""
            SELECT *
            FROM store_order_operation_results
            WHERE operation = ? COLLATE BINARY
              AND {column} = ? COLLATE BINARY
            """,
            (operation, value),
        ).fetchone()

    def _submission_by(self, column: str, value: str) -> sqlite3.Row | None:
        allowed_columns = {
            "processing_order_ref",
            "submit_idempotency_key",
            "redeem_idempotency_key",
            "success_fact_ref",
        }
        if column not in allowed_columns:
            raise ValueError("unsupported submission lookup")
        return self._connection.execute(
            f"""
            SELECT s.*, c.code, c.category, c.status AS cdk_status
            FROM processing_submissions AS s
            JOIN cdk_codes AS c ON c.id = s.cdk_id
            WHERE s.{column} = ?
            """,
            (value,),
        ).fetchone()

    def _idempotency_in_use(self, column: str, value: str) -> bool:
        if column not in {"issue_idempotency_key", "release_idempotency_key"}:
            raise ValueError("unsupported lock idempotency lookup")
        return (
            self._connection.execute(
                f"SELECT 1 FROM store_order_locks WHERE {column} = ?", (value,)
            ).fetchone()
            is not None
        )

    def _insert_event(
        self,
        cdk_id: int,
        event_type: str,
        from_status: str | None,
        to_status: str,
        created_at: str,
        *,
        store_order_ref: str | None = None,
        processing_order_ref: str | None = None,
        reference: str | None = None,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO cdk_events (
                cdk_id, event_type, from_status, to_status,
                store_order_ref, processing_order_ref, reference, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cdk_id,
                event_type,
                from_status,
                to_status,
                store_order_ref,
                processing_order_ref,
                reference,
                created_at,
            ),
        )

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> CdkListItem:
        return CdkListItem(
            int(row["id"]),
            str(row["category"]),
            str(row["status"]),
            str(row["origin"]),
            str(row["created_at"]),
            str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_release_snapshot(row: sqlite3.Row) -> LockResult:
        return LockResult(
            str(row["store_order_ref"]),
            int(row["cdk_id"]),
            str(row["category"]),
            "released",
            "available",
            str(row["lock_deadline"]),
        )

    @staticmethod
    def _row_to_issue_snapshot(row: sqlite3.Row) -> IssueResult:
        return IssueResult(
            str(row["store_order_ref"]),
            int(row["cdk_id"]),
            str(row["category"]),
            "issued",
            str(row["code"]),
            str(row["completed_at"]),
        )

    @staticmethod
    def _row_to_submission(row: sqlite3.Row) -> SubmissionResult:
        return SubmissionResult(
            str(row["processing_order_ref"]),
            int(row["cdk_id"]),
            str(row["category"]),
            "submitted",
            str(row["submitted_at"]),
        )

    @staticmethod
    def _row_to_redemption(row: sqlite3.Row) -> RedemptionResult:
        return RedemptionResult(
            str(row["processing_order_ref"]),
            int(row["cdk_id"]),
            str(row["category"]),
            str(row["cdk_status"]),
            str(row["redeemed_at"]),
        )


__all__ = [
    "CATEGORIES",
    "STATUSES",
    "SCHEMA_VERSIONS",
    "CdkDomain",
    "CdkDomainError",
    "InvalidCategory",
    "InvalidStatus",
    "InvalidCode",
    "InvalidDeadline",
    "DuplicateCode",
    "CdkNotFound",
    "OrderNotFound",
    "OutOfStock",
    "InvalidState",
    "IdempotencyConflict",
    "LockNotExpired",
    "SchemaConflict",
    "CdkListItem",
    "LockResult",
    "IssueResult",
    "SubmissionResult",
    "RedemptionResult",
    "InventoryDTO",
    "PageDTO",
]
