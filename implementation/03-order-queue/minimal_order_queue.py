from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


CATEGORIES = ("plus", "pro_5x", "pro_20x")
STATUSES = (
    "waiting_resource",
    "ready_to_submit",
    "submitting",
    "provider_processing",
    "manual_review",
    "succeeded",
    "failed",
)
FAILURE_CATEGORIES = ("card", "session", "provider", "unknown")

_CATEGORY_SET = frozenset(CATEGORIES)
_STATUS_SET = frozenset(STATUSES)
_FAILURE_CATEGORY_SET = frozenset(FAILURE_CATEGORIES)
_TERMINAL_STATUSES = frozenset(("succeeded", "failed"))
_MANUALLY_RESOLVABLE_STATUSES = frozenset(
    ("waiting_resource", "manual_review", "failed")
)
_DELETABLE_STATUSES = frozenset(("manual_review", "succeeded", "failed"))
_ALLOWED_BUSINESS_TABLES = frozenset(
    ("cdks", "processing_orders", "card_pools", "cards", "yika_card_operations")
)
_MAX_SQLITE_INTEGER = 9_223_372_036_854_775_807
_DELETE_AUTH_FUNCTION = "_03_order_delete_authorized"
_EXPECTED_COLUMNS = (
    "processing_order_ref",
    "cdk_code",
    "cdk_consumed_at",
    "category",
    "dispatch_seq",
    "status",
    "session_json",
    "session_digest",
    "account_name",
    "account_plan",
    "email",
    "result_summary",
    "card_lock_ref",
    "create_attempted",
    "create_started_at_ms",
    "provider_order_no",
    "card_key",
    "card_key_received_at_ms",
    "next_poll_at_ms",
    "poll_deadline_at_ms",
    "first_failed_at_ms",
    "failed_retry_attempt",
    "provider_retry_attempt",
    "failure_category",
    "card_outcome_reported",
    "finished_at",
    "created_at",
    "updated_at",
)
_EXPECTED_INDEXES = {
    "idx_minimal_processing_orders_status_dispatch",
    "idx_minimal_processing_orders_category_dispatch",
    "uq_minimal_processing_orders_single_active",
}
_EXPECTED_TRIGGERS = {
    "trg_minimal_processing_orders_no_identity_replace",
    "trg_minimal_processing_orders_identity_immutable",
    "trg_minimal_processing_orders_session_retention",
    "trg_minimal_processing_orders_provider_ids_once",
    "trg_minimal_processing_orders_create_once",
    "trg_minimal_processing_orders_status_transition",
    "trg_minimal_processing_orders_provider_ready",
    "trg_minimal_processing_orders_terminal_time",
    "trg_minimal_processing_orders_no_delete",
}


class MinimalOrderQueueError(RuntimeError):
    pass


class SchemaError(MinimalOrderQueueError):
    pass


class InvalidOrderReference(MinimalOrderQueueError):
    pass


class InvalidCdk(MinimalOrderQueueError):
    pass


class CdkAlreadyConsumed(MinimalOrderQueueError):
    pass


class InvalidCategory(MinimalOrderQueueError):
    pass


class InvalidSession(MinimalOrderQueueError):
    pass


class InvalidStatus(MinimalOrderQueueError):
    pass


class ImmutableOrderConflict(MinimalOrderQueueError):
    pass


class OrderNotFound(MinimalOrderQueueError):
    pass


class InvalidTransition(MinimalOrderQueueError):
    pass


class ConcurrentStatusChange(MinimalOrderQueueError):
    pass


class SequenceExhausted(MinimalOrderQueueError):
    pass


class ProviderStateConflict(MinimalOrderQueueError):
    pass


@dataclass(frozen=True, slots=True)
class ProcessingOrder:
    processing_order_ref: str
    category: str
    dispatch_seq: int
    status: str
    failure_category: str | None
    created_at: str
    updated_at: str
    finished_at: str | None


@dataclass(frozen=True, slots=True)
class CustomerOrder:
    email: str
    category: str
    status: str
    created_at: str
    updated_at: str
    finished_at: str | None


@dataclass(frozen=True, slots=True, repr=False)
class CustomerOrderByRef:
    processing_order_ref: str
    email: str
    category: str
    created_at: str
    customer_status: str


@dataclass(frozen=True, slots=True, repr=False)
class OrderSessionJson:
    processing_order_ref: str
    session_json: str


@dataclass(frozen=True, slots=True)
class ExecutionHead:
    processing_order_ref: str
    category: str
    dispatch_seq: int
    status: str
    card_lock_ref: str | None


@dataclass(frozen=True, slots=True, repr=False)
class SubmissionData:
    processing_order_ref: str
    category: str
    card_lock_ref: str
    session_json: str
    email: str


@dataclass(frozen=True, slots=True, repr=False)
class PollingData:
    processing_order_ref: str
    card_key: str
    card_key_received_at_ms: int
    next_poll_at_ms: int
    poll_deadline_at_ms: int
    first_failed_at_ms: int | None
    failed_retry_attempt: int | None
    provider_retry_attempt: int | None


@dataclass(frozen=True, slots=True)
class CardOutcome:
    processing_order_ref: str
    card_lock_ref: str
    succeeded: bool
    failure_category: str | None


