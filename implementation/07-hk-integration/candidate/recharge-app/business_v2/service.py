from __future__ import annotations

import hashlib
import secrets
import sqlite3
import string
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Mapping

from .cdk_domain import CATEGORIES, CdkDomain, DuplicateCode
from .order_queue import ImmutableOrderConflict, OrderQueue


DEFAULT_DATABASE_PATH = "/opt/recharge-app/business_v2.sqlite3"
CONTRACT_VERSION = "business-v2-json-v2"
CDK_PREFIX = "ss"
CDK_BODY_LENGTH = 19
CDK_ALPHABET = string.ascii_uppercase + string.digits
SAGA_STATES = ("cdk_submitted", "queue_created", "complete")
_SAGA_RANK = {state: index for index, state in enumerate(SAGA_STATES, start=1)}
_MIGRATIONS = (
    (1, "submission_queue_saga", "001_business_v2_integration.sql"),
    (2, "remove_legacy_execution", "002_remove_legacy_execution.sql"),
)
_TARGET_SAGA_COLUMNS = {
    "processing_order_ref",
    "submission_idempotency_key",
    "queue_request_id",
    "cdk_id",
    "category",
    "state",
    "created_at",
    "updated_at",
}
_OLD_SAGA_COLUMNS = {
    "processing_order_ref",
    "submission_request_id",
    "queue_request_id",
    "cdk_id",
    "category",
    "state",
    "legacy_order_id",
    "created_at",
    "updated_at",
}
_FORBIDDEN_INTEGRATION_COLUMN_PARTS = {
    "account",
    "customer",
    "email",
    "name",
    "plan",
    "profile",
    "session",
}


class BusinessV2Error(RuntimeError):
    pass


class IntegrationSchemaError(BusinessV2Error):
    pass


class SagaConflict(BusinessV2Error):
    pass


class SagaIncomplete(BusinessV2Error):
    def __init__(self, stage: str, processing_order_ref: str) -> None:
        super().__init__(f"business v2 submission is retryable at {stage}")
        self.stage = stage
        self.processing_order_ref = processing_order_ref


@dataclass(frozen=True, slots=True)
class GeneratedBatch:
    category: str
    count: int
    cdk_ids: tuple[int, ...]
    created_at: str


@dataclass(frozen=True, slots=True)
class SagaSnapshot:
    processing_order_ref: str
    submission_idempotency_key: str
    queue_request_id: str
    cdk_id: int
    category: str
    state: str
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class SubmissionOutcome:
    processing_order_ref: str
    cdk_id: int
    category: str
    cdk_status: str
    queue_status: str
    original_global_seq: int
    dispatch_seq: int
    saga_state: str
    submitted_at: str


