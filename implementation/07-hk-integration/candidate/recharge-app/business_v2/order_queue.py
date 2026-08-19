"""SQLite domain model for CDK processing-order scheduling.

This module deliberately stops at the order/resource-reservation boundary.  It
does not contain browser execution logic, card data, or card counters.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Protocol, Sequence


VALID_CATEGORIES = frozenset({"plus", "pro_5x", "pro_20x"})
VALID_STATUSES = frozenset(
    {
        "queued",
        "waiting_resource",
        "processing",
        "paused",
        "manual_required",
        "completed",
        "failed",
        "cancelled",
    }
)
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
RESULT_STATUSES = frozenset({"completed", "failed", "manual_required"})
RESERVATION_RESERVED = "RESERVED"
RESERVATION_WAITING_RESOURCE = "WAITING_RESOURCE"
RESERVATION_WAITING_REASON = "NO_ELIGIBLE_RESOURCE"
REQUEST_SUPERSEDED_REASON = "REQUEST_SUPERSEDED"
REQUEST_RETIRED_REASON = "REQUEST_RETIRED"
RESERVATION_TERMINAL_REASONS = frozenset(
    {REQUEST_SUPERSEDED_REASON, REQUEST_RETIRED_REASON}
)
VALID_RESERVATION_DECISIONS = frozenset(
    {RESERVATION_RESERVED, RESERVATION_WAITING_RESOURCE}
)
RESERVATION_DECISION_FIELDS = frozenset(
    {"status", "reservation_ref", "resource_ref", "reason_code"}
)
COMPENSATION_RELEASED = "RELEASED"
COMPENSATION_UNCERTAIN = "UNCERTAIN"
COMPENSATION_RELEASE_FIELDS = frozenset(
    {
        "status",
        "active_lease",
        "active_occupancy",
        "pending_result",
        "reason_code",
        "superseded_request_id",
        "current_request_id",
    }
)
REQUEST_BINDING_CURRENT = "CURRENT"
REQUEST_BINDING_SUPERSEDED = "SUPERSEDED"
REQUEST_BINDING_RETIRED = "RETIRED"
MANUAL_REQUEUE_REASON = "MANUAL_REQUEUE"


class OrderQueueError(RuntimeError):
    """Base exception for order queue domain failures."""


class InvalidCategory(OrderQueueError, ValueError):
    """Raised when a category is outside the frozen category set."""


class InvalidStatus(OrderQueueError, ValueError):
    """Raised when a status is unknown or invalid for an operation."""


class OrderNotFound(OrderQueueError, LookupError):
    """Raised when a processing-order reference does not exist."""


class InvalidTransition(OrderQueueError):
    """Raised when an order cannot make the requested state transition."""


class IdempotencyConflict(OrderQueueError):
    """Raised when a request ID is reused with different input."""


class ImmutableOrderConflict(OrderQueueError, ValueError):
    """Raised when an existing order is recreated with another category."""


class ReservationProtocolError(OrderQueueError):
    """Raised when the resource gateway violates the minimal 03/04 contract."""


@dataclass(frozen=True)
class ProcessingOrder:
    processing_order_ref: str
    category: str
    original_global_seq: int
    dispatch_seq: int
    status: str
    reservation_ref: Optional[str]
    resource_ref: Optional[str]
    resource_request_id: Optional[str]
    version: int
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ResourceRequest:
    processing_order_ref: str
    category: str
    dispatch_seq: int
    request_id: str

    def to_payload(self) -> dict[str, Any]:
        order_ref = _required_text(self.processing_order_ref, "processing_order_ref")
        category = _category(self.category)
        if (
            not isinstance(self.dispatch_seq, int)
            or isinstance(self.dispatch_seq, bool)
            or self.dispatch_seq <= 0
        ):
            raise ValueError("dispatch_seq must be a positive integer")
        request_id = _required_text(self.request_id, "request_id")
        return {
            "processing_order_ref": order_ref,
            "category": category,
            "dispatch_seq": self.dispatch_seq,
            "request_id": request_id,
        }


@dataclass(frozen=True)
class ReservationDecision:
    status: str
    reservation_ref: Optional[str] = None
    resource_ref: Optional[str] = None
    reason_code: Optional[str] = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> "ReservationDecision":
        if not isinstance(payload, Mapping):
            raise ReservationProtocolError(
                "resource gateway must return a JSON object"
            )
        if set(payload) != RESERVATION_DECISION_FIELDS:
            raise ReservationProtocolError(
                "reservation decision fields must be exactly "
                f"{sorted(RESERVATION_DECISION_FIELDS)}"
            )

        status = payload["status"]
        reservation_ref = payload["reservation_ref"]
        resource_ref = payload["resource_ref"]
        reason_code = payload["reason_code"]
        if not isinstance(status, str) or status not in VALID_RESERVATION_DECISIONS:
            raise ReservationProtocolError(
                "reservation decision status must be RESERVED or WAITING_RESOURCE"
            )

        if status == RESERVATION_RESERVED:
            if (
                not isinstance(reservation_ref, str)
                or not reservation_ref.strip()
                or not isinstance(resource_ref, str)
                or not resource_ref.strip()
                or reason_code is not None
            ):
                raise ReservationProtocolError(
                    "RESERVED requires non-empty opaque reservation_ref and "
                    "resource_ref with no reason_code"
                )
        elif (
            reservation_ref is not None
            or resource_ref is not None
            or reason_code
            not in {RESERVATION_WAITING_REASON, *RESERVATION_TERMINAL_REASONS}
        ):
            raise ReservationProtocolError(
                "WAITING_RESOURCE requires an approved reason_code and empty references"
            )

        return cls(
            status=status,
            reservation_ref=reservation_ref,
            resource_ref=resource_ref,
            reason_code=reason_code,
        )

    @property
    def is_terminal_request(self) -> bool:
        return (
            self.status == RESERVATION_WAITING_RESOURCE
            and self.reason_code in RESERVATION_TERMINAL_REASONS
        )


@dataclass(frozen=True)
class CompensationReleaseDecision:
    status: str
    active_lease: bool
    active_occupancy: bool
    pending_result: bool
    reason_code: Optional[str]
    superseded_request_id: str
    current_request_id: Optional[str]

    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
        *,
        expected_superseded_request_id: str,
        expected_current_request_id: str,
    ) -> "CompensationReleaseDecision":
        if not isinstance(payload, Mapping):
            raise ReservationProtocolError(
                "compensation release must return a JSON object"
            )
        if set(payload) != COMPENSATION_RELEASE_FIELDS:
            raise ReservationProtocolError(
                "compensation release fields must be exactly "
                f"{sorted(COMPENSATION_RELEASE_FIELDS)}"
            )
        status = payload["status"]
        active_lease = payload["active_lease"]
        active_occupancy = payload["active_occupancy"]
        pending_result = payload["pending_result"]
        reason_code = payload["reason_code"]
        superseded_request_id = payload["superseded_request_id"]
        current_request_id = payload["current_request_id"]
        if status not in {COMPENSATION_RELEASED, COMPENSATION_UNCERTAIN}:
            raise ReservationProtocolError(
                "compensation release status must be RELEASED or UNCERTAIN"
            )
        if any(
            type(value) is not bool
            for value in (active_lease, active_occupancy, pending_result)
        ):
            raise ReservationProtocolError(
                "compensation activity fields must be JSON booleans"
            )
        if superseded_request_id != expected_superseded_request_id:
            raise ReservationProtocolError(
                "compensation response references another superseded request"
            )
        if status == COMPENSATION_RELEASED:
            if (
                active_lease
                or active_occupancy
                or pending_result
                or reason_code != REQUEST_SUPERSEDED_REASON
                or current_request_id != expected_current_request_id
            ):
                raise ReservationProtocolError(
                    "RELEASED requires the proposed current request, no active "
                    "state, and REQUEST_SUPERSEDED"
                )
        else:
            if (
                not isinstance(reason_code, str)
                or not reason_code.strip()
                or current_request_id is not None
            ):
                raise ReservationProtocolError(
                    "UNCERTAIN requires no current request and a reason_code"
                )
        return cls(
            status=str(status),
            active_lease=active_lease,
            active_occupancy=active_occupancy,
            pending_result=pending_result,
            reason_code=reason_code,
            superseded_request_id=str(superseded_request_id),
            current_request_id=(
                str(current_request_id) if current_request_id is not None else None
            ),
        )

    @property
    def permits_supersede(self) -> bool:
        return (
            self.status == COMPENSATION_RELEASED
            and not self.active_lease
            and not self.active_occupancy
            and not self.pending_result
            and self.reason_code == REQUEST_SUPERSEDED_REASON
            and self.current_request_id is not None
        )


@dataclass(frozen=True)
class RetirementDecision:
    @classmethod
    def from_payload(
        cls,
        payload: Mapping[str, Any],
    ) -> "RetirementDecision":
        decision = ReservationDecision.from_payload(payload)
        if (
            decision.status != RESERVATION_WAITING_RESOURCE
            or decision.reservation_ref is not None
            or decision.resource_ref is not None
            or decision.reason_code != REQUEST_RETIRED_REASON
        ):
            raise ReservationProtocolError(
                "manual retirement requires WAITING_RESOURCE/REQUEST_RETIRED"
            )
        return cls()


@dataclass(frozen=True)
class ResourceRequestBinding:
    request_id: str
    processing_order_ref: str
    category: str
    dispatch_seq: int
    state: str
    superseded_by_request_id: Optional[str]
    reason_code: Optional[str]
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AuditEvent:
    event_id: int
    processing_order_ref: str
    original_global_seq: int
    dispatch_seq: int
    request_id: str
    action: str
    from_status: Optional[str]
    to_status: str
    old_dispatch_seq: Optional[int]
    new_dispatch_seq: int
    created_at: str
    details: Mapping[str, Any]


class ResourceGateway(Protocol):
    def reserve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Exchange strict JSON-compatible reservation payloads."""

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return an explicit release/activity confirmation payload."""

    def retire(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Atomically retire one never-reserved waiting request."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_queue_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_queue_sequence (
    sequence_name TEXT PRIMARY KEY,
    current_value INTEGER NOT NULL CHECK (current_value >= 0)
);

INSERT OR IGNORE INTO order_queue_sequence(sequence_name, current_value)
VALUES ('global_dispatch', 0);

CREATE TABLE IF NOT EXISTS processing_orders (
    processing_order_ref TEXT PRIMARY KEY,
    category TEXT NOT NULL CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    original_global_seq INTEGER NOT NULL UNIQUE CHECK (original_global_seq > 0),
    dispatch_seq INTEGER NOT NULL UNIQUE CHECK (dispatch_seq > 0),
    status TEXT NOT NULL CHECK (
        status IN (
            'queued', 'waiting_resource', 'processing', 'paused',
            'manual_required', 'completed', 'failed', 'cancelled'
        )
    ),
    reservation_ref TEXT,
    resource_ref TEXT,
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_processing_orders_dispatch
ON processing_orders(status, dispatch_seq);

CREATE INDEX IF NOT EXISTS idx_processing_orders_category_dispatch
ON processing_orders(category, status, dispatch_seq);

CREATE TABLE IF NOT EXISTS order_request_idempotency (
    request_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_state_audit (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    processing_order_ref TEXT NOT NULL,
    request_id TEXT NOT NULL,
    action TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    old_dispatch_seq INTEGER,
    new_dispatch_seq INTEGER NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(processing_order_ref)
        REFERENCES processing_orders(processing_order_ref)
);

CREATE INDEX IF NOT EXISTS idx_order_state_audit_order
ON order_state_audit(processing_order_ref, event_id);

CREATE INDEX IF NOT EXISTS idx_order_state_audit_request
ON order_state_audit(request_id, event_id);

CREATE VIEW IF NOT EXISTS processing_orders_plus AS
SELECT * FROM processing_orders WHERE category = 'plus';

CREATE VIEW IF NOT EXISTS processing_orders_pro_5x AS
SELECT * FROM processing_orders WHERE category = 'pro_5x';

CREATE VIEW IF NOT EXISTS processing_orders_pro_20x AS
SELECT * FROM processing_orders WHERE category = 'pro_20x';

CREATE TRIGGER IF NOT EXISTS trg_processing_orders_immutable_identity
BEFORE UPDATE OF processing_order_ref, category, original_global_seq
ON processing_orders
WHEN NEW.processing_order_ref <> OLD.processing_order_ref
  OR NEW.category <> OLD.category
  OR NEW.original_global_seq <> OLD.original_global_seq
BEGIN
    SELECT RAISE(ABORT, 'processing order identity fields are immutable');
END;

"""

