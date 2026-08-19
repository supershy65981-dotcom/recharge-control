"""Isolated SQLite domain model for classified card-resource pools.

This module only manages opaque card resource references and order-resource
metadata.  It contains no payment, browser, YIKA, credential, or WeCom network
code.  Balances are integers in the caller-defined minor currency unit.
"""

from __future__ import annotations

import json
import hashlib
import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional, Protocol, Union


ALL_POOLS = ("public", "plus", "pro_5x", "pro_20x")
CATEGORY_POOLS = ("plus", "pro_5x", "pro_20x")
BALANCE_STATUSES = ("ok", "missing", "error")
OUTCOMES = ("success", "failure")

EVENT_CATEGORY_NO_ELIGIBLE_CARD = "category_no_eligible_card"
EVENT_CARD_LIMIT_REACHED = "card_limit_reached"
EVENT_CARD_BALANCE_ANOMALY = "card_balance_anomaly"
EVENT_CATEGORY_RESOURCE_RECOVERED = "category_resource_recovered"

DECISION_RESERVED = "RESERVED"
DECISION_WAITING_RESOURCE = "WAITING_RESOURCE"

REASON_NO_ELIGIBLE_RESOURCE = "NO_ELIGIBLE_RESOURCE"
REASON_MANUAL_REQUEUE = "MANUAL_REQUEUE"
ERROR_INVALID_REQUEST = "INVALID_REQUEST"
ERROR_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
ERROR_RESERVATION_MISMATCH = "RESERVATION_MISMATCH"
ERROR_INVALID_RESERVATION_STATE = "INVALID_RESERVATION_STATE"
ERROR_REQUEST_SUPERSEDED = "REQUEST_SUPERSEDED"
ERROR_REQUEST_RETIRED = "REQUEST_RETIRED"
ERROR_DOMAIN_ERROR = "DOMAIN_ERROR"

_WAITING_DECISION_REASONS = frozenset(
    {
        REASON_NO_ELIGIBLE_RESOURCE,
        ERROR_REQUEST_SUPERSEDED,
        ERROR_REQUEST_RETIRED,
    }
)

_RESOURCE_REQUEST_WIRE_KEYS = frozenset(
    {"processing_order_ref", "category", "dispatch_seq", "request_id"}
)
_RELEASE_REQUEST_WIRE_KEYS = _RESOURCE_REQUEST_WIRE_KEYS | {"reservation_ref"}
_RETIRE_REQUEST_WIRE_KEYS = _RESOURCE_REQUEST_WIRE_KEYS | {"reason_code"}


class CardPoolError(Exception):
    """Base exception for domain-level failures."""


class ValidationError(CardPoolError):
    """Input does not satisfy the domain contract."""


class NotFoundError(CardPoolError):
    """Requested domain object does not exist."""


class ConflictError(CardPoolError):
    """Input conflicts with an existing idempotency or state record."""


class InvalidTransitionError(CardPoolError):
    """Requested state transition is not currently allowed."""


class NoEligibleCardError(CardPoolError):
    """A classified pool currently contains no selectable card."""

    def __init__(self, category: str) -> None:
        super().__init__(f"no eligible card for category: {category}")
        self.category = category


