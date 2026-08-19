from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator


CATEGORIES = ("plus", "pro_5x", "pro_20x")
STATUSES = (
    "unused",
    "submitted",
    "processing",
    "manual_required",
    "success",
    "failed",
)
RESERVATION_SECONDS = 300
CDK_PREFIX = "SS"
CDK_BODY_LENGTH = 19
CDK_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
CDK_DIGITS = "0123456789"
CDK_ALPHABET = CDK_LETTERS + CDK_DIGITS
CODE_GENERATION_RETRY_LIMIT = 100
STORE_AUTO_ISSUE_NOTE = "商城自动发货"
CodeFactory = Callable[[], str]


class CdkError(Exception):
    """Base class for expected minimal CDK domain failures."""


class InvalidCategory(CdkError):
    pass


class InvalidCode(CdkError):
    pass


class DuplicateCode(CdkError):
    pass


class OutOfStock(CdkError):
    pass


class CdkNotFound(CdkError):
    pass


class OrderNotFound(CdkError):
    pass


class InvalidState(CdkError):
    pass


class ReservationExpired(CdkError):
    pass


class ReservationNotExpired(CdkError):
    pass


class ConfirmationRequired(CdkError):
    pass


class VersionConflict(CdkError):
    pass


class SchemaConflict(CdkError):
    pass


class IdempotencyConflict(CdkError):
    pass


class ReservationReleased(CdkError):
    pass


class CdkNotIssued(CdkError):
    pass


@dataclass(frozen=True, slots=True)
class CdkItem:
    id: int
    category: str
    status: str
    issued_at: str | None
    issued_to: str | None
    issue_note: str | None
    issue_source: str | None
    issue_batch_ref: str | None
    issue_item_no: int | None
    store_order_ref: str | None
    store_order_item_no: int | None
    reserved_at: str | None
    reserved_until: str | None
    processing_order_ref: str | None
    created_at: str
    updated_at: str
    submitted_at: str | None
    processing_at: str | None
    manual_required_at: str | None
    success_at: str | None
    failed_at: str | None
    failure_reason: str | None