_RESOURCE_REQUEST_BINDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS resource_request_bindings (
    request_id TEXT PRIMARY KEY,
    processing_order_ref TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('plus', 'pro_5x', 'pro_20x')),
    dispatch_seq INTEGER NOT NULL CHECK (dispatch_seq > 0),
    state TEXT NOT NULL CHECK (state IN ('CURRENT', 'SUPERSEDED', 'RETIRED')),
    superseded_by_request_id TEXT,
    reason_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(processing_order_ref)
        REFERENCES processing_orders(processing_order_ref),
    UNIQUE(request_id, processing_order_ref, category, dispatch_seq),
    FOREIGN KEY(
        superseded_by_request_id, processing_order_ref, category, dispatch_seq
    ) REFERENCES resource_request_bindings(
        request_id, processing_order_ref, category, dispatch_seq
    ) DEFERRABLE INITIALLY DEFERRED,
    CHECK (superseded_by_request_id IS NULL OR superseded_by_request_id <> request_id),
    CHECK (
        (state = 'CURRENT' AND superseded_by_request_id IS NULL)
        OR (
            state = 'SUPERSEDED'
            AND superseded_by_request_id IS NOT NULL
            AND reason_code = 'REQUEST_SUPERSEDED'
        )
        OR (
            state = 'RETIRED'
            AND superseded_by_request_id IS NULL
            AND reason_code = 'MANUAL_REQUEUE'
        )
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_resource_request_binding_current_order
ON resource_request_bindings(processing_order_ref)
WHERE state = 'CURRENT';

CREATE INDEX IF NOT EXISTS idx_resource_request_binding_order_history
ON resource_request_bindings(processing_order_ref, dispatch_seq, created_at);

CREATE TRIGGER IF NOT EXISTS trg_resource_request_binding_identity_immutable
BEFORE UPDATE OF request_id, processing_order_ref, category, dispatch_seq, created_at
ON resource_request_bindings
BEGIN
    SELECT RAISE(ABORT, 'resource request binding identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_resource_request_binding_state_forward_only
BEFORE UPDATE OF state ON resource_request_bindings
WHEN OLD.state <> 'CURRENT' OR NEW.state NOT IN ('SUPERSEDED', 'RETIRED')
BEGIN
    SELECT RAISE(ABORT, 'resource request binding state is forward-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_resource_request_binding_terminal_immutable
BEFORE UPDATE ON resource_request_bindings
WHEN OLD.state IN ('SUPERSEDED', 'RETIRED')
BEGIN
    SELECT RAISE(ABORT, 'terminal resource request binding is immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_resource_request_binding_no_delete
BEFORE DELETE ON resource_request_bindings
BEGIN
    SELECT RAISE(ABORT, 'resource request bindings cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS trg_processing_order_current_request
BEFORE UPDATE OF resource_request_id, dispatch_seq ON processing_orders
WHEN (OLD.resource_request_id IS NOT NULL AND NEW.resource_request_id IS NULL)
 OR (
     NEW.resource_request_id IS NOT NULL
     AND NOT EXISTS (
         SELECT 1
         FROM resource_request_bindings AS binding
         WHERE binding.request_id = NEW.resource_request_id
           AND binding.processing_order_ref = NEW.processing_order_ref
           AND binding.category = NEW.category
           AND binding.dispatch_seq = NEW.dispatch_seq
           AND binding.state = 'CURRENT'
     )
 )
BEGIN
    SELECT RAISE(ABORT, 'processing order requires one current request binding');
END;
"""

_REQUIRED_SCHEMA_COLUMNS = {
    "order_queue_schema_migrations": {
        "version",
        "name",
        "applied_at",
    },
    "order_queue_sequence": {"sequence_name", "current_value"},
    "processing_orders": {
        "processing_order_ref",
        "category",
        "original_global_seq",
        "dispatch_seq",
        "status",
        "reservation_ref",
        "resource_ref",
        "resource_request_id",
        "version",
        "created_at",
        "updated_at",
    },
    "order_request_idempotency": {
        "request_id",
        "operation",
        "request_fingerprint",
        "response_json",
        "created_at",
    },
    "order_state_audit": {
        "event_id",
        "processing_order_ref",
        "request_id",
        "action",
        "from_status",
        "to_status",
        "old_dispatch_seq",
        "new_dispatch_seq",
        "details_json",
        "created_at",
    },
    "resource_request_bindings": {
        "request_id",
        "processing_order_ref",
        "category",
        "dispatch_seq",
        "state",
        "superseded_by_request_id",
        "reason_code",
        "created_at",
        "updated_at",
    },
}

_REQUIRED_SCHEMA_OBJECTS = {
    "idx_processing_orders_dispatch": "index",
    "idx_processing_orders_category_dispatch": "index",
    "idx_order_state_audit_order": "index",
    "idx_order_state_audit_request": "index",
    "uq_processing_orders_resource_request": "index",
    "uq_resource_request_binding_current_order": "index",
    "idx_resource_request_binding_order_history": "index",
    "processing_orders_plus": "view",
    "processing_orders_pro_5x": "view",
    "processing_orders_pro_20x": "view",
    "trg_processing_orders_immutable_identity": "trigger",
    "trg_resource_request_binding_identity_immutable": "trigger",
    "trg_resource_request_binding_state_forward_only": "trigger",
    "trg_resource_request_binding_terminal_immutable": "trigger",
    "trg_resource_request_binding_no_delete": "trigger",
    "trg_processing_order_current_request": "trigger",
}


class OrderQueue:
    """Transactional SQLite repository and scheduler for processing orders."""

    def __init__(
        self,
        database: str | os.PathLike[str] = "order_queue.db",
        *,
        timeout: float = 30.0,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self._timeout = float(timeout)
        self._keeper: Optional[sqlite3.Connection] = None

        database_text = os.fspath(database)
        if database_text == ":memory:":
            # A keeper connection makes independent operation connections share
            # the same in-memory database, including across test threads.
            self._database = f"file:order_queue_{uuid.uuid4().hex}?mode=memory&cache=shared"
            self._uri = True
            self._keeper = self._new_connection()
        else:
            self._database = str(Path(database_text))
            self._uri = self._database.startswith("file:")

    def close(self) -> None:
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None

    def __enter__(self) -> "OrderQueue":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def migrate(self) -> None:
        """Apply versioned migrations atomically and reject schema drift."""
        with self._transaction() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS order_queue_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            applied = {
                int(row["version"])
                for row in connection.execute(
                    "SELECT version FROM order_queue_schema_migrations"
                ).fetchall()
            }

            if 1 not in applied:
                _execute_sqlite_script(connection, _SCHEMA)
                self._record_migration(
                    connection, 1, "initial_order_queue_domain"
                )

            columns = self._table_columns(connection, "processing_orders")
            if 2 not in applied:
                if "resource_ref" not in columns:
                    connection.execute(
                        "ALTER TABLE processing_orders ADD COLUMN resource_ref TEXT"
                    )
                self._record_migration(connection, 2, "add_opaque_resource_ref")
            elif "resource_ref" not in columns:
                raise OrderQueueError(
                    "schema migration 2 is recorded but resource_ref is missing"
                )

            columns = self._table_columns(connection, "processing_orders")
            if 3 not in applied:
                if "resource_request_id" not in columns:
                    connection.execute(
                        """
                        ALTER TABLE processing_orders
                        ADD COLUMN resource_request_id TEXT
                        """
                    )
                self._backfill_resource_request_ids(connection)
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS
                        uq_processing_orders_resource_request
                    ON processing_orders(resource_request_id)
                    WHERE resource_request_id IS NOT NULL
                    """
                )
                self._record_migration(
                    connection, 3, "add_per_order_resource_request_id"
                )

            if 4 not in applied:
                _execute_sqlite_script(connection, _RESOURCE_REQUEST_BINDING_SCHEMA)
                self._backfill_resource_request_bindings(connection)
                self._record_migration(
                    connection,
                    4,
                    "add_resource_request_binding_lifecycle",
                )

            self._repair_superseded_order_pointers(connection)
            self._validate_schema(connection)

    @staticmethod
    def _record_migration(
        connection: sqlite3.Connection, version: int, name: str
    ) -> None:
        connection.execute(
            """
            INSERT INTO order_queue_schema_migrations(
                version, name, applied_at
            ) VALUES (?, ?, ?)
            """,
            (version, name, _utc_now(connection)),
        )

    @staticmethod
    def _table_columns(
        connection: sqlite3.Connection, table_name: str
    ) -> set[str]:
        return {
            str(row["name"])
            for row in connection.execute(
                f"PRAGMA table_info({table_name})"
            ).fetchall()
        }

    @classmethod
    def _backfill_resource_request_ids(
        cls, connection: sqlite3.Connection
    ) -> None:
        rows = connection.execute(
            """
            SELECT orders.processing_order_ref, orders.dispatch_seq,
                   (
                       SELECT audit.request_id
                       FROM order_state_audit AS audit
                       WHERE audit.processing_order_ref = orders.processing_order_ref
                         AND audit.action IN ('resource_unavailable', 'claim')
                         AND audit.new_dispatch_seq = orders.dispatch_seq
                       ORDER BY audit.event_id DESC
                       LIMIT 1
                   ) AS legacy_request_id
            FROM processing_orders AS orders
            WHERE orders.resource_request_id IS NULL
            ORDER BY orders.dispatch_seq ASC
            """
        ).fetchall()
        used = {
            str(existing["resource_request_id"])
            for existing in connection.execute(
                """
                SELECT resource_request_id FROM processing_orders
                WHERE resource_request_id IS NOT NULL
                """
            ).fetchall()
        }
        for row in rows:
            legacy_request_id = row["legacy_request_id"]
            if legacy_request_id is None:
                continue
            candidate = str(legacy_request_id)
            if candidate in used:
                candidate = _resource_request_id(
                    str(row["processing_order_ref"]), int(row["dispatch_seq"])
                )
            used.add(candidate)
            connection.execute(
                """
                UPDATE processing_orders
                SET resource_request_id = ?
                WHERE processing_order_ref = ?
                  AND resource_request_id IS NULL
                """,
                (candidate, row["processing_order_ref"]),
            )

    @staticmethod
    def _backfill_resource_request_bindings(connection: sqlite3.Connection) -> None:
        now = _utc_now(connection)
        connection.execute(
            """
            INSERT OR IGNORE INTO resource_request_bindings(
                request_id, processing_order_ref, category, dispatch_seq,
                state, superseded_by_request_id, reason_code,
                created_at, updated_at
            )
            SELECT resource_request_id, processing_order_ref, category,
                   dispatch_seq, 'CURRENT', NULL,
                   CASE
                       WHEN status = 'waiting_resource'
                       THEN 'NO_ELIGIBLE_RESOURCE'
                       ELSE NULL
                   END,
                   ?, ?
            FROM processing_orders
            WHERE resource_request_id IS NOT NULL
            """,
            (now, now),
        )

    @classmethod
    def _repair_superseded_order_pointers(
        cls,
        connection: sqlite3.Connection,
        processing_order_ref: Optional[str] = None,
    ) -> int:
        """Finish a locally durable supersede after an interrupted pointer update."""
        where = "" if processing_order_ref is None else "AND orders.processing_order_ref = ?"
        parameters: Sequence[Any] = () if processing_order_ref is None else (
            processing_order_ref,
        )
        rows = connection.execute(
            f"""
            SELECT orders.processing_order_ref, orders.status,
                   orders.dispatch_seq, orders.version,
                   orders.resource_request_id AS order_request_id,
                   old.request_id AS old_request_id,
                   current.request_id AS current_request_id
            FROM processing_orders AS orders
            JOIN resource_request_bindings AS current
              ON current.processing_order_ref = orders.processing_order_ref
             AND current.category = orders.category
             AND current.dispatch_seq = orders.dispatch_seq
             AND current.state = 'CURRENT'
            JOIN resource_request_bindings AS old
              ON old.processing_order_ref = orders.processing_order_ref
             AND old.category = orders.category
             AND old.dispatch_seq = orders.dispatch_seq
             AND old.state = 'SUPERSEDED'
             AND old.superseded_by_request_id = current.request_id
            WHERE (
                  orders.resource_request_id IS NULL
                  OR orders.resource_request_id = old.request_id
              )
              {where}
            ORDER BY orders.processing_order_ref
            """,
            parameters,
        ).fetchall()
        repaired = 0
        for row in rows:
            now = _utc_now(connection)
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET resource_request_id = ?, version = version + 1,
                    updated_at = ?
                WHERE processing_order_ref = ?
                  AND dispatch_seq = ?
                  AND version = ?
                  AND resource_request_id IS ?
                """,
                (
                    row["current_request_id"],
                    now,
                    row["processing_order_ref"],
                    row["dispatch_seq"],
                    row["version"],
                    row["order_request_id"],
                ),
            ).rowcount
            if changed != 1:
                raise InvalidTransition(
                    "superseded resource request pointer lost its repair race"
                )
            cls._append_audit(
                connection,
                str(row["processing_order_ref"]),
                str(row["current_request_id"]),
                "resource_request_superseded",
                str(row["status"]),
                str(row["status"]),
                int(row["dispatch_seq"]),
                int(row["dispatch_seq"]),
                {
                    "superseded_resource_request_id": row["old_request_id"],
                    "resource_request_id": row["current_request_id"],
                    "reason_code": REQUEST_SUPERSEDED_REASON,
                },
            )
            repaired += 1
        return repaired

    @classmethod
    def _validate_schema(cls, connection: sqlite3.Connection) -> None:
        migrations = {
            int(row["version"]): str(row["name"])
            for row in connection.execute(
                "SELECT version, name FROM order_queue_schema_migrations"
            )
        }
        expected_migrations = {
            1: "initial_order_queue_domain",
            2: "add_opaque_resource_ref",
            3: "add_per_order_resource_request_id",
            4: "add_resource_request_binding_lifecycle",
        }
        if migrations != expected_migrations:
            raise OrderQueueError("order queue migration versions are incompatible")

        for table_name, required_columns in _REQUIRED_SCHEMA_COLUMNS.items():
            actual_columns = cls._table_columns(connection, table_name)
            missing = required_columns - actual_columns
            if missing:
                raise OrderQueueError(
                    f"schema object {table_name!r} is missing columns "
                    f"{sorted(missing)}"
                )

        objects = {
            str(row["name"]): str(row["type"])
            for row in connection.execute(
                """
                SELECT name, type FROM sqlite_master
                WHERE name IN ({})
                """.format(
                    ",".join("?" for _ in _REQUIRED_SCHEMA_OBJECTS)
                ),
                tuple(_REQUIRED_SCHEMA_OBJECTS),
            ).fetchall()
        }
        for object_name, expected_type in _REQUIRED_SCHEMA_OBJECTS.items():
            if objects.get(object_name) != expected_type:
                raise OrderQueueError(
                    f"required {expected_type} {object_name!r} is missing"
                )

        binding_schema_row = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'resource_request_bindings'"
        ).fetchone()
        binding_schema = (
            "".join(str(binding_schema_row["sql"]).split()).lower()
            if binding_schema_row is not None and binding_schema_row["sql"]
            else ""
        )
        required_binding_fragments = (
            "andreason_code='manual_requeue'",
            "unique(request_id,processing_order_ref,category,dispatch_seq)",
            "foreignkey(superseded_by_request_id,processing_order_ref,category,"
            "dispatch_seq)referencesresource_request_bindings(request_id,"
            "processing_order_ref,category,dispatch_seq)deferrableinitiallydeferred",
        )
        if any(fragment not in binding_schema for fragment in required_binding_fragments):
            raise OrderQueueError(
                "resource request binding constraints do not match contract v4"
            )

        pointer_trigger_row = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'trigger' AND name = 'trg_processing_order_current_request'"
        ).fetchone()
        pointer_trigger = (
            "".join(str(pointer_trigger_row["sql"]).split()).lower()
            if pointer_trigger_row is not None and pointer_trigger_row["sql"]
            else ""
        )
        if (
            "beforeupdateofresource_request_id,dispatch_seqonprocessing_orders"
            not in pointer_trigger
            or "old.resource_request_idisnotnullandnew.resource_request_idisnull"
            not in pointer_trigger
        ):
            raise OrderQueueError(
                "processing order current-request trigger is incompatible"
            )

        resource_indexes = connection.execute(
            "PRAGMA index_list(processing_orders)"
        ).fetchall()
        resource_index = next(
            (
                row
                for row in resource_indexes
                if row["name"] == "uq_processing_orders_resource_request"
            ),
            None,
        )
        if (
            resource_index is None
            or int(resource_index["unique"]) != 1
            or int(resource_index["partial"]) != 1
        ):
            raise OrderQueueError(
                "resource_request_id must have a unique partial index"
            )

        binding_indexes = connection.execute(
            "PRAGMA index_list(resource_request_bindings)"
        ).fetchall()
        current_binding_index = next(
            (
                row
                for row in binding_indexes
                if row["name"] == "uq_resource_request_binding_current_order"
            ),
            None,
        )
        if (
            current_binding_index is None
            or int(current_binding_index["unique"]) != 1
            or int(current_binding_index["partial"]) != 1
        ):
            raise OrderQueueError(
                "current resource request binding must have a unique partial index"
            )
        current_binding_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'index' "
            "AND name = 'uq_resource_request_binding_current_order'"
        ).fetchone()
        current_binding_sql = (
            "".join(str(current_binding_sql_row["sql"]).split()).lower()
            if current_binding_sql_row is not None and current_binding_sql_row["sql"]
            else ""
        )
        if "wherestate='current'" not in current_binding_sql:
            raise OrderQueueError(
                "current resource request binding index predicate is incompatible"
            )

        invalid = connection.execute(
            """
            SELECT processing_order_ref
            FROM processing_orders
            WHERE status IN ('waiting_resource', 'processing')
              AND resource_request_id IS NULL
            LIMIT 1
            """
        ).fetchone()
        if invalid is not None:
            raise OrderQueueError(
                "waiting or processing order is missing resource_request_id: "
                f"{invalid['processing_order_ref']!r}"
            )

        invalid_binding = connection.execute(
            """
            SELECT orders.processing_order_ref
            FROM processing_orders AS orders
            LEFT JOIN resource_request_bindings AS binding
              ON binding.request_id = orders.resource_request_id
             AND binding.processing_order_ref = orders.processing_order_ref
             AND binding.category = orders.category
             AND binding.dispatch_seq = orders.dispatch_seq
             AND binding.state = 'CURRENT'
            WHERE (
                orders.resource_request_id IS NOT NULL
                AND binding.request_id IS NULL
            ) OR EXISTS (
                SELECT 1
                FROM resource_request_bindings AS current_binding
                WHERE current_binding.processing_order_ref = orders.processing_order_ref
                  AND current_binding.state = 'CURRENT'
                  AND (
                      orders.resource_request_id IS NULL
                      OR current_binding.request_id <> orders.resource_request_id
                  )
            )
            LIMIT 1
            """
        ).fetchone()
        if invalid_binding is not None:
            raise OrderQueueError(
                "processing order current request binding is inconsistent: "
                f"{invalid_binding['processing_order_ref']!r}"
            )

        sequence = connection.execute(
            """
            SELECT current_value FROM order_queue_sequence
            WHERE sequence_name = 'global_dispatch'
            """
        ).fetchone()
        maximum = connection.execute(
            """
            SELECT MAX(value) AS maximum_value
            FROM (
                SELECT MAX(original_global_seq) AS value FROM processing_orders
                UNION ALL
                SELECT MAX(dispatch_seq) AS value FROM processing_orders
            )
            """
        ).fetchone()
        maximum_value = int(maximum["maximum_value"] or 0)
        if sequence is None or int(sequence["current_value"]) < maximum_value:
            raise OrderQueueError(
                "authoritative sequence is behind persisted order sequences"
            )

    def create_order(
        self,
        processing_order_ref: str,
        category: str,
        request_id: str,
    ) -> ProcessingOrder:
        """Create one immutable-category order and atomically assign its sequence."""
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        category = _category(category)
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"order_ref": order_ref, "category": category})

        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, "create_order", fingerprint
            )
            if replay is not None:
                return _order_from_payload(replay["order"])

            existing = self._select_order(connection, order_ref)
            if existing is not None:
                if existing.category != category:
                    raise ImmutableOrderConflict(
                        f"order {order_ref!r} already has immutable category "
                        f"{existing.category!r}"
                    )
                response = {"order": asdict(existing)}
                self._store_idempotency(
                    connection,
                    request_id,
                    "create_order",
                    fingerprint,
                    response,
                )
                return existing

            sequence = self._allocate_sequence(connection)
            now = _utc_now(connection)
            connection.execute(
                """
                INSERT INTO processing_orders(
                    processing_order_ref, category, original_global_seq,
                    dispatch_seq, status, reservation_ref, resource_ref,
                    resource_request_id, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', NULL, NULL, NULL, 1, ?, ?)
                """,
                (order_ref, category, sequence, sequence, now, now),
            )
            self._append_audit(
                connection,
                order_ref,
                request_id,
                "create",
                None,
                "queued",
                None,
                sequence,
                {"category": category},
            )
            order = self._require_order(connection, order_ref)
            self._store_idempotency(
                connection,
                request_id,
                "create_order",
                fingerprint,
                {"order": asdict(order)},
            )
            return order

    def get_order(self, processing_order_ref: str) -> ProcessingOrder:
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        with self._connection() as connection:
            return self._require_order(connection, order_ref)

    def list_orders(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[ProcessingOrder]:
        """Return the public management projection from the single order table."""
        if category is not None:
            category = _category(category)
        if status is not None and statuses is not None:
            raise ValueError("use either status or statuses, not both")
        if status is not None:
            status_filters = (_status(status),)
        elif statuses is not None:
            if isinstance(statuses, (str, bytes)):
                raise ValueError("statuses must be a sequence of status strings")
            status_filters = tuple(dict.fromkeys(_status(item) for item in statuses))
            if not status_filters:
                return []
        else:
            status_filters = ()
        limit, offset = _pagination(limit, offset)

        clauses: list[str] = []
        parameters: list[Any] = []
        if category is not None:
            clauses.append("category = ?")
            parameters.append(category)
        if status_filters:
            placeholders = ",".join("?" for _ in status_filters)
            clauses.append(f"status IN ({placeholders})")
            parameters.extend(status_filters)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.extend((limit, offset))

        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM processing_orders
                {where}
                ORDER BY original_global_seq ASC
                LIMIT ? OFFSET ?
                """,
                parameters,
            ).fetchall()
        return [_order_from_row(row) for row in rows]

    def list_category_orders(
        self,
        category: str,
        *,
        status: Optional[str] = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[ProcessingOrder]:
        """A category page is a filter over the shared processing_orders table."""
        return self.list_orders(
            category=category,
            status=status,
            limit=limit,
            offset=offset,
        )

    def list_dispatch_queue(
        self,
        *,
        category: Optional[str] = None,
        limit: int = 1000,
    ) -> list[ProcessingOrder]:
        """Return only dispatch-visible queued/waiting orders in current priority."""
        if category is not None:
            category = _category(category)
        limit, _ = _pagination(limit, 0)
        category_clause = "AND category = ?" if category is not None else ""
        parameters: Sequence[Any] = (category, limit) if category else (limit,)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM processing_orders
                WHERE status IN ('queued', 'waiting_resource')
                {category_clause}
                ORDER BY dispatch_seq ASC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_order_from_row(row) for row in rows]

    def schedule_next(
        self,
        gateway: ResourceGateway,
        request_id: str,
    ) -> Optional[ProcessingOrder]:
        """Reserve and claim the first resource-capable queued order.

        The write transaction intentionally spans ``gateway.reserve`` so two
        schedulers cannot reserve the same order.  The gateway must therefore
        be a bounded, idempotent adapter and must not call back into this queue.
        """
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"scope": "public_dispatch_queue"})
        reserved_request: Optional[ResourceRequest] = None
        reserved_ref: Optional[str] = None

        try:
            with self._transaction() as connection:
                replay = self._idempotent_replay(
                    connection, request_id, "schedule_next", fingerprint
                )
                if replay is not None:
                    payload = replay.get("order")
                    return _order_from_payload(payload) if payload is not None else None

                self._repair_superseded_order_pointers(connection)
                candidates = connection.execute(
                    """
                    SELECT * FROM processing_orders
                    WHERE status = 'queued'
                    ORDER BY dispatch_seq ASC
                    """
                ).fetchall()

                for row in candidates:
                    order = _order_from_row(row)
                    order = self._ensure_resource_request_id(connection, order)
                    assert order.resource_request_id is not None
                    resource_request = ResourceRequest(
                        processing_order_ref=order.processing_order_ref,
                        category=order.category,
                        dispatch_seq=order.dispatch_seq,
                        request_id=order.resource_request_id,
                    )
                    decision_payload = gateway.reserve(resource_request.to_payload())
                    if (
                        isinstance(decision_payload, Mapping)
                        and isinstance(
                            decision_payload.get("reservation_ref"), str
                        )
                        and decision_payload["reservation_ref"].strip()
                    ):
                        reserved_request = resource_request
                        reserved_ref = decision_payload["reservation_ref"]
                    decision = ReservationDecision.from_payload(decision_payload)

                    if decision.status == RESERVATION_WAITING_RESOURCE:
                        if decision.is_terminal_request:
                            assert decision.reason_code is not None
                            binding_changed = connection.execute(
                                """
                                UPDATE resource_request_bindings
                                SET reason_code = ?, updated_at = ?
                                WHERE request_id = ? AND state = 'CURRENT'
                                """,
                                (
                                    decision.reason_code,
                                    _utc_now(connection),
                                    order.resource_request_id,
                                ),
                            ).rowcount
                            if binding_changed != 1:
                                raise InvalidTransition(
                                    "terminal resource request has no current binding"
                                )
                            changed = self._conditional_status_update(
                                connection,
                                order,
                                "manual_required",
                                reservation_ref=None,
                                resource_ref=None,
                            )
                            if not changed:
                                raise InvalidTransition(
                                    "terminal resource request lost its hold race"
                                )
                            self._append_audit(
                                connection,
                                order.processing_order_ref,
                                request_id,
                                "terminal_resource_request",
                                "queued",
                                "manual_required",
                                order.dispatch_seq,
                                order.dispatch_seq,
                                {
                                    "reason_code": decision.reason_code,
                                    "resource_request_id": order.resource_request_id,
                                },
                            )
                            continue
                        changed = self._conditional_status_update(
                            connection,
                            order,
                            "waiting_resource",
                            reservation_ref=None,
                            resource_ref=None,
                        )
                        if not changed:
                            continue
                        binding_changed = connection.execute(
                            """
                            UPDATE resource_request_bindings
                            SET reason_code = ?, updated_at = ?
                            WHERE request_id = ? AND state = 'CURRENT'
                            """,
                            (
                                RESERVATION_WAITING_REASON,
                                _utc_now(connection),
                                order.resource_request_id,
                            ),
                        ).rowcount
                        if binding_changed != 1:
                            raise InvalidTransition(
                                "waiting resource request has no current binding"
                            )
                        self._append_audit(
                            connection,
                            order.processing_order_ref,
                            request_id,
                            "resource_unavailable",
                            "queued",
                            "waiting_resource",
                            order.dispatch_seq,
                            order.dispatch_seq,
                            {
                                "reason_code": decision.reason_code,
                                "resource_request_id": order.resource_request_id,
                            },
                        )
                        continue

                    reservation_ref = decision.reservation_ref
                    resource_ref = decision.resource_ref
                    assert reservation_ref is not None
                    assert resource_ref is not None

                    changed = self._conditional_status_update(
                        connection,
                        order,
                        "processing",
                        reservation_ref=reservation_ref,
                        resource_ref=resource_ref,
                    )
                    if not changed:
                        raise InvalidTransition(
                            f"order {order.processing_order_ref!r} lost its claim race"
                        )
                    self._append_audit(
                        connection,
                        order.processing_order_ref,
                        request_id,
                        "claim",
                        "queued",
                        "processing",
                        order.dispatch_seq,
                        order.dispatch_seq,
                        {
                            "reservation_ref": reservation_ref,
                            "resource_ref": resource_ref,
                            "resource_request_id": order.resource_request_id,
                        },
                    )
                    claimed = self._require_order(connection, order.processing_order_ref)
                    self._store_idempotency(
                        connection,
                        request_id,
                        "schedule_next",
                        fingerprint,
                        {"order": asdict(claimed)},
                    )
                    return claimed

                self._store_idempotency(
                    connection,
                    request_id,
                    "schedule_next",
                    fingerprint,
                    {"order": None},
                )
                return None
        except BaseException as error:
            if reserved_request is not None and reserved_ref is not None:
                proposed_request_id = _rotated_resource_request_id(
                    reserved_request.processing_order_ref,
                    reserved_request.dispatch_seq,
                    reserved_request.request_id,
                )
                release_decision, hold_reason = _compensate_release(
                    gateway,
                    reserved_request,
                    reserved_ref,
                    proposed_request_id,
                    original_error=error,
                )
                if (
                    release_decision is not None
                    and release_decision.permits_supersede
                ):
                    self._supersede_compensated_resource_request(
                        reserved_request,
                        proposed_request_id,
                        original_error=error,
                    )
                else:
                    self._mark_compensation_manual_required(
                        reserved_request,
                        hold_reason,
                        original_error=error,
                    )
            raise

    def claim_order(
        self,
        processing_order_ref: str,
        reservation_ref: str,
        resource_ref: str,
        request_id: str,
    ) -> ProcessingOrder:
        """Conditionally claim a specifically reserved queued order."""
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        reservation_ref = _required_text(reservation_ref, "reservation_ref")
        resource_ref = _required_text(resource_ref, "resource_ref")
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint(
            {
                "order_ref": order_ref,
                "reservation_ref": reservation_ref,
                "resource_ref": resource_ref,
            }
        )

        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, "claim_order", fingerprint
            )
            if replay is not None:
                return _order_from_payload(replay["order"])

            order = self._require_order(connection, order_ref)
            if (
                order.status == "processing"
                and order.reservation_ref == reservation_ref
                and order.resource_ref == resource_ref
            ):
                claimed = order
            else:
                if order.status != "queued":
                    raise InvalidTransition(
                        f"cannot claim {order_ref!r} from {order.status!r}"
                    )
                order = self._ensure_resource_request_id(connection, order)
                if not self._conditional_status_update(
                    connection,
                    order,
                    "processing",
                    reservation_ref=reservation_ref,
                    resource_ref=resource_ref,
                ):
                    raise InvalidTransition(f"order {order_ref!r} lost its claim race")
                self._append_audit(
                    connection,
                    order_ref,
                    request_id,
                    "claim",
                    "queued",
                    "processing",
                    order.dispatch_seq,
                    order.dispatch_seq,
                    {
                        "reservation_ref": reservation_ref,
                        "resource_ref": resource_ref,
                        "resource_request_id": order.resource_request_id,
                    },
                )
                claimed = self._require_order(connection, order_ref)

            self._store_idempotency(
                connection,
                request_id,
                "claim_order",
                fingerprint,
                {"order": asdict(claimed)},
            )
            return claimed

    def restore_category(self, category: str, request_id: str) -> int:
        """Restore category waiters without changing their current dispatch_seq."""
        category = _category(category)
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"category": category})

        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, "restore_category", fingerprint
            )
            if replay is not None:
                return int(replay["restored_count"])

            rows = connection.execute(
                """
                SELECT * FROM processing_orders
                WHERE category = ? AND status = 'waiting_resource'
                ORDER BY dispatch_seq ASC
                """,
                (category,),
            ).fetchall()
            restored = 0
            for row in rows:
                order = _order_from_row(row)
                if not self._conditional_status_update(
                    connection,
                    order,
                    "queued",
                    reservation_ref=None,
                    resource_ref=None,
                ):
                    continue
                self._append_audit(
                    connection,
                    order.processing_order_ref,
                    request_id,
                    "resource_restored",
                    "waiting_resource",
                    "queued",
                    order.dispatch_seq,
                    order.dispatch_seq,
                    {"category": category},
                )
                restored += 1

            self._store_idempotency(
                connection,
                request_id,
                "restore_category",
                fingerprint,
                {"restored_count": restored},
            )
            return restored

    def requeue_order(
        self,
        processing_order_ref: str,
        request_id: str,
        gateway: ResourceGateway,
    ) -> ProcessingOrder:
        """Move one confirmed never-reserved resource waiter to the queue tail."""
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"order_ref": order_ref})

        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, "requeue_order", fingerprint
            )
            if replay is not None:
                return _order_from_payload(replay["order"])

            order = self._require_order(connection, order_ref)
            if order.status != "waiting_resource":
                raise InvalidTransition(
                    f"cannot manually requeue {order_ref!r} from {order.status!r}"
                )
            if order.resource_request_id is None:
                raise InvalidTransition("waiting order has no resource request")
            binding = self._require_current_binding(
                connection,
                order.resource_request_id,
                order,
            )
            if binding["reason_code"] != RESERVATION_WAITING_REASON:
                raise InvalidTransition(
                    "manual requeue requires NO_ELIGIBLE_RESOURCE history"
                )

            resource_request = ResourceRequest(
                processing_order_ref=order.processing_order_ref,
                category=order.category,
                dispatch_seq=order.dispatch_seq,
                request_id=order.resource_request_id,
            )
            try:
                retire_payload = resource_request.to_payload()
                retire_payload["reason_code"] = MANUAL_REQUEUE_REASON
                RetirementDecision.from_payload(gateway.retire(retire_payload))
            except BaseException as error:
                raise InvalidTransition(
                    "resource request retirement was not explicitly confirmed"
                ) from error

            new_dispatch_seq = self._allocate_sequence(connection)
            new_resource_request_id = _resource_request_id(
                order.processing_order_ref,
                new_dispatch_seq,
            )
            now = _utc_now(connection)
            retired = connection.execute(
                """
                UPDATE resource_request_bindings
                SET state = 'RETIRED', reason_code = ?, updated_at = ?
                WHERE request_id = ? AND state = 'CURRENT'
                """,
                (MANUAL_REQUEUE_REASON, now, order.resource_request_id),
            ).rowcount
            if retired != 1:
                raise InvalidTransition(
                    "current resource request could not be retired"
                )
            connection.execute(
                """
                INSERT INTO resource_request_bindings(
                    request_id, processing_order_ref, category, dispatch_seq,
                    state, superseded_by_request_id, reason_code,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'CURRENT', NULL, NULL, ?, ?)
                """,
                (
                    new_resource_request_id,
                    order.processing_order_ref,
                    order.category,
                    new_dispatch_seq,
                    now,
                    now,
                ),
            )
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET status = 'queued', dispatch_seq = ?, reservation_ref = NULL,
                    resource_ref = NULL, resource_request_id = ?,
                    version = version + 1, updated_at = ?
                WHERE processing_order_ref = ? AND status = ? AND version = ?
                """,
                (
                    new_dispatch_seq,
                    new_resource_request_id,
                    now,
                    order_ref,
                    order.status,
                    order.version,
                ),
            ).rowcount
            if changed != 1:
                raise InvalidTransition(f"order {order_ref!r} lost its requeue race")
            self._append_audit(
                connection,
                order_ref,
                request_id,
                "manual_requeue",
                order.status,
                "queued",
                order.dispatch_seq,
                new_dispatch_seq,
                {
                    "original_global_seq": order.original_global_seq,
                    "retired_resource_request_id": order.resource_request_id,
                    "resource_request_id": new_resource_request_id,
                    "reason_code": MANUAL_REQUEUE_REASON,
                },
            )
            requeued = self._require_order(connection, order_ref)
            self._store_idempotency(
                connection,
                request_id,
                "requeue_order",
                fingerprint,
                {"order": asdict(requeued)},
            )
            return requeued

    def record_result(
        self,
        processing_order_ref: str,
        status: str,
        request_id: str,
    ) -> ProcessingOrder:
        """Record a queue-side result; the current integration does not expose it."""
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        status = _status(status)
        if status not in RESULT_STATUSES:
            raise InvalidStatus(
                "record_result status must be completed, failed, or manual_required"
            )
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"order_ref": order_ref, "status": status})

        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, "record_result", fingerprint
            )
            if replay is not None:
                return _order_from_payload(replay["order"])

            order = self._require_order(connection, order_ref)
            if order.status == status:
                result = order
            else:
                valid = order.status == "processing" or (
                    order.status == "manual_required" and status in {"completed", "failed"}
                )
                if not valid:
                    raise InvalidTransition(
                        f"cannot record result {status!r} from {order.status!r}"
                    )
                if not self._conditional_status_update(
                    connection,
                    order,
                    status,
                    reservation_ref=order.reservation_ref,
                    resource_ref=order.resource_ref,
                ):
                    raise InvalidTransition(f"order {order_ref!r} lost its result race")
                self._append_audit(
                    connection,
                    order_ref,
                    request_id,
                    "record_result",
                    order.status,
                    status,
                    order.dispatch_seq,
                    order.dispatch_seq,
                    {},
                )
                result = self._require_order(connection, order_ref)

            self._store_idempotency(
                connection,
                request_id,
                "record_result",
                fingerprint,
                {"order": asdict(result)},
            )
            return result

    def pause_order(
        self, processing_order_ref: str, request_id: str
    ) -> ProcessingOrder:
        return self._simple_transition(
            processing_order_ref,
            request_id,
            operation="pause_order",
            action="pause",
            target_status="paused",
            allowed_from={"queued", "waiting_resource", "manual_required"},
        )

    def cancel_order(
        self, processing_order_ref: str, request_id: str
    ) -> ProcessingOrder:
        return self._simple_transition(
            processing_order_ref,
            request_id,
            operation="cancel_order",
            action="cancel",
            target_status="cancelled",
            allowed_from={"queued", "waiting_resource", "paused", "manual_required"},
        )

    def customer_projection(
        self, order: ProcessingOrder | str
    ) -> Mapping[str, Any]:
        """Return a non-sensitive customer projection.

        Resource waits deliberately remain indistinguishable from active
        processing to customers.
        """
        if isinstance(order, str):
            order = self.get_order(order)
        customer_status = (
            "processing"
            if order.status in {"queued", "waiting_resource", "processing"}
            else order.status
        )
        return {
            "processing_order_ref": order.processing_order_ref,
            "status": customer_status,
        }

    def audit_events(
        self,
        processing_order_ref: Optional[str] = None,
        *,
        limit: int = 1000,
    ) -> list[AuditEvent]:
        limit, _ = _pagination(limit, 0)
        parameters: Sequence[Any]
        if processing_order_ref is None:
            where = ""
            parameters = (limit,)
        else:
            order_ref = _required_text(
                processing_order_ref, "processing_order_ref"
            )
            where = "WHERE processing_order_ref = ?"
            parameters = (order_ref, limit)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT audit.*, orders.original_global_seq
                FROM order_state_audit AS audit
                JOIN processing_orders AS orders USING (processing_order_ref)
                {where}
                ORDER BY audit.event_id ASC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return [_audit_from_row(row) for row in rows]

    def resource_request_binding(self, request_id: str) -> ResourceRequestBinding:
        request_id = _required_text(request_id, "request_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM resource_request_bindings WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        if row is None:
            raise OrderNotFound("resource request binding was not found")
        return _binding_from_row(row)

    def _simple_transition(
        self,
        processing_order_ref: str,
        request_id: str,
        *,
        operation: str,
        action: str,
        target_status: str,
        allowed_from: set[str],
    ) -> ProcessingOrder:
        order_ref = _required_text(processing_order_ref, "processing_order_ref")
        request_id = _required_text(request_id, "request_id")
        fingerprint = _fingerprint({"order_ref": order_ref})
        with self._transaction() as connection:
            replay = self._idempotent_replay(
                connection, request_id, operation, fingerprint
            )
            if replay is not None:
                return _order_from_payload(replay["order"])

            order = self._require_order(connection, order_ref)
            if order.status == target_status:
                result = order
            else:
                if order.status not in allowed_from:
                    raise InvalidTransition(
                        f"cannot {action} {order_ref!r} from {order.status!r}"
                    )
                if not self._conditional_status_update(
                    connection,
                    order,
                    target_status,
                    reservation_ref=None,
                    resource_ref=None,
                ):
                    raise InvalidTransition(
                        f"order {order_ref!r} lost its {action} race"
                    )
                self._append_audit(
                    connection,
                    order_ref,
                    request_id,
                    action,
                    order.status,
                    target_status,
                    order.dispatch_seq,
                    order.dispatch_seq,
                    {},
                )
                result = self._require_order(connection, order_ref)

            self._store_idempotency(
                connection,
                request_id,
                operation,
                fingerprint,
                {"order": asdict(result)},
            )
            return result

    def _new_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._database,
            timeout=self._timeout,
            isolation_level=None,
            check_same_thread=False,
            uri=self._uri,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(self._timeout * 1000)}")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._new_connection()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._new_connection()
        deadline = time.monotonic() + self._timeout
        while True:
            try:
                connection.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as error:
                message = str(error).lower()
                if (
                    ("locked" not in message and "busy" not in message)
                    or time.monotonic() >= deadline
                ):
                    connection.close()
                    raise
                time.sleep(0.01)
        try:
            yield connection
        except BaseException as error:
            _rollback_with_note(connection, error)
            raise
        else:
            try:
                connection.commit()
            except BaseException as error:
                _rollback_with_note(connection, error)
                raise
        finally:
            connection.close()

    @staticmethod
    def _allocate_sequence(connection: sqlite3.Connection) -> int:
        changed = connection.execute(
            """
            UPDATE order_queue_sequence
            SET current_value = current_value + 1
            WHERE sequence_name = 'global_dispatch'
            """
        ).rowcount
        if changed != 1:
            raise OrderQueueError("authoritative order sequence is unavailable")
        row = connection.execute(
            """
            SELECT current_value FROM order_queue_sequence
            WHERE sequence_name = 'global_dispatch'
            """
        ).fetchone()
        return int(row["current_value"])

    @staticmethod
    def _select_order(
        connection: sqlite3.Connection, processing_order_ref: str
    ) -> Optional[ProcessingOrder]:
        row = connection.execute(
            """
            SELECT * FROM processing_orders WHERE processing_order_ref = ?
            """,
            (processing_order_ref,),
        ).fetchone()
        return _order_from_row(row) if row is not None else None

    def _require_order(
        self, connection: sqlite3.Connection, processing_order_ref: str
    ) -> ProcessingOrder:
        order = self._select_order(connection, processing_order_ref)
        if order is None:
            raise OrderNotFound(f"processing order {processing_order_ref!r} not found")
        return order

    def _ensure_resource_request_id(
        self, connection: sqlite3.Connection, order: ProcessingOrder
    ) -> ProcessingOrder:
        if order.resource_request_id is not None:
            self._require_current_binding(
                connection,
                order.resource_request_id,
                order,
            )
            return order
        resource_request_id = _resource_request_id(
            order.processing_order_ref, order.dispatch_seq
        )
        now = _utc_now(connection)
        try:
            connection.execute(
                """
                INSERT INTO resource_request_bindings(
                    request_id, processing_order_ref, category, dispatch_seq,
                    state, superseded_by_request_id, reason_code,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'CURRENT', NULL, NULL, ?, ?)
                """,
                (
                    resource_request_id,
                    order.processing_order_ref,
                    order.category,
                    order.dispatch_seq,
                    now,
                    now,
                ),
            )
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET resource_request_id = ?, version = version + 1,
                    updated_at = ?
                WHERE processing_order_ref = ?
                  AND resource_request_id IS NULL
                  AND dispatch_seq = ?
                  AND status = 'queued'
                  AND version = ?
                """,
                (
                    resource_request_id,
                    now,
                    order.processing_order_ref,
                    order.dispatch_seq,
                    order.version,
                ),
            ).rowcount
        except sqlite3.IntegrityError as error:
            raise OrderQueueError(
                "could not allocate a unique resource request ID"
            ) from error
        if changed != 1:
            raise InvalidTransition(
                f"order {order.processing_order_ref!r} lost its resource binding race"
            )
        return self._require_order(connection, order.processing_order_ref)

    @staticmethod
    def _require_current_binding(
        connection: sqlite3.Connection,
        request_id: str,
        order: ProcessingOrder,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM resource_request_bindings
            WHERE request_id = ?
            """,
            (request_id,),
        ).fetchone()
        if row is None or (
            row["processing_order_ref"] != order.processing_order_ref
            or row["category"] != order.category
            or int(row["dispatch_seq"]) != order.dispatch_seq
            or row["state"] != REQUEST_BINDING_CURRENT
        ):
            raise OrderQueueError(
                "processing order does not have a matching current request binding"
            )
        return row

    def _supersede_compensated_resource_request(
        self,
        request: ResourceRequest,
        replacement: str,
        *,
        original_error: BaseException,
    ) -> None:
        """Persist the binding switch, then repair the order pointer idempotently."""
        try:
            with self._transaction() as connection:
                order = self._require_order(connection, request.processing_order_ref)
                if order.dispatch_seq != request.dispatch_seq:
                    raise InvalidTransition(
                        "released request no longer has the confirmed dispatch sequence"
                    )
                if order.resource_request_id not in {
                    None,
                    request.request_id,
                    replacement,
                }:
                    raise InvalidTransition(
                        "processing order already has another current request"
                    )
                if order.status != "queued":
                    raise InvalidTransition(
                        "released resource request can only be rotated for a queued order"
                    )
                now = _utc_now(connection)
                existing = connection.execute(
                    "SELECT * FROM resource_request_bindings WHERE request_id = ?",
                    (request.request_id,),
                ).fetchone()
                if existing is None:
                    current = connection.execute(
                        """
                        SELECT request_id FROM resource_request_bindings
                        WHERE processing_order_ref = ? AND state = 'CURRENT'
                        """,
                        (request.processing_order_ref,),
                    ).fetchone()
                    if current is not None:
                        raise InvalidTransition(
                            "processing order already has a current request binding"
                        )
                    connection.execute(
                        """
                        INSERT INTO resource_request_bindings(
                            request_id, processing_order_ref, category,
                            dispatch_seq, state, superseded_by_request_id,
                            reason_code, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'SUPERSEDED', ?, ?, ?, ?)
                        """,
                        (
                            request.request_id,
                            request.processing_order_ref,
                            request.category,
                            request.dispatch_seq,
                            replacement,
                            REQUEST_SUPERSEDED_REASON,
                            now,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO resource_request_bindings(
                            request_id, processing_order_ref, category, dispatch_seq,
                            state, superseded_by_request_id, reason_code,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'CURRENT', NULL, NULL, ?, ?)
                        """,
                        (
                            replacement,
                            request.processing_order_ref,
                            request.category,
                            request.dispatch_seq,
                            now,
                            now,
                        ),
                    )
                elif existing["state"] == REQUEST_BINDING_CURRENT:
                    if (
                        existing["processing_order_ref"] != request.processing_order_ref
                        or existing["category"] != request.category
                        or int(existing["dispatch_seq"]) != request.dispatch_seq
                    ):
                        raise InvalidTransition(
                            "released request is not the current binding"
                        )
                    changed = connection.execute(
                        """
                        UPDATE resource_request_bindings
                        SET state = 'SUPERSEDED',
                            superseded_by_request_id = ?,
                            reason_code = ?, updated_at = ?
                        WHERE request_id = ? AND state = 'CURRENT'
                        """,
                        (
                            replacement,
                            REQUEST_SUPERSEDED_REASON,
                            now,
                            request.request_id,
                        ),
                    ).rowcount
                    if changed != 1:
                        raise InvalidTransition(
                            "released request lost its binding transition race"
                        )
                    connection.execute(
                        """
                        INSERT INTO resource_request_bindings(
                            request_id, processing_order_ref, category, dispatch_seq,
                            state, superseded_by_request_id, reason_code,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'CURRENT', NULL, NULL, ?, ?)
                        """,
                        (
                            replacement,
                            request.processing_order_ref,
                            request.category,
                            request.dispatch_seq,
                            now,
                            now,
                        ),
                    )
                else:
                    replacement_row = connection.execute(
                        "SELECT * FROM resource_request_bindings WHERE request_id = ?",
                        (replacement,),
                    ).fetchone()
                    if (
                        existing["processing_order_ref"]
                        != request.processing_order_ref
                        or existing["category"] != request.category
                        or int(existing["dispatch_seq"]) != request.dispatch_seq
                        or existing["state"] != REQUEST_BINDING_SUPERSEDED
                        or existing["superseded_by_request_id"] != replacement
                        or existing["reason_code"] != REQUEST_SUPERSEDED_REASON
                        or replacement_row is None
                        or replacement_row["processing_order_ref"]
                        != request.processing_order_ref
                        or replacement_row["category"] != request.category
                        or int(replacement_row["dispatch_seq"])
                        != request.dispatch_seq
                        or replacement_row["state"] != REQUEST_BINDING_CURRENT
                    ):
                        raise InvalidTransition(
                            "released request has incompatible supersede history"
                        )

            with self._transaction() as connection:
                order = self._require_order(connection, request.processing_order_ref)
                if order.resource_request_id == replacement:
                    return
                repaired = self._repair_superseded_order_pointers(
                    connection,
                    request.processing_order_ref,
                )
                if repaired != 1:
                    raise InvalidTransition(
                        "released resource request pointer was not repairable"
                    )
        except BaseException as rotation_error:
            add_note = getattr(original_error, "add_note", None)
            if callable(add_note):
                add_note(
                    "released resource request rotation failed with "
                    f"{type(rotation_error).__name__}"
                )
            raise OrderQueueError(
                "released resource request could not be superseded"
            ) from rotation_error

    def _mark_compensation_manual_required(
        self,
        request: ResourceRequest,
        reason_code: str,
        *,
        original_error: BaseException,
    ) -> None:
        try:
            with self._transaction() as connection:
                order = self._require_order(connection, request.processing_order_ref)
                if order.dispatch_seq != request.dispatch_seq:
                    raise InvalidTransition(
                        "compensation state changed before manual hold"
                    )
                if order.resource_request_id not in {None, request.request_id}:
                    raise InvalidTransition(
                        "processing order already has another current request"
                    )
                if order.status != "queued":
                    raise InvalidTransition(
                        "compensation uncertainty can only hold a queued order"
                    )
                now = _utc_now(connection)
                binding = connection.execute(
                    "SELECT * FROM resource_request_bindings WHERE request_id = ?",
                    (request.request_id,),
                ).fetchone()
                if binding is None:
                    connection.execute(
                        """
                        INSERT INTO resource_request_bindings(
                            request_id, processing_order_ref, category,
                            dispatch_seq, state, superseded_by_request_id,
                            reason_code, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'CURRENT', NULL, ?, ?, ?)
                        """,
                        (
                            request.request_id,
                            request.processing_order_ref,
                            request.category,
                            request.dispatch_seq,
                            reason_code,
                            now,
                            now,
                        ),
                    )
                else:
                    if (
                        binding["processing_order_ref"] != request.processing_order_ref
                        or binding["category"] != request.category
                        or int(binding["dispatch_seq"]) != request.dispatch_seq
                        or binding["state"] != REQUEST_BINDING_CURRENT
                    ):
                        raise InvalidTransition(
                            "uncertain request is not the current binding"
                        )
                    connection.execute(
                        """
                        UPDATE resource_request_bindings
                        SET reason_code = ?, updated_at = ?
                        WHERE request_id = ? AND state = 'CURRENT'
                        """,
                        (reason_code, now, request.request_id),
                    )
                changed = connection.execute(
                    """
                    UPDATE processing_orders
                    SET status = 'manual_required', resource_request_id = ?,
                        reservation_ref = NULL, resource_ref = NULL,
                        version = version + 1, updated_at = ?
                    WHERE processing_order_ref = ?
                      AND dispatch_seq = ?
                      AND status = 'queued'
                      AND version = ?
                    """,
                    (
                        request.request_id,
                        now,
                        request.processing_order_ref,
                        request.dispatch_seq,
                        order.version,
                    ),
                ).rowcount
                if changed != 1:
                    raise InvalidTransition(
                        "compensation uncertainty lost its manual-hold race"
                    )
                self._append_audit(
                    connection,
                    request.processing_order_ref,
                    request.request_id,
                    "compensation_manual_required",
                    "queued",
                    "manual_required",
                    request.dispatch_seq,
                    request.dispatch_seq,
                    {
                        "resource_request_id": request.request_id,
                        "reason_code": reason_code,
                    },
                )
        except BaseException as hold_error:
            add_note = getattr(original_error, "add_note", None)
            if callable(add_note):
                add_note(
                    "compensation manual hold failed with "
                    f"{type(hold_error).__name__}"
                )
            raise OrderQueueError(
                "compensation uncertainty could not be held for manual review"
            ) from hold_error

    @staticmethod
    def _conditional_status_update(
        connection: sqlite3.Connection,
        order: ProcessingOrder,
        target_status: str,
        *,
        reservation_ref: Optional[str],
        resource_ref: Optional[str],
    ) -> bool:
        now = _utc_now(connection)
        changed = connection.execute(
            """
            UPDATE processing_orders
            SET status = ?, reservation_ref = ?, resource_ref = ?,
                version = version + 1, updated_at = ?
            WHERE processing_order_ref = ? AND status = ? AND version = ?
            """,
            (
                target_status,
                reservation_ref,
                resource_ref,
                now,
                order.processing_order_ref,
                order.status,
                order.version,
            ),
        ).rowcount
        return changed == 1

    @staticmethod
    def _append_audit(
        connection: sqlite3.Connection,
        processing_order_ref: str,
        request_id: str,
        action: str,
        from_status: Optional[str],
        to_status: str,
        old_dispatch_seq: Optional[int],
        new_dispatch_seq: int,
        details: Mapping[str, Any],
    ) -> None:
        connection.execute(
            """
            INSERT INTO order_state_audit(
                processing_order_ref, request_id, action, from_status,
                to_status, old_dispatch_seq, new_dispatch_seq,
                details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                processing_order_ref,
                request_id,
                action,
                from_status,
                to_status,
                old_dispatch_seq,
                new_dispatch_seq,
                json.dumps(details, sort_keys=True, separators=(",", ":")),
                _utc_now(connection),
            ),
        )

    @staticmethod
    def _idempotent_replay(
        connection: sqlite3.Connection,
        request_id: str,
        operation: str,
        fingerprint: str,
    ) -> Optional[Mapping[str, Any]]:
        row = connection.execute(
            """
            SELECT operation, request_fingerprint, response_json
            FROM order_request_idempotency
            WHERE request_id = ?
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["request_fingerprint"] != fingerprint:
            raise IdempotencyConflict(
                f"request_id {request_id!r} was already used for another request"
            )
        return json.loads(row["response_json"])

    @staticmethod
    def _store_idempotency(
        connection: sqlite3.Connection,
        request_id: str,
        operation: str,
        fingerprint: str,
        response: Mapping[str, Any],
    ) -> None:
        connection.execute(
            """
            INSERT INTO order_request_idempotency(
                request_id, operation, request_fingerprint,
                response_json, created_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                request_id,
                operation,
                fingerprint,
                json.dumps(response, sort_keys=True, separators=(",", ":")),
                _utc_now(connection),
            ),
        )


def _execute_sqlite_script(
    connection: sqlite3.Connection, script: str
) -> None:
    statement_lines: list[str] = []
    for line in script.splitlines(keepends=True):
        statement_lines.append(line)
        statement = "".join(statement_lines)
        if not sqlite3.complete_statement(statement):
            continue
        if statement.strip():
            connection.execute(statement)
        statement_lines.clear()
    if "".join(statement_lines).strip():
        raise OrderQueueError("embedded migration contains incomplete SQL")


def _rollback_with_note(
    connection: sqlite3.Connection, original_error: BaseException
) -> None:
    if not connection.in_transaction:
        return
    try:
        connection.rollback()
    except BaseException as rollback_error:
        add_note = getattr(original_error, "add_note", None)
        if callable(add_note):
            add_note(
                "transaction rollback failed with "
                f"{type(rollback_error).__name__}"
            )


def _compensate_release(
    gateway: ResourceGateway,
    request: ResourceRequest,
    reservation_ref: str,
    proposed_request_id: str,
    *,
    original_error: BaseException,
) -> tuple[Optional[CompensationReleaseDecision], str]:
    try:
        release_payload = request.to_payload()
        release_payload["reservation_ref"] = reservation_ref
        release_payload["supersede_request_id"] = proposed_request_id
        response = gateway.release(release_payload)
    except BaseException as release_error:
        add_note = getattr(original_error, "add_note", None)
        if callable(add_note):
            add_note(
                "resource release compensation failed with "
                f"{type(release_error).__name__}"
            )
        return None, "COMPENSATION_RELEASE_FAILED"
    try:
        decision = CompensationReleaseDecision.from_payload(
            response,
            expected_superseded_request_id=request.request_id,
            expected_current_request_id=proposed_request_id,
        )
    except BaseException as protocol_error:
        add_note = getattr(original_error, "add_note", None)
        if callable(add_note):
            add_note(
                "resource release confirmation was uncertain with "
                f"{type(protocol_error).__name__}"
            )
        return None, "COMPENSATION_RELEASE_UNCERTAIN"
    if not decision.permits_supersede:
        return decision, "COMPENSATION_RELEASE_UNCERTAIN"
    return decision, ""


def _order_from_row(row: sqlite3.Row) -> ProcessingOrder:
    return ProcessingOrder(
        processing_order_ref=str(row["processing_order_ref"]),
        category=str(row["category"]),
        original_global_seq=int(row["original_global_seq"]),
        dispatch_seq=int(row["dispatch_seq"]),
        status=str(row["status"]),
        reservation_ref=(
            str(row["reservation_ref"])
            if row["reservation_ref"] is not None
            else None
        ),
        resource_ref=(
            str(row["resource_ref"]) if row["resource_ref"] is not None else None
        ),
        resource_request_id=(
            str(row["resource_request_id"])
            if row["resource_request_id"] is not None
            else None
        ),
        version=int(row["version"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _order_from_payload(payload: Mapping[str, Any]) -> ProcessingOrder:
    return ProcessingOrder(
        processing_order_ref=str(payload["processing_order_ref"]),
        category=str(payload["category"]),
        original_global_seq=int(payload["original_global_seq"]),
        dispatch_seq=int(payload["dispatch_seq"]),
        status=str(payload["status"]),
        reservation_ref=(
            str(payload["reservation_ref"])
            if payload.get("reservation_ref") is not None
            else None
        ),
        resource_ref=(
            str(payload["resource_ref"])
            if payload.get("resource_ref") is not None
            else None
        ),
        resource_request_id=(
            str(payload["resource_request_id"])
            if payload.get("resource_request_id") is not None
            else None
        ),
        version=int(payload["version"]),
        created_at=str(payload["created_at"]),
        updated_at=str(payload["updated_at"]),
    )


def _audit_from_row(row: sqlite3.Row) -> AuditEvent:
    return AuditEvent(
        event_id=int(row["event_id"]),
        processing_order_ref=str(row["processing_order_ref"]),
        original_global_seq=int(row["original_global_seq"]),
        dispatch_seq=int(row["new_dispatch_seq"]),
        request_id=str(row["request_id"]),
        action=str(row["action"]),
        from_status=(str(row["from_status"]) if row["from_status"] else None),
        to_status=str(row["to_status"]),
        old_dispatch_seq=(
            int(row["old_dispatch_seq"])
            if row["old_dispatch_seq"] is not None
            else None
        ),
        new_dispatch_seq=int(row["new_dispatch_seq"]),
        created_at=str(row["created_at"]),
        details=json.loads(row["details_json"]),
    )


def _binding_from_row(row: sqlite3.Row) -> ResourceRequestBinding:
    return ResourceRequestBinding(
        request_id=str(row["request_id"]),
        processing_order_ref=str(row["processing_order_ref"]),
        category=str(row["category"]),
        dispatch_seq=int(row["dispatch_seq"]),
        state=str(row["state"]),
        superseded_by_request_id=(
            str(row["superseded_by_request_id"])
            if row["superseded_by_request_id"] is not None
            else None
        ),
        reason_code=(
            str(row["reason_code"])
            if row["reason_code"] is not None
            else None
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _category(value: Any) -> str:
    if not isinstance(value, str) or value not in VALID_CATEGORIES:
        raise InvalidCategory(
            f"category must be one of {sorted(VALID_CATEGORIES)}, got {value!r}"
        )
    return value


def _status(value: Any) -> str:
    if not isinstance(value, str) or value not in VALID_STATUSES:
        raise InvalidStatus(
            f"status must be one of {sorted(VALID_STATUSES)}, got {value!r}"
        )
    return value


def _pagination(limit: Any, offset: Any) -> tuple[int, int]:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10_000:
        raise ValueError("limit must be an integer from 1 to 10000")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    return limit, offset


def _fingerprint(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _resource_request_id(processing_order_ref: str, dispatch_seq: int) -> str:
    encoded = (
        "order-queue-resource-request-v1\0"
        f"{processing_order_ref}\0{dispatch_seq}"
    ).encode("utf-8")
    return "rrq_" + hashlib.sha256(encoded).hexdigest()


def _rotated_resource_request_id(
    processing_order_ref: str,
    dispatch_seq: int,
    retired_request_id: str,
) -> str:
    encoded = (
        "order-queue-resource-request-supersede-v2\0"
        f"{processing_order_ref}\0{dispatch_seq}\0{retired_request_id}"
    ).encode("utf-8")
    return "rrq_" + hashlib.sha256(encoded).hexdigest()


def _utc_now(connection: sqlite3.Connection) -> str:
    row = connection.execute(
        "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
    ).fetchone()
    return str(row[0])


__all__ = [
    "AuditEvent",
    "COMPENSATION_RELEASED",
    "COMPENSATION_UNCERTAIN",
    "CompensationReleaseDecision",
    "IdempotencyConflict",
    "ImmutableOrderConflict",
    "InvalidCategory",
    "InvalidStatus",
    "InvalidTransition",
    "OrderNotFound",
    "OrderQueue",
    "OrderQueueError",
    "ProcessingOrder",
    "RESERVATION_RESERVED",
    "RESERVATION_WAITING_RESOURCE",
    "RESERVATION_WAITING_REASON",
    "ReservationDecision",
    "ReservationProtocolError",
    "RESERVATION_TERMINAL_REASONS",
    "REQUEST_BINDING_CURRENT",
    "REQUEST_BINDING_RETIRED",
    "REQUEST_BINDING_SUPERSEDED",
    "REQUEST_RETIRED_REASON",
    "REQUEST_SUPERSEDED_REASON",
    "ResourceGateway",
    "ResourceRequest",
    "ResourceRequestBinding",
    "RetirementDecision",
    "RESULT_STATUSES",
    "TERMINAL_STATUSES",
    "VALID_CATEGORIES",
    "VALID_RESERVATION_DECISIONS",
    "VALID_STATUSES",
]