class BusinessService:
    """Compose the isolated CDK domain and public order-queue metadata."""

    def __init__(
        self,
        database_path: str | Path = DEFAULT_DATABASE_PATH,
        *,
        checkpoint: Callable[[str], None] | None = None,
        code_factory: Callable[[], str] | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.database_path = str(database_path)
        self._checkpoint = checkpoint or (lambda _stage: None)
        self._code_factory = code_factory or self._new_code
        self._timeout_seconds = timeout_seconds
        self._queue = OrderQueue(self.database_path, timeout=timeout_seconds)

    def close(self) -> None:
        self._queue.close()

    def __enter__(self) -> BusinessService:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def initialize(self) -> None:
        if self.database_path == ":memory:":
            raise ValueError("BusinessService requires a file-backed SQLite database")
        path = Path(self.database_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        with CdkDomain(
            self.database_path,
            timeout_seconds=self._timeout_seconds,
        ) as domain:
            domain.initialize()
        self._queue.migrate()

        connection = self._connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            migrations_dir = Path(__file__).with_name("migrations")
            first_script = (migrations_dir / _MIGRATIONS[0][2]).read_text(
                encoding="utf-8"
            )
            self._execute_sqlite_script(connection, first_script)
            self._forward_repair_old_saga_schema(connection)
            second_script = (migrations_dir / _MIGRATIONS[1][2]).read_text(
                encoding="utf-8"
            )
            self._execute_sqlite_script(connection, second_script)
            self._validate_integration_schema(connection)
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def generate_codes(self, category: str, count: int) -> GeneratedBatch:
        if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 5000:
            raise ValueError("count must be an integer from 1 to 5000")

        for _attempt in range(10):
            codes = tuple(self._code_factory() for _ in range(count))
            if len(set(code.casefold() for code in codes)) != len(codes):
                continue
            try:
                with self._cdk_domain() as domain:
                    items = domain.create_codes(category, codes)
                return GeneratedBatch(
                    category=category,
                    count=len(items),
                    cdk_ids=tuple(item.id for item in items),
                    created_at=items[0].created_at,
                )
            except DuplicateCode:
                continue
        raise BusinessV2Error("unable to allocate a unique CDK batch")

    def inventory(self, category: str | None = None) -> tuple[Mapping[str, object], ...]:
        with self._cdk_domain() as domain:
            rows = tuple(asdict(item) for item in domain.inventory(category))
        rank = {value: index for index, value in enumerate(CATEGORIES)}
        return tuple(sorted(rows, key=lambda row: rank[str(row["category"])]))

    def cdk_category_page(
        self,
        category: str,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            page = domain.category_page(category, status, limit, offset)
        return self._page_payload(page)

    def cdk_all_page(
        self,
        *,
        category: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            page = domain.all_page(category, status, limit, offset)
        return self._page_payload(page)

    def lock_store_order(
        self,
        store_order_ref: str,
        category: str,
        lock_deadline: int | float,
        idempotency_key: str,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            result = domain.lock_for_store_order(
                store_order_ref,
                category,
                lock_deadline,
                idempotency_key,
            )
        return asdict(result)

    def issue_store_order(
        self,
        store_order_ref: str,
        idempotency_key: str,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            result = domain.issue_for_paid_order(store_order_ref, idempotency_key)
        return asdict(result)

    def release_store_order(
        self,
        store_order_ref: str,
        idempotency_key: str,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            result = domain.release_for_unpaid_timeout(
                store_order_ref,
                idempotency_key,
            )
        return asdict(result)

    def disable_cdk(
        self,
        cdk_id: int,
        reason: str,
        idempotency_key: str,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            result = domain.disable(cdk_id, reason, idempotency_key)
        return asdict(result)

    def redeem_cdk(
        self,
        processing_order_ref: str,
        success_fact_ref: str,
        idempotency_key: str,
    ) -> Mapping[str, object]:
        with self._cdk_domain() as domain:
            result = domain.redeem(
                processing_order_ref,
                success_fact_ref,
                idempotency_key,
            )
        return asdict(result)

    def queue_orders(
        self,
        *,
        category: str | None = None,
        status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> tuple[Mapping[str, object], ...]:
        return tuple(
            asdict(order)
            for order in self._queue.list_orders(
                category=category,
                status=status,
                limit=limit,
                offset=offset,
            )
        )

    def pending_queue(
        self,
        *,
        category: str | None = None,
        limit: int = 1000,
    ) -> tuple[Mapping[str, object], ...]:
        return tuple(
            asdict(order)
            for order in self._queue.list_dispatch_queue(
                category=category,
                limit=limit,
            )
        )

    def order_queue_projection(self, processing_order_ref: str) -> Mapping[str, object]:
        return self._queue.customer_projection(processing_order_ref)

    def pause_order(self, processing_order_ref: str, request_id: str) -> Mapping[str, object]:
        return asdict(self._queue.pause_order(processing_order_ref, request_id))

    def cancel_order(self, processing_order_ref: str, request_id: str) -> Mapping[str, object]:
        return asdict(self._queue.cancel_order(processing_order_ref, request_id))

    def submit_cdk(
        self,
        raw_cdk: str,
        processing_order_ref: str,
        idempotency_key: str,
    ) -> SubmissionOutcome:
        order_ref = self._required_text(processing_order_ref, "processing_order_ref")
        submit_key = self._required_text(idempotency_key, "idempotency_key")
        queue_request_id = self._queue_request_id(order_ref, submit_key)

        with self._cdk_domain() as domain:
            submission = domain.submit(raw_cdk, order_ref, submit_key)

        stage = "after_cdk_submit"
        try:
            self._checkpoint(stage)
            self._record_saga_stage(
                order_ref,
                submit_key,
                queue_request_id,
                submission.cdk_id,
                submission.category,
                "cdk_submitted",
            )
            queue_order = self._queue.create_order(
                order_ref,
                submission.category,
                queue_request_id,
            )
            stage = "after_queue_create"
            self._checkpoint(stage)
            self._record_saga_stage(
                order_ref,
                submit_key,
                queue_request_id,
                submission.cdk_id,
                submission.category,
                "queue_created",
            )
            stage = "before_complete"
            self._checkpoint(stage)
            saga = self._record_saga_stage(
                order_ref,
                submit_key,
                queue_request_id,
                submission.cdk_id,
                submission.category,
                "complete",
            )
        except SagaConflict:
            raise
        except ImmutableOrderConflict as error:
            raise SagaConflict("processing order already has another category") from error
        except BaseException as error:
            raise SagaIncomplete(stage, order_ref) from error

        return SubmissionOutcome(
            processing_order_ref=submission.processing_order_ref,
            cdk_id=submission.cdk_id,
            category=submission.category,
            cdk_status=submission.status,
            queue_status=queue_order.status,
            original_global_seq=queue_order.original_global_seq,
            dispatch_seq=queue_order.dispatch_seq,
            saga_state=saga.state,
            submitted_at=submission.submitted_at,
        )

    def saga(self, processing_order_ref: str) -> SagaSnapshot:
        order_ref = self._required_text(processing_order_ref, "processing_order_ref")
        connection = self._connection()
        try:
            row = connection.execute(
                "SELECT * FROM business_v2_submission_sagas "
                "WHERE processing_order_ref = ?",
                (order_ref,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise KeyError("business v2 saga was not found")
        return self._saga_from_row(row)

    def _record_saga_stage(
        self,
        processing_order_ref: str,
        submission_idempotency_key: str,
        queue_request_id: str,
        cdk_id: int,
        category: str,
        state: str,
    ) -> SagaSnapshot:
        if state not in _SAGA_RANK:
            raise ValueError("unsupported saga state")

        connection = self._connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now = self._utc_now(connection)
            connection.execute(
                """
                INSERT OR IGNORE INTO business_v2_submission_sagas(
                    processing_order_ref, submission_idempotency_key,
                    queue_request_id, cdk_id, category, state,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    processing_order_ref,
                    submission_idempotency_key,
                    queue_request_id,
                    cdk_id,
                    category,
                    state,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM business_v2_submission_sagas "
                "WHERE processing_order_ref = ?",
                (processing_order_ref,),
            ).fetchone()
            if row is None or (
                row["submission_idempotency_key"] != submission_idempotency_key
                or row["queue_request_id"] != queue_request_id
                or int(row["cdk_id"]) != cdk_id
                or row["category"] != category
            ):
                raise SagaConflict("processing order is bound to another saga identity")

            current_state = str(row["state"])
            if _SAGA_RANK[state] > _SAGA_RANK[current_state]:
                connection.execute(
                    """
                    UPDATE business_v2_submission_sagas
                    SET state = ?, updated_at = ?
                    WHERE processing_order_ref = ?
                    """,
                    (state, now, processing_order_ref),
                )
            connection.execute(
                """
                INSERT OR IGNORE INTO business_v2_saga_events(
                    processing_order_ref, state, created_at
                ) VALUES (?, ?, ?)
                """,
                (processing_order_ref, state, now),
            )
            connection.commit()
            final_row = connection.execute(
                "SELECT * FROM business_v2_submission_sagas "
                "WHERE processing_order_ref = ?",
                (processing_order_ref,),
            ).fetchone()
            if final_row is None:
                raise IntegrationSchemaError("saga disappeared after commit")
            return self._saga_from_row(final_row)
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _forward_repair_old_saga_schema(self, connection: sqlite3.Connection) -> None:
        columns = self._table_columns(connection, "business_v2_submission_sagas")
        if columns == _TARGET_SAGA_COLUMNS:
            return
        if columns != _OLD_SAGA_COLUMNS:
            raise IntegrationSchemaError("unsupported business v2 saga schema")

        for trigger in (
            "business_v2_saga_identity_immutable",
            "business_v2_saga_state_monotonic",
            "business_v2_saga_no_delete",
            "business_v2_saga_event_no_update",
            "business_v2_saga_event_no_delete",
        ):
            connection.execute(f'DROP TRIGGER IF EXISTS "{trigger}"')
        connection.execute("DROP TABLE IF EXISTS business_v2_submission_sagas_repaired")
        connection.execute(
            """
            CREATE TABLE business_v2_submission_sagas_repaired (
                processing_order_ref TEXT PRIMARY KEY,
                submission_idempotency_key TEXT NOT NULL UNIQUE,
                queue_request_id TEXT NOT NULL UNIQUE,
                cdk_id INTEGER NOT NULL UNIQUE,
                category TEXT NOT NULL CHECK (
                    category IN ('plus', 'pro_5x', 'pro_20x')
                ),
                state TEXT NOT NULL CHECK (
                    state IN ('cdk_submitted', 'queue_created', 'complete')
                ),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (cdk_id) REFERENCES cdk_codes(id)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO business_v2_submission_sagas_repaired(
                processing_order_ref, submission_idempotency_key,
                queue_request_id, cdk_id, category, state,
                created_at, updated_at
            )
            SELECT old.processing_order_ref, old.submission_request_id,
                   old.queue_request_id, old.cdk_id, old.category,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM processing_orders AS orders
                       WHERE orders.processing_order_ref = old.processing_order_ref
                         AND orders.category = old.category
                   ) THEN 'complete' ELSE 'cdk_submitted' END,
                   old.created_at, old.updated_at
            FROM business_v2_submission_sagas AS old
            """
        )
        connection.execute("DROP TABLE business_v2_saga_events")
        connection.execute("DROP TABLE business_v2_submission_sagas")
        connection.execute(
            "ALTER TABLE business_v2_submission_sagas_repaired "
            "RENAME TO business_v2_submission_sagas"
        )
        connection.execute(
            """
            CREATE TABLE business_v2_saga_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                processing_order_ref TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('cdk_submitted', 'queue_created', 'complete')
                ),
                created_at TEXT NOT NULL,
                UNIQUE (processing_order_ref, state),
                FOREIGN KEY (processing_order_ref)
                    REFERENCES business_v2_submission_sagas(processing_order_ref)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO business_v2_saga_events(
                processing_order_ref, state, created_at
            )
            SELECT processing_order_ref, 'cdk_submitted', created_at
            FROM business_v2_submission_sagas
            """
        )
        connection.execute(
            """
            INSERT INTO business_v2_saga_events(
                processing_order_ref, state, created_at
            )
            SELECT processing_order_ref, stage.state, updated_at
            FROM business_v2_submission_sagas
            JOIN (
                SELECT 'queue_created' AS state
                UNION ALL SELECT 'complete'
            ) AS stage
            WHERE business_v2_submission_sagas.state = 'complete'
            """
        )
        connection.execute(
            "UPDATE business_v2_schema_migrations "
            "SET name = 'submission_queue_saga' WHERE version = 1"
        )
        self._execute_sqlite_script(connection, self._trigger_script())

    def _validate_integration_schema(self, connection: sqlite3.Connection) -> None:
        required_columns = {
            "business_v2_schema_migrations": {"version", "name", "applied_at"},
            "business_v2_submission_sagas": _TARGET_SAGA_COLUMNS,
            "business_v2_saga_events": {
                "event_id",
                "processing_order_ref",
                "state",
                "created_at",
            },
        }
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table'"
            )
        }
        if not set(required_columns).issubset(present):
            raise IntegrationSchemaError("business v2 integration schema is incomplete")
        versions = tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT version, name FROM business_v2_schema_migrations ORDER BY version"
            )
        )
        expected_versions = tuple((version, name) for version, name, _ in _MIGRATIONS)
        if versions != expected_versions:
            raise IntegrationSchemaError("business v2 migration versions are invalid")

        for table, expected_columns in required_columns.items():
            columns = self._table_columns(connection, table)
            if columns != expected_columns:
                raise IntegrationSchemaError(
                    "business v2 integration schema columns are incompatible"
                )
            if table == "business_v2_schema_migrations":
                continue
            for column in expected_columns:
                if any(part in column for part in _FORBIDDEN_INTEGRATION_COLUMN_PARTS):
                    raise IntegrationSchemaError(
                        "business v2 integration schema contains a prohibited field"
                    )

        required_triggers = {
            "business_v2_saga_identity_immutable",
            "business_v2_saga_state_monotonic",
            "business_v2_saga_no_delete",
            "business_v2_saga_event_no_update",
            "business_v2_saga_event_no_delete",
        }
        triggers = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'trigger' "
                "AND name LIKE 'business_v2_%'"
            )
        }
        if triggers != required_triggers:
            raise IntegrationSchemaError("business v2 integration triggers are incompatible")

    @staticmethod
    def _trigger_script() -> str:
        return """
        CREATE TRIGGER IF NOT EXISTS business_v2_saga_identity_immutable
        BEFORE UPDATE OF processing_order_ref, submission_idempotency_key,
                         queue_request_id, cdk_id, category, created_at
        ON business_v2_submission_sagas
        BEGIN
            SELECT RAISE(ABORT, 'business v2 saga identity is immutable');
        END;
        CREATE TRIGGER IF NOT EXISTS business_v2_saga_state_monotonic
        BEFORE UPDATE OF state ON business_v2_submission_sagas
        WHEN CASE OLD.state
                 WHEN 'cdk_submitted' THEN 1
                 WHEN 'queue_created' THEN 2
                 WHEN 'complete' THEN 3
             END >
             CASE NEW.state
                 WHEN 'cdk_submitted' THEN 1
                 WHEN 'queue_created' THEN 2
                 WHEN 'complete' THEN 3
             END
        BEGIN
            SELECT RAISE(ABORT, 'business v2 saga state cannot regress');
        END;
        CREATE TRIGGER IF NOT EXISTS business_v2_saga_no_delete
        BEFORE DELETE ON business_v2_submission_sagas
        BEGIN
            SELECT RAISE(ABORT, 'business v2 sagas cannot be deleted');
        END;
        CREATE TRIGGER IF NOT EXISTS business_v2_saga_event_no_update
        BEFORE UPDATE ON business_v2_saga_events
        BEGIN
            SELECT RAISE(ABORT, 'business v2 saga events are immutable');
        END;
        CREATE TRIGGER IF NOT EXISTS business_v2_saga_event_no_delete
        BEFORE DELETE ON business_v2_saga_events
        BEGIN
            SELECT RAISE(ABORT, 'business v2 saga events cannot be deleted');
        END;
        """

    @staticmethod
    def _execute_sqlite_script(connection: sqlite3.Connection, script: str) -> None:
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if not sqlite3.complete_statement(statement):
                continue
            if statement.strip():
                connection.execute(statement)
            statement = ""
        if statement.strip():
            raise IntegrationSchemaError("integration migration contains incomplete SQL")

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
        return {
            str(row[1]).lower()
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        }

    def _connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=self._timeout_seconds,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA recursive_triggers = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self._timeout_seconds * 1000)}")
        return connection

    def _cdk_domain(self) -> CdkDomain:
        return CdkDomain(self.database_path, timeout_seconds=self._timeout_seconds)

    @staticmethod
    def _new_code() -> str:
        while True:
            body = "".join(secrets.choice(CDK_ALPHABET) for _ in range(CDK_BODY_LENGTH))
            if any(character.isalpha() for character in body) and any(
                character.isdigit() for character in body
            ):
                return CDK_PREFIX + body

    @staticmethod
    def _queue_request_id(processing_order_ref: str, idempotency_key: str) -> str:
        digest = hashlib.sha256(
            b"recharge-app-business-v2-queue-v2\0"
            + processing_order_ref.encode("utf-8")
            + b"\0"
            + idempotency_key.encode("utf-8")
        ).hexdigest()
        return f"b2q_{digest}"

    @staticmethod
    def _required_text(value: str, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _page_payload(page: object) -> Mapping[str, object]:
        return {
            "items": [asdict(item) for item in page.items],
            "total": page.total,
            "limit": page.limit,
            "offset": page.offset,
        }

    @staticmethod
    def _utc_now(connection: sqlite3.Connection) -> str:
        row = connection.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
        ).fetchone()
        return str(row[0])

    @staticmethod
    def _saga_from_row(row: sqlite3.Row) -> SagaSnapshot:
        return SagaSnapshot(
            processing_order_ref=str(row["processing_order_ref"]),
            submission_idempotency_key=str(row["submission_idempotency_key"]),
            queue_request_id=str(row["queue_request_id"]),
            cdk_id=int(row["cdk_id"]),
            category=str(row["category"]),
            state=str(row["state"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


__all__ = [
    "BusinessService",
    "BusinessV2Error",
    "CONTRACT_VERSION",
    "DEFAULT_DATABASE_PATH",
    "GeneratedBatch",
    "IntegrationSchemaError",
    "SagaConflict",
    "SagaIncomplete",
    "SagaSnapshot",
    "SubmissionOutcome",
]