class ResourceContractError(Exception):
    """Stable 03/04 boundary error without leaking domain internals."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class ResourceRequest:
    """The complete and intentionally narrow input contract owned by 03."""

    processing_order_ref: str
    category: str
    dispatch_seq: int
    request_id: str

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> "ResourceRequest":
        """Parse the authoritative four-key JSON request schema."""

        if not isinstance(payload, Mapping):
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        try:
            if set(payload.keys()) != _RESOURCE_REQUEST_WIRE_KEYS:
                raise ResourceContractError(ERROR_INVALID_REQUEST)
            processing_order_ref = payload["processing_order_ref"]
            category = payload["category"]
            dispatch_seq = payload["dispatch_seq"]
            request_id = payload["request_id"]
        except ResourceContractError:
            raise
        except Exception as exc:
            raise ResourceContractError(ERROR_INVALID_REQUEST) from exc

        if (
            type(processing_order_ref) is not str
            or not processing_order_ref.strip()
            or type(category) is not str
            or category not in CATEGORY_POOLS
            or type(dispatch_seq) is not int
            or dispatch_seq < 0
            or type(request_id) is not str
            or not request_id.strip()
        ):
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        return cls(
            processing_order_ref=processing_order_ref,
            category=category,
            dispatch_seq=dispatch_seq,
            request_id=request_id,
        )


@dataclass(frozen=True, slots=True)
class ReservationDecision:
    """Reservation response containing public opaque references only."""

    status: str
    reservation_ref: Optional[str]
    resource_ref: Optional[str]
    reason_code: Optional[str]

    def __post_init__(self) -> None:
        if self.status == DECISION_RESERVED:
            valid = (
                type(self.reservation_ref) is str
                and bool(self.reservation_ref.strip())
                and type(self.resource_ref) is str
                and bool(self.resource_ref.strip())
                and self.reason_code is None
            )
        elif self.status == DECISION_WAITING_RESOURCE:
            valid = (
                self.reservation_ref is None
                and self.resource_ref is None
                and self.reason_code in _WAITING_DECISION_REASONS
            )
        else:
            valid = False
        if not valid:
            raise ValueError("invalid ReservationDecision state")

    def to_payload(self) -> dict[str, Optional[str]]:
        """Return the authoritative four-key JSON-compatible response."""

        return {
            "status": self.status,
            "reservation_ref": self.reservation_ref,
            "resource_ref": self.resource_ref,
            "reason_code": self.reason_code,
        }

@dataclass(frozen=True)
class Card:
    id: int
    resource_ref: str
    pool_name: str
    operational_state: str
    occupied: bool
    balance_minor: Optional[int]
    balance_status: str
    balance_checked_at: Optional[str]
    use_count: int
    success_count: int
    failure_count: int
    max_use: int
    max_success: int
    failure_limit: int
    limit_paused: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Reservation:
    id: int
    request_id: str
    processing_order_ref: str
    category: str
    dispatch_seq: int
    card_id: int
    status: str
    reserved_at: str
    pending_result_at: Optional[str]
    released_at: Optional[str]
    completed_at: Optional[str]
    idempotent_replay: bool = False


@dataclass(frozen=True)
class ResultRecord:
    reservation_id: int
    card_id: int
    outcome: str
    use_count: int
    success_count: int
    failure_count: int
    limit_paused: bool
    recorded_at: str
    idempotent_replay: bool = False


@dataclass(frozen=True)
class PoolMove:
    id: int
    card_id: int
    from_pool: str
    to_pool: str
    actor: str
    reason: str
    moved_at: str


@dataclass(frozen=True)
class DomainEvent:
    id: int
    event_type: str
    dedup_token: str
    incident_id: int
    category: Optional[str]
    card_id: Optional[int]
    payload: Mapping[str, object]
    notification_state: str
    created_at: str
    delivered_at: Optional[str]


class NotificationAdapter(Protocol):
    """Side-effect boundary; this isolated module ships no live adapter."""

    def deliver(self, event: DomainEvent) -> str:
        """Return ``disabled`` or ``mocked`` after handling an event."""


class DisabledNotificationAdapter:
    """Default adapter.  It records suppression and performs no I/O."""

    def deliver(self, event: DomainEvent) -> str:
        del event
        return "disabled"


class MockNotificationAdapter:
    """In-memory test adapter.  It never performs network I/O."""

    def __init__(self) -> None:
        self.events: list[DomainEvent] = []

    def deliver(self, event: DomainEvent) -> str:
        self.events.append(event)
        return "mocked"


DatabasePath = Union[str, Path]
Clock = Callable[[], Union[datetime, str]]


class CardPoolDomain:
    """Transactional domain service backed by one SQLite connection."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        notification_adapter: Optional[NotificationAdapter] = None,
        clock: Optional[Clock] = None,
        owns_connection: bool = False,
    ) -> None:
        if connection.in_transaction:
            raise ValidationError("connection must not have an active transaction")
        connection.isolation_level = None
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        self._connection = connection
        self._unusable_reason: Optional[str] = None
        self.notification_adapter = notification_adapter or DisabledNotificationAdapter()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._owns_connection = owns_connection

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the connection unless a failed rollback poisoned this domain."""

        if self._unusable_reason is not None:
            raise CardPoolError(
                f"database domain is unusable: {self._unusable_reason}"
            )
        return self._connection

    @classmethod
    def open(
        cls,
        database: DatabasePath,
        *,
        initialize: bool = True,
        notification_adapter: Optional[NotificationAdapter] = None,
        clock: Optional[Clock] = None,
    ) -> "CardPoolDomain":
        connection = sqlite3.connect(
            str(database),
            timeout=5.0,
            isolation_level=None,
        )
        domain = cls(
            connection,
            notification_adapter=notification_adapter,
            clock=clock,
            owns_connection=True,
        )
        if initialize:
            try:
                domain.apply_migrations()
            except BaseException:
                domain.close()
                raise
        return domain

    def __enter__(self) -> "CardPoolDomain":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_connection:
            self._connection.close()
            self._owns_connection = False

    def apply_migrations(self) -> None:
        migrations = self._discover_migrations()
        while True:
            with self._transaction():
                self.connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TEXT NOT NULL,
                        checksum TEXT
                    )
                    """
                )
                columns = {
                    row["name"]
                    for row in self.connection.execute(
                        "PRAGMA table_info(schema_migrations)"
                    ).fetchall()
                }
                if "checksum" not in columns:
                    self.connection.execute(
                        "ALTER TABLE schema_migrations ADD COLUMN checksum TEXT"
                    )

                # Re-read under BEGIN IMMEDIATE on every iteration.  Another
                # initializer may have committed the next migration while this
                # connection was waiting for the write lock.
                applied = self.connection.execute(
                    "SELECT version, checksum FROM schema_migrations ORDER BY rowid"
                ).fetchall()
                expected_prefix = [item[0] for item in migrations[: len(applied)]]
                applied_versions = [str(row["version"]) for row in applied]
                if applied_versions != expected_prefix:
                    raise CardPoolError(
                        "applied migrations are unknown, duplicated, or out of order"
                    )

                for row, (version, _path, _sql, checksum) in zip(
                    applied, migrations
                ):
                    recorded = row["checksum"]
                    if recorded is not None and recorded != checksum:
                        raise CardPoolError(
                            f"migration checksum mismatch: {version}"
                        )
                    if recorded is None:
                        self.connection.execute(
                            """
                            UPDATE schema_migrations SET checksum = ?
                            WHERE version = ? AND checksum IS NULL
                            """,
                            (checksum, version),
                        )

                if len(applied) == len(migrations):
                    break

                version, path, sql, checksum = migrations[len(applied)]
                statements = self._migration_statements(path, sql)
                for statement in statements:
                    self.connection.execute(statement)
                self.connection.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at, checksum)
                    VALUES (?, ?, ?)
                    """,
                    (version, self._now(), checksum),
                )

        violations = self.connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise CardPoolError("migration validation failed: foreign key violation")
        integrity = self.connection.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise CardPoolError("migration validation failed: integrity check")

    initialize_schema = apply_migrations

    @staticmethod
    def _discover_migrations() -> list[tuple[str, Path, str, str]]:
        directory = Path(__file__).with_name("migrations")
        paths = sorted(directory.glob("*.sql"))
        if not paths:
            raise CardPoolError("no migration scripts found")
        discovered: list[tuple[str, Path, str, str]] = []
        for expected_number, path in enumerate(paths, start=1):
            match = re.fullmatch(r"(\d{3})_[a-z0-9_]+\.sql", path.name)
            if match is None or int(match.group(1)) != expected_number:
                raise CardPoolError(f"invalid migration sequence: {path.name}")
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            discovered.append((path.stem, path, sql, checksum))
        return discovered

    @staticmethod
    def _migration_statements(path: Path, sql: str) -> list[str]:
        statements: list[str] = []
        buffer: list[str] = []
        for line in sql.splitlines(keepends=True):
            buffer.append(line)
            candidate = "".join(buffer)
            if sqlite3.complete_statement(candidate):
                statement = candidate.strip()
                if statement:
                    leading = re.sub(
                        r"\A(?:\s|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*",
                        "",
                        statement,
                        flags=re.DOTALL,
                    )
                    keyword = leading.split(None, 1)[0].upper() if leading else ""
                    if keyword in {"BEGIN", "COMMIT", "ROLLBACK"}:
                        raise CardPoolError(
                            f"migration controls its own transaction: {path.name}"
                        )
                    statements.append(statement)
                buffer = []
        if "".join(buffer).strip():
            raise CardPoolError(f"incomplete SQL statement: {path.name}")
        return statements

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        connection = self.connection
        if connection.in_transaction:
            raise CardPoolError("nested transactions are not supported")
        try:
            connection.execute("BEGIN IMMEDIATE")
        except BaseException as exc:
            self._rollback_or_poison(connection, exc, commit_failed=False)
            raise
        try:
            yield
        except BaseException as exc:
            self._rollback_or_poison(connection, exc, commit_failed=False)
            raise
        else:
            try:
                connection.execute("COMMIT")
            except BaseException as exc:
                self._rollback_or_poison(connection, exc, commit_failed=True)
                raise

    def _rollback_or_poison(
        self,
        connection: sqlite3.Connection,
        original: BaseException,
        *,
        commit_failed: bool,
    ) -> None:
        try:
            in_transaction = connection.in_transaction
        except BaseException as state_error:
            self._unusable_reason = "transaction state could not be inspected"
            raise CardPoolError(
                "transaction state is unknown; database domain is unusable"
            ) from state_error
        if not in_transaction:
            if commit_failed:
                self._unusable_reason = "commit outcome is uncertain"
                raise CardPoolError(
                    "commit failed without an active transaction; "
                    "database domain is unusable"
                ) from original
            return
        try:
            connection.execute("ROLLBACK")
        except BaseException as rollback_error:
            self._unusable_reason = (
                f"rollback failed after {type(original).__name__}"
            )
            raise CardPoolError(
                "transaction rollback failed; database domain is unusable"
            ) from rollback_error
        try:
            rollback_complete = not connection.in_transaction
        except BaseException as state_error:
            self._unusable_reason = "rollback state could not be inspected"
            raise CardPoolError(
                "rollback state is unknown; database domain is unusable"
            ) from state_error
        if not rollback_complete:
            self._unusable_reason = "rollback left a transaction active"
            raise CardPoolError(
                "rollback did not end the transaction; database domain is unusable"
            ) from original

    def _now(self) -> str:
        value = self._clock()
        if isinstance(value, str):
            if not value:
                raise ValidationError("clock returned an empty timestamp")
            return value
        if not isinstance(value, datetime):
            raise ValidationError("clock must return datetime or ISO-8601 string")
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

    @staticmethod
    def _required_text(value: object, field: str, *, preserve: bool = True) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValidationError(f"{field} must be a non-empty string")
        return value if preserve else value.strip()

    @staticmethod
    def _nonnegative_int(value: object, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValidationError(f"{field} must be a non-negative integer")
        return value

    @classmethod
    def _resolve_max_use_alias(
        cls,
        max_use: Optional[int],
        max_success: Optional[int],
        *,
        required: bool,
    ) -> Optional[int]:
        """Resolve two names for the same successful-use ceiling."""

        if max_use is None and max_success is None:
            if required:
                raise ValidationError("max_use (or max_success alias) is required")
            return None
        resolved_max_use = (
            None
            if max_use is None
            else cls._nonnegative_int(max_use, "max_use")
        )
        resolved_alias = (
            None
            if max_success is None
            else cls._nonnegative_int(max_success, "max_success")
        )
        if (
            resolved_max_use is not None
            and resolved_alias is not None
            and resolved_max_use != resolved_alias
        ):
            raise ValidationError("max_success alias must equal max_use")
        return resolved_max_use if resolved_max_use is not None else resolved_alias

    @staticmethod
    def _pool(value: object, *, allow_public: bool) -> str:
        valid = ALL_POOLS if allow_public else CATEGORY_POOLS
        if value not in valid:
            names = ", ".join(valid)
            raise ValidationError(f"pool/category must be one of: {names}")
        return str(value)

    @staticmethod
    def _details_json(details: Mapping[str, object]) -> str:
        return json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @staticmethod
    def _card_from_row(row: sqlite3.Row) -> Card:
        return Card(
            id=row["id"],
            resource_ref=row["resource_ref"],
            pool_name=row["pool_name"],
            operational_state=row["operational_state"],
            occupied=bool(row["occupied"]),
            balance_minor=row["balance_minor"],
            balance_status=row["balance_status"],
            balance_checked_at=row["balance_checked_at"],
            use_count=row["use_count"],
            success_count=row["success_count"],
            failure_count=row["failure_count"],
            max_use=row["max_use"],
            max_success=row["max_success"],
            failure_limit=row["failure_limit"],
            limit_paused=bool(row["limit_paused"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _reservation_from_row(
        row: sqlite3.Row, *, idempotent_replay: bool = False
    ) -> Reservation:
        return Reservation(
            id=row["id"],
            request_id=row["request_id"],
            processing_order_ref=row["processing_order_ref"],
            category=row["category"],
            dispatch_seq=row["dispatch_seq"],
            card_id=row["card_id"],
            status=row["status"],
            reserved_at=row["reserved_at"],
            pending_result_at=row["pending_result_at"],
            released_at=row["released_at"],
            completed_at=row["completed_at"],
            idempotent_replay=idempotent_replay,
        )

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> DomainEvent:
        return DomainEvent(
            id=row["id"],
            event_type=row["event_type"],
            dedup_token=row["dedup_token"],
            incident_id=row["incident_id"],
            category=row["category"],
            card_id=row["card_id"],
            payload=json.loads(row["payload_json"]),
            notification_state=row["notification_state"],
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
        )

    def get_card(self, card_id: int) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        row = self.connection.execute(
            "SELECT * FROM cards WHERE id = ?", (card_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"card not found: {card_id}")
        return self._card_from_row(row)

    def get_reservation(self, request_id: str) -> Reservation:
        request_id = self._required_text(request_id, "request_id")
        row = self.connection.execute(
            "SELECT * FROM reservations WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"reservation not found for request_id: {request_id}")
        return self._reservation_from_row(row)

    def get_minimum_balance(self, category: str) -> int:
        category = self._pool(category, allow_public=False)
        row = self.connection.execute(
            "SELECT minimum_balance_minor FROM card_pools WHERE pool_name = ?",
            (category,),
        ).fetchone()
        if row is None:
            raise NotFoundError(f"pool not found: {category}")
        return int(row["minimum_balance_minor"])

    def register_card(
        self,
        resource_ref: str,
        *,
        max_use: Optional[int] = None,
        max_success: Optional[int] = None,
        failure_limit: int,
        pool_name: str = "public",
        balance_status: str = "missing",
        balance_minor: Optional[int] = None,
        actor: str = "system",
        reason: str = "register resource metadata",
    ) -> Card:
        resource_ref = self._required_text(resource_ref, "resource_ref")
        pool_name = self._pool(pool_name, allow_public=True)
        resolved_max_use = self._resolve_max_use_alias(
            max_use, max_success, required=True
        )
        assert resolved_max_use is not None
        failure_limit = self._nonnegative_int(failure_limit, "failure_limit")
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        if balance_status not in BALANCE_STATUSES:
            raise ValidationError("balance_status must be ok, missing, or error")
        if balance_status == "ok":
            balance_minor = self._nonnegative_int(balance_minor, "balance_minor")
        elif balance_minor is not None:
            raise ValidationError("balance_minor must be absent unless balance_status is ok")

        now = self._now()
        initially_paused = int(resolved_max_use == 0 or failure_limit == 0)
        with self._transaction():
            try:
                cursor = self.connection.execute(
                    """
                    INSERT INTO cards (
                        resource_ref, pool_name, balance_minor, balance_status,
                        balance_checked_at, use_count, max_use, max_success, failure_limit,
                        limit_paused, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resource_ref,
                        pool_name,
                        balance_minor,
                        balance_status,
                        now if balance_status in BALANCE_STATUSES else None,
                        resolved_max_use,
                        resolved_max_use,
                        failure_limit,
                        initially_paused,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"resource_ref already exists: {resource_ref}") from exc
            card_id = int(cursor.lastrowid)
            self._write_admin_audit(
                card_id,
                "register_card",
                actor,
                reason,
                {
                    "pool_name": pool_name,
                    "max_success": resolved_max_use,
                    "max_use_alias": resolved_max_use,
                    "failure_limit": failure_limit,
                },
                now,
            )
            if balance_status != "ok":
                self._open_balance_incident(card_id, pool_name, balance_status, now)
            if initially_paused:
                self._open_limit_incident(card_id, pool_name, now)
            if pool_name in CATEGORY_POOLS:
                self._reconcile_category(pool_name, now)
            row = self.connection.execute(
                "SELECT * FROM cards WHERE id = ?", (card_id,)
            ).fetchone()
        assert row is not None
        return self._card_from_row(row)

    def set_minimum_balance(
        self,
        category: str,
        minimum_balance_minor: int,
        *,
        actor: str,
        reason: str,
    ) -> int:
        category = self._pool(category, allow_public=False)
        minimum_balance_minor = self._nonnegative_int(
            minimum_balance_minor, "minimum_balance_minor"
        )
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            row = self.connection.execute(
                "SELECT minimum_balance_minor FROM card_pools WHERE pool_name = ?",
                (category,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"pool not found: {category}")
            previous = int(row["minimum_balance_minor"])
            self.connection.execute(
                """
                UPDATE card_pools
                SET minimum_balance_minor = ?, updated_at = ?
                WHERE pool_name = ?
                """,
                (minimum_balance_minor, now, category),
            )
            self._write_admin_audit(
                None,
                "set_pool_minimum_balance",
                actor,
                reason,
                {
                    "category": category,
                    "previous": previous,
                    "current": minimum_balance_minor,
                },
                now,
            )
            self._reconcile_category(category, now)
        return minimum_balance_minor

    def update_balance(
        self,
        card_id: int,
        *,
        status: str,
        balance_minor: Optional[int] = None,
    ) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        if status not in BALANCE_STATUSES:
            raise ValidationError("status must be ok, missing, or error")
        if status == "ok":
            balance_minor = self._nonnegative_int(balance_minor, "balance_minor")
        elif balance_minor is not None:
            raise ValidationError("balance_minor must be absent unless status is ok")
        now = self._now()
        with self._transaction():
            current = self._require_card_row(card_id)
            self.connection.execute(
                """
                UPDATE cards
                SET balance_minor = ?, balance_status = ?, balance_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (balance_minor, status, now, now, card_id),
            )
            if status == "ok":
                self._resolve_incident("card_balance_anomaly", f"card:{card_id}", now)
            else:
                self._open_balance_incident(card_id, current["pool_name"], status, now)
            if current["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(current["pool_name"], now)
            row = self._require_card_row(card_id)
        return self._card_from_row(row)

    def set_operational_state(
        self,
        card_id: int,
        state: str,
        *,
        actor: str,
        reason: str,
    ) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        if state not in ("idle", "maintenance", "retired"):
            raise ValidationError("state must be idle, maintenance, or retired")
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            current = self._require_card_row(card_id)
            self.connection.execute(
                "UPDATE cards SET operational_state = ?, updated_at = ? WHERE id = ?",
                (state, now, card_id),
            )
            self._write_admin_audit(
                card_id,
                "set_operational_state",
                actor,
                reason,
                {"previous": current["operational_state"], "current": state},
                now,
            )
            if current["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(current["pool_name"], now)
            row = self._require_card_row(card_id)
        return self._card_from_row(row)

    def set_occupied(
        self,
        card_id: int,
        occupied: bool,
        *,
        actor: str,
        reason: str,
    ) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        if not isinstance(occupied, bool):
            raise ValidationError("occupied must be a boolean")
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            current = self._require_card_row(card_id)
            self.connection.execute(
                "UPDATE cards SET occupied = ?, updated_at = ? WHERE id = ?",
                (int(occupied), now, card_id),
            )
            self._write_admin_audit(
                card_id,
                "set_occupied",
                actor,
                reason,
                {"previous": bool(current["occupied"]), "current": occupied},
                now,
            )
            if current["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(current["pool_name"], now)
            row = self._require_card_row(card_id)
        return self._card_from_row(row)

    def move_card(
        self,
        card_id: int,
        target_pool: str,
        *,
        actor: str,
        reason: str,
    ) -> PoolMove:
        card_id = self._nonnegative_int(card_id, "card_id")
        target_pool = self._pool(target_pool, allow_public=True)
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            card = self._require_card_row(card_id)
            source_pool = card["pool_name"]
            if source_pool == target_pool:
                raise ValidationError("source and target pool must differ")
            if card["operational_state"] != "idle":
                raise InvalidTransitionError("card must be idle before moving pools")
            if card["occupied"]:
                raise InvalidTransitionError("occupied card cannot move pools")
            active = self.connection.execute(
                """
                SELECT status FROM reservations
                WHERE card_id = ? AND status IN ('reserved', 'pending_result')
                """,
                (card_id,),
            ).fetchone()
            if active is not None:
                raise InvalidTransitionError(
                    "card with an active lease or pending result cannot move pools"
                )
            self.connection.execute(
                "UPDATE cards SET pool_name = ?, updated_at = ? WHERE id = ?",
                (target_pool, now, card_id),
            )
            cursor = self.connection.execute(
                """
                INSERT INTO card_pool_moves (
                    card_id, from_pool, to_pool, actor, reason, moved_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (card_id, source_pool, target_pool, actor, reason, now),
            )
            if source_pool in CATEGORY_POOLS:
                self._reconcile_category(source_pool, now)
            if target_pool in CATEGORY_POOLS:
                self._reconcile_category(target_pool, now)
            move_id = int(cursor.lastrowid)
        return PoolMove(move_id, card_id, source_pool, target_pool, actor, reason, now)

    def list_pool_moves(self, card_id: Optional[int] = None) -> list[PoolMove]:
        if card_id is None:
            rows = self.connection.execute(
                "SELECT * FROM card_pool_moves ORDER BY id"
            ).fetchall()
        else:
            card_id = self._nonnegative_int(card_id, "card_id")
            rows = self.connection.execute(
                "SELECT * FROM card_pool_moves WHERE card_id = ? ORDER BY id",
                (card_id,),
            ).fetchall()
        return [
            PoolMove(
                id=row["id"],
                card_id=row["card_id"],
                from_pool=row["from_pool"],
                to_pool=row["to_pool"],
                actor=row["actor"],
                reason=row["reason"],
                moved_at=row["moved_at"],
            )
            for row in rows
        ]

    def list_eligible_cards(self, category: str) -> list[Card]:
        category = self._pool(category, allow_public=False)
        rows = self.connection.execute(self._eligible_cards_sql(), (category,)).fetchall()
        return [self._card_from_row(row) for row in rows]

    def reserve(
        self,
        *,
        processing_order_ref: str,
        category: str,
        dispatch_seq: int,
        request_id: str,
    ) -> Reservation:
        processing_order_ref = self._required_text(
            processing_order_ref, "processing_order_ref"
        )
        category = self._pool(category, allow_public=False)
        dispatch_seq = self._nonnegative_int(dispatch_seq, "dispatch_seq")
        request_id = self._required_text(request_id, "request_id")
        now = self._now()
        with self._transaction():
            reservation = self._reserve_in_transaction(
                processing_order_ref=processing_order_ref,
                category=category,
                dispatch_seq=dispatch_seq,
                request_id=request_id,
                now=now,
            )
        if reservation is None:
            raise NoEligibleCardError(category)
        return reservation

    def _reserve_in_transaction(
        self,
        *,
        processing_order_ref: str,
        category: str,
        dispatch_seq: int,
        request_id: str,
        now: str,
        allow_released_order_history: bool = False,
    ) -> Optional[Reservation]:
        """Reserve inside the caller's transaction, returning ``None`` on shortage."""

        existing = self.connection.execute(
            "SELECT * FROM reservations WHERE request_id = ?", (request_id,)
        ).fetchone()
        if existing is not None:
            expected = (processing_order_ref, category, dispatch_seq)
            actual = (
                existing["processing_order_ref"],
                existing["category"],
                existing["dispatch_seq"],
            )
            if actual != expected:
                raise ConflictError(
                    "request_id already exists with different reservation input"
                )
            return self._reservation_from_row(existing, idempotent_replay=True)

        same_order = self.connection.execute(
            """
            SELECT request_id, status FROM reservations
            WHERE processing_order_ref = ?
            """,
            (processing_order_ref,),
        ).fetchall()
        if same_order and (
            not allow_released_order_history
            or any(row["status"] != "released" for row in same_order)
        ):
            raise ConflictError(
                "processing_order_ref has a conflicting reservation history"
            )
        card = self.connection.execute(
            self._eligible_cards_sql() + " LIMIT 1", (category,)
        ).fetchone()
        if card is None:
            self._open_no_eligible_incident(category, now)
            return None

        self._resolve_no_eligible_incident(category, now, card["id"])
        cursor = self.connection.execute(
            """
            INSERT INTO reservations (
                request_id, processing_order_ref, category,
                dispatch_seq, card_id, status, reserved_at
            ) VALUES (?, ?, ?, ?, ?, 'reserved', ?)
            """,
            (
                request_id,
                processing_order_ref,
                category,
                dispatch_seq,
                card["id"],
                now,
            ),
        )
        row = self.connection.execute(
            "SELECT * FROM reservations WHERE id = ?",
            (int(cursor.lastrowid),),
        ).fetchone()
        assert row is not None
        return self._reservation_from_row(row)

    def mark_pending_result(
        self, *, processing_order_ref: str, request_id: str
    ) -> Reservation:
        processing_order_ref = self._required_text(
            processing_order_ref, "processing_order_ref"
        )
        request_id = self._required_text(request_id, "request_id")
        now = self._now()
        with self._transaction():
            row = self._require_reservation_pair(processing_order_ref, request_id)
            if row["status"] == "pending_result":
                return self._reservation_from_row(row, idempotent_replay=True)
            if row["status"] != "reserved":
                raise InvalidTransitionError(
                    f"cannot mark {row['status']} reservation as pending_result"
                )
            self.connection.execute(
                """
                UPDATE reservations
                SET status = 'pending_result', pending_result_at = ?
                WHERE id = ?
                """,
                (now, row["id"]),
            )
            updated = self.connection.execute(
                "SELECT * FROM reservations WHERE id = ?", (row["id"],)
            ).fetchone()
        assert updated is not None
        return self._reservation_from_row(updated)

    def release(
        self, *, processing_order_ref: str, request_id: str
    ) -> Reservation:
        processing_order_ref = self._required_text(
            processing_order_ref, "processing_order_ref"
        )
        request_id = self._required_text(request_id, "request_id")
        now = self._now()
        with self._transaction():
            return self._release_in_transaction(
                processing_order_ref=processing_order_ref,
                request_id=request_id,
                now=now,
            )

    def _release_in_transaction(
        self, *, processing_order_ref: str, request_id: str, now: str
    ) -> Reservation:
        row = self._require_reservation_pair(processing_order_ref, request_id)
        if row["status"] == "released":
            return self._reservation_from_row(row, idempotent_replay=True)
        if row["status"] in ("pending_result", "completed"):
            raise InvalidTransitionError(
                f"cannot release {row['status']} reservation"
            )
        self.connection.execute(
            """
            UPDATE reservations
            SET status = 'released', released_at = ?
            WHERE id = ?
            """,
            (now, row["id"]),
        )
        self._reconcile_category(row["category"], now)
        updated = self.connection.execute(
            "SELECT * FROM reservations WHERE id = ?", (row["id"],)
        ).fetchone()
        assert updated is not None
        return self._reservation_from_row(updated)

    def record_result(
        self,
        *,
        processing_order_ref: str,
        request_id: str,
        outcome: str,
    ) -> ResultRecord:
        processing_order_ref = self._required_text(
            processing_order_ref, "processing_order_ref"
        )
        request_id = self._required_text(request_id, "request_id")
        if outcome not in OUTCOMES:
            raise ValidationError("outcome must be success or failure")
        now = self._now()
        with self._transaction():
            reservation = self._require_reservation_pair(
                processing_order_ref, request_id
            )
            prior = self.connection.execute(
                """
                SELECT outcome, use_count_after, success_count_after, failure_count_after,
                       limit_paused_after, recorded_at
                FROM reservation_results
                WHERE reservation_id = ?
                """,
                (reservation["id"],),
            ).fetchone()
            if prior is not None:
                if prior["outcome"] != outcome:
                    raise ConflictError(
                        "reservation result already recorded with different outcome"
                    )
                return ResultRecord(
                    reservation_id=reservation["id"],
                    card_id=reservation["card_id"],
                    outcome=outcome,
                    use_count=prior["use_count_after"],
                    success_count=prior["success_count_after"],
                    failure_count=prior["failure_count_after"],
                    limit_paused=bool(prior["limit_paused_after"]),
                    recorded_at=prior["recorded_at"],
                    idempotent_replay=True,
                )
            if reservation["status"] not in ("reserved", "pending_result"):
                raise InvalidTransitionError(
                    f"cannot record result for {reservation['status']} reservation"
                )
            if reservation["status"] == "reserved":
                self.connection.execute(
                    """
                    UPDATE reservations
                    SET status = 'pending_result', pending_result_at = ?
                    WHERE id = ?
                    """,
                    (now, reservation["id"]),
                )
            card = self._require_card_row(reservation["card_id"])
            use_count = card["use_count"] + int(outcome == "success")
            success_count = card["success_count"] + int(outcome == "success")
            failure_count = card["failure_count"] + int(outcome == "failure")
            should_pause = (
                use_count >= card["max_use"]
                or failure_count >= card["failure_limit"]
            )
            limit_paused = bool(card["limit_paused"] or should_pause)
            self.connection.execute(
                """
                UPDATE cards
                SET use_count = ?, success_count = ?, failure_count = ?,
                    limit_paused = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    use_count,
                    success_count,
                    failure_count,
                    int(limit_paused),
                    now,
                    card["id"],
                ),
            )
            self.connection.execute(
                """
                INSERT INTO reservation_results (
                    reservation_id, outcome, use_count_after, success_count_after,
                    failure_count_after, limit_paused_after, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reservation["id"],
                    outcome,
                    use_count,
                    success_count,
                    failure_count,
                    int(limit_paused),
                    now,
                ),
            )
            self.connection.execute(
                """
                UPDATE reservations
                SET status = 'completed', released_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (now, now, reservation["id"]),
            )
            if limit_paused:
                self._open_limit_incident(card["id"], card["pool_name"], now)
            if card["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(card["pool_name"], now)
        return ResultRecord(
            reservation_id=reservation["id"],
            card_id=reservation["card_id"],
            outcome=outcome,
            use_count=use_count,
            success_count=success_count,
            failure_count=failure_count,
            limit_paused=limit_paused,
            recorded_at=now,
        )

    def update_limits(
        self,
        card_id: int,
        *,
        max_use: Optional[int] = None,
        max_success: Optional[int] = None,
        failure_limit: Optional[int] = None,
        actor: str,
        reason: str,
    ) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        if max_use is None and max_success is None and failure_limit is None:
            raise ValidationError("at least one limit must be provided")
        resolved_max_use = self._resolve_max_use_alias(
            max_use, max_success, required=False
        )
        if failure_limit is not None:
            failure_limit = self._nonnegative_int(failure_limit, "failure_limit")
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            card = self._require_card_row(card_id)
            new_max = (
                card["max_use"]
                if resolved_max_use is None
                else resolved_max_use
            )
            new_failure_limit = (
                card["failure_limit"] if failure_limit is None else failure_limit
            )
            reached = (
                card["use_count"] >= new_max
                or card["failure_count"] >= new_failure_limit
            )
            # A raised limit never clears an existing pause.  Recovery is separate.
            new_paused = bool(card["limit_paused"] or reached)
            self.connection.execute(
                """
                UPDATE cards
                SET max_use = ?, max_success = ?, failure_limit = ?,
                    limit_paused = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_max,
                    new_max,
                    new_failure_limit,
                    int(new_paused),
                    now,
                    card_id,
                ),
            )
            self._write_admin_audit(
                card_id,
                "update_limits",
                actor,
                reason,
                {
                    "previous_max_success": card["max_success"],
                    "current_max_success": new_max,
                    "max_use_alias": new_max,
                    "previous_failure_limit": card["failure_limit"],
                    "current_failure_limit": new_failure_limit,
                    "limit_paused": new_paused,
                },
                now,
            )
            if new_paused:
                self._open_limit_incident(card_id, card["pool_name"], now)
            if card["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(card["pool_name"], now)
            updated = self._require_card_row(card_id)
        return self._card_from_row(updated)

    def recover_from_limit(
        self,
        card_id: int,
        *,
        actor: str,
        reason: str,
    ) -> Card:
        card_id = self._nonnegative_int(card_id, "card_id")
        actor = self._required_text(actor, "actor", preserve=False)
        reason = self._required_text(reason, "reason", preserve=False)
        now = self._now()
        with self._transaction():
            card = self._require_card_row(card_id)
            if not card["limit_paused"]:
                raise InvalidTransitionError("card is not paused by a limit")
            if (
                card["use_count"] >= card["max_use"]
                or card["failure_count"] >= card["failure_limit"]
            ):
                raise InvalidTransitionError(
                    "limits must exceed historical counters before recovery"
                )
            self.connection.execute(
                """
                UPDATE cards SET limit_paused = 0, updated_at = ? WHERE id = ?
                """,
                (now, card_id),
            )
            self._write_admin_audit(
                card_id,
                "recover_from_limit",
                actor,
                reason,
                {
                    "use_count": card["use_count"],
                    "success_count": card["success_count"],
                    "failure_count": card["failure_count"],
                    "max_success": card["max_success"],
                    "max_use_alias": card["max_use"],
                    "failure_limit": card["failure_limit"],
                },
                now,
            )
            self._resolve_incident("card_limit_reached", f"card:{card_id}", now)
            if card["pool_name"] in CATEGORY_POOLS:
                self._reconcile_category(card["pool_name"], now)
            updated = self._require_card_row(card_id)
        return self._card_from_row(updated)

    def list_events(
        self, *, notification_state: Optional[str] = None
    ) -> list[DomainEvent]:
        if notification_state is None:
            rows = self.connection.execute(
                "SELECT * FROM domain_events ORDER BY id"
            ).fetchall()
        else:
            if notification_state not in ("pending", "disabled", "mocked"):
                raise ValidationError("invalid notification_state")
            rows = self.connection.execute(
                """
                SELECT * FROM domain_events
                WHERE notification_state = ? ORDER BY id
                """,
                (notification_state,),
            ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def dispatch_notifications(self, *, limit: int = 100) -> int:
        """Deliver pending outbox rows through disabled/mock adapters only.

        The built-in adapters cannot perform network I/O.  A production WeCom
        adapter is deliberately outside this isolated domain module.
        """

        limit = self._nonnegative_int(limit, "limit")
        if limit == 0:
            return 0
        delivered = 0
        with self._transaction():
            rows = self.connection.execute(
                """
                SELECT * FROM domain_events
                WHERE notification_state = 'pending'
                ORDER BY id LIMIT ?
                """,
                (limit,),
            ).fetchall()
            for row in rows:
                event = self._event_from_row(row)
                state = self.notification_adapter.deliver(event)
                if state not in ("disabled", "mocked"):
                    raise CardPoolError(
                        "isolated notification adapter must return disabled or mocked"
                    )
                now = self._now()
                self.connection.execute(
                    """
                    UPDATE domain_events
                    SET notification_state = ?, delivered_at = ?
                    WHERE id = ? AND notification_state = 'pending'
                    """,
                    (state, now, event.id),
                )
                delivered += 1
        return delivered

    def _eligible_cards_sql(self) -> str:
        return """
            SELECT c.*
            FROM cards AS c
            JOIN card_pools AS p ON p.pool_name = c.pool_name
            WHERE c.pool_name = ?
              AND c.pool_name <> 'public'
              AND c.operational_state = 'idle'
              AND c.occupied = 0
              AND c.limit_paused = 0
              AND c.use_count < c.max_use
              AND c.failure_count < c.failure_limit
              AND c.balance_status = 'ok'
              AND c.balance_minor IS NOT NULL
              AND p.minimum_balance_minor IS NOT NULL
              AND c.balance_minor >= p.minimum_balance_minor
              AND NOT EXISTS (
                  SELECT 1 FROM reservations AS r
                  WHERE r.card_id = c.id
                    AND r.status IN ('reserved', 'pending_result')
              )
            ORDER BY c.use_count ASC,
                     c.failure_count ASC,
                     c.balance_minor DESC,
                     c.id ASC
        """

    def _require_card_row(self, card_id: int) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM cards WHERE id = ?", (card_id,)
        ).fetchone()
        if row is None:
            raise NotFoundError(f"card not found: {card_id}")
        return row

    def _require_reservation_pair(
        self, processing_order_ref: str, request_id: str
    ) -> sqlite3.Row:
        row = self.connection.execute(
            "SELECT * FROM reservations WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is not None:
            if row["processing_order_ref"] != processing_order_ref:
                raise ConflictError(
                    "request_id does not belong to processing_order_ref"
                )
            return row
        order = self.connection.execute(
            """
            SELECT request_id FROM reservations WHERE processing_order_ref = ?
            """,
            (processing_order_ref,),
        ).fetchone()
        if order is not None:
            raise ConflictError(
                "processing_order_ref is bound to a different request_id"
            )
        raise NotFoundError("reservation pair not found")

    def _write_admin_audit(
        self,
        card_id: Optional[int],
        action: str,
        actor: str,
        reason: str,
        details: Mapping[str, object],
        now: str,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO card_admin_audit (
                card_id, action, actor, reason, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (card_id, action, actor, reason, self._details_json(details), now),
        )

    def _open_incident(
        self,
        incident_type: str,
        dedup_key: str,
        *,
        event_type: str,
        category: Optional[str],
        card_id: Optional[int],
        payload: Mapping[str, object],
        now: str,
    ) -> int:
        existing = self.connection.execute(
            """
            SELECT id, occurrence_count FROM event_incidents
            WHERE incident_type = ? AND dedup_key = ? AND status = 'open'
            """,
            (incident_type, dedup_key),
        ).fetchone()
        if existing is not None:
            occurrence_count = int(existing["occurrence_count"]) + 1
            self.connection.execute(
                """
                UPDATE event_incidents
                SET occurrence_count = ?, last_seen_at = ?
                WHERE id = ? AND status = 'open'
                """,
                (occurrence_count, now, existing["id"]),
            )
            aggregate_payload = dict(payload)
            aggregate_payload["merged_count"] = occurrence_count
            self.connection.execute(
                """
                UPDATE domain_events
                SET payload_json = ?
                WHERE dedup_token = ?
                """,
                (
                    self._details_json(aggregate_payload),
                    f"incident:{existing['id']}:opened",
                ),
            )
            return int(existing["id"])
        cursor = self.connection.execute(
            """
            INSERT INTO event_incidents (
                incident_type, dedup_key, status, category, card_id,
                occurrence_count, opened_at, last_seen_at
            ) VALUES (?, ?, 'open', ?, ?, 1, ?, ?)
            """,
            (incident_type, dedup_key, category, card_id, now, now),
        )
        incident_id = int(cursor.lastrowid)
        initial_payload = dict(payload)
        initial_payload["merged_count"] = 1
        self.connection.execute(
            """
            INSERT INTO domain_events (
                event_type, dedup_token, incident_id, category,
                card_id, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                f"incident:{incident_id}:opened",
                incident_id,
                category,
                card_id,
                self._details_json(initial_payload),
                now,
            ),
        )
        return incident_id

    def _resolve_incident(
        self,
        incident_type: str,
        dedup_key: str,
        now: str,
    ) -> Optional[sqlite3.Row]:
        row = self.connection.execute(
            """
            SELECT * FROM event_incidents
            WHERE incident_type = ? AND dedup_key = ? AND status = 'open'
            """,
            (incident_type, dedup_key),
        ).fetchone()
        if row is None:
            return None
        self.connection.execute(
            """
            UPDATE event_incidents
            SET status = 'resolved', resolved_at = ?
            WHERE id = ? AND status = 'open'
            """,
            (now, row["id"]),
        )
        return row

    def _open_no_eligible_incident(self, category: str, now: str) -> int:
        return self._open_incident(
            EVENT_CATEGORY_NO_ELIGIBLE_CARD,
            f"category:{category}",
            event_type=EVENT_CATEGORY_NO_ELIGIBLE_CARD,
            category=category,
            card_id=None,
            payload={"category": category},
            now=now,
        )

    def _resolve_no_eligible_incident(
        self, category: str, now: str, available_card_id: int
    ) -> None:
        incident = self._resolve_incident(
            EVENT_CATEGORY_NO_ELIGIBLE_CARD, f"category:{category}", now
        )
        if incident is None:
            return
        opening_event = self.connection.execute(
            """
            SELECT id FROM domain_events
            WHERE incident_id = ? AND event_type = ?
            ORDER BY id LIMIT 1
            """,
            (incident["id"], EVENT_CATEGORY_NO_ELIGIBLE_CARD),
        ).fetchone()
        self.connection.execute(
            """
            INSERT INTO domain_events (
                event_type, dedup_token, incident_id, category,
                card_id, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                EVENT_CATEGORY_RESOURCE_RECOVERED,
                f"incident:{incident['id']}:recovered",
                incident["id"],
                category,
                available_card_id,
                self._details_json(
                    {
                        "category": category,
                        "available_card_id": available_card_id,
                        "original_event_id": (
                            opening_event["id"] if opening_event is not None else None
                        ),
                    }
                ),
                now,
            ),
        )

    def _open_balance_incident(
        self, card_id: int, pool_name: str, balance_status: str, now: str
    ) -> int:
        category = pool_name if pool_name in CATEGORY_POOLS else None
        return self._open_incident(
            EVENT_CARD_BALANCE_ANOMALY,
            f"card:{card_id}",
            event_type=EVENT_CARD_BALANCE_ANOMALY,
            category=category,
            card_id=card_id,
            payload={"card_id": card_id, "balance_status": balance_status},
            now=now,
        )

    def _open_limit_incident(self, card_id: int, pool_name: str, now: str) -> int:
        card = self._require_card_row(card_id)
        category = pool_name if pool_name in CATEGORY_POOLS else None
        reached: list[str] = []
        if card["use_count"] >= card["max_use"]:
            reached.append("max_success")
        if card["failure_count"] >= card["failure_limit"]:
            reached.append("failure_limit")
        return self._open_incident(
            EVENT_CARD_LIMIT_REACHED,
            f"card:{card_id}",
            event_type=EVENT_CARD_LIMIT_REACHED,
            category=category,
            card_id=card_id,
            payload={
                "card_id": card_id,
                "reached": reached,
                "use_count": card["use_count"],
                "success_count": card["success_count"],
                "failure_count": card["failure_count"],
                "max_success": card["max_success"],
                "max_use_alias": card["max_use"],
                "failure_limit": card["failure_limit"],
            },
            now=now,
        )

    def _reconcile_category(self, category: str, now: str) -> bool:
        card = self.connection.execute(
            self._eligible_cards_sql() + " LIMIT 1", (category,)
        ).fetchone()
        if card is None:
            return False
        self._resolve_no_eligible_incident(category, now, card["id"])
        return True


class OrderResourceAdapter:
    """Narrow 03-facing boundary over :class:`CardPoolDomain`.

    Domain IDs and stored resource references never cross this boundary.  The
    adapter creates persistent random aliases, so retries return the same
    aliases without encoding a card ID, order reference, or request ID.
    """

    _MAX_REFERENCE_ATTEMPTS = 16

    def __init__(
        self,
        domain: CardPoolDomain,
    ) -> None:
        if not isinstance(domain, CardPoolDomain):
            raise TypeError("domain must be CardPoolDomain")
        self.domain = domain

    def reserve(self, request: ResourceRequest) -> ReservationDecision:
        request = self._validate_request(request)
        try:
            now = self.domain._now()
            with self.domain._transaction():
                (
                    binding_state,
                    allow_released_order_history,
                    terminal_reason,
                ) = self._bind_request_in_transaction(request, now)
                if terminal_reason is None:
                    reservation = self.domain._reserve_in_transaction(
                        processing_order_ref=request.processing_order_ref,
                        category=request.category,
                        dispatch_seq=request.dispatch_seq,
                        request_id=request.request_id,
                        now=now,
                        allow_released_order_history=allow_released_order_history,
                    )
                else:
                    reservation = None
                if reservation is None:
                    reservation_ref = None
                    resource_ref = None
                else:
                    if binding_state == "active_waiting":
                        updated = self.domain.connection.execute(
                            """
                            UPDATE resource_request_bindings
                            SET state = 'reserved', reserved_at = ?,
                                last_decision_reason = NULL
                            WHERE request_id = ? AND state = 'active_waiting'
                            """,
                            (now, request.request_id),
                        )
                        if updated.rowcount != 1:
                            raise CardPoolError(
                                "active binding could not transition to reserved"
                            )
                    elif binding_state != "reserved":
                        raise CardPoolError("invalid binding state for reservation")
                    reservation_ref, resource_ref = (
                        self._ensure_opaque_refs_in_transaction(reservation, now)
                    )
            if reservation is None:
                return ReservationDecision(
                    status=DECISION_WAITING_RESOURCE,
                    reservation_ref=None,
                    resource_ref=None,
                    reason_code=terminal_reason or REASON_NO_ELIGIBLE_RESOURCE,
                )
            if reservation_ref is None or resource_ref is None:
                raise CardPoolError("reserved decision is missing opaque references")
            return ReservationDecision(
                status=DECISION_RESERVED,
                reservation_ref=reservation_ref,
                resource_ref=resource_ref,
                reason_code=None,
            )
        except ResourceContractError:
            raise
        except Exception as exc:
            raise ResourceContractError(ERROR_DOMAIN_ERROR) from exc

    def reserve_payload(
        self, payload: Mapping[str, object]
    ) -> dict[str, Optional[str]]:
        """Validate a wire request and return a JSON-compatible decision."""

        request = ResourceRequest.from_payload(payload)
        return self.reserve(request).to_payload()

    def release(
        self, request: ResourceRequest, reservation_ref: str
    ) -> None:
        request = self._validate_request(request)
        try:
            reservation_ref = CardPoolDomain._required_text(
                reservation_ref, "reservation_ref"
            )
        except ValidationError as exc:
            raise ResourceContractError(ERROR_INVALID_REQUEST) from exc
        except Exception as exc:
            raise ResourceContractError(ERROR_DOMAIN_ERROR) from exc

        try:
            now = self.domain._now()
            with self.domain._transaction():
                binding = self.domain.connection.execute(
                    """
                    SELECT * FROM resource_request_bindings
                    WHERE request_id = ?
                    """,
                    (request.request_id,),
                ).fetchone()
                if binding is None or (
                    binding["processing_order_ref"] != request.processing_order_ref
                    or binding["category"] != request.category
                    or binding["dispatch_seq"] != request.dispatch_seq
                ):
                    raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
                binding_state = str(binding["state"])
                if binding_state == "superseded":
                    raise ResourceContractError(ERROR_REQUEST_SUPERSEDED)
                if binding_state == "retired":
                    raise ResourceContractError(ERROR_REQUEST_RETIRED)

                row = self.domain.connection.execute(
                    """
                    SELECT r.*
                    FROM opaque_reservation_refs AS public_ref
                    JOIN reservations AS r ON r.id = public_ref.reservation_id
                    WHERE public_ref.opaque_reservation_ref = ?
                    """,
                    (reservation_ref,),
                ).fetchone()
                if row is None or (
                    row["processing_order_ref"] != request.processing_order_ref
                    or row["category"] != request.category
                    or row["dispatch_seq"] != request.dispatch_seq
                    or row["request_id"] != request.request_id
                ):
                    raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
                reservation_status = str(row["status"])
                if binding_state == "reserved" and reservation_status != "reserved":
                    raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
                if binding_state == "released" and reservation_status != "released":
                    raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
                if binding_state not in ("reserved", "released"):
                    raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
                self.domain._release_in_transaction(
                    processing_order_ref=request.processing_order_ref,
                    request_id=request.request_id,
                    now=now,
                )
                if binding_state == "reserved":
                    updated = self.domain.connection.execute(
                        """
                        UPDATE resource_request_bindings
                        SET state = 'released', released_at = ?
                        WHERE request_id = ? AND state = 'reserved'
                        """,
                        (now, request.request_id),
                    )
                    if updated.rowcount != 1:
                        raise CardPoolError(
                            "reserved binding could not transition to released"
                        )
        except ResourceContractError:
            raise
        except (NotFoundError, ConflictError) as exc:
            raise ResourceContractError(ERROR_RESERVATION_MISMATCH) from exc
        except InvalidTransitionError as exc:
            raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE) from exc
        except Exception as exc:
            raise ResourceContractError(ERROR_DOMAIN_ERROR) from exc
        return None

    def release_payload(self, payload: Mapping[str, object]) -> None:
        """Validate the strict five-key wire release request."""

        if not isinstance(payload, Mapping):
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        try:
            if set(payload.keys()) != _RELEASE_REQUEST_WIRE_KEYS:
                raise ResourceContractError(ERROR_INVALID_REQUEST)
            reservation_ref = payload["reservation_ref"]
            request_payload = {
                key: payload[key] for key in _RESOURCE_REQUEST_WIRE_KEYS
            }
        except ResourceContractError:
            raise
        except Exception as exc:
            raise ResourceContractError(ERROR_INVALID_REQUEST) from exc
        if type(reservation_ref) is not str or not reservation_ref.strip():
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        request = ResourceRequest.from_payload(request_payload)
        return self.release(request, reservation_ref)

    def retire(
        self, request: ResourceRequest, reason_code: str
    ) -> ReservationDecision:
        """Retire a never-reserved waiting request for explicit manual requeue."""

        request = self._validate_request(request)
        if type(reason_code) is not str or reason_code != REASON_MANUAL_REQUEUE:
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        try:
            now = self.domain._now()
            with self.domain._transaction():
                binding = self.domain.connection.execute(
                    """
                    SELECT * FROM resource_request_bindings
                    WHERE request_id = ?
                    """,
                    (request.request_id,),
                ).fetchone()
                if binding is None:
                    raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
                if (
                    binding["processing_order_ref"] != request.processing_order_ref
                    or binding["category"] != request.category
                    or binding["dispatch_seq"] != request.dispatch_seq
                ):
                    raise ResourceContractError(ERROR_IDEMPOTENCY_CONFLICT)

                state = str(binding["state"])
                if state == "retired":
                    if (
                        binding["retired_reason"] != REASON_MANUAL_REQUEUE
                        or binding["retired_at"] is None
                        or binding["last_decision_reason"]
                        != REASON_NO_ELIGIBLE_RESOURCE
                    ):
                        raise CardPoolError("retired binding metadata is inconsistent")
                elif state == "superseded":
                    raise ResourceContractError(ERROR_REQUEST_SUPERSEDED)
                elif state != "active_waiting":
                    raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
                else:
                    if (
                        binding["last_decision_reason"]
                        != REASON_NO_ELIGIBLE_RESOURCE
                    ):
                        raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)

                    reservation_history = self.domain.connection.execute(
                        """
                        SELECT 1 FROM reservations
                        WHERE processing_order_ref = ?
                        LIMIT 1
                        """,
                        (request.processing_order_ref,),
                    ).fetchone()
                    if reservation_history is not None:
                        raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)

                    updated = self.domain.connection.execute(
                        """
                        UPDATE resource_request_bindings
                        SET state = 'retired', retired_at = ?,
                            retired_reason = ?
                        WHERE request_id = ? AND state = 'active_waiting'
                          AND last_decision_reason = ?
                        """,
                        (
                            now,
                            REASON_MANUAL_REQUEUE,
                            request.request_id,
                            REASON_NO_ELIGIBLE_RESOURCE,
                        ),
                    )
                    if updated.rowcount != 1:
                        raise CardPoolError(
                            "waiting binding could not transition to retired"
                        )
        except ResourceContractError:
            raise
        except Exception as exc:
            raise ResourceContractError(ERROR_DOMAIN_ERROR) from exc
        return ReservationDecision(
            status=DECISION_WAITING_RESOURCE,
            reservation_ref=None,
            resource_ref=None,
            reason_code=ERROR_REQUEST_RETIRED,
        )

    def retire_payload(
        self, payload: Mapping[str, object]
    ) -> dict[str, Optional[str]]:
        """Validate the strict five-key manual-retirement command."""

        if not isinstance(payload, Mapping):
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        try:
            if set(payload.keys()) != _RETIRE_REQUEST_WIRE_KEYS:
                raise ResourceContractError(ERROR_INVALID_REQUEST)
            reason_code = payload["reason_code"]
            request_payload = {
                key: payload[key] for key in _RESOURCE_REQUEST_WIRE_KEYS
            }
        except ResourceContractError:
            raise
        except Exception as exc:
            raise ResourceContractError(ERROR_INVALID_REQUEST) from exc
        if type(reason_code) is not str or reason_code != REASON_MANUAL_REQUEUE:
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        request = ResourceRequest.from_payload(request_payload)
        return self.retire(request, reason_code).to_payload()

    def _validate_request(self, request: ResourceRequest) -> ResourceRequest:
        if type(request) is not ResourceRequest:
            raise ResourceContractError(ERROR_INVALID_REQUEST)
        try:
            CardPoolDomain._required_text(
                request.processing_order_ref, "processing_order_ref"
            )
            CardPoolDomain._pool(request.category, allow_public=False)
            CardPoolDomain._nonnegative_int(request.dispatch_seq, "dispatch_seq")
            CardPoolDomain._required_text(request.request_id, "request_id")
        except ValidationError as exc:
            raise ResourceContractError(ERROR_INVALID_REQUEST) from exc
        except Exception as exc:
            raise ResourceContractError(ERROR_DOMAIN_ERROR) from exc
        return request

    def _bind_request_in_transaction(
        self, request: ResourceRequest, now: str
    ) -> tuple[str, bool, Optional[str]]:
        """Bind one request or identify a terminal historical replay."""

        by_request = self.domain.connection.execute(
            "SELECT * FROM resource_request_bindings WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if by_request is not None:
            if (
                by_request["processing_order_ref"] != request.processing_order_ref
                or by_request["category"] != request.category
                or by_request["dispatch_seq"] != request.dispatch_seq
            ):
                raise ResourceContractError(ERROR_IDEMPOTENCY_CONFLICT)
            state = str(by_request["state"])
            if state == "superseded":
                return state, False, ERROR_REQUEST_SUPERSEDED
            if state == "retired":
                return state, False, ERROR_REQUEST_RETIRED
            reservation = self.domain.connection.execute(
                "SELECT * FROM reservations WHERE request_id = ?",
                (request.request_id,),
            ).fetchone()
            if state == "active_waiting":
                if reservation is not None:
                    raise CardPoolError("waiting binding has a reservation")
                if by_request["last_decision_reason"] != REASON_NO_ELIGIBLE_RESOURCE:
                    raise CardPoolError("waiting binding has no shortage decision")
                rotated = self.domain.connection.execute(
                    """
                    SELECT 1 FROM resource_request_bindings AS old_binding
                    JOIN reservations AS old_reservation
                      ON old_reservation.request_id = old_binding.request_id
                    WHERE old_binding.processing_order_ref = ?
                      AND old_binding.state = 'superseded'
                    LIMIT 1
                    """,
                    (request.processing_order_ref,),
                ).fetchone()
                return state, rotated is not None, None
            if state == "reserved":
                if reservation is None or (
                    reservation["processing_order_ref"]
                    != request.processing_order_ref
                    or reservation["category"] != request.category
                    or reservation["dispatch_seq"] != request.dispatch_seq
                ):
                    raise CardPoolError("reserved binding is missing its reservation")
                return state, False, None
            if state == "released":
                if reservation is None or reservation["status"] != "released":
                    raise CardPoolError("released binding is missing a released reservation")
                raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
            raise CardPoolError("unknown resource request binding state")

        prior_request = self.domain.connection.execute(
            "SELECT * FROM reservations WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        if prior_request is not None:
            if (
                prior_request["processing_order_ref"]
                != request.processing_order_ref
                or prior_request["category"] != request.category
                or prior_request["dispatch_seq"] != request.dispatch_seq
            ):
                raise ResourceContractError(ERROR_IDEMPOTENCY_CONFLICT)
            if prior_request["status"] == "released":
                binding_state = "released"
            else:
                binding_state = "reserved"
            self.domain.connection.execute(
                """
                INSERT INTO resource_request_bindings (
                    request_id, processing_order_ref, category, dispatch_seq,
                    state, bound_at, reserved_at, released_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.request_id,
                    request.processing_order_ref,
                    request.category,
                    request.dispatch_seq,
                    binding_state,
                    now,
                    now,
                    prior_request["released_at"]
                    if binding_state == "released"
                    else None,
                ),
            )
            if binding_state == "released":
                raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
            return "reserved", False, None

        active_bindings = self.domain.connection.execute(
            """
            SELECT * FROM resource_request_bindings
            WHERE processing_order_ref = ?
              AND state IN ('active_waiting', 'reserved', 'released')
            ORDER BY bound_at, request_id
            """,
            (request.processing_order_ref,),
        ).fetchall()
        if len(active_bindings) > 1:
            raise CardPoolError("order has multiple active resource bindings")
        retired_predecessor: Optional[sqlite3.Row] = None
        if active_bindings:
            active = active_bindings[0]
            if (
                active["category"] != request.category
                or active["dispatch_seq"] != request.dispatch_seq
            ):
                raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
            if active["state"] == "active_waiting":
                raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
            if active["state"] == "reserved":
                raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
            if active["state"] != "released":
                raise CardPoolError("unknown active binding state")

            old_reservation = self.domain.connection.execute(
                "SELECT * FROM reservations WHERE request_id = ?",
                (active["request_id"],),
            ).fetchone()
            if old_reservation is None or old_reservation["status"] != "released":
                raise CardPoolError("released binding is missing a released reservation")
            old_card = self.domain.connection.execute(
                "SELECT occupied FROM cards WHERE id = ?",
                (old_reservation["card_id"],),
            ).fetchone()
            if old_card is None:
                raise CardPoolError("released binding references a missing card")
            active_lease = self.domain.connection.execute(
                """
                SELECT 1 FROM reservations
                WHERE card_id = ? AND status IN ('reserved', 'pending_result')
                LIMIT 1
                """,
                (old_reservation["card_id"],),
            ).fetchone()
            if old_card["occupied"] or active_lease is not None:
                raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
            updated = self.domain.connection.execute(
                """
                UPDATE resource_request_bindings
                SET state = 'superseded', superseded_at = ?
                WHERE request_id = ? AND state = 'released'
                """,
                (now, active["request_id"]),
            )
            if updated.rowcount != 1:
                raise CardPoolError("released binding could not be superseded")
        else:
            open_retirements = self.domain.connection.execute(
                """
                SELECT * FROM resource_request_bindings
                WHERE processing_order_ref = ?
                  AND state = 'retired'
                  AND retired_successor_request_id IS NULL
                """,
                (request.processing_order_ref,),
            ).fetchall()
            if len(open_retirements) > 1:
                raise CardPoolError("order has multiple open manual requeues")
            if open_retirements:
                retired_predecessor = open_retirements[0]
                if retired_predecessor["category"] != request.category:
                    raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
                if retired_predecessor["dispatch_seq"] == request.dispatch_seq:
                    raise ResourceContractError(ERROR_RESERVATION_MISMATCH)
                if (
                    retired_predecessor["retired_reason"]
                    != REASON_MANUAL_REQUEUE
                    or retired_predecessor["last_decision_reason"]
                    != REASON_NO_ELIGIBLE_RESOURCE
                ):
                    raise CardPoolError("manual requeue metadata is inconsistent")
                reservation_history = self.domain.connection.execute(
                    """
                    SELECT 1 FROM reservations
                    WHERE processing_order_ref = ?
                    LIMIT 1
                    """,
                    (request.processing_order_ref,),
                ).fetchone()
                if reservation_history is not None:
                    raise ResourceContractError(ERROR_INVALID_RESERVATION_STATE)
            else:
                history = self.domain.connection.execute(
                    """
                    SELECT 1 FROM resource_request_bindings
                    WHERE processing_order_ref = ?
                    UNION ALL
                    SELECT 1 FROM reservations
                    WHERE processing_order_ref = ?
                    LIMIT 1
                    """,
                    (request.processing_order_ref, request.processing_order_ref),
                ).fetchone()
                if history is not None:
                    raise CardPoolError("order history has no current resource binding")

        self.domain.connection.execute(
            """
            INSERT INTO resource_request_bindings (
                request_id, processing_order_ref, category, dispatch_seq,
                state, bound_at, last_decision_reason
            ) VALUES (?, ?, ?, ?, 'active_waiting', ?, ?)
            """,
            (
                request.request_id,
                request.processing_order_ref,
                request.category,
                request.dispatch_seq,
                now,
                REASON_NO_ELIGIBLE_RESOURCE,
            ),
        )
        if retired_predecessor is not None:
            linked = self.domain.connection.execute(
                """
                UPDATE resource_request_bindings
                SET retired_successor_request_id = ?
                WHERE request_id = ? AND state = 'retired'
                  AND retired_successor_request_id IS NULL
                """,
                (request.request_id, retired_predecessor["request_id"]),
            )
            if linked.rowcount != 1:
                raise CardPoolError("retired binding successor could not be linked")
        return "active_waiting", bool(active_bindings), None

    def _ensure_opaque_refs(self, reservation: Reservation) -> tuple[str, str]:
        now = self.domain._now()
        with self.domain._transaction():
            return self._ensure_opaque_refs_in_transaction(reservation, now)

    def _ensure_opaque_refs_in_transaction(
        self, reservation: Reservation, now: str
    ) -> tuple[str, str]:
        resource_ref = self._ensure_card_ref(reservation.card_id, now)
        reservation_ref = self._ensure_reservation_ref(reservation.id, now)
        return reservation_ref, resource_ref

    def _ensure_card_ref(self, card_id: int, now: str) -> str:
        row = self.domain.connection.execute(
            "SELECT opaque_resource_ref FROM opaque_card_refs WHERE card_id = ?",
            (card_id,),
        ).fetchone()
        if row is not None:
            return str(row["opaque_resource_ref"])
        for _ in range(self._MAX_REFERENCE_ATTEMPTS):
            candidate = self._new_reference("resource")
            self.domain.connection.execute(
                """
                INSERT OR IGNORE INTO opaque_card_refs (
                    card_id, opaque_resource_ref, created_at
                ) VALUES (?, ?, ?)
                """,
                (card_id, candidate, now),
            )
            row = self.domain.connection.execute(
                "SELECT opaque_resource_ref FROM opaque_card_refs WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            if row is not None:
                return str(row["opaque_resource_ref"])
        raise CardPoolError("could not allocate opaque resource reference")

    def _ensure_reservation_ref(self, reservation_id: int, now: str) -> str:
        row = self.domain.connection.execute(
            """
            SELECT opaque_reservation_ref
            FROM opaque_reservation_refs WHERE reservation_id = ?
            """,
            (reservation_id,),
        ).fetchone()
        if row is not None:
            return str(row["opaque_reservation_ref"])
        for _ in range(self._MAX_REFERENCE_ATTEMPTS):
            candidate = self._new_reference("reservation")
            self.domain.connection.execute(
                """
                INSERT OR IGNORE INTO opaque_reservation_refs (
                    reservation_id, opaque_reservation_ref, created_at
                ) VALUES (?, ?, ?)
                """,
                (reservation_id, candidate, now),
            )
            row = self.domain.connection.execute(
                """
                SELECT opaque_reservation_ref
                FROM opaque_reservation_refs WHERE reservation_id = ?
                """,
                (reservation_id,),
            ).fetchone()
            if row is not None:
                return str(row["opaque_reservation_ref"])
        raise CardPoolError("could not allocate opaque reservation reference")

    def _new_reference(self, prefix: str) -> str:
        token = secrets.token_urlsafe(24)
        return f"{prefix}_{token}"


__all__ = [
    "ALL_POOLS",
    "CATEGORY_POOLS",
    "DECISION_RESERVED",
    "DECISION_WAITING_RESOURCE",
    "ERROR_DOMAIN_ERROR",
    "ERROR_IDEMPOTENCY_CONFLICT",
    "ERROR_INVALID_REQUEST",
    "ERROR_INVALID_RESERVATION_STATE",
    "ERROR_REQUEST_RETIRED",
    "ERROR_REQUEST_SUPERSEDED",
    "ERROR_RESERVATION_MISMATCH",
    "REASON_MANUAL_REQUEUE",
    "REASON_NO_ELIGIBLE_RESOURCE",
    "Card",
    "CardPoolDomain",
    "CardPoolError",
    "ConflictError",
    "DisabledNotificationAdapter",
    "DomainEvent",
    "InvalidTransitionError",
    "MockNotificationAdapter",
    "NoEligibleCardError",
    "NotFoundError",
    "OrderResourceAdapter",
    "PoolMove",
    "Reservation",
    "ReservationDecision",
    "ResourceContractError",
    "ResourceRequest",
    "ResultRecord",
    "ValidationError",
]