@dataclass(frozen=True, slots=True)
class SecretCdk:
    id: int
    category: str
    item_no: int
    code: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ManualIssueBatch:
    batch_ref: str
    category: str
    quantity: int
    issued_to: str
    issue_note: str | None
    issued_at: str
    codes: tuple[SecretCdk, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoreReservationBatch:
    store_order_ref: str
    category: str
    quantity: int
    reserved_at: str
    reserved_until: str
    items: tuple[CdkItem, ...]


@dataclass(frozen=True, slots=True)
class StoreDeliveryBatch:
    store_order_ref: str
    category: str
    quantity: int
    issued_at: str
    issued_to: str
    issue_note: str
    codes: tuple[SecretCdk, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class StoreReleaseResult:
    store_order_ref: str
    category: str
    quantity: int
    cdk_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ReserveBatchRequest:
    order_id: str
    category: str
    source_id: str
    quantity: int
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class LockReceipt:
    order_id: str
    batch_ref: str
    generation: int
    cdk_refs: tuple[str, ...]
    category: str
    source_id: str
    quantity: int
    expires_at: str


@dataclass(frozen=True, slots=True)
class IssueReservedBatchRequest:
    order_id: str
    event_id: str
    batch_ref: str
    generation: int
    expected_cdk_refs: tuple[str, ...]
    registration_note: str
    finalized_at: datetime


@dataclass(frozen=True, slots=True)
class AcquireAndIssueBatchRequest:
    order_id: str
    event_id: str
    category: str
    source_id: str
    quantity: int
    registration_note: str
    finalized_at: datetime


@dataclass(frozen=True, slots=True)
class IssueReceipt:
    order_id: str
    batch_ref: str
    generation: int
    cdk_refs: tuple[str, ...]
    category: str
    source_id: str
    quantity: int
    registration_note: str


@dataclass(frozen=True, slots=True)
class ReleaseBatchRequest:
    order_id: str
    event_id: str
    batch_ref: str
    generation: int
    expected_cdk_refs: tuple[str, ...]
    finalized_at: datetime


@dataclass(frozen=True, slots=True)
class ReleaseReceipt:
    order_id: str
    batch_ref: str
    generation: int
    cdk_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RevealIssuedBatchRequest:
    order_id: str
    batch_ref: str
    generation: int
    cdk_refs: tuple[str, ...]


class ProtectedCdk:
    """Opaque secret wrapper for the authorized Host customer-delivery path."""

    __slots__ = ("id", "category", "item_no", "__code")

    def __init__(self, cdk_id: int, category: str, item_no: int, code: str) -> None:
        self.id = cdk_id
        self.category = category
        self.item_no = item_no
        self.__code = code

    def reveal_for_customer(self) -> str:
        return self.__code

    def __repr__(self) -> str:
        return (
            f"ProtectedCdk(id={self.id!r}, category={self.category!r}, "
            f"item_no={self.item_no!r}, code='[REDACTED-CDK]')"
        )

    __str__ = __repr__

    def __deepcopy__(self, memo: dict[int, object]) -> ProtectedCdk:
        return self


@dataclass(frozen=True, slots=True)
class RevealedBatch:
    order_id: str
    batch_ref: str
    generation: int
    cdk_refs: tuple[str, ...]
    cdks: tuple[ProtectedCdk, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class CustomerCdkLookup:
    category: str
    processing_order_ref: str | None
    is_consumed: bool


@dataclass(frozen=True, slots=True)
class InventoryRow:
    category: str
    total: int
    stock: int
    unused: int
    reserved: int
    issued_unused: int
    submitted: int
    processing: int
    manual_required: int
    success: int
    failed: int


@dataclass(frozen=True, slots=True)
class CdkPage:
    items: tuple[CdkItem, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class DeletePlan:
    cdk_id: int
    category: str
    status: str
    expected_updated_at: str
    processing_order_ref: str | None
    confirmation_level: str
    requires_processing_order_delete: bool


@dataclass(frozen=True, slots=True)
class DeleteResult:
    cdk_id: int
    category: str
    former_status: str
    processing_order_ref: str | None


ITEM_COLUMNS = """
    id, category, status,
    issued_at, issued_to, issue_note, issue_source, issue_batch_ref, issue_item_no,
    store_order_ref, store_order_item_no, reserved_at, reserved_until,
    store_batch_ref, store_generation, store_issue_event_id,
    store_issue_finalized_at, last_store_release_order_ref,
    last_store_release_event_id, last_store_released_at,
    last_store_release_item_no,
    processing_order_ref, created_at, updated_at, submitted_at, processing_at,
    manual_required_at, success_at, failed_at, failure_reason
"""


class MinimalCdkDomain:
    def __init__(self, db_path: str | Path, *, timeout_seconds: float = 5.0) -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(
            self.db_path,
            isolation_level=None,
            timeout=timeout_seconds,
        )
        self._owns_connection = True
        self._delete_authorization: tuple[int, str, str | None, str] | None = None
        self._configure_connection(timeout_seconds)

    @classmethod
    def from_connection(
        cls,
        connection: sqlite3.Connection,
        *,
        timeout_seconds: float = 5.0,
    ) -> MinimalCdkDomain:
        """Bind to a caller-owned connection for a shared SQLite transaction."""

        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be sqlite3.Connection")
        instance = cls.__new__(cls)
        instance.db_path = "<caller-owned-connection>"
        instance._connection = connection
        instance._owns_connection = False
        instance._delete_authorization = None
        instance._configure_connection(timeout_seconds)
        return instance

    def _configure_connection(self, timeout_seconds: float) -> None:
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA recursive_triggers = ON")
        self._connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
        self._connection.create_function(
            "cdk_delete_authorized", 4, self._is_delete_authorized
        )

    def __enter__(self) -> MinimalCdkDomain:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_connection:
            self._connection.close()

    def initialize(self) -> None:
        migration = Path(__file__).with_name("minimal_cdk_migration.sql")
        migration_sql = migration.read_text(encoding="utf-8")
        expected = self._expected_schema(migration_sql)
        existing = self._schema_blueprint(self._connection)
        if existing and existing != expected:
            raise SchemaConflict(
                "existing CDK schema conflicts with the frozen empty-database schema"
            )
        try:
            self._connection.executescript(migration_sql)
        except sqlite3.DatabaseError as exc:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise SchemaConflict(str(exc)) from exc
        if self._schema_blueprint(self._connection) != expected:
            raise SchemaConflict("installed CDK schema does not match the migration")

    def generate_codes(
        self,
        category: str,
        count: int,
        *,
        code_factory: CodeFactory | None = None,
        now: datetime | None = None,
    ) -> tuple[CdkItem, ...]:
        category = _validate_category(category)
        count = _validate_count(count)
        factory = code_factory or _random_code
        created_at = _timestamp(now)
        created_ids: list[int] = []
        created_codes: set[str] = set()

        try:
            with self._transaction(immediate=True):
                for _ in range(count):
                    for _attempt in range(CODE_GENERATION_RETRY_LIMIT):
                        try:
                            code = _normalize_code(factory())
                        except StopIteration as exc:
                            raise DuplicateCode(
                                "CDK factory was exhausted after a collision"
                            ) from exc
                        if code in created_codes:
                            continue
                        self._assert_code_not_in_metadata(code)
                        try:
                            cursor = self._connection.execute(
                                """
                                INSERT INTO cdks (
                                    code, category, status, created_at, updated_at
                                ) VALUES (?, ?, 'unused', ?, ?)
                                """,
                                (code, category, created_at, created_at),
                            )
                        except sqlite3.IntegrityError as exc:
                            if _is_code_collision(exc):
                                continue
                            raise
                        created_ids.append(int(cursor.lastrowid))
                        created_codes.add(code)
                        break
                    else:
                        raise DuplicateCode(
                            "could not generate a unique CDK within the retry limit"
                        )
                return tuple(self._item_by_id(cdk_id) for cdk_id in created_ids)
        except sqlite3.IntegrityError as exc:
            if "cdks.code" in str(exc) or "existing CDK" in str(exc):
                raise DuplicateCode("exact CDK already exists") from exc
            raise CdkError(str(exc)) from exc

    def acquire_manual_batch(
        self,
        batch_ref: str,
        category: str,
        count: int,
        issued_to: str,
        issue_note: str | None = None,
        *,
        now: datetime | None = None,
    ) -> ManualIssueBatch:
        batch_ref = _require_ref(batch_ref, "batch_ref")
        category = _validate_category(category)
        count = _validate_count(count)
        issued_to = _require_ref(issued_to, "issued_to")
        issue_note = _optional_text(issue_note, "issue_note")
        now_text = _timestamp(now)

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(batch_ref, issued_to, issue_note)
            replay = self._rows_by_issue_batch("manual", batch_ref, include_code=True)
            if replay:
                self._validate_issue_replay(
                    replay,
                    category=category,
                    count=count,
                    issued_to=issued_to,
                    issue_note=issue_note,
                )
                return _rows_to_manual_batch(replay)

            self._clear_expired_reservation_groups(now_text)
            rows = self._connection.execute(
                """
                SELECT id FROM cdks
                WHERE category = ? COLLATE BINARY
                  AND status = 'unused'
                  AND issued_at IS NULL
                  AND store_order_ref IS NULL
                ORDER BY id
                LIMIT ?
                """,
                (category, count),
            ).fetchall()
            if len(rows) != count:
                raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            for item_no, row in enumerate(rows, start=1):
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET issued_at = ?, issued_to = ?, issue_note = ?,
                        issue_source = 'manual', issue_batch_ref = ?,
                        issue_item_no = ?, updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL AND store_order_ref IS NULL
                    """,
                    (
                        now_text,
                        issued_to,
                        issue_note,
                        batch_ref,
                        item_no,
                        now_text,
                        int(row["id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            issued = self._rows_by_issue_batch("manual", batch_ref, include_code=True)
            return _rows_to_manual_batch(issued)

    def reserve_store_batch(
        self,
        store_order_ref: str,
        category: str,
        quantity: int,
        *,
        now: datetime | None = None,
    ) -> StoreReservationBatch:
        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        category = _validate_category(category)
        quantity = _validate_count(quantity)
        now_value = _as_utc(now)
        now_text = _timestamp(now_value)
        until_text = _timestamp(now_value + timedelta(seconds=RESERVATION_SECONDS))

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(store_order_ref)
            delivered = self._rows_by_issue_batch(
                "store", store_order_ref, include_code=False
            )
            if delivered:
                raise InvalidState("store order has already been fulfilled")

            existing = self._rows_by_store_order(store_order_ref)
            if existing:
                if any(row["store_batch_ref"] is not None for row in existing):
                    raise IdempotencyConflict(
                        "store order is bound to the managed batch port"
                    )
                self._validate_reservation_replay(
                    existing, category=category, quantity=quantity
                )
                if str(existing[0]["reserved_until"]) <= now_text:
                    raise ReservationExpired("store reservation has expired")
                return _rows_to_reservation_batch(existing)

            self._clear_expired_reservation_groups(now_text)
            rows = self._connection.execute(
                """
                SELECT id FROM cdks
                WHERE category = ? COLLATE BINARY
                  AND status = 'unused'
                  AND issued_at IS NULL
                  AND store_order_ref IS NULL
                ORDER BY id
                LIMIT ?
                """,
                (category, quantity),
            ).fetchall()
            if len(rows) != quantity:
                raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            for item_no, row in enumerate(rows, start=1):
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET store_order_ref = ?, store_order_item_no = ?,
                        reserved_at = ?, reserved_until = ?, updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL AND store_order_ref IS NULL
                    """,
                    (
                        store_order_ref,
                        item_no,
                        now_text,
                        until_text,
                        now_text,
                        int(row["id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            reserved = self._rows_by_store_order(store_order_ref)
            return _rows_to_reservation_batch(reserved)

    def release_store_reservation(
        self,
        store_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> StoreReleaseResult:
        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        now_text = _timestamp(now)

        with self._transaction(immediate=True):
            rows = self._rows_by_store_order(store_order_ref)
            if not rows:
                if self._rows_by_issue_batch("store", store_order_ref):
                    raise InvalidState("a fulfilled store order cannot be released")
                raise OrderNotFound("store reservation was not found")
            if any(row["store_batch_ref"] is not None for row in rows):
                raise InvalidState("managed reservation requires release_batch")
            if any(
                row["status"] != "unused" or row["issued_at"] is not None
                for row in rows
            ):
                raise InvalidState("store reservation is no longer releasable")
            if any(str(row["reserved_until"]) > now_text for row in rows):
                raise ReservationNotExpired("store reservation has not expired")

            category = str(rows[0]["category"])
            cdk_ids = tuple(int(row["id"]) for row in rows)
            cursor = self._connection.execute(
                """
                UPDATE cdks
                SET store_order_ref = NULL, store_order_item_no = NULL,
                    reserved_at = NULL, reserved_until = NULL, updated_at = ?
                WHERE store_order_ref = ? COLLATE BINARY
                """,
                (now_text, store_order_ref),
            )
            if cursor.rowcount != len(rows):
                raise InvalidState("store reservation changed concurrently")
            return StoreReleaseResult(
                store_order_ref=store_order_ref,
                category=category,
                quantity=len(rows),
                cdk_ids=cdk_ids,
            )

    def deliver_store_batch(
        self,
        store_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> StoreDeliveryBatch:
        """Register one authoritative reserved batch; no payment data is accepted."""

        store_order_ref = _require_ref(store_order_ref, "store_order_ref")
        now_text = _timestamp(now)

        with self._transaction(immediate=True):
            replay = self._rows_by_issue_batch(
                "store", store_order_ref, include_code=True
            )
            if replay:
                self._validate_issue_replay(
                    replay,
                    category=str(replay[0]["category"]),
                    count=len(replay),
                    issued_to=store_order_ref,
                    issue_note=STORE_AUTO_ISSUE_NOTE,
                )
                return _rows_to_store_delivery(replay)

            rows = self._rows_by_store_order(store_order_ref, include_code=True)
            if not rows:
                raise OrderNotFound("store reservation was not found")
            if any(row["store_batch_ref"] is not None for row in rows):
                raise InvalidState(
                    "managed reservation requires issue_reserved_batch"
                )
            if any(
                row["status"] != "unused" or row["issued_at"] is not None
                for row in rows
            ):
                raise InvalidState("store reservation is no longer fulfillable")
            if any(str(row["reserved_until"]) <= now_text for row in rows):
                raise ReservationExpired("store reservation has expired")

            for row in rows:
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET issued_at = ?, issued_to = ?, issue_note = ?,
                        issue_source = 'store', issue_batch_ref = ?,
                        issue_item_no = store_order_item_no,
                        store_order_ref = NULL, store_order_item_no = NULL,
                        reserved_at = NULL, reserved_until = NULL,
                        updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL
                      AND store_order_ref = ? COLLATE BINARY
                    """,
                    (
                        now_text,
                        store_order_ref,
                        STORE_AUTO_ISSUE_NOTE,
                        store_order_ref,
                        now_text,
                        int(row["id"]),
                        store_order_ref,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidState("store reservation changed concurrently")

            delivered = self._rows_by_issue_batch(
                "store", store_order_ref, include_code=True
            )
            return _rows_to_store_delivery(delivered)

    def reserve_batch(self, request: ReserveBatchRequest) -> LockReceipt:
        """Implement the 02 ReserveBatch port without accepting payment data."""

        if not isinstance(request, ReserveBatchRequest):
            raise TypeError("request must be ReserveBatchRequest")
        order_id = _require_ref(request.order_id, "order_id")
        category = _validate_category(request.category)
        source_id = _validate_source_id(request.source_id, category)
        quantity = _validate_count(request.quantity)
        expires_at = _as_utc(request.expires_at)
        expires_text = _timestamp(expires_at)
        reserved_text = _timestamp(
            expires_at - timedelta(seconds=RESERVATION_SECONDS)
        )

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(order_id)
            issued = self._rows_by_store_issue_order(order_id)
            if issued:
                raise InvalidState("store order has already been issued")

            existing = self._rows_by_store_order(order_id)
            if existing:
                if any(row["store_batch_ref"] is None for row in existing):
                    raise IdempotencyConflict(
                        "store order is bound to the legacy reservation port"
                    )
                self._validate_managed_reservation_replay(
                    existing,
                    category=category,
                    source_id=source_id,
                    quantity=quantity,
                    expires_at=expires_text,
                )
                return _rows_to_lock_receipt(existing)

            self._clear_expired_reservation_groups(reserved_text)
            candidates = self._connection.execute(
                """
                SELECT id FROM cdks
                WHERE category = ? COLLATE BINARY
                  AND status = 'unused'
                  AND issued_at IS NULL
                  AND store_order_ref IS NULL
                ORDER BY id
                LIMIT ?
                """,
                (category, quantity),
            ).fetchall()
            if len(candidates) != quantity:
                raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            cdk_refs = _cdk_refs(
                (int(row["id"]) for row in candidates), generation=1
            )
            batch_ref = _store_batch_ref(order_id, 1, cdk_refs)
            self._assert_metadata_code_free(batch_ref, *cdk_refs)
            for item_no, row in enumerate(candidates, start=1):
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET store_order_ref = ?, store_order_item_no = ?,
                        reserved_at = ?, reserved_until = ?,
                        store_batch_ref = ?, store_generation = 1,
                        updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL AND store_order_ref IS NULL
                    """,
                    (
                        order_id,
                        item_no,
                        reserved_text,
                        expires_text,
                        batch_ref,
                        reserved_text,
                        int(row["id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise OutOfStock(
                        f"insufficient unregistered CDKs for {category}"
                    )

            return _rows_to_lock_receipt(self._rows_by_store_order(order_id))

    def issue_reserved_batch(
        self, request: IssueReservedBatchRequest
    ) -> IssueReceipt:
        """Atomically register the exact generation-one reservation."""

        if not isinstance(request, IssueReservedBatchRequest):
            raise TypeError("request must be IssueReservedBatchRequest")
        order_id = _require_ref(request.order_id, "order_id")
        event_id = _require_ref(request.event_id, "event_id")
        batch_ref = _require_ref(request.batch_ref, "batch_ref")
        generation = _validate_generation(request.generation)
        refs = _validate_cdk_refs(request.expected_cdk_refs, generation)
        _validate_batch_ref(order_id, generation, refs, batch_ref)
        if generation != 1:
            raise InvalidState("reserved store batch must be generation one")
        note = _validate_store_note(request.registration_note)
        finalized_text = _timestamp(request.finalized_at)

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(
                order_id, event_id, batch_ref, note, *refs
            )
            issued = self._rows_by_store_issue_order(order_id)
            if issued:
                self._validate_issue_reserved_replay(
                    issued,
                    event_id=event_id,
                    batch_ref=batch_ref,
                    generation=generation,
                    refs=refs,
                    note=note,
                    finalized_at=finalized_text,
                )
                return _rows_to_issue_receipt(issued)

            rows = self._rows_by_store_order(order_id, include_code=True)
            if not rows:
                released = self._rows_by_last_store_release(order_id)
                if len(released) == len(refs):
                    self._validate_released_batch(
                        released,
                        batch_ref=batch_ref,
                        generation=generation,
                        refs=refs,
                    )
                # 02 owns the durable released-order fact. The per-CDK marker
                # can be partially or fully replaced after stock is reused.
                raise ReservationReleased(
                    "store reservation was already released"
                )
            self._validate_managed_batch(
                rows, batch_ref=batch_ref, generation=generation, refs=refs
            )

            for row in rows:
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET issued_at = ?, issued_to = ?, issue_note = ?,
                        issue_source = 'store', issue_batch_ref = ?,
                        issue_item_no = store_order_item_no,
                        store_order_ref = NULL, store_order_item_no = NULL,
                        reserved_at = NULL, reserved_until = NULL,
                        store_issue_event_id = ?,
                        store_issue_finalized_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL
                      AND store_order_ref = ? COLLATE BINARY
                      AND store_batch_ref = ? COLLATE BINARY
                      AND store_generation = ?
                    """,
                    (
                        finalized_text,
                        order_id,
                        note,
                        batch_ref,
                        event_id,
                        finalized_text,
                        finalized_text,
                        int(row["id"]),
                        order_id,
                        batch_ref,
                        generation,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidState("store reservation changed concurrently")

            issued = self._rows_by_store_issue_order(order_id)
            return _rows_to_issue_receipt(issued)

    def acquire_and_issue_batch(
        self, request: AcquireAndIssueBatchRequest
    ) -> IssueReceipt:
        """Atomically acquire current stock for a released store order."""

        if not isinstance(request, AcquireAndIssueBatchRequest):
            raise TypeError("request must be AcquireAndIssueBatchRequest")
        order_id = _require_ref(request.order_id, "order_id")
        event_id = _require_ref(request.event_id, "event_id")
        category = _validate_category(request.category)
        source_id = _validate_source_id(request.source_id, category)
        quantity = _validate_count(request.quantity)
        note = _validate_store_note(request.registration_note)
        finalized_text = _timestamp(request.finalized_at)

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(order_id, event_id, note)
            issued = self._rows_by_store_issue_order(order_id)
            if issued:
                self._validate_acquire_issue_replay(
                    issued,
                    event_id=event_id,
                    category=category,
                    source_id=source_id,
                    quantity=quantity,
                    note=note,
                    finalized_at=finalized_text,
                )
                return _rows_to_issue_receipt(issued)
            if self._rows_by_store_order(order_id):
                raise InvalidState("store reservation must be released first")
            released = self._rows_by_last_store_release(order_id)
            if released and any(row["category"] != category for row in released):
                raise IdempotencyConflict(
                    "reacquire request does not match the released order"
                )

            self._clear_expired_reservation_groups(finalized_text)
            candidates = self._connection.execute(
                """
                SELECT id FROM cdks
                WHERE category = ? COLLATE BINARY
                  AND status = 'unused'
                  AND issued_at IS NULL
                  AND store_order_ref IS NULL
                ORDER BY id
                LIMIT ?
                """,
                (category, quantity),
            ).fetchall()
            if len(candidates) != quantity:
                raise OutOfStock(f"insufficient unregistered CDKs for {category}")

            generation = 2
            refs = _cdk_refs(
                (int(row["id"]) for row in candidates), generation=generation
            )
            batch_ref = _store_batch_ref(order_id, generation, refs)
            self._assert_metadata_code_free(batch_ref, *refs)
            for item_no, row in enumerate(candidates, start=1):
                cursor = self._connection.execute(
                    """
                    UPDATE cdks
                    SET issued_at = ?, issued_to = ?, issue_note = ?,
                        issue_source = 'store', issue_batch_ref = ?,
                        issue_item_no = ?, store_batch_ref = ?,
                        store_generation = ?, store_issue_event_id = ?,
                        store_issue_finalized_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'unused'
                      AND issued_at IS NULL AND store_order_ref IS NULL
                    """,
                    (
                        finalized_text,
                        order_id,
                        note,
                        batch_ref,
                        item_no,
                        batch_ref,
                        generation,
                        event_id,
                        finalized_text,
                        finalized_text,
                        int(row["id"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise OutOfStock(
                        f"insufficient unregistered CDKs for {category}"
                    )

            return _rows_to_issue_receipt(
                self._rows_by_store_issue_order(order_id)
            )

    def release_batch(self, request: ReleaseBatchRequest) -> ReleaseReceipt:
        """Release one exact batch; 02 owns final-event claim persistence."""

        if not isinstance(request, ReleaseBatchRequest):
            raise TypeError("request must be ReleaseBatchRequest")
        order_id = _require_ref(request.order_id, "order_id")
        event_id = _require_ref(request.event_id, "event_id")
        batch_ref = _require_ref(request.batch_ref, "batch_ref")
        generation = _validate_generation(request.generation)
        refs = _validate_cdk_refs(request.expected_cdk_refs, generation)
        _validate_batch_ref(order_id, generation, refs, batch_ref)
        if generation != 1:
            raise InvalidState("reserved store batch must be generation one")
        finalized_text = _timestamp(request.finalized_at)

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(order_id, event_id, batch_ref, *refs)
            if self._rows_by_store_issue_order(order_id):
                raise InvalidState("an issued store batch cannot be released")
            rows = self._rows_by_store_order(order_id)
            if not rows:
                released = self._rows_by_last_store_release(order_id)
                if len(released) == len(refs):
                    self._validate_release_replay(
                        released,
                        event_id=event_id,
                        batch_ref=batch_ref,
                        generation=generation,
                        refs=refs,
                        finalized_at=finalized_text,
                    )
                # A later store order may have reused and overwritten some or
                # all per-CDK markers. 02 owns the durable final-event fact.
                return ReleaseReceipt(order_id, batch_ref, generation, refs)
            self._validate_managed_batch(
                rows, batch_ref=batch_ref, generation=generation, refs=refs
            )
            if any(str(row["reserved_until"]) > finalized_text for row in rows):
                raise ReservationNotExpired(
                    "release fact precedes the reservation deadline"
                )

            cursor = self._connection.execute(
                """
                UPDATE cdks
                SET store_order_ref = NULL, store_order_item_no = NULL,
                    reserved_at = NULL, reserved_until = NULL,
                    store_batch_ref = NULL, store_generation = NULL,
                    last_store_release_order_ref = ?,
                    last_store_release_event_id = ?,
                    last_store_released_at = ?,
                    last_store_release_item_no = store_order_item_no,
                    updated_at = ?
                WHERE store_order_ref = ? COLLATE BINARY
                  AND store_batch_ref = ? COLLATE BINARY
                  AND store_generation = ?
                """,
                (
                    order_id,
                    event_id,
                    finalized_text,
                    finalized_text,
                    order_id,
                    batch_ref,
                    generation,
                ),
            )
            if cursor.rowcount != len(rows):
                raise InvalidState("store reservation changed concurrently")
            return ReleaseReceipt(order_id, batch_ref, generation, refs)

    def reveal_issued_batch(
        self, request: RevealIssuedBatchRequest
    ) -> RevealedBatch:
        """Read the exact issued batch into redacting Host-only wrappers."""

        if not isinstance(request, RevealIssuedBatchRequest):
            raise TypeError("request must be RevealIssuedBatchRequest")
        order_id = _require_ref(request.order_id, "order_id")
        batch_ref = _require_ref(request.batch_ref, "batch_ref")
        generation = _validate_generation(request.generation)
        refs = _validate_cdk_refs(request.cdk_refs, generation)
        _validate_batch_ref(order_id, generation, refs, batch_ref)

        with self._transaction(immediate=False):
            rows = self._rows_by_issue_batch("store", batch_ref, include_code=True)
            if not rows:
                raise CdkNotIssued("store CDK batch has not been issued")
            actual_refs = _rows_to_cdk_refs(rows, generation)
            if (
                any(row["issued_to"] != order_id for row in rows)
                or any(int(row["store_generation"]) != generation for row in rows)
                or actual_refs != refs
            ):
                raise CdkNotIssued("issued CDK batch does not match the request")
            protected = tuple(
                ProtectedCdk(
                    int(row["id"]),
                    str(row["category"]),
                    int(row["issue_item_no"]),
                    str(row["code"]),
                )
                for row in rows
            )
            return RevealedBatch(
                order_id=order_id,
                batch_ref=batch_ref,
                generation=generation,
                cdk_refs=refs,
                cdks=protected,
            )

    def consume_for_processing_order(
        self,
        raw_code: str,
        processing_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> CustomerCdkLookup:
        with self._transaction(immediate=True):
            return self._consume_for_processing_order(
                raw_code, processing_order_ref, now=now
            )

    def consume_for_processing_order_in_transaction(
        self,
        raw_code: str,
        processing_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> CustomerCdkLookup:
        """Consume without commit inside the caller's shared SQLite transaction."""

        if not self._connection.in_transaction:
            raise RuntimeError("an active caller-owned transaction is required")
        return self._consume_for_processing_order(
            raw_code, processing_order_ref, now=now
        )

    @contextmanager
    def integration_transaction(self) -> Iterator[None]:
        """Hold the transaction shared by connection-bound 01 and 03 owners."""

        with self._transaction(immediate=True):
            yield

    def _consume_for_processing_order(
        self,
        raw_code: str,
        processing_order_ref: str,
        *,
        now: datetime | None,
    ) -> CustomerCdkLookup:
        code = _normalize_code(raw_code)
        processing_order_ref = _require_ref(
            processing_order_ref, "processing_order_ref"
        )
        now_text = _timestamp(now)
        row = self._connection.execute(
            "SELECT * FROM cdks WHERE code = ? COLLATE BINARY", (code,)
        ).fetchone()
        if row is None:
            raise CdkNotFound("CDK was not found")
        self._assert_metadata_code_free(processing_order_ref)

        bound = self._connection.execute(
            "SELECT id FROM cdks WHERE processing_order_ref = ? COLLATE BINARY",
            (processing_order_ref,),
        ).fetchone()
        if bound is not None and int(bound["id"]) != int(row["id"]):
            raise InvalidState("processing order is already bound to another CDK")
        if row["processing_order_ref"] is not None:
            if row["processing_order_ref"] == processing_order_ref:
                return _row_to_customer_lookup(row)
            raise InvalidState("CDK is already bound to another processing order")
        if (
            row["status"] != "unused"
            or row["issued_at"] is None
            or row["store_order_ref"] is not None
        ):
            raise InvalidState("only a registered unused CDK can be submitted")

        cursor = self._connection.execute(
            """
            UPDATE cdks
            SET status = 'submitted', processing_order_ref = ?,
                submitted_at = ?, updated_at = ?
            WHERE id = ? AND status = 'unused'
              AND issued_at IS NOT NULL AND store_order_ref IS NULL
              AND processing_order_ref IS NULL
            """,
            (processing_order_ref, now_text, now_text, int(row["id"])),
        )
        if cursor.rowcount != 1:
            raise InvalidState("CDK is no longer unused")
        return _row_to_customer_lookup(self._row_by_id(int(row["id"])))

    def resolve_customer_code(self, raw_code: str) -> CustomerCdkLookup:
        code = _normalize_code(raw_code)
        row = self._connection.execute(
            """
            SELECT category, processing_order_ref, status
            FROM cdks
            WHERE code = ? COLLATE BINARY AND issued_at IS NOT NULL
            """,
            (code,),
        ).fetchone()
        if row is None:
            raise CdkNotFound("CDK was not found")
        return CustomerCdkLookup(
            category=str(row["category"]),
            processing_order_ref=row["processing_order_ref"],
            is_consumed=str(row["status"]) != "unused",
        )

    def mark_processing(
        self,
        processing_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> CdkItem:
        return self._transition(
            processing_order_ref,
            target="processing",
            allowed=("submitted", "manual_required"),
            timestamp_column="processing_at",
            now=now,
        )

    def mark_manual_required(
        self,
        processing_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> CdkItem:
        return self._transition(
            processing_order_ref,
            target="manual_required",
            allowed=("submitted", "processing"),
            timestamp_column="manual_required_at",
            now=now,
        )

    def mark_success(
        self,
        processing_order_ref: str,
        *,
        now: datetime | None = None,
    ) -> CdkItem:
        return self._transition(
            processing_order_ref,
            target="success",
            allowed=("processing", "manual_required"),
            timestamp_column="success_at",
            now=now,
        )

    def mark_failed(
        self,
        processing_order_ref: str,
        failure_reason: str,
        *,
        now: datetime | None = None,
    ) -> CdkItem:
        processing_order_ref = _require_ref(
            processing_order_ref, "processing_order_ref"
        )
        failure_reason = _require_ref(failure_reason, "failure_reason")
        now_text = _timestamp(now)

        with self._transaction(immediate=True):
            self._assert_metadata_code_free(failure_reason)
            row = self._row_by_processing_order(processing_order_ref)
            if row is None:
                raise OrderNotFound("processing order was not found")
            if row["status"] == "failed":
                if row["failure_reason"] != failure_reason:
                    raise InvalidState("failed reason is immutable")
                return _row_to_item(row)
            if row["status"] not in {"submitted", "processing", "manual_required"}:
                raise InvalidState("CDK cannot transition to failed")
            cursor = self._connection.execute(
                """
                UPDATE cdks
                SET status = 'failed', failed_at = ?, failure_reason = ?,
                    updated_at = ?
                WHERE id = ? AND status IN ('submitted', 'processing', 'manual_required')
                """,
                (now_text, failure_reason, now_text, int(row["id"])),
            )
            if cursor.rowcount != 1:
                raise InvalidState("CDK state changed concurrently")
            return self._item_by_id(int(row["id"]))

    def _transition(
        self,
        processing_order_ref: str,
        *,
        target: str,
        allowed: tuple[str, ...],
        timestamp_column: str,
        now: datetime | None,
    ) -> CdkItem:
        processing_order_ref = _require_ref(
            processing_order_ref, "processing_order_ref"
        )
        now_text = _timestamp(now)
        placeholders = ", ".join("?" for _ in allowed)

        with self._transaction(immediate=True):
            row = self._row_by_processing_order(processing_order_ref)
            if row is None:
                raise OrderNotFound("processing order was not found")
            if row["status"] == target:
                return _row_to_item(row)
            if row["status"] not in allowed:
                raise InvalidState(f"CDK cannot transition to {target}")
            cursor = self._connection.execute(
                f"""
                UPDATE cdks
                SET status = ?, {timestamp_column} = COALESCE({timestamp_column}, ?),
                    updated_at = ?
                WHERE id = ? AND status IN ({placeholders})
                """,
                (target, now_text, now_text, int(row["id"]), *allowed),
            )
            if cursor.rowcount != 1:
                raise InvalidState("CDK state changed concurrently")
            return self._item_by_id(int(row["id"]))

    def prepare_delete(
        self,
        cdk_id: int,
        *,
        now: datetime | None = None,
    ) -> DeletePlan:
        cdk_id = _validate_id(cdk_id)
        now_text = _timestamp(now)
        with self._transaction(immediate=True):
            row = self._row_by_id(cdk_id)
            if row is None:
                raise CdkNotFound("CDK was not found")
            row = self._clear_target_expired_reservation(row, now_text)
            return _delete_plan_from_row(row)

    def prepare_delete_by_code(
        self,
        raw_code: str,
        *,
        now: datetime | None = None,
    ) -> DeletePlan:
        code = _normalize_code(raw_code)
        now_text = _timestamp(now)
        with self._transaction(immediate=True):
            row = self._connection.execute(
                "SELECT * FROM cdks WHERE code = ? COLLATE BINARY",
                (code,),
            ).fetchone()
            if row is None:
                raise CdkNotFound("CDK was not found")
            row = self._clear_target_expired_reservation(row, now_text)
            if str(row["status"]) != "unused":
                raise InvalidState("only an unused CDK can be destroyed by code")
            return _delete_plan_from_row(row)

    def delete_code(
        self,
        cdk_id: int,
        *,
        expected_updated_at: str,
        confirm: bool,
        confirm_used: bool = False,
        deleted_processing_order_ref: str | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        with self._transaction(immediate=True):
            return self.delete_code_in_transaction(
                cdk_id,
                expected_updated_at=expected_updated_at,
                confirm=confirm,
                confirm_used=confirm_used,
                deleted_processing_order_ref=deleted_processing_order_ref,
                now=now,
            )

    def delete_code_in_transaction(
        self,
        cdk_id: int,
        *,
        expected_updated_at: str,
        confirm: bool,
        confirm_used: bool = False,
        deleted_processing_order_ref: str | None = None,
        now: datetime | None = None,
    ) -> DeleteResult:
        """Delete without owning the transaction used by the integration host."""

        if not self._connection.in_transaction:
            raise RuntimeError("an active caller-owned transaction is required")
        return self._delete_code_in_current_transaction(
            cdk_id,
            expected_updated_at=expected_updated_at,
            confirm=confirm,
            confirm_used=confirm_used,
            deleted_processing_order_ref=deleted_processing_order_ref,
            now=now,
        )

    def _delete_code_in_current_transaction(
        self,
        cdk_id: int,
        *,
        expected_updated_at: str,
        confirm: bool,
        confirm_used: bool,
        deleted_processing_order_ref: str | None,
        now: datetime | None,
    ) -> DeleteResult:
        cdk_id = _validate_id(cdk_id)
        if confirm is not True:
            raise ConfirmationRequired("normal deletion confirmation is required")
        if not isinstance(expected_updated_at, str) or not expected_updated_at:
            raise ValueError("expected_updated_at is required")
        if deleted_processing_order_ref is not None:
            deleted_processing_order_ref = _require_ref(
                deleted_processing_order_ref, "deleted_processing_order_ref"
            )
        operation_time = _timestamp(now)

        row = self._row_by_id(cdk_id)
        if row is None:
            raise CdkNotFound("CDK was not found")
        row = self._clear_target_expired_reservation(row, operation_time)
        plan = _delete_plan_from_row(row)
        if plan.expected_updated_at != expected_updated_at:
            raise VersionConflict("CDK changed after deletion preview")
        if plan.confirmation_level == "second":
            if confirm_used is not True:
                raise ConfirmationRequired(
                    "second confirmation is required for a used CDK"
                )
            if deleted_processing_order_ref != plan.processing_order_ref:
                raise InvalidState(
                    "the linked control processing order must be deleted first"
                )
        elif deleted_processing_order_ref is not None:
            raise InvalidState("unused CDK has no processing order to delete")

        authorization = (
            int(row["id"]),
            str(row["status"]),
            row["processing_order_ref"],
            str(row["updated_at"]),
        )
        self._delete_authorization = authorization
        try:
            cursor = self._connection.execute(
                """
                DELETE FROM cdks
                WHERE id = ? AND status = ? AND updated_at = ?
                  AND processing_order_ref IS ?
                """,
                (
                    authorization[0],
                    authorization[1],
                    authorization[3],
                    authorization[2],
                ),
            )
        finally:
            self._delete_authorization = None
        if cursor.rowcount != 1:
            raise VersionConflict("CDK changed during physical deletion")
        return DeleteResult(
            cdk_id=cdk_id,
            category=str(row["category"]),
            former_status=str(row["status"]),
            processing_order_ref=row["processing_order_ref"],
        )

    def inventory(
        self,
        *,
        now: datetime | None = None,
    ) -> tuple[InventoryRow, ...]:
        now_text = _timestamp(now)
        rows = self._connection.execute(
            """
            SELECT
                category,
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'unused' THEN 1 ELSE 0 END) AS unused,
                SUM(CASE WHEN status = 'unused' AND issued_at IS NULL
                    AND (store_order_ref IS NULL OR
                        (store_batch_ref IS NULL AND reserved_until <= ?))
                    THEN 1 ELSE 0 END) AS stock,
                SUM(CASE WHEN status = 'unused' AND issued_at IS NULL
                    AND store_order_ref IS NOT NULL
                    AND (store_batch_ref IS NOT NULL OR reserved_until > ?)
                    THEN 1 ELSE 0 END) AS reserved,
                SUM(CASE WHEN status = 'unused' AND issued_at IS NOT NULL
                    THEN 1 ELSE 0 END) AS issued_unused,
                SUM(CASE WHEN status = 'submitted' THEN 1 ELSE 0 END) AS submitted,
                SUM(CASE WHEN status = 'processing' THEN 1 ELSE 0 END) AS processing,
                SUM(CASE WHEN status = 'manual_required' THEN 1 ELSE 0 END)
                    AS manual_required,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM cdks
            GROUP BY category
            """,
            (now_text, now_text),
        ).fetchall()
        found = {str(row["category"]): row for row in rows}
        result: list[InventoryRow] = []
        for category in CATEGORIES:
            row = found.get(category)
            if row is None:
                result.append(InventoryRow(category, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
                continue
            result.append(
                InventoryRow(
                    category=category,
                    total=int(row["total"]),
                    stock=int(row["stock"]),
                    unused=int(row["unused"]),
                    reserved=int(row["reserved"]),
                    issued_unused=int(row["issued_unused"]),
                    submitted=int(row["submitted"]),
                    processing=int(row["processing"]),
                    manual_required=int(row["manual_required"]),
                    success=int(row["success"]),
                    failed=int(row["failed"]),
                )
            )
        return tuple(result)

    def list_codes(
        self,
        *,
        category: str | None = None,
        status: str | None = None,
        issued: bool | None = None,
        reserved: bool | None = None,
        limit: int = 50,
        offset: int = 0,
        now: datetime | None = None,
    ) -> CdkPage:
        if category is not None:
            category = _validate_category(category)
        if status is not None and status not in STATUSES:
            raise ValueError("invalid status")
        if issued is not None and not isinstance(issued, bool):
            raise ValueError("issued must be bool or None")
        if reserved is not None and not isinstance(reserved, bool):
            raise ValueError("reserved must be bool or None")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")

        clauses: list[str] = []
        parameters: list[object] = []
        if category is not None:
            clauses.append("category = ? COLLATE BINARY")
            parameters.append(category)
        if status is not None:
            clauses.append("status = ? COLLATE BINARY")
            parameters.append(status)
        if issued is not None:
            clauses.append("issued_at IS NOT NULL" if issued else "issued_at IS NULL")
        if reserved is not None:
            now_text = _timestamp(now)
            if reserved:
                clauses.append(
                    "store_order_ref IS NOT NULL AND "
                    "(store_batch_ref IS NOT NULL OR reserved_until > ?)"
                )
            else:
                clauses.append(
                    "(store_order_ref IS NULL OR "
                    "(store_batch_ref IS NULL AND reserved_until <= ?))"
                )
            parameters.append(now_text)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._transaction(immediate=False):
            total = int(
                self._connection.execute(
                    f"SELECT COUNT(*) FROM cdks{where}", parameters
                ).fetchone()[0]
            )
            rows = self._connection.execute(
                f"""
                SELECT {ITEM_COLUMNS}
                FROM cdks{where}
                ORDER BY id
                LIMIT ? OFFSET ?
                """,
                [*parameters, limit, offset],
            ).fetchall()
        return CdkPage(
            items=tuple(_row_to_item(row) for row in rows),
            total=total,
            limit=limit,
            offset=offset,
        )

    def _clear_expired_reservation_groups(self, now_text: str) -> None:
        self._connection.execute(
            """
            UPDATE cdks
            SET store_order_ref = NULL, store_order_item_no = NULL,
                reserved_at = NULL, reserved_until = NULL, updated_at = ?
            WHERE store_order_ref IN (
                SELECT store_order_ref
                FROM cdks
                WHERE store_order_ref IS NOT NULL
                  AND store_batch_ref IS NULL
                GROUP BY store_order_ref
                HAVING MAX(reserved_until) <= ?
            )
              AND store_batch_ref IS NULL
            """,
            (now_text, now_text),
        )

    def _assert_metadata_code_free(self, *values: str | None) -> None:
        for value in values:
            if value is None:
                continue
            collision = self._connection.execute(
                "SELECT 1 FROM cdks WHERE instr(?, code) > 0 LIMIT 1",
                (value,),
            ).fetchone()
            if collision is not None:
                raise ValueError("metadata must not contain a CDK")

    def _assert_code_not_in_metadata(self, code: str) -> None:
        collision = self._connection.execute(
            """
            SELECT 1 FROM cdks
            WHERE instr(issued_to, ?) > 0
               OR instr(issue_note, ?) > 0
               OR instr(issue_batch_ref, ?) > 0
               OR instr(store_order_ref, ?) > 0
               OR instr(store_batch_ref, ?) > 0
               OR instr(store_issue_event_id, ?) > 0
               OR instr(last_store_release_order_ref, ?) > 0
               OR instr(last_store_release_event_id, ?) > 0
               OR instr(processing_order_ref, ?) > 0
               OR instr(failure_reason, ?) > 0
            LIMIT 1
            """,
            (code, code, code, code, code, code, code, code, code, code),
        ).fetchone()
        if collision is not None:
            raise InvalidCode("generated CDK collides with stored metadata")

    def _clear_target_expired_reservation(
        self, row: sqlite3.Row, now_text: str
    ) -> sqlite3.Row:
        if row["store_order_ref"] is None:
            return row
        if row["store_batch_ref"] is not None:
            return row
        order_ref = str(row["store_order_ref"])
        group = self._rows_by_store_order(order_ref)
        if any(str(item["reserved_until"]) > now_text for item in group):
            return row
        self._connection.execute(
            """
            UPDATE cdks
            SET store_order_ref = NULL, store_order_item_no = NULL,
                reserved_at = NULL, reserved_until = NULL, updated_at = ?
            WHERE store_order_ref = ? COLLATE BINARY
            """,
            (now_text, order_ref),
        )
        refreshed = self._row_by_id(int(row["id"]))
        if refreshed is None:
            raise CdkNotFound("CDK was not found")
        return refreshed

    def _validate_issue_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        category: str,
        count: int,
        issued_to: str,
        issue_note: str | None,
    ) -> None:
        if len(rows) != count or [int(row["issue_item_no"]) for row in rows] != list(
            range(1, count + 1)
        ):
            raise InvalidState("issuance batch does not match the request")
        if any(
            row["category"] != category
            or row["issued_to"] != issued_to
            or row["issue_note"] != issue_note
            for row in rows
        ):
            raise InvalidState("issuance batch does not match the request")

    def _validate_reservation_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        category: str,
        quantity: int,
    ) -> None:
        if len(rows) != quantity or [
            int(row["store_order_item_no"]) for row in rows
        ] != list(range(1, quantity + 1)):
            raise InvalidState("store reservation does not match the request")
        if any(
            row["category"] != category
            or row["status"] != "unused"
            or row["issued_at"] is not None
            or row["reserved_at"] != rows[0]["reserved_at"]
            or row["reserved_until"] != rows[0]["reserved_until"]
            for row in rows
        ):
            raise InvalidState("store reservation does not match the request")

    def _validate_managed_reservation_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        category: str,
        source_id: str,
        quantity: int,
        expires_at: str,
    ) -> None:
        if source_id != category:
            raise IdempotencyConflict("store source does not match the category")
        try:
            receipt = _rows_to_lock_receipt(rows)
        except (TypeError, ValueError) as exc:
            raise IdempotencyConflict("reservation fingerprint is invalid") from exc
        if (
            receipt.category != category
            or receipt.source_id != source_id
            or receipt.quantity != quantity
            or receipt.expires_at != expires_at
        ):
            raise IdempotencyConflict(
                "store reservation request changed for the same order"
            )

    def _validate_managed_batch(
        self,
        rows: list[sqlite3.Row],
        *,
        batch_ref: str,
        generation: int,
        refs: tuple[str, ...],
    ) -> None:
        if not rows or any(row["store_batch_ref"] is None for row in rows):
            raise InvalidState("managed store reservation was not found")
        actual_refs = _rows_to_cdk_refs(rows, generation, item_column="store_order_item_no")
        if (
            any(row["store_batch_ref"] != batch_ref for row in rows)
            or any(int(row["store_generation"]) != generation for row in rows)
            or actual_refs != refs
            or [int(row["store_order_item_no"]) for row in rows]
            != list(range(1, len(rows) + 1))
        ):
            raise InvalidState("store batch fingerprint does not match")

    def _validate_issue_reserved_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        event_id: str,
        batch_ref: str,
        generation: int,
        refs: tuple[str, ...],
        note: str,
        finalized_at: str,
    ) -> None:
        if any(row["store_generation"] is None for row in rows):
            raise IdempotencyConflict("store order was issued by the legacy port")
        actual_refs = _rows_to_cdk_refs(rows, generation)
        if (
            generation != 1
            or any(row["issue_batch_ref"] != batch_ref for row in rows)
            or any(int(row["store_generation"]) != generation for row in rows)
            or actual_refs != refs
            or any(row["store_issue_event_id"] != event_id for row in rows)
            or any(row["issue_note"] != note for row in rows)
            or any(row["store_issue_finalized_at"] != finalized_at for row in rows)
        ):
            raise IdempotencyConflict(
                "issued store batch does not match the repeated request"
            )

    def _validate_acquire_issue_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        event_id: str,
        category: str,
        source_id: str,
        quantity: int,
        note: str,
        finalized_at: str,
    ) -> None:
        if any(row["store_generation"] is None for row in rows):
            raise IdempotencyConflict("store order was issued by the legacy port")
        generation = int(rows[0]["store_generation"])
        if (
            generation <= 1
            or len(rows) != quantity
            or any(row["category"] != category for row in rows)
            or source_id != category
            or any(int(row["store_generation"]) != generation for row in rows)
            or any(row["store_issue_event_id"] != event_id for row in rows)
            or any(row["issue_note"] != note for row in rows)
            or any(row["store_issue_finalized_at"] != finalized_at for row in rows)
        ):
            raise IdempotencyConflict(
                "reacquired store batch does not match the repeated request"
            )

    def _validate_released_batch(
        self,
        rows: list[sqlite3.Row],
        *,
        batch_ref: str,
        generation: int,
        refs: tuple[str, ...],
    ) -> None:
        actual_refs = _rows_to_cdk_refs(
            rows, generation, item_column="last_store_release_item_no"
        )
        order_id = str(rows[0]["last_store_release_order_ref"])
        _validate_batch_ref(order_id, generation, actual_refs, batch_ref)
        if generation != 1 or actual_refs != refs:
            raise InvalidState("released store batch fingerprint does not match")

    def _validate_release_replay(
        self,
        rows: list[sqlite3.Row],
        *,
        event_id: str,
        batch_ref: str,
        generation: int,
        refs: tuple[str, ...],
        finalized_at: str,
    ) -> None:
        self._validate_released_batch(
            rows, batch_ref=batch_ref, generation=generation, refs=refs
        )
        if any(
            row["last_store_release_event_id"] != event_id
            or row["last_store_released_at"] != finalized_at
            for row in rows
        ):
            raise IdempotencyConflict(
                "release request changed for an already released batch"
            )

    def _rows_by_issue_batch(
        self,
        source: str,
        batch_ref: str,
        *,
        include_code: bool = True,
    ) -> list[sqlite3.Row]:
        columns = "*" if include_code else ITEM_COLUMNS
        return self._connection.execute(
            f"""
            SELECT {columns} FROM cdks
            WHERE issue_source = ? COLLATE BINARY
              AND issue_batch_ref = ? COLLATE BINARY
            ORDER BY issue_item_no
            """,
            (source, batch_ref),
        ).fetchall()

    def _rows_by_store_order(
        self,
        store_order_ref: str,
        *,
        include_code: bool = False,
    ) -> list[sqlite3.Row]:
        columns = "*" if include_code else ITEM_COLUMNS
        return self._connection.execute(
            f"""
            SELECT {columns} FROM cdks
            WHERE store_order_ref = ? COLLATE BINARY
            ORDER BY store_order_item_no
            """,
            (store_order_ref,),
        ).fetchall()

    def _rows_by_store_issue_order(
        self,
        store_order_ref: str,
        *,
        include_code: bool = False,
    ) -> list[sqlite3.Row]:
        columns = "*" if include_code else ITEM_COLUMNS
        return self._connection.execute(
            f"""
            SELECT {columns} FROM cdks
            WHERE issue_source = 'store'
              AND issued_to = ? COLLATE BINARY
            ORDER BY issue_item_no
            """,
            (store_order_ref,),
        ).fetchall()

    def _rows_by_last_store_release(
        self, store_order_ref: str
    ) -> list[sqlite3.Row]:
        return self._connection.execute(
            """
            SELECT * FROM cdks
            WHERE last_store_release_order_ref = ? COLLATE BINARY
            ORDER BY last_store_release_item_no
            """,
            (store_order_ref,),
        ).fetchall()

    def _row_by_processing_order(self, processing_order_ref: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM cdks WHERE processing_order_ref = ? COLLATE BINARY",
            (processing_order_ref,),
        ).fetchone()

    def _row_by_id(self, cdk_id: int) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM cdks WHERE id = ?", (cdk_id,)
        ).fetchone()

    def _item_by_id(self, cdk_id: int) -> CdkItem:
        row = self._connection.execute(
            f"SELECT {ITEM_COLUMNS} FROM cdks WHERE id = ?", (cdk_id,)
        ).fetchone()
        if row is None:
            raise CdkNotFound("CDK was not found")
        return _row_to_item(row)

    @contextmanager
    def _transaction(self, *, immediate: bool) -> Iterator[None]:
        self._connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield
            self._connection.commit()
        except BaseException:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise

    def _is_delete_authorized(
        self,
        cdk_id: int,
        status: str,
        processing_order_ref: str | None,
        updated_at: str,
    ) -> int:
        candidate = (int(cdk_id), str(status), processing_order_ref, str(updated_at))
        return int(self._delete_authorization == candidate)

    @classmethod
    def _expected_schema(cls, migration_sql: str) -> tuple[tuple[str, ...], ...]:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.executescript(migration_sql)
            return cls._schema_blueprint(connection)
        finally:
            connection.close()

    @staticmethod
    def _schema_blueprint(
        connection: sqlite3.Connection,
    ) -> tuple[tuple[str, ...], ...]:
        rows = connection.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_schema
            WHERE tbl_name = 'cdks' AND sql IS NOT NULL
            ORDER BY type, name
            """
        ).fetchall()
        return tuple(
            (
                str(row["type"]),
                str(row["name"]),
                str(row["tbl_name"]),
                " ".join(str(row["sql"]).split()),
            )
            for row in rows
        )


def _random_code() -> str:
    while True:
        body = "".join(secrets.choice(CDK_ALPHABET) for _ in range(CDK_BODY_LENGTH))
        if any(character in CDK_LETTERS for character in body) and any(
            character in CDK_DIGITS for character in body
        ):
            return CDK_PREFIX + body


def _is_code_collision(exc: sqlite3.IntegrityError) -> bool:
    message = str(exc)
    return "cdks.code" in message or "existing CDK" in message


def _validate_category(category: str) -> str:
    if category not in CATEGORIES:
        raise InvalidCategory("category must be plus, pro_5x, or pro_20x")
    return category


def _validate_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10_000:
        raise ValueError("count must be between 1 and 10000")
    return count


def _validate_source_id(source_id: str, category: str) -> str:
    source_id = _require_ref(source_id, "source_id")
    if source_id != category:
        raise InvalidCategory("source_id must equal the authoritative category")
    return source_id


def _validate_generation(generation: int) -> int:
    if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise ValueError("generation must be a positive integer")
    return generation


def _cdk_refs(cdk_ids: Iterator[int], *, generation: int) -> tuple[str, ...]:
    generation = _validate_generation(generation)
    return tuple(f"cdk-ref-{generation}-{_validate_id(cdk_id)}" for cdk_id in cdk_ids)


def _validate_cdk_refs(
    cdk_refs: tuple[str, ...], generation: int
) -> tuple[str, ...]:
    generation = _validate_generation(generation)
    if not isinstance(cdk_refs, tuple) or not cdk_refs:
        raise ValueError("cdk_refs must be a non-empty tuple")
    prefix = f"cdk-ref-{generation}-"
    seen: set[str] = set()
    for cdk_ref in cdk_refs:
        cdk_ref = _require_ref(cdk_ref, "cdk_ref")
        if cdk_ref in seen or not cdk_ref.startswith(prefix):
            raise ValueError("cdk_refs must be unique refs for the stated generation")
        identifier = cdk_ref[len(prefix) :]
        if not identifier.isascii() or not identifier.isdecimal() or int(identifier) <= 0:
            raise ValueError("cdk_ref has an invalid opaque identifier")
        if str(int(identifier)) != identifier:
            raise ValueError("cdk_ref has a non-canonical opaque identifier")
        seen.add(cdk_ref)
    return cdk_refs


def _store_batch_ref(
    order_id: str, generation: int, cdk_refs: tuple[str, ...]
) -> str:
    payload = json.dumps(
        (order_id, generation, cdk_refs),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return f"store-batch-{hashlib.sha256(payload).hexdigest()}"


def _validate_batch_ref(
    order_id: str,
    generation: int,
    cdk_refs: tuple[str, ...],
    batch_ref: str,
) -> None:
    expected = _store_batch_ref(order_id, generation, cdk_refs)
    if not secrets.compare_digest(expected, batch_ref):
        raise InvalidState("batch_ref does not match the ordered CDK references")


def _validate_store_note(note: str) -> str:
    if note != STORE_AUTO_ISSUE_NOTE:
        raise ValueError("registration_note must be exactly 商城自动发货")
    return note


def _validate_id(cdk_id: int) -> int:
    if isinstance(cdk_id, bool) or not isinstance(cdk_id, int) or cdk_id <= 0:
        raise ValueError("cdk_id must be a positive integer")
    return cdk_id


def _normalize_code(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidCode("CDK must be text")
    code = value.strip()
    if not code or "\x00" in code:
        raise InvalidCode("CDK must be non-empty text without NUL")
    return code


def _require_ref(value: str, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\x00" in value
    ):
        raise ValueError(
            f"{field_name} must be non-empty text without outer whitespace or NUL"
        )
    return value


def _optional_text(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    return _require_ref(value, field_name)


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("time values must be timezone-aware datetimes")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime | None) -> str:
    return _as_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _row_to_item(row: sqlite3.Row) -> CdkItem:
    return CdkItem(
        id=int(row["id"]),
        category=str(row["category"]),
        status=str(row["status"]),
        issued_at=row["issued_at"],
        issued_to=row["issued_to"],
        issue_note=row["issue_note"],
        issue_source=row["issue_source"],
        issue_batch_ref=row["issue_batch_ref"],
        issue_item_no=row["issue_item_no"],
        store_order_ref=row["store_order_ref"],
        store_order_item_no=row["store_order_item_no"],
        reserved_at=row["reserved_at"],
        reserved_until=row["reserved_until"],
        processing_order_ref=row["processing_order_ref"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        submitted_at=row["submitted_at"],
        processing_at=row["processing_at"],
        manual_required_at=row["manual_required_at"],
        success_at=row["success_at"],
        failed_at=row["failed_at"],
        failure_reason=row["failure_reason"],
    )


def _row_to_customer_lookup(row: sqlite3.Row) -> CustomerCdkLookup:
    return CustomerCdkLookup(
        category=str(row["category"]),
        processing_order_ref=row["processing_order_ref"],
        is_consumed=str(row["status"]) != "unused",
    )


def _rows_to_secret_codes(rows: list[sqlite3.Row]) -> tuple[SecretCdk, ...]:
    return tuple(
        SecretCdk(
            id=int(row["id"]),
            category=str(row["category"]),
            item_no=int(row["issue_item_no"]),
            code=str(row["code"]),
        )
        for row in rows
    )


def _rows_to_manual_batch(rows: list[sqlite3.Row]) -> ManualIssueBatch:
    first = rows[0]
    return ManualIssueBatch(
        batch_ref=str(first["issue_batch_ref"]),
        category=str(first["category"]),
        quantity=len(rows),
        issued_to=str(first["issued_to"]),
        issue_note=first["issue_note"],
        issued_at=str(first["issued_at"]),
        codes=_rows_to_secret_codes(rows),
    )


def _rows_to_store_delivery(rows: list[sqlite3.Row]) -> StoreDeliveryBatch:
    first = rows[0]
    return StoreDeliveryBatch(
        store_order_ref=str(first["issue_batch_ref"]),
        category=str(first["category"]),
        quantity=len(rows),
        issued_at=str(first["issued_at"]),
        issued_to=str(first["issued_to"]),
        issue_note=str(first["issue_note"]),
        codes=_rows_to_secret_codes(rows),
    )


def _rows_to_cdk_refs(
    rows: list[sqlite3.Row],
    generation: int,
    *,
    item_column: str = "issue_item_no",
) -> tuple[str, ...]:
    if [int(row[item_column]) for row in rows] != list(range(1, len(rows) + 1)):
        raise InvalidState("store batch item order is invalid")
    return _cdk_refs((int(row["id"]) for row in rows), generation=generation)


def _rows_to_lock_receipt(rows: list[sqlite3.Row]) -> LockReceipt:
    if not rows or rows[0]["store_generation"] is None:
        raise InvalidState("managed store reservation was not found")
    first = rows[0]
    generation = int(first["store_generation"])
    refs = _rows_to_cdk_refs(
        rows, generation, item_column="store_order_item_no"
    )
    batch_ref = str(first["store_batch_ref"])
    order_id = str(first["store_order_ref"])
    _validate_batch_ref(order_id, generation, refs, batch_ref)
    if any(
        row["category"] != first["category"]
        or row["reserved_at"] != first["reserved_at"]
        or row["reserved_until"] != first["reserved_until"]
        or row["store_batch_ref"] != batch_ref
        or int(row["store_generation"]) != generation
        for row in rows
    ):
        raise InvalidState("managed store reservation group is inconsistent")
    return LockReceipt(
        order_id=order_id,
        batch_ref=batch_ref,
        generation=generation,
        cdk_refs=refs,
        category=str(first["category"]),
        source_id=str(first["category"]),
        quantity=len(rows),
        expires_at=str(first["reserved_until"]),
    )


def _rows_to_issue_receipt(rows: list[sqlite3.Row]) -> IssueReceipt:
    if not rows or rows[0]["store_generation"] is None:
        raise InvalidState("managed store issue was not found")
    first = rows[0]
    generation = int(first["store_generation"])
    refs = _rows_to_cdk_refs(rows, generation)
    order_id = str(first["issued_to"])
    batch_ref = str(first["issue_batch_ref"])
    _validate_batch_ref(order_id, generation, refs, batch_ref)
    if any(
        row["category"] != first["category"]
        or row["issued_to"] != order_id
        or row["issue_batch_ref"] != batch_ref
        or row["issue_note"] != first["issue_note"]
        or int(row["store_generation"]) != generation
        for row in rows
    ):
        raise InvalidState("managed store issue group is inconsistent")
    return IssueReceipt(
        order_id=order_id,
        batch_ref=batch_ref,
        generation=generation,
        cdk_refs=refs,
        category=str(first["category"]),
        source_id=str(first["category"]),
        quantity=len(rows),
        registration_note=str(first["issue_note"]),
    )


def _rows_to_reservation_batch(rows: list[sqlite3.Row]) -> StoreReservationBatch:
    first = rows[0]
    return StoreReservationBatch(
        store_order_ref=str(first["store_order_ref"]),
        category=str(first["category"]),
        quantity=len(rows),
        reserved_at=str(first["reserved_at"]),
        reserved_until=str(first["reserved_until"]),
        items=tuple(_row_to_item(row) for row in rows),
    )


def _delete_plan_from_row(row: sqlite3.Row) -> DeletePlan:
    status = str(row["status"])
    if row["store_order_ref"] is not None:
        raise InvalidState("a reserved CDK cannot be deleted")
    if status in {"submitted", "processing", "manual_required"}:
        raise InvalidState("an active CDK cannot be deleted")
    if status == "unused":
        level = "normal"
        requires_order_delete = False
    elif status in {"success", "failed"}:
        if row["processing_order_ref"] is None:
            raise InvalidState("consumed CDK has no processing order binding")
        level = "second"
        requires_order_delete = True
    else:
        raise InvalidState("CDK cannot be deleted")
    return DeletePlan(
        cdk_id=int(row["id"]),
        category=str(row["category"]),
        status=status,
        expected_updated_at=str(row["updated_at"]),
        processing_order_ref=row["processing_order_ref"],
        confirmation_level=level,
        requires_processing_order_delete=requires_order_delete,
    )