class MinimalOrderQueue:
    """Single-table authority for the minimal direct order lifecycle."""

    def __init__(
        self,
        database_path: str | Path,
        migration_path: str | Path | None = None,
        legacy_migration_path: str | Path | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self.migration_path = (
            Path(migration_path)
            if migration_path is not None
            else Path(__file__).with_name("migrations")
            / "004_manual_resolution.sql"
        )
        self.previous_migration_path = Path(__file__).with_name("migrations") / (
            "002_retain_session_json.sql"
        )
        self.legacy_migration_path = (
            Path(legacy_migration_path)
            if legacy_migration_path is not None
            else Path(__file__).with_name("migrations")
            / "001_minimal_processing_orders.sql"
        )

    def migrate(self) -> None:
        script = self.migration_path.read_text(encoding="utf-8")
        legacy_script = self.legacy_migration_path.read_text(encoding="utf-8")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            tables = self._user_tables(connection)
            unknown_tables = tables - _ALLOWED_BUSINESS_TABLES
            if unknown_tables:
                raise SchemaError(
                    "order database contains an unknown business table"
                )
            self._assert_owned_object_names(connection)
            if "processing_orders" in tables:
                try:
                    self._validate_schema(connection, script)
                except SchemaError:
                    previous_script = self.previous_migration_path.read_text(
                        encoding="utf-8"
                    )
                    try:
                        self._validate_schema(connection, previous_script)
                    except SchemaError:
                        self._validate_schema(connection, legacy_script)
                        self._upgrade_legacy_session_schema(connection, script)
                    else:
                        self._upgrade_previous_manual_resolution_schema(
                            connection,
                            previous_script,
                            script,
                        )
                    self._validate_schema(connection, script)
            else:
                for statement in _sql_statements(script):
                    connection.execute(statement)
                self._validate_schema(connection, script)
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def create_order(
        self,
        processing_order_ref: str,
        cdk_code: str,
        category: str,
        session_json: str,
        *,
        account_name: str | None = None,
        account_plan: str = "free",
        email: str | None = None,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            order = self.insert_order_in_transaction(
                connection,
                processing_order_ref,
                cdk_code,
                category,
                session_json,
                account_name=account_name,
                account_plan=account_plan,
                email=email,
                now_ms=now_ms,
            )
            connection.commit()
            return order
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def insert_order_in_transaction(
        self,
        connection: sqlite3.Connection,
        processing_order_ref: str,
        cdk_code: str,
        category: str,
        session_json: str,
        *,
        account_name: str | None = None,
        account_plan: str = "free",
        email: str | None = None,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        """Insert without committing so a CDK owner can share the transaction."""

        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be sqlite3.Connection")
        if not connection.in_transaction:
            raise ValueError("an active outer transaction is required")
        if connection.row_factory is not sqlite3.Row:
            raise ValueError("connection.row_factory must be sqlite3.Row")
        self._validate_schema(connection)
        _validate_order_ref(processing_order_ref)
        normalized_cdk = _normalize_cdk(cdk_code)
        _validate_category(category)
        session_email = _validate_session_json(session_json)
        stored_email = session_email if email is None else _validate_email(email)
        if stored_email != session_email:
            raise InvalidSession(
                "subscription-profile email does not match Session email"
            )
        stored_account_name = (
            _session_account_name(session_json, stored_email)
            if account_name is None
            else _validate_account_name(account_name)
        )
        stored_account_plan = _normalize_account_plan(account_plan)
        if stored_account_plan != "free":
            raise InvalidSession("new processing orders require a canonical Free plan")
        digest = session_json_digest(session_json)
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)

        existing = connection.execute(
            """
            SELECT * FROM processing_orders
            WHERE processing_order_ref = ?
            """,
            (processing_order_ref,),
        ).fetchone()
        if existing is not None:
            if (
                str(existing["cdk_code"]) != normalized_cdk
                or str(existing["category"]) != category
                or str(existing["session_digest"]) != digest
                or str(existing["account_name"]) != stored_account_name
                or str(existing["account_plan"]) != stored_account_plan
                or str(existing["email"]) != stored_email
            ):
                raise ImmutableOrderConflict(
                    "an existing order cannot replace its CDK, category, or Session"
                )
            return _row_to_public_order(existing)

        cdk_owner = connection.execute(
            """
            SELECT processing_order_ref FROM processing_orders
            WHERE cdk_code = ?
            """,
            (normalized_cdk,),
        ).fetchone()
        if cdk_owner is not None:
            raise CdkAlreadyConsumed("CDK is already consumed")

        last_sequence = int(
            connection.execute(
                "SELECT COALESCE((SELECT seq FROM sqlite_sequence "
                "WHERE name = 'processing_orders'), 0)"
            ).fetchone()[0]
        )
        if last_sequence >= _MAX_SQLITE_INTEGER:
            raise SequenceExhausted("dispatch_seq has reached SQLite integer max")
        connection.execute(
            """
            INSERT INTO processing_orders(
                processing_order_ref,
                cdk_code,
                cdk_consumed_at,
                category,
                status,
                session_json,
                session_digest,
                account_name,
                account_plan,
                email,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, 'waiting_resource', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                processing_order_ref,
                normalized_cdk,
                timestamp,
                category,
                session_json,
                digest,
                stored_account_name,
                stored_account_plan,
                stored_email,
                timestamp,
                timestamp,
            ),
        )
        row = self._select_row(connection, processing_order_ref)
        return _row_to_public_order(row)

    def delete_order_in_transaction(
        self,
        connection: sqlite3.Connection,
        processing_order_ref: str,
    ) -> None:
        """Delete one resolved order inside the 01-owned confirmed transaction."""

        if not isinstance(connection, sqlite3.Connection):
            raise TypeError("connection must be sqlite3.Connection")
        if not connection.in_transaction:
            raise ValueError("an active outer transaction is required")
        if connection.row_factory is not sqlite3.Row:
            raise ValueError("connection.row_factory must be sqlite3.Row")
        self._validate_schema(connection)
        _validate_order_ref(processing_order_ref)
        row = self._select_row(connection, processing_order_ref)
        if row is None:
            raise OrderNotFound(processing_order_ref)
        if str(row["status"]) not in _DELETABLE_STATUSES:
            raise InvalidTransition(
                "only manual-review or terminal orders may be physically deleted"
            )

        connection.create_function(_DELETE_AUTH_FUNCTION, 0, lambda: 1)
        try:
            changed = connection.execute(
                "DELETE FROM processing_orders WHERE processing_order_ref = ?",
                (processing_order_ref,),
            ).rowcount
        finally:
            connection.create_function(_DELETE_AUTH_FUNCTION, 0, lambda: 0)
        if changed != 1:
            raise ConcurrentStatusChange(processing_order_ref)

    def get_order(self, processing_order_ref: str) -> ProcessingOrder:
        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            return _row_to_public_order(row)
        finally:
            connection.close()

    def get_customer_order_by_ref(
        self,
        processing_order_ref: str,
    ) -> CustomerOrderByRef:
        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, email, category, created_at, status
                FROM processing_orders
                WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if row is None:
                raise OrderNotFound(processing_order_ref)
            return CustomerOrderByRef(
                processing_order_ref=str(row["processing_order_ref"]),
                email=str(row["email"]),
                category=str(row["category"]),
                created_at=str(row["created_at"]),
                customer_status=_customer_status(str(row["status"])),
            )
        finally:
            connection.close()

    def get_order_session_json(
        self,
        processing_order_ref: str,
    ) -> OrderSessionJson:
        """Return retained Session JSON for one exact admin-selected order only."""

        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, session_json
                FROM processing_orders
                WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if row is None:
                raise OrderNotFound(processing_order_ref)
            if row["session_json"] is None:
                raise InvalidSession("retained Session JSON is unavailable")
            return OrderSessionJson(
                processing_order_ref=str(row["processing_order_ref"]),
                session_json=str(row["session_json"]),
            )
        finally:
            connection.close()

    def customer_session_matches(
        self,
        processing_order_ref: str,
        session_json: str,
    ) -> bool:
        """Compare a customer-supplied Session without exposing the stored value."""

        _validate_order_ref(processing_order_ref)
        supplied_digest = session_json_digest(session_json)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT session_digest
                FROM processing_orders
                WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if row is None:
                raise OrderNotFound(processing_order_ref)
            return hmac.compare_digest(
                str(row["session_digest"]),
                supplied_digest,
            )
        finally:
            connection.close()

    def get_customer_order_for_session(
        self,
        processing_order_ref: str,
        session_json: str,
    ) -> CustomerOrderByRef | None:
        """Return one customer-safe row snapshot after constant-time Session proof."""

        _validate_order_ref(processing_order_ref)
        supplied_digest = session_json_digest(session_json)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, email, category, created_at,
                       status, session_digest
                FROM processing_orders
                WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if row is None:
                raise OrderNotFound(processing_order_ref)
            if not hmac.compare_digest(
                str(row["session_digest"]), supplied_digest
            ):
                return None
            return CustomerOrderByRef(
                processing_order_ref=str(row["processing_order_ref"]),
                email=str(row["email"]),
                category=str(row["category"]),
                created_at=str(row["created_at"]),
                customer_status=_customer_status(str(row["status"])),
            )
        finally:
            connection.close()

    def list_public_queue(self) -> tuple[ProcessingOrder, ...]:
        connection = self._connect()
        try:
            self._validate_schema(connection)
            rows = connection.execute(
                "SELECT * FROM processing_orders ORDER BY dispatch_seq ASC"
            ).fetchall()
            return tuple(_row_to_public_order(row) for row in rows)
        finally:
            connection.close()

    def list_by_category(self, category: str) -> tuple[ProcessingOrder, ...]:
        _validate_category(category)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            rows = connection.execute(
                """
                SELECT * FROM processing_orders
                WHERE category = ?
                ORDER BY dispatch_seq ASC
                """,
                (category,),
            ).fetchall()
            return tuple(_row_to_public_order(row) for row in rows)
        finally:
            connection.close()

    def lookup_customer_by_cdk(self, cdk_code: str) -> CustomerOrder:
        normalized_cdk = _normalize_cdk(cdk_code)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT email, category, status, created_at, updated_at, finished_at
                FROM processing_orders
                WHERE cdk_code = ?
                """,
                (normalized_cdk,),
            ).fetchone()
            if row is None:
                raise OrderNotFound("CDK has no processing order")
            return CustomerOrder(
                email=str(row["email"]),
                category=str(row["category"]),
                status=_customer_status(str(row["status"])),
                created_at=str(row["created_at"]),
                updated_at=str(row["updated_at"]),
                finished_at=(
                    None if row["finished_at"] is None else str(row["finished_at"])
                ),
            )
        finally:
            connection.close()

    def execution_head(self) -> ExecutionHead | None:
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, category, dispatch_seq, status,
                       card_lock_ref
                FROM processing_orders
                WHERE status NOT IN ('succeeded', 'failed')
                ORDER BY dispatch_seq ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            return ExecutionHead(
                processing_order_ref=str(row["processing_order_ref"]),
                category=str(row["category"]),
                dispatch_seq=int(row["dispatch_seq"]),
                status=str(row["status"]),
                card_lock_ref=(
                    None
                    if row["card_lock_ref"] is None
                    else str(row["card_lock_ref"])
                ),
            )
        finally:
            connection.close()

    def mark_ready_to_submit(
        self,
        processing_order_ref: str,
        card_lock_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ExecutionHead:
        _validate_order_ref(processing_order_ref)
        _validate_nonempty(card_lock_ref, "card_lock_ref")
        timestamp = _iso_from_ms(_coerce_now_ms(now_ms))
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            self._assert_execution_head(connection, processing_order_ref)
            status = str(row["status"])
            current_lock = row["card_lock_ref"]
            if current_lock is not None and str(current_lock) != card_lock_ref:
                raise ImmutableOrderConflict("card_lock_ref cannot be replaced")
            if status == "waiting_resource":
                changed = connection.execute(
                    """
                    UPDATE processing_orders
                    SET status = 'ready_to_submit', card_lock_ref = ?, updated_at = ?
                    WHERE processing_order_ref = ? AND status = 'waiting_resource'
                    """,
                    (card_lock_ref, timestamp, processing_order_ref),
                ).rowcount
                if changed != 1:
                    raise ConcurrentStatusChange(processing_order_ref)
            elif status != "ready_to_submit":
                raise InvalidTransition(f"cannot prepare an order in {status}")
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_execution_head(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def begin_submission(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> SubmissionData:
        _validate_order_ref(processing_order_ref)
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            self._assert_execution_head(connection, processing_order_ref)
            if str(row["status"]) != "ready_to_submit":
                raise InvalidTransition("only a ready order can begin provider creation")
            if int(row["create_attempted"]) != 0:
                raise InvalidTransition("provider creation was already attempted")
            if row["card_lock_ref"] is None:
                raise InvalidTransition("ready order has no card lock")
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET status = 'submitting', create_attempted = 1,
                    create_started_at_ms = ?, updated_at = ?
                WHERE processing_order_ref = ?
                  AND status = 'ready_to_submit'
                  AND create_attempted = 0
                """,
                (timestamp_ms, timestamp, processing_order_ref),
            ).rowcount
            if changed != 1:
                raise ConcurrentStatusChange(processing_order_ref)
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return SubmissionData(
                processing_order_ref=processing_order_ref,
                category=str(row["category"]),
                card_lock_ref=str(row["card_lock_ref"]),
                session_json=str(row["session_json"]),
                email=str(row["email"]),
            )
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_submission_manual(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        return self._change_to_manual(
            processing_order_ref,
            expected_status="submitting",
            result_summary="submission_uncertain",
            now_ms=now_ms,
        )

    def mark_ready_manual(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        return self._change_to_manual(
            processing_order_ref,
            expected_status="ready_to_submit",
            result_summary="card_lock_conflict",
            now_ms=now_ms,
        )

    def accept_provider_creation(
        self,
        processing_order_ref: str,
        provider_order_no: str,
        card_key: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        _validate_order_ref(processing_order_ref)
        _validate_nonempty(provider_order_no, "provider_order_no")
        _validate_nonempty(card_key, "card_key")
        if len(card_key) > 128:
            raise ValueError("card_key must be at most 128 characters")
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET status = 'provider_processing',
                    provider_order_no = ?,
                    card_key = ?,
                    card_key_received_at_ms = ?,
                    next_poll_at_ms = ?,
                    poll_deadline_at_ms = ?,
                    updated_at = ?
                WHERE processing_order_ref = ?
                  AND status = 'submitting'
                  AND create_attempted = 1
                """,
                (
                    provider_order_no,
                    card_key,
                    timestamp_ms,
                    timestamp_ms + 3_000,
                    timestamp_ms + 300_000,
                    timestamp,
                    processing_order_ref,
                ),
            ).rowcount
            if changed != 1:
                raise ConcurrentStatusChange(processing_order_ref)
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def polling_data(self) -> PollingData | None:
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT * FROM processing_orders
                WHERE status = 'provider_processing'
                ORDER BY dispatch_seq ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            required = (
                "card_key",
                "card_key_received_at_ms",
                "next_poll_at_ms",
                "poll_deadline_at_ms",
            )
            if any(row[field] is None for field in required):
                raise SchemaError("provider processing row lacks polling identity")
            return PollingData(
                processing_order_ref=str(row["processing_order_ref"]),
                card_key=str(row["card_key"]),
                card_key_received_at_ms=int(row["card_key_received_at_ms"]),
                next_poll_at_ms=int(row["next_poll_at_ms"]),
                poll_deadline_at_ms=int(row["poll_deadline_at_ms"]),
                first_failed_at_ms=(
                    None
                    if row["first_failed_at_ms"] is None
                    else int(row["first_failed_at_ms"])
                ),
                failed_retry_attempt=(
                    None
                    if row["failed_retry_attempt"] is None
                    else int(row["failed_retry_attempt"])
                ),
                provider_retry_attempt=(
                    None
                    if row["provider_retry_attempt"] is None
                    else int(row["provider_retry_attempt"])
                ),
            )
        finally:
            connection.close()

    def record_provider_progress(
        self,
        processing_order_ref: str,
        retry_attempt: int,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        _validate_retry_attempt(retry_attempt)
        return self._record_nonterminal_poll(
            processing_order_ref,
            retry_attempt=retry_attempt,
            clear_failed=True,
            now_ms=now_ms,
        )

    def defer_provider_query(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        return self._record_nonterminal_poll(
            processing_order_ref,
            retry_attempt=None,
            clear_failed=False,
            now_ms=now_ms,
        )

    def record_provider_success(
        self,
        processing_order_ref: str,
        retry_attempt: int,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        _validate_retry_attempt(retry_attempt)
        return self._finish_provider_order(
            processing_order_ref,
            succeeded=True,
            retry_attempt=retry_attempt,
            failure_category=None,
            now_ms=now_ms,
        )

    def record_provider_failed(
        self,
        processing_order_ref: str,
        retry_attempt: int,
        failure_category: str | None,
        *,
        now_ms: int | None = None,
    ) -> tuple[ProcessingOrder, bool]:
        _validate_retry_attempt(retry_attempt)
        normalized_failure = _normalize_failure_category(failure_category)
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            if str(row["status"]) != "provider_processing":
                raise InvalidTransition("provider result arrived for inactive order")
            previous_attempt = row["provider_retry_attempt"]
            if previous_attempt is not None and retry_attempt < int(previous_attempt):
                raise ProviderStateConflict("provider retry attempt moved backwards")
            first_failed = row["first_failed_at_ms"]
            failed_attempt = row["failed_retry_attempt"]
            if (
                first_failed is None
                or failed_attempt is None
                or retry_attempt != int(failed_attempt)
            ):
                next_poll = min(timestamp_ms + 3_000, int(row["poll_deadline_at_ms"]))
                connection.execute(
                    """
                    UPDATE processing_orders
                    SET first_failed_at_ms = ?, failed_retry_attempt = ?,
                        provider_retry_attempt = ?, next_poll_at_ms = ?,
                        updated_at = ?
                    WHERE processing_order_ref = ?
                      AND status = 'provider_processing'
                    """,
                    (
                        timestamp_ms,
                        retry_attempt,
                        retry_attempt,
                        next_poll,
                        timestamp,
                        processing_order_ref,
                    ),
                )
                row = self._select_row(connection, processing_order_ref)
                connection.commit()
                return _row_to_public_order(row), False
            if timestamp_ms < int(first_failed) + 3_000:
                connection.execute(
                    """
                    UPDATE processing_orders
                    SET next_poll_at_ms = ?, updated_at = ?
                    WHERE processing_order_ref = ?
                      AND status = 'provider_processing'
                    """,
                    (int(first_failed) + 3_000, timestamp, processing_order_ref),
                )
                row = self._select_row(connection, processing_order_ref)
                connection.commit()
                return _row_to_public_order(row), False

            self._finish_in_transaction(
                connection,
                processing_order_ref,
                succeeded=False,
                retry_attempt=retry_attempt,
                failure_category=normalized_failure,
                timestamp_ms=timestamp_ms,
                timestamp=timestamp,
            )
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row), True
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def mark_poll_timeout_manual(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        timestamp_ms = _coerce_now_ms(now_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            deadline = row["poll_deadline_at_ms"]
            if deadline is None or timestamp_ms < int(deadline):
                raise InvalidTransition("poll deadline has not elapsed")
        finally:
            connection.close()
        return self._change_to_manual(
            processing_order_ref,
            expected_status="provider_processing",
            result_summary="provider_timeout",
            now_ms=timestamp_ms,
        )

    def mark_provider_processing_manual(
        self,
        processing_order_ref: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        return self._change_to_manual(
            processing_order_ref,
            expected_status="provider_processing",
            result_summary="provider_protocol_error",
            now_ms=now_ms,
        )

    def provider_query_key(self, processing_order_ref: str) -> str:
        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            if row["card_key"] is None:
                raise InvalidTransition("order has no provider query key")
            return str(row["card_key"])
        finally:
            connection.close()

    def resolve_manually(
        self,
        processing_order_ref: str,
        result: str,
        failure_category: str | None = None,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        _validate_order_ref(processing_order_ref)
        if result not in ("succeeded", "failed"):
            raise InvalidStatus("manual result must be succeeded or failed")
        normalized_failure = (
            None
            if result == "succeeded"
            else _normalize_failure_category(failure_category)
        )
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            status = str(row["status"])
            if status == "succeeded":
                if result != "succeeded":
                    raise InvalidTransition("successful result cannot be overwritten")
                connection.commit()
                return _row_to_public_order(row)
            if status not in _MANUALLY_RESOLVABLE_STATUSES:
                raise InvalidTransition(
                    f"cannot manually resolve an order in {status}"
                )
            if status == "failed" and result == "failed":
                connection.commit()
                return _row_to_public_order(row)
            if (
                status == "failed"
                and result == "succeeded"
                and row["card_lock_ref"] is not None
                and int(row["card_outcome_reported"]) == 1
            ):
                raise InvalidTransition(
                    "reported failed card outcome cannot be changed to success"
                )
            report_done = (
                int(row["card_outcome_reported"])
                if status == "failed"
                else (1 if row["card_lock_ref"] is None else 0)
            )
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET status = ?, failure_category = ?, finished_at = ?,
                    next_poll_at_ms = NULL, card_outcome_reported = ?,
                    result_summary = ?, updated_at = ?
                WHERE processing_order_ref = ?
                  AND status IN ('waiting_resource', 'manual_review', 'failed')
                """,
                (
                    result,
                    normalized_failure,
                    timestamp,
                    report_done,
                    (
                        "manual_success"
                        if result == "succeeded"
                        else f"manual_failed:{normalized_failure}"
                    ),
                    timestamp,
                    processing_order_ref,
                ),
            ).rowcount
            if changed != 1:
                raise ConcurrentStatusChange(processing_order_ref)
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def next_card_outcome(self) -> CardOutcome | None:
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, card_lock_ref, status, failure_category
                FROM processing_orders
                WHERE status IN ('succeeded', 'failed')
                  AND card_outcome_reported = 0
                  AND card_lock_ref IS NOT NULL
                ORDER BY dispatch_seq ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                return None
            return CardOutcome(
                processing_order_ref=str(row["processing_order_ref"]),
                card_lock_ref=str(row["card_lock_ref"]),
                succeeded=str(row["status"]) == "succeeded",
                failure_category=(
                    None
                    if row["failure_category"] is None
                    else str(row["failure_category"])
                ),
            )
        finally:
            connection.close()

    def card_outcome_for(
        self, processing_order_ref: str
    ) -> CardOutcome | None:
        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            row = connection.execute(
                """
                SELECT processing_order_ref, card_lock_ref, status, failure_category
                FROM processing_orders
                WHERE processing_order_ref = ?
                  AND status IN ('succeeded', 'failed')
                  AND card_outcome_reported = 0
                  AND card_lock_ref IS NOT NULL
                """,
                (processing_order_ref,),
            ).fetchone()
            if row is None:
                return None
            return CardOutcome(
                processing_order_ref=str(row["processing_order_ref"]),
                card_lock_ref=str(row["card_lock_ref"]),
                succeeded=str(row["status"]) == "succeeded",
                failure_category=(
                    None
                    if row["failure_category"] is None
                    else str(row["failure_category"])
                ),
            )
        finally:
            connection.close()

    def mark_card_outcome_reported(self, processing_order_ref: str) -> None:
        _validate_order_ref(processing_order_ref)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET card_outcome_reported = 1
                WHERE processing_order_ref = ?
                  AND status IN ('succeeded', 'failed')
                  AND card_outcome_reported = 0
                """,
                (processing_order_ref,),
            ).rowcount
            if changed not in (0, 1):
                raise ConcurrentStatusChange(processing_order_ref)
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _record_nonterminal_poll(
        self,
        processing_order_ref: str,
        *,
        retry_attempt: int | None,
        clear_failed: bool,
        now_ms: int | None,
    ) -> ProcessingOrder:
        _validate_order_ref(processing_order_ref)
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            row = self._select_row(connection, processing_order_ref)
            if row is None:
                raise OrderNotFound(processing_order_ref)
            if str(row["status"]) != "provider_processing":
                raise InvalidTransition("provider query arrived for inactive order")
            previous_attempt = row["provider_retry_attempt"]
            if (
                retry_attempt is not None
                and previous_attempt is not None
                and retry_attempt < int(previous_attempt)
            ):
                raise ProviderStateConflict("provider retry attempt moved backwards")
            next_poll = _next_poll_at(
                int(row["card_key_received_at_ms"]),
                int(row["poll_deadline_at_ms"]),
                timestamp_ms,
            )
            connection.execute(
                """
                UPDATE processing_orders
                SET provider_retry_attempt = COALESCE(?, provider_retry_attempt),
                    first_failed_at_ms = CASE WHEN ? THEN NULL ELSE first_failed_at_ms END,
                    failed_retry_attempt = CASE WHEN ? THEN NULL ELSE failed_retry_attempt END,
                    next_poll_at_ms = ?, updated_at = ?
                WHERE processing_order_ref = ?
                  AND status = 'provider_processing'
                """,
                (
                    retry_attempt,
                    int(clear_failed),
                    int(clear_failed),
                    next_poll,
                    timestamp,
                    processing_order_ref,
                ),
            )
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _finish_provider_order(
        self,
        processing_order_ref: str,
        *,
        succeeded: bool,
        retry_attempt: int,
        failure_category: str | None,
        now_ms: int | None,
    ) -> ProcessingOrder:
        timestamp_ms = _coerce_now_ms(now_ms)
        timestamp = _iso_from_ms(timestamp_ms)
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            self._finish_in_transaction(
                connection,
                processing_order_ref,
                succeeded=succeeded,
                retry_attempt=retry_attempt,
                failure_category=failure_category,
                timestamp_ms=timestamp_ms,
                timestamp=timestamp,
            )
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _finish_in_transaction(
        self,
        connection: sqlite3.Connection,
        processing_order_ref: str,
        *,
        succeeded: bool,
        retry_attempt: int,
        failure_category: str | None,
        timestamp_ms: int,
        timestamp: str,
    ) -> None:
        row = self._select_row(connection, processing_order_ref)
        if row is None:
            raise OrderNotFound(processing_order_ref)
        if str(row["status"]) != "provider_processing":
            raise InvalidTransition("provider result arrived for inactive order")
        previous_attempt = row["provider_retry_attempt"]
        if previous_attempt is not None and retry_attempt < int(previous_attempt):
            raise ProviderStateConflict("provider retry attempt moved backwards")
        report_done = 1 if row["card_lock_ref"] is None else 0
        target = "succeeded" if succeeded else "failed"
        changed = connection.execute(
            """
            UPDATE processing_orders
            SET status = ?, provider_retry_attempt = ?, failure_category = ?,
                next_poll_at_ms = NULL, finished_at = ?,
                card_outcome_reported = ?,
                result_summary = ?, updated_at = ?
            WHERE processing_order_ref = ?
              AND status = 'provider_processing'
            """,
            (
                target,
                retry_attempt,
                failure_category,
                timestamp,
                report_done,
                (
                    "provider_success"
                    if succeeded
                    else f"provider_failed:{failure_category or 'unknown'}"
                ),
                timestamp,
                processing_order_ref,
            ),
        ).rowcount
        if changed != 1:
            raise ConcurrentStatusChange(processing_order_ref)

    def _change_to_manual(
        self,
        processing_order_ref: str,
        *,
        expected_status: str,
        result_summary: str,
        now_ms: int | None,
    ) -> ProcessingOrder:
        _validate_order_ref(processing_order_ref)
        _validate_nonempty(result_summary, "result_summary")
        timestamp = _iso_from_ms(_coerce_now_ms(now_ms))
        connection = self._connect()
        try:
            self._validate_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """
                UPDATE processing_orders
                SET status = 'manual_review', next_poll_at_ms = NULL,
                    result_summary = ?, updated_at = ?
                WHERE processing_order_ref = ? AND status = ?
                """,
                (
                    result_summary,
                    timestamp,
                    processing_order_ref,
                    expected_status,
                ),
            ).rowcount
            if changed != 1:
                row = self._select_row(connection, processing_order_ref)
                if row is None:
                    raise OrderNotFound(processing_order_ref)
                if str(row["status"]) != "manual_review":
                    raise ConcurrentStatusChange(processing_order_ref)
            row = self._select_row(connection, processing_order_ref)
            connection.commit()
            return _row_to_public_order(row)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(self.database_path),
            timeout=30.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.create_function(_DELETE_AUTH_FUNCTION, 0, lambda: 0)
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @staticmethod
    def _select_row(
        connection: sqlite3.Connection, processing_order_ref: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM processing_orders WHERE processing_order_ref = ?",
            (processing_order_ref,),
        ).fetchone()

    @staticmethod
    def _assert_execution_head(
        connection: sqlite3.Connection,
        processing_order_ref: str,
    ) -> None:
        head = connection.execute(
            """
            SELECT processing_order_ref
            FROM processing_orders
            WHERE status NOT IN ('succeeded', 'failed')
            ORDER BY dispatch_seq ASC
            LIMIT 1
            """
        ).fetchone()
        if head is None or str(head["processing_order_ref"]) != processing_order_ref:
            raise InvalidTransition(
                "only the earliest nonterminal order may advance"
            )

    @staticmethod
    def _user_tables(connection: sqlite3.Connection) -> set[str]:
        return {
            str(row[0])
            for row in connection.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall()
        }

    @staticmethod
    def _assert_owned_object_names(connection: sqlite3.Connection) -> None:
        owned_names = _EXPECTED_INDEXES | _EXPECTED_TRIGGERS
        placeholders = ", ".join("?" for _ in owned_names)
        collisions = connection.execute(
            "SELECT name, tbl_name FROM sqlite_master "
            "WHERE type IN ('index', 'trigger') "
            f"AND name IN ({placeholders}) AND tbl_name <> 'processing_orders'",
            tuple(sorted(owned_names)),
        ).fetchall()
        if collisions:
            raise SchemaError("a 03 schema object name is owned by another table")

    @classmethod
    def _upgrade_legacy_session_schema(
        cls,
        connection: sqlite3.Connection,
        migration_script: str,
    ) -> None:
        """Atomically rebuild only the approved legacy Session-clear schema."""

        if not isinstance(connection, sqlite3.Connection) or not connection.in_transaction:
            raise SchemaError("an active migration transaction is required")
        statements = tuple(_sql_statements(migration_script))
        if not statements:
            raise SchemaError("migration does not create processing_orders")
        legacy_table = "_03_processing_orders_session_clear_legacy"
        if legacy_table in cls._user_tables(connection):
            raise SchemaError("legacy migration scratch table already exists")
        before_count = int(
            connection.execute("SELECT COUNT(*) FROM processing_orders").fetchone()[0]
        )
        for name in sorted(_EXPECTED_TRIGGERS):
            connection.execute(f'DROP TRIGGER "{name}"')
        for name in sorted(_EXPECTED_INDEXES):
            connection.execute(f'DROP INDEX "{name}"')
        connection.execute(
            f'ALTER TABLE processing_orders RENAME TO "{legacy_table}"'
        )
        connection.execute(statements[0])
        columns = ", ".join(f'"{name}"' for name in _EXPECTED_COLUMNS)
        connection.execute(
            f'INSERT INTO processing_orders ({columns}) '
            f'SELECT {columns} FROM "{legacy_table}"'
        )
        after_count = int(
            connection.execute("SELECT COUNT(*) FROM processing_orders").fetchone()[0]
        )
        if after_count != before_count:
            raise SchemaError("legacy Session migration did not preserve every order")
        connection.execute(f'DROP TABLE "{legacy_table}"')
        for statement in statements[1:]:
            connection.execute(statement)

    @classmethod
    def _upgrade_previous_manual_resolution_schema(
        cls,
        connection: sqlite3.Connection,
        previous_script: str,
        target_script: str,
    ) -> None:
        """Replace only the exactly frozen status-transition trigger from 002."""

        previous_statements = tuple(_sql_statements(previous_script))
        target_statements = tuple(_sql_statements(target_script))
        _, previous_triggers = _expected_schema_object_sql(previous_statements)
        _, target_triggers = _expected_schema_object_sql(target_statements)
        trigger_name = "trg_minimal_processing_orders_status_transition"
        if (
            set(previous_triggers) != _EXPECTED_TRIGGERS
            or set(target_triggers) != _EXPECTED_TRIGGERS
            or previous_triggers[trigger_name] == target_triggers[trigger_name]
        ):
            raise SchemaError("manual-resolution migration definitions are invalid")
        changed_names = {
            name
            for name in _EXPECTED_TRIGGERS
            if previous_triggers[name] != target_triggers[name]
        }
        if changed_names != {trigger_name}:
            raise SchemaError("manual-resolution migration changes an unexpected trigger")
        actual = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=? "
            "AND tbl_name='processing_orders'",
            (trigger_name,),
        ).fetchone()
        if actual is None or _normalize_sql(str(actual["sql"])) != previous_triggers[
            trigger_name
        ]:
            raise SchemaError("previous status-transition trigger is incompatible")
        connection.execute(f'DROP TRIGGER "{trigger_name}"')
        target_statement = next(
            statement
            for statement in target_statements
            if _normalize_sql(statement).startswith(f"create trigger {trigger_name} ")
        )
        connection.execute(target_statement)

    @classmethod
    def _validate_columns(cls, connection: sqlite3.Connection) -> None:
        columns = tuple(
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(processing_orders)"
            ).fetchall()
        )
        if columns != _EXPECTED_COLUMNS:
            raise SchemaError(
                "processing_orders must contain exactly the direct-order columns"
            )

    def _validate_schema(
        self,
        connection: sqlite3.Connection,
        migration_script: str | None = None,
    ) -> None:
        tables = self._user_tables(connection)
        if "processing_orders" not in tables:
            raise SchemaError("processing_orders is required")
        if tables - _ALLOWED_BUSINESS_TABLES:
            raise SchemaError("order database contains an unknown business table")
        self._validate_columns(connection)
        table_row = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'processing_orders'
            """
        ).fetchone()
        normalized_sql = _normalize_processing_orders_table_sql(
            str(table_row[0])
        )
        if migration_script is None:
            try:
                migration_script = self.migration_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise SchemaError("processing_orders migration is unavailable") from exc
        statements = tuple(_sql_statements(migration_script))
        if not statements:
            raise SchemaError("migration does not create processing_orders")
        if normalized_sql != _normalize_processing_orders_table_sql(statements[0]):
            raise SchemaError("processing_orders table definition is incompatible")
        expected_index_sql, expected_trigger_sql = _expected_schema_object_sql(
            statements
        )
        if set(expected_index_sql) != _EXPECTED_INDEXES:
            raise SchemaError("migration index definitions are incompatible")
        if set(expected_trigger_sql) != _EXPECTED_TRIGGERS:
            raise SchemaError("migration trigger definitions are incompatible")
        required_fragments = (
            "category in ('plus', 'pro_5x', 'pro_20x')",
            "'waiting_resource'",
            "'ready_to_submit'",
            "'submitting'",
            "'provider_processing'",
            "'manual_review'",
            "'succeeded'",
            "'failed'",
            "'card', 'session', 'provider', 'unknown'",
            "failed_retry_attempt between 1 and 3",
            "provider_retry_attempt between 1 and 3",
            "session_digest text not null",
            "account_name text not null",
            "account_plan text not null",
            "'manual_review', 'succeeded', 'failed'",
            "dispatch_seq integer primary key autoincrement",
            "processing_order_ref text not null collate binary unique",
        )
        if any(fragment not in normalized_sql for fragment in required_fragments):
            raise SchemaError("processing_orders constraints are incomplete")

        index_rows = connection.execute(
            "PRAGMA index_list(processing_orders)"
        ).fetchall()
        named_indexes = {
            str(row["name"])
            for row in index_rows
            if not str(row["name"]).startswith("sqlite_autoindex_")
        }
        if named_indexes != _EXPECTED_INDEXES:
            raise SchemaError("processing_orders indexes are incompatible")
        actual_index_sql = {
            str(row["name"]): _normalize_sql(str(row["sql"]))
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = 'processing_orders' "
                "AND sql IS NOT NULL"
            ).fetchall()
        }
        if actual_index_sql != expected_index_sql:
            raise SchemaError("processing_orders index definitions are incompatible")
        inline_unique_columns = []
        for row in index_rows:
            index_name = str(row["name"])
            if not index_name.startswith("sqlite_autoindex_"):
                continue
            if int(row["unique"]) != 1:
                raise SchemaError("processing_orders inline index is incompatible")
            columns = tuple(
                str(index_row["name"])
                for index_row in connection.execute(
                    f"PRAGMA index_info('{index_name}')"
                ).fetchall()
                if index_row["name"] is not None
            )
            inline_unique_columns.append(columns)
        if sorted(inline_unique_columns) != sorted(
            (("processing_order_ref",), ("cdk_code",), ("card_key",))
        ):
            raise SchemaError(
                "order reference, cdk_code, and card_key uniqueness is incompatible"
            )
        dispatch_info = connection.execute(
            "PRAGMA table_info(processing_orders)"
        ).fetchall()[_EXPECTED_COLUMNS.index("dispatch_seq")]
        if int(dispatch_info["pk"]) != 1 or str(dispatch_info["type"]).upper() != "INTEGER":
            raise SchemaError("dispatch_seq must be the AUTOINCREMENT row identity")
        sequence_state = connection.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM sqlite_sequence "
            " WHERE name = 'processing_orders') AS sequence_count, "
            "(SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence "
            " WHERE name = 'processing_orders') AS sequence_value, "
            "COALESCE(MAX(dispatch_seq), 0) AS maximum_dispatch "
            "FROM processing_orders"
        ).fetchone()
        sequence_count = int(sequence_state["sequence_count"])
        if sequence_count > 1:
            raise SchemaError("processing_orders sequence metadata is ambiguous")
        if sequence_count == 0 and int(sequence_state["maximum_dispatch"]) > 0:
            raise SchemaError("processing_orders sequence metadata is missing")
        if sequence_count == 1:
            try:
                sequence_value = int(sequence_state["sequence_value"])
                maximum_dispatch = int(sequence_state["maximum_dispatch"])
            except (TypeError, ValueError, OverflowError):
                raise SchemaError("processing_orders sequence is invalid") from None
            if (
                sequence_value < maximum_dispatch
                or sequence_value < 0
                or sequence_value > _MAX_SQLITE_INTEGER
            ):
                raise SchemaError("processing_orders sequence is invalid")

        triggers = {
            str(row[0])
            for row in connection.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'trigger' AND tbl_name = 'processing_orders'
                """
            ).fetchall()
        }
        if triggers != _EXPECTED_TRIGGERS:
            raise SchemaError("processing_orders triggers are incompatible")
        actual_trigger_sql = {
            str(row["name"]): _normalize_sql(str(row["sql"]))
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'processing_orders'"
            ).fetchall()
        }
        if actual_trigger_sql != expected_trigger_sql:
            raise SchemaError("processing_orders trigger definitions are incompatible")


def _sql_statements(script: str) -> Iterator[str]:
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                yield statement
            buffer = ""
    if buffer.strip():
        raise SchemaError("migration contains an incomplete SQL statement")


def _normalize_processing_orders_table_sql(sql: str) -> str:
    normalized = _normalize_sql(sql)
    prefixes = (
        "create table if not exists processing_orders",
        'create table if not exists "processing_orders"',
        "create table processing_orders",
        'create table "processing_orders"',
    )
    for prefix in prefixes:
        if normalized.startswith(prefix):
            return "create table processing_orders" + normalized[len(prefix) :]
    raise SchemaError("migration must define processing_orders")


def _normalize_sql(sql: str) -> str:
    source = sql.strip()
    if source.endswith(";"):
        source = source[:-1].rstrip()
    normalized_parts: list[str] = []
    pending_space = False
    in_literal = False
    index = 0
    while index < len(source):
        character = source[index]
        if in_literal:
            normalized_parts.append(character)
            if character == "'":
                if index + 1 < len(source) and source[index + 1] == "'":
                    normalized_parts.append("'")
                    index += 1
                else:
                    in_literal = False
            index += 1
            continue
        if character == "'":
            if pending_space and normalized_parts:
                normalized_parts.append(" ")
            pending_space = False
            normalized_parts.append(character)
            in_literal = True
        elif character.isspace():
            pending_space = True
        else:
            if pending_space and normalized_parts:
                normalized_parts.append(" ")
            pending_space = False
            normalized_parts.append(character.lower())
        index += 1
    if in_literal:
        raise SchemaError("processing_orders definition has an unterminated literal")
    return "".join(normalized_parts)


def _expected_schema_object_sql(
    statements: tuple[str, ...],
) -> tuple[dict[str, str], dict[str, str]]:
    indexes: dict[str, str] = {}
    triggers: dict[str, str] = {}
    for statement in statements[1:]:
        normalized = _normalize_sql(statement)
        tokens = normalized.split()
        if tokens[:3] == ["create", "unique", "index"] and len(tokens) >= 4:
            name = tokens[3]
            if name in indexes:
                raise SchemaError("migration repeats an index definition")
            indexes[name] = normalized
        elif tokens[:2] == ["create", "index"] and len(tokens) >= 3:
            name = tokens[2]
            if name in indexes:
                raise SchemaError("migration repeats an index definition")
            indexes[name] = normalized
        elif tokens[:2] == ["create", "trigger"] and len(tokens) >= 3:
            name = tokens[2]
            if name in triggers:
                raise SchemaError("migration repeats a trigger definition")
            triggers[name] = normalized
    return indexes, triggers


def _validate_order_ref(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidOrderReference(
            "processing_order_ref must be a non-empty trimmed string"
        )


def _normalize_cdk(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidCdk("CDK must be a string")
    normalized = value.strip()
    if not normalized:
        raise InvalidCdk("CDK must not be empty")
    return normalized


def _validate_category(value: str) -> None:
    if not isinstance(value, str) or value not in _CATEGORY_SET:
        raise InvalidCategory(f"category must be one of {CATEGORIES}")


def _validate_session_json(raw_json: str) -> str:
    if not isinstance(raw_json, str) or not raw_json:
        raise InvalidSession("Session JSON must be a non-empty string")
    try:
        session = json.loads(raw_json)
    except (TypeError, ValueError):
        raise InvalidSession("Session JSON is invalid") from None
    if not isinstance(session, dict):
        raise InvalidSession("Session JSON must contain an object")
    user = session.get("user")
    account = session.get("account")
    access_token = session.get("accessToken")
    if not isinstance(user, dict):
        raise InvalidSession("Session user is required")
    email = _validate_email(user.get("email"))
    if not isinstance(account, dict):
        raise InvalidSession("Session account is required")
    account_id = account.get("id")
    if (
        not isinstance(account_id, str)
        or not account_id
        or account_id != account_id.strip()
    ):
        raise InvalidSession("Session account.id must be a non-empty string")
    if not isinstance(access_token, str) or not access_token:
        raise InvalidSession("Session accessToken is required")
    if "sessionToken" in session and not isinstance(session["sessionToken"], str):
        raise InvalidSession("Session sessionToken must be a string when supplied")
    return email


def session_json_digest(raw_json: str) -> str:
    if not isinstance(raw_json, str) or not raw_json:
        raise InvalidSession("Session JSON must be a non-empty string")
    return hashlib.sha256(raw_json.encode("utf-8")).hexdigest()


def _validate_email(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidSession("Session email must be a non-empty trimmed string")
    return value


def _validate_account_name(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidSession("account_name must be a non-empty trimmed string")
    return value


def _normalize_account_plan(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidSession("account_plan must be a non-empty string")
    return value.strip().casefold()


def _session_account_name(raw_json: str, email: str) -> str:
    try:
        session = json.loads(raw_json)
    except (TypeError, ValueError):
        return email
    if isinstance(session, dict):
        user = session.get("user")
        if isinstance(user, dict):
            for field_name in ("name", "account_name", "username"):
                candidate = user.get(field_name)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
    return email


def _validate_nonempty(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")


def _validate_retry_attempt(value: int) -> None:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 1 <= value <= 3
    ):
        raise ValueError("retry_attempt must be an integer from 1 to 3")


def _normalize_failure_category(value: str | None) -> str:
    if value is None:
        return "unknown"
    if not isinstance(value, str) or value not in _FAILURE_CATEGORY_SET:
        return "unknown"
    return value


def _coerce_now_ms(value: int | None) -> int:
    if value is None:
        return time.time_ns() // 1_000_000
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("now_ms must be a non-negative integer")
    return value


def _iso_from_ms(value: int) -> str:
    return (
        datetime.fromtimestamp(value / 1_000, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _next_poll_at(start_ms: int, deadline_ms: int, now_ms: int) -> int:
    delay = 3_000 if now_ms - start_ms < 30_000 else 10_000
    return min(now_ms + delay, deadline_ms)


def _customer_status(status: str) -> str:
    if status == "succeeded":
        return "success"
    if status == "failed":
        return "failed"
    if status == "manual_review":
        return "manual_review"
    return "processing"


def _row_to_public_order(row: sqlite3.Row) -> ProcessingOrder:
    return ProcessingOrder(
        processing_order_ref=str(row["processing_order_ref"]),
        category=str(row["category"]),
        dispatch_seq=int(row["dispatch_seq"]),
        status=str(row["status"]),
        failure_category=(
            None
            if row["failure_category"] is None
            else str(row["failure_category"])
        ),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        finished_at=(
            None if row["finished_at"] is None else str(row["finished_at"])
        ),
    )


def _row_to_execution_head(row: sqlite3.Row) -> ExecutionHead:
    return ExecutionHead(
        processing_order_ref=str(row["processing_order_ref"]),
        category=str(row["category"]),
        dispatch_seq=int(row["dispatch_seq"]),
        status=str(row["status"]),
        card_lock_ref=(
            None if row["card_lock_ref"] is None else str(row["card_lock_ref"])
        ),
    )


__all__ = [
    "CATEGORIES",
    "FAILURE_CATEGORIES",
    "STATUSES",
    "CardOutcome",
    "CdkAlreadyConsumed",
    "ConcurrentStatusChange",
    "CustomerOrder",
    "CustomerOrderByRef",
    "ExecutionHead",
    "ImmutableOrderConflict",
    "InvalidCategory",
    "InvalidCdk",
    "InvalidOrderReference",
    "InvalidSession",
    "InvalidStatus",
    "InvalidTransition",
    "MinimalOrderQueue",
    "MinimalOrderQueueError",
    "OrderNotFound",
    "OrderSessionJson",
    "PollingData",
    "ProcessingOrder",
    "ProviderStateConflict",
    "SchemaError",
    "SequenceExhausted",
    "SubmissionData",
    "session_json_digest",
]
