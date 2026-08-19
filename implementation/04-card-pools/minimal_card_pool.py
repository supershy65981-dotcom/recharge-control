"""Minimal local card-pool and YIKA-operation metadata domain.

The module owns exactly three SQLite tables and performs persistence only.
Provider I/O remains behind the replaceable integration boundary.
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence


POOL_PUBLIC = "public"
CATEGORY_POOLS = ("plus", "pro_5x", "pro_20x")
POOL_NAMES = (POOL_PUBLIC, *CATEGORY_POOLS)
SCHEMA_VERSION = 4
BALANCE_FRESHNESS_SECONDS = 20
MIGRATION_DIRECTORY = Path(__file__).resolve().parent / "minimal_migrations"
MIGRATION_PATHS = {
    1: MIGRATION_DIRECTORY / "001_minimal_card_pools.sql",
    2: MIGRATION_DIRECTORY / "002_atomic_order_lock.sql",
    3: MIGRATION_DIRECTORY / "003_yika_card_operations.sql",
    4: MIGRATION_DIRECTORY / "004_yika_operation_queue.sql",
}
MIGRATION_PATH = MIGRATION_PATHS[1]
COUNTED_OUTCOMES = ("success", "card_failure")
UNCOUNTED_OUTCOMES = ("session_failure", "provider_failure", "unknown")
OUTCOMES = (*COUNTED_OUTCOMES, *UNCOUNTED_OUTCOMES)

_CARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PROVIDER_NUMERIC_CARD_ID_RE = re.compile(r"^[0-9]{12,19}$")
_OPAQUE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_LOCAL_IDEMPOTENCY_KEY_RE = re.compile(r"^yik_[0-9a-f]{48}$")
_JWT_SHAPE_RE = re.compile(
    r"^eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$"
)
_CREDENTIAL_PREFIXES = (
    "session:",
    "sessionid:",
    "jsessionid:",
    "phpsessid:",
    "connect.sid:",
    "cookie:",
    "bearer:",
    "authorization:",
    "token:",
)
_CREDENTIAL_LABEL_RE = re.compile(
    r"^(?:session(?:id)?|jsessionid|phpsessid|connect[.]sid|cookie|bearer|"
    r"authorization|token|api[._-]?key|secret|credential|password|passwd|"
    r"client[._-]?secret|access[._-]?token)(?:$|[\s.:=_-])",
    re.IGNORECASE,
)
_CREDENTIAL_VALUE_PREFIXES = (
    "sk_live_",
    "sk-proj-",
    "ghp_",
    "github_pat_",
    "xoxb-",
    "akia",
    "aiza",
)
_BASE_CARD_COLUMNS = (
    "card_id",
    "pool_name",
    "balance_minor",
    "currency",
    "success_count",
    "failure_count",
    "total_use_count",
    "use_limit",
    "failure_limit",
    "occupied",
    "enabled",
    "created_at",
    "updated_at",
)
_V2_CARD_COLUMNS = (
    *_BASE_CARD_COLUMNS,
    "occupied_at",
    "processing_order_ref",
    "card_lock_ref",
    "result_pool_name",
    "result_order_ref",
    "result_lock_ref",
    "result_outcome",
)
_CARD_COLUMNS = (
    *_V2_CARD_COLUMNS,
    "available_balance_minor",
    "frozen_balance_minor",
    "balance_checked_at",
    "ledger_updated_at",
    "yika_status",
)
_POOL_COLUMNS = ("pool_name", "minimum_balance_minor")
YIKA_CARD_STATUSES = (
    "UNKNOWN",
    "PENDING",
    "ACTIVE",
    "FROZEN",
    "CANCELED",
    "FAILED",
)
YIKA_OPERATION_TYPES = (
    "OPEN_CARD",
    "RECHARGE",
    "REFUND",
    "FREEZE",
    "UNFREEZE",
    "LIMIT_UPDATE",
)
YIKA_OPERATION_STATUSES = (
    "QUEUED",
    "UNCERTAIN",
    "PENDING",
    "SUCCEEDED",
    "FAILED",
    "MANUAL_REVIEW",
)
_ACTIVE_YIKA_OPERATION_STATUSES = (
    "QUEUED",
    "UNCERTAIN",
    "PENDING",
    "MANUAL_REVIEW",
)
_V3_YIKA_OPERATION_COLUMNS = (
    "operation_id",
    "idempotency_key",
    "operation_type",
    "card_id",
    "status",
    "attempt_count",
    "provider_order_id",
    "provider_request_id",
    "amount_minor",
    "card_bin_code",
    "per_transaction_limit_minor",
    "daily_limit_minor",
    "monthly_limit_minor",
    "accepted_at",
    "created_at",
    "updated_at",
)
_YIKA_OPERATION_COLUMNS = (
    *_V3_YIKA_OPERATION_COLUMNS[:10],
    "card_alias",
    "cardholder_first_name",
    "cardholder_last_name",
    "queued_at",
    *_V3_YIKA_OPERATION_COLUMNS[10:],
)


def identifier_has_sensitive_shape(value: object) -> bool:
    """Detect card or credential material disguised as an opaque identifier."""

    if type(value) is not str:
        return False
    folded = value.casefold()
    if (
        folded.startswith((_CREDENTIAL_PREFIXES + _CREDENTIAL_VALUE_PREFIXES))
        or _CREDENTIAL_LABEL_RE.match(value)
        or _JWT_SHAPE_RE.fullmatch(value)
    ):
        return True

    compact = re.sub(r"[\s._:=\-]", "", value)
    if compact.isascii() and compact.isdecimal() and len(compact) in (3, 4):
        return True
    return 12 <= len(compact) <= 19 and _luhn_valid(compact)


def _luhn_valid(digits: str) -> bool:
    if not digits.isascii() or not digits.isdecimal():
        return False
    total = 0
    parity = len(digits) % 2
    for index, character in enumerate(digits):
        digit = int(character)
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


class MinimalCardPoolError(RuntimeError):
    """Base error for the minimal owner module."""


class ValidationError(MinimalCardPoolError):
    """Input does not satisfy the minimal contract."""


class NotFoundError(MinimalCardPoolError):
    """An internal card or pool identifier does not exist."""


class ConflictError(MinimalCardPoolError):
    """A conditional mutation cannot be applied safely."""


class SchemaError(MinimalCardPoolError):
    """The database is not the isolated minimal schema."""


class OperationUncertain(MinimalCardPoolError):
    """A SQLite commit or rollback outcome cannot be proved."""


@dataclass(frozen=True, slots=True, repr=False)
class CardRecord:
    card_id: str
    pool_name: str
    balance_minor: Optional[int]
    currency: str
    success_count: int
    failure_count: int
    total_use_count: int
    use_limit: Optional[int]
    failure_limit: Optional[int]
    occupied: bool
    enabled: bool
    created_at: str
    updated_at: str
    occupied_at: Optional[str]
    processing_order_ref: Optional[str]
    card_lock_ref: Optional[str]
    result_pool_name: Optional[str]
    result_order_ref: Optional[str]
    result_lock_ref: Optional[str]
    result_outcome: Optional[str]
    available_balance_minor: Optional[int]
    frozen_balance_minor: Optional[int]
    balance_checked_at: Optional[str]
    ledger_updated_at: Optional[str]
    yika_status: str
    balance_fresh: bool
    eligible: bool


@dataclass(frozen=True, slots=True, repr=False)
class CardLock:
    card_id: str
    card_lock_ref: str
    category: str


@dataclass(frozen=True, slots=True, repr=False)
class OutcomeReceipt:
    card_id: str
    card_lock_ref: str
    outcome: str
    counted: bool


@dataclass(frozen=True, slots=True)
class PoolRecord:
    pool_name: str
    minimum_balance_minor: Optional[int]
    total_count: int
    eligible_count: int


@dataclass(frozen=True, slots=True, repr=False)
class YikaOperationRecord:
    operation_id: str
    idempotency_key: str
    operation_type: str
    card_id: Optional[str]
    status: str
    attempt_count: int
    provider_order_id: Optional[str]
    provider_request_id: Optional[str]
    amount_minor: Optional[int]
    card_bin_code: Optional[str]
    card_alias: Optional[str]
    cardholder_first_name: Optional[str]
    cardholder_last_name: Optional[str]
    queued_at: Optional[str]
    per_transaction_limit_minor: Optional[int]
    daily_limit_minor: Optional[int]
    monthly_limit_minor: Optional[int]
    accepted_at: Optional[str]
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True, repr=False)
class YikaOperationCreation:
    operation: YikaOperationRecord
    created: bool


class MinimalCardPool:
    """Transactional access to the isolated three-table SQLite model."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        now: Callable[[], str] | None = None,
    ) -> None:
        self._connection = connection
        self._now = now or self._utc_now
        self._closed = False
        self._unusable_reason: Optional[str] = None

    @classmethod
    def open(
        cls,
        database: str | Path = ":memory:",
        *,
        now: Callable[[], str] | None = None,
    ) -> "MinimalCardPool":
        connection = sqlite3.connect(
            str(database),
            isolation_level=None,
            timeout=5.0,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        domain = cls(connection, now=now)
        try:
            domain._initialize()
        except BaseException:
            connection.close()
            raise
        return domain

    def __enter__(self) -> "MinimalCardPool":
        self._ensure_open()
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    @property
    def connection(self) -> sqlite3.Connection:
        self._ensure_open()
        return self._connection

    def assert_usable(self) -> None:
        """Fail before any provider I/O when persistence was poisoned."""

        self._ensure_open()

    def close(self) -> None:
        if not self._closed:
            self._connection.close()
            self._closed = True

    def _initialize(self) -> None:
        tables = self._table_names()
        version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
        if version == 0 and tables:
            raise SchemaError("database is not the isolated minimal schema")
        while version < SCHEMA_VERSION:
            if version == 1:
                self._validate_v1_schema()
            elif version == 2:
                self._validate_v2_schema()
            elif version == 3:
                self._validate_v3_schema()
            elif version != 0:
                raise SchemaError("minimal schema version is unsupported")
            self._apply_migration(version + 1)
            tables = self._table_names()
            version = int(
                self._connection.execute("PRAGMA user_version").fetchone()[0]
            )
        if tables != {"card_pools", "cards", "yika_card_operations"} or version != SCHEMA_VERSION:
            raise SchemaError("database is not the isolated minimal schema")
        self._validate_schema()

    def _apply_migration(self, version: int) -> None:
        path = MIGRATION_PATHS.get(version)
        if path is None:
            raise SchemaError("minimal schema migration is unavailable")
        try:
            self._connection.executescript(path.read_text(encoding="utf-8"))
        except (OSError, sqlite3.DatabaseError) as exc:
            if self._connection.in_transaction:
                self._connection.rollback()
            raise SchemaError("minimal schema migration failed") from exc

    def _validate_v1_schema(self) -> None:
        if self._table_names() != {"card_pools", "cards"}:
            raise SchemaError("v1 schema must contain exactly two tables")
        if self._column_names("card_pools") != _POOL_COLUMNS:
            raise SchemaError("v1 card_pools columns do not match")
        if self._column_names("cards") != _BASE_CARD_COLUMNS:
            raise SchemaError("v1 cards columns do not match")
        self._validate_pools()

    def _validate_v2_schema(self) -> None:
        if self._table_names() != {"card_pools", "cards"}:
            raise SchemaError("v2 schema must contain exactly two tables")
        if self._column_names("card_pools") != _POOL_COLUMNS:
            raise SchemaError("v2 card_pools columns do not match")
        if self._column_names("cards") != _V2_CARD_COLUMNS:
            raise SchemaError("v2 cards columns do not match")
        self._validate_pools()

    def _validate_v3_schema(self) -> None:
        if self._table_names() != {"card_pools", "cards", "yika_card_operations"}:
            raise SchemaError("v3 schema must contain exactly three tables")
        if self._column_names("card_pools") != _POOL_COLUMNS:
            raise SchemaError("v3 card_pools columns do not match")
        if self._column_names("cards") != _CARD_COLUMNS:
            raise SchemaError("v3 cards columns do not match")
        if (
            self._column_names("yika_card_operations")
            != _V3_YIKA_OPERATION_COLUMNS
        ):
            raise SchemaError("v3 YIKA operation columns do not match")
        self._validate_unique_indexes(include_queued=False)
        self._validate_pools()

    def _validate_schema(self) -> None:
        if self._table_names() != {"card_pools", "cards", "yika_card_operations"}:
            raise SchemaError("minimal schema must contain exactly three tables")
        if self._column_names("card_pools") != _POOL_COLUMNS:
            raise SchemaError("card_pools columns do not match the minimal schema")
        if self._column_names("cards") != _CARD_COLUMNS:
            raise SchemaError("cards columns do not match the minimal schema")
        if self._column_names("yika_card_operations") != _YIKA_OPERATION_COLUMNS:
            raise SchemaError("YIKA operation columns do not match the minimal schema")
        if (
            int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            != SCHEMA_VERSION
        ):
            raise SchemaError("minimal schema version does not match")
        self._validate_unique_indexes()
        self._validate_pools()
        self._validate_persisted_identifiers()
        invalid_state = self._connection.execute(
            """
            SELECT 1 FROM cards
            WHERE
                (occupied = 0 AND (
                    occupied_at IS NOT NULL
                    OR processing_order_ref IS NOT NULL
                    OR card_lock_ref IS NOT NULL
                ))
                OR (occupied = 1 AND (
                    occupied_at IS NULL
                    OR processing_order_ref IS NULL
                    OR card_lock_ref IS NULL
                ))
                OR (
                    (result_order_ref IS NULL)
                    <> (result_lock_ref IS NULL)
                )
                OR (
                    (result_order_ref IS NULL)
                    <> (result_pool_name IS NULL)
                )
                OR (
                    (result_order_ref IS NULL)
                    <> (result_outcome IS NULL)
                )
                OR (
                    result_outcome IS NOT NULL
                    AND result_outcome NOT IN (
                        'success', 'card_failure', 'session_failure',
                        'provider_failure', 'unknown'
                    )
                )
                OR (
                    result_pool_name IS NOT NULL
                    AND result_pool_name NOT IN ('plus', 'pro_5x', 'pro_20x')
                )
            LIMIT 1
            """
        ).fetchone()
        if invalid_state is not None:
            raise SchemaError("card occupancy state is inconsistent")
        invalid_operation = self._connection.execute(
            """
            SELECT 1 FROM yika_card_operations
            WHERE operation_type NOT IN (
                    'OPEN_CARD', 'RECHARGE', 'REFUND',
                    'FREEZE', 'UNFREEZE', 'LIMIT_UPDATE'
                )
               OR status NOT IN (
                    'QUEUED', 'UNCERTAIN', 'PENDING', 'SUCCEEDED',
                    'FAILED', 'MANUAL_REVIEW'
                )
               OR (
                    (status = 'QUEUED' AND attempt_count <> 0)
                    OR (status <> 'QUEUED' AND attempt_count NOT IN (1, 2))
               )
            LIMIT 1
            """
        ).fetchone()
        if invalid_operation is not None:
            raise SchemaError("YIKA operation state is inconsistent")

    def _validate_persisted_identifiers(self) -> None:
        try:
            for row in self._connection.execute(
                """
                SELECT card_id, processing_order_ref, card_lock_ref,
                       result_order_ref, result_lock_ref
                FROM cards
                """
            ).fetchall():
                self._card_id(row["card_id"], provider_assigned=True)
                self._optional_opaque_ref(
                    row["processing_order_ref"], "processing_order_ref"
                )
                self._optional_opaque_ref(row["card_lock_ref"], "card_lock_ref")
                self._optional_opaque_ref(
                    row["result_order_ref"], "result_order_ref"
                )
                self._optional_opaque_ref(row["result_lock_ref"], "result_lock_ref")

            for row in self._connection.execute(
                """
                SELECT operation_id, idempotency_key, card_id,
                       provider_order_id, provider_request_id, card_bin_code,
                       card_alias, cardholder_first_name, cardholder_last_name,
                       queued_at
                FROM yika_card_operations
                """
            ).fetchall():
                self._operation_id(row["operation_id"])
                self._idempotency_key(row["idempotency_key"])
                if row["card_id"] is not None:
                    self._card_id(row["card_id"], provider_assigned=True)
                self._optional_opaque_ref(
                    row["provider_order_id"], "provider_order_id"
                )
                self._optional_opaque_ref(
                    row["provider_request_id"], "provider_request_id"
                )
                self._optional_card_bin_code(row["card_bin_code"])
                if row["card_alias"] is not None:
                    self._card_alias(row["card_alias"])
                if row["cardholder_first_name"] is not None:
                    self._cardholder_name(
                        row["cardholder_first_name"], "cardholder_first_name"
                    )
                if row["cardholder_last_name"] is not None:
                    self._cardholder_name(
                        row["cardholder_last_name"], "cardholder_last_name"
                    )
                self._optional_timestamp(row["queued_at"], "queued_at")
        except ValidationError:
            raise SchemaError("persisted identifier boundary is invalid") from None

    def _validate_unique_indexes(self, *, include_queued: bool = True) -> None:
        active_statuses = (
            "'QUEUED', 'UNCERTAIN', 'PENDING', 'MANUAL_REVIEW'"
            if include_queued
            else "'UNCERTAIN', 'PENDING', 'MANUAL_REVIEW'"
        )
        named = {
            "ux_cards_current_order": (
                "cards",
                ("processing_order_ref",),
                "CREATE UNIQUE INDEX ux_cards_current_order "
                "ON cards(processing_order_ref) "
                "WHERE processing_order_ref IS NOT NULL",
            ),
            "ux_cards_current_lock": (
                "cards",
                ("card_lock_ref",),
                "CREATE UNIQUE INDEX ux_cards_current_lock "
                "ON cards(card_lock_ref) WHERE card_lock_ref IS NOT NULL",
            ),
            "ux_cards_result_order": (
                "cards",
                ("result_order_ref",),
                "CREATE UNIQUE INDEX ux_cards_result_order "
                "ON cards(result_order_ref) WHERE result_order_ref IS NOT NULL",
            ),
            "ux_cards_result_lock": (
                "cards",
                ("result_lock_ref",),
                "CREATE UNIQUE INDEX ux_cards_result_lock "
                "ON cards(result_lock_ref) WHERE result_lock_ref IS NOT NULL",
            ),
            "ux_yika_card_operations_active_card": (
                "yika_card_operations",
                ("card_id",),
                "CREATE UNIQUE INDEX ux_yika_card_operations_active_card "
                "ON yika_card_operations(card_id) WHERE card_id IS NOT NULL "
                f"AND status IN ({active_statuses})",
            ),
            "ux_yika_card_operations_provider_order": (
                "yika_card_operations",
                ("provider_order_id",),
                "CREATE UNIQUE INDEX ux_yika_card_operations_provider_order "
                "ON yika_card_operations(provider_order_id) "
                "WHERE provider_order_id IS NOT NULL",
            ),
        }
        for name, (table, columns, expected_sql) in named.items():
            rows = {
                str(row["name"]): row
                for row in self._connection.execute(
                    f"PRAGMA index_list({table})"
                ).fetchall()
            }
            row = rows.get(name)
            if row is None or int(row["unique"]) != 1 or int(row["partial"]) != 1:
                raise SchemaError("required unique index is missing")
            observed_columns = tuple(
                str(item["name"])
                for item in self._connection.execute(
                    f"PRAGMA index_info({name})"
                ).fetchall()
            )
            schema_row = self._connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type = 'index' AND name = ?",
                (name,),
            ).fetchone()
            observed_sql = None if schema_row is None else schema_row["sql"]
            if (
                observed_columns != columns
                or type(observed_sql) is not str
                or self._normalize_sql(observed_sql)
                != self._normalize_sql(expected_sql)
            ):
                raise SchemaError("required unique index does not match")

        automatic = {
            "cards": {
                (("card_id",), "pk"),
            },
            "yika_card_operations": {
                (("operation_id",), "pk"),
                (("idempotency_key",), "u"),
            },
        }
        for table, required in automatic.items():
            observed: set[tuple[tuple[str, ...], str]] = set()
            for row in self._connection.execute(
                f"PRAGMA index_list({table})"
            ).fetchall():
                if int(row["unique"]) != 1 or int(row["partial"]) != 0:
                    continue
                columns = tuple(
                    str(item["name"])
                    for item in self._connection.execute(
                        f"PRAGMA index_info({row['name']})"
                    ).fetchall()
                )
                observed.add((columns, str(row["origin"])))
            if not required.issubset(observed):
                raise SchemaError("required identity index is missing")

    @staticmethod
    def _normalize_sql(value: str) -> str:
        return " ".join(value.split())

    def _validate_pools(self) -> None:
        pools = self._connection.execute(
            "SELECT pool_name, minimum_balance_minor FROM card_pools"
        ).fetchall()
        observed = {row["pool_name"]: row["minimum_balance_minor"] for row in pools}
        if set(observed) != set(POOL_NAMES):
            raise SchemaError("minimal schema must seed exactly four pools")
        if observed[POOL_PUBLIC] is not None:
            raise SchemaError("public pool must not have a balance floor")
        if any(observed[name] is None or observed[name] < 0 for name in CATEGORY_POOLS):
            raise SchemaError("classified pools require nonnegative balance floors")
        if self._connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise SchemaError("minimal schema foreign keys are inconsistent")

    def _table_names(self) -> set[str]:
        rows = self._connection.execute(
            """
            SELECT name FROM sqlite_schema
            WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            """
        ).fetchall()
        return {str(row["name"]) for row in rows}

    def _column_names(self, table: str) -> tuple[str, ...]:
        rows = self._connection.execute(f"PRAGMA table_info({table})").fetchall()
        return tuple(str(row["name"]) for row in rows)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._ensure_open()
        connection = self._connection
        if connection.in_transaction:
            raise ConflictError("nested transactions are not supported")
        try:
            connection.execute("BEGIN IMMEDIATE")
        except BaseException as exc:
            self._rollback_or_poison(connection, exc, commit_started=False)
            self._raise_precommit_failure(exc)
        try:
            yield
        except BaseException as exc:
            self._rollback_or_poison(connection, exc, commit_started=False)
            self._raise_precommit_failure(exc)
        else:
            try:
                connection.commit()
            except BaseException as exc:
                self._rollback_or_poison(connection, exc, commit_started=True)
                self._raise_precommit_failure(exc)

    def _rollback_or_poison(
        self,
        connection: sqlite3.Connection,
        original: BaseException,
        *,
        commit_started: bool,
    ) -> None:
        try:
            in_transaction = connection.in_transaction
        except BaseException as state_error:
            self._poison(
                "transaction state could not be inspected",
                state_error,
            )
        if not in_transaction:
            if commit_started:
                self._poison("commit outcome is uncertain", original)
            return
        try:
            connection.rollback()
        except BaseException as rollback_error:
            self._poison("transaction rollback failed", rollback_error)
        try:
            rollback_complete = not connection.in_transaction
        except BaseException as state_error:
            self._poison("rollback state could not be inspected", state_error)
        if not rollback_complete:
            self._poison("rollback left a transaction active", original)

    def _poison(self, reason: str, cause: BaseException) -> None:
        self._unusable_reason = reason
        raise OperationUncertain(
            "SQLite transaction outcome is uncertain; domain is unusable"
        ) from cause

    @staticmethod
    def _raise_precommit_failure(original: BaseException) -> None:
        if isinstance(original, MinimalCardPoolError):
            raise original
        if isinstance(original, sqlite3.IntegrityError):
            raise ConflictError(
                "SQLite constraint rejected transaction"
            ) from original
        if isinstance(original, sqlite3.DatabaseError):
            raise MinimalCardPoolError(
                "SQLite transaction failed before commit"
            ) from original
        raise original

    @staticmethod
    def _utc_now() -> str:
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )

    def register_card(
        self,
        card_id: str,
        *,
        pool_name: Optional[str] = None,
        balance_minor: Optional[int] = None,
        currency: str = "USD",
        success_count: int = 0,
        failure_count: int = 0,
        total_use_count: int = 0,
        use_limit: Optional[int] = None,
        failure_limit: Optional[int] = None,
        occupied: bool = False,
        enabled: Optional[bool] = None,
        available_balance_minor: Optional[int] = None,
        frozen_balance_minor: Optional[int] = None,
        balance_checked_at: Optional[str] = None,
        ledger_updated_at: Optional[str] = None,
        yika_status: str = "UNKNOWN",
        _provider_assigned: bool = False,
    ) -> CardRecord:
        if type(_provider_assigned) is not bool:
            raise ValidationError("provider card identifier flag is invalid")
        card_id = self._card_id(card_id, provider_assigned=_provider_assigned)
        explicit_pool = pool_name is not None
        if pool_name is None:
            pool_name = POOL_PUBLIC
        pool_name = self._pool_name(pool_name)
        balance_minor = self._optional_nonnegative(balance_minor, "balance_minor")
        currency = self._currency(currency)
        success_count = self._nonnegative(success_count, "success_count")
        failure_count = self._nonnegative(failure_count, "failure_count")
        total_use_count = self._nonnegative(total_use_count, "total_use_count")
        if total_use_count != success_count + failure_count:
            raise ValidationError("total_use_count must equal success plus failure")
        use_limit = self._optional_nonnegative(use_limit, "use_limit")
        failure_limit = self._optional_nonnegative(
            failure_limit, "failure_limit"
        )
        occupied = self._boolean(occupied, "occupied")
        if enabled is None:
            enabled = explicit_pool and pool_name != POOL_PUBLIC
        enabled = self._boolean(enabled, "enabled")
        available_balance_minor = self._optional_nonnegative(
            available_balance_minor, "available_balance_minor"
        )
        frozen_balance_minor = self._optional_nonnegative(
            frozen_balance_minor, "frozen_balance_minor"
        )
        if (
            balance_minor is not None
            and available_balance_minor is None
            and frozen_balance_minor is None
        ):
            # Backward-compatible synthetic registration for offline owner
            # tests. Production synchronization registers without a balance.
            available_balance_minor = balance_minor
            frozen_balance_minor = 0
            if balance_checked_at is None:
                balance_checked_at = self._current_time()[0]
            if yika_status == "UNKNOWN":
                yika_status = "ACTIVE"
        self._validate_balance_parts(
            balance_minor,
            available_balance_minor,
            frozen_balance_minor,
        )
        balance_checked_at = self._optional_timestamp(
            balance_checked_at, "balance_checked_at"
        )
        ledger_updated_at = self._optional_timestamp(
            ledger_updated_at, "ledger_updated_at"
        )
        if balance_checked_at is not None and balance_minor is None:
            raise ValidationError("balance timestamp requires complete balances")
        yika_status = self._yika_card_status(yika_status)
        try:
            with self._transaction():
                now, _now_value = self._current_time()
                if occupied:
                    legacy_token = secrets.token_hex(16)
                    processing_order_ref = f"legacy_order_{legacy_token}"
                    card_lock_ref = f"legacy_lock_{legacy_token}"
                    occupied_at = now
                else:
                    processing_order_ref = None
                    card_lock_ref = None
                    occupied_at = None
                self._connection.execute(
                    """
                    INSERT INTO cards(
                        card_id, pool_name, balance_minor, currency,
                        success_count, failure_count, total_use_count,
                        use_limit, failure_limit, occupied, enabled,
                        created_at, updated_at, occupied_at,
                        processing_order_ref, card_lock_ref,
                        result_pool_name, result_order_ref,
                        result_lock_ref, result_outcome,
                        available_balance_minor, frozen_balance_minor,
                        balance_checked_at, ledger_updated_at, yika_status
                    ) VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        card_id,
                        pool_name,
                        balance_minor,
                        currency,
                        success_count,
                        failure_count,
                        total_use_count,
                        use_limit,
                        failure_limit,
                        int(occupied),
                        int(enabled),
                        now,
                        now,
                        occupied_at,
                        processing_order_ref,
                        card_lock_ref,
                        None,
                        None,
                        None,
                        None,
                        available_balance_minor,
                        frozen_balance_minor,
                        balance_checked_at,
                        ledger_updated_at,
                        yika_status,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("card_id already exists or data is invalid") from exc
        return self.get_card(card_id)

    def get_card(self, card_id: str) -> CardRecord:
        self._ensure_open()
        card_id = self._card_id(card_id, provider_assigned=True)
        cutoff = self._fresh_cutoff()
        row = self._connection.execute(
            self._card_select_sql() + " WHERE c.card_id = ?",
            (card_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError("card does not exist")
        return self._card_from_row(row, cutoff)

    def list_cards(self, pool_name: str) -> list[CardRecord]:
        self._ensure_open()
        pool_name = self._pool_name(pool_name)
        cutoff = self._fresh_cutoff()
        rows = self._connection.execute(
            self._card_select_sql()
            + " WHERE c.pool_name = ? ORDER BY c.card_id COLLATE BINARY",
            (pool_name,),
        ).fetchall()
        return [self._card_from_row(row, cutoff) for row in rows]

    def list_all_cards(self) -> list[CardRecord]:
        self._ensure_open()
        cutoff = self._fresh_cutoff()
        rows = self._connection.execute(
            self._card_select_sql() + " ORDER BY c.card_id COLLATE BINARY"
        ).fetchall()
        return [self._card_from_row(row, cutoff) for row in rows]

    def list_eligible_cards(self, pool_name: str) -> list[CardRecord]:
        self._ensure_open()
        pool_name = self._pool_name(pool_name, classified_only=True)
        cutoff = self._fresh_cutoff()
        rows = self._connection.execute(
            self._card_select_sql()
            + " WHERE c.pool_name = ? AND "
            + self._eligibility_sql()
            + " ORDER BY c.card_id COLLATE BINARY",
            (pool_name,),
        ).fetchall()
        return [self._card_from_row(row, cutoff) for row in rows]

    def list_pools(self) -> list[PoolRecord]:
        self._ensure_open()
        cutoff = self._fresh_cutoff()
        rows = self._connection.execute(
            """
            SELECT
                p.pool_name,
                p.minimum_balance_minor,
                COUNT(c.card_id) AS total_count,
                COALESCE(SUM(CASE WHEN
            """
            + self._eligibility_sql()
            + """
                THEN 1 ELSE 0 END), 0) AS eligible_count
            FROM card_pools AS p
            LEFT JOIN cards AS c ON c.pool_name = p.pool_name
            GROUP BY p.pool_name, p.minimum_balance_minor
            ORDER BY CASE p.pool_name
                WHEN 'public' THEN 0
                WHEN 'plus' THEN 1
                WHEN 'pro_5x' THEN 2
                WHEN 'pro_20x' THEN 3
            END
            """,
        ).fetchall()
        return [
            PoolRecord(
                pool_name=str(row["pool_name"]),
                minimum_balance_minor=row["minimum_balance_minor"],
                total_count=int(row["total_count"]),
                eligible_count=int(row["eligible_count"]),
            )
            for row in rows
        ]

    def eligible_count(self, pool_name: str) -> int:
        self._ensure_open()
        pool_name = self._pool_name(pool_name)
        if pool_name == POOL_PUBLIC:
            return 0
        return sum(1 for _card in self.list_eligible_cards(pool_name))

    def set_minimum_balance(
        self, pool_name: str, minimum_balance_minor: int
    ) -> PoolRecord:
        pool_name = self._pool_name(pool_name, classified_only=True)
        minimum_balance_minor = self._nonnegative(
            minimum_balance_minor, "minimum_balance_minor"
        )
        with self._transaction():
            self._connection.execute(
                """
                UPDATE card_pools SET minimum_balance_minor = ?
                WHERE pool_name = ?
                """,
                (minimum_balance_minor, pool_name),
            )
        return self._pool_record(pool_name)

    def set_balance(
        self,
        card_id: str,
        balance_minor: Optional[int],
        *,
        currency: Optional[str] = None,
    ) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        balance_minor = self._optional_nonnegative(balance_minor, "balance_minor")
        normalized_currency = None if currency is None else self._currency(currency)
        now = self._now()
        with self._transaction():
            if normalized_currency is None:
                cursor = self._connection.execute(
                    """
                    UPDATE cards
                    SET balance_minor = ?, available_balance_minor = NULL,
                        frozen_balance_minor = NULL, balance_checked_at = NULL,
                        updated_at = ?
                    WHERE card_id = ?
                    """,
                    (balance_minor, now, card_id),
                )
            else:
                cursor = self._connection.execute(
                    """
                    UPDATE cards
                    SET balance_minor = ?, currency = ?,
                        available_balance_minor = NULL,
                        frozen_balance_minor = NULL, balance_checked_at = NULL,
                        updated_at = ?
                    WHERE card_id = ?
                    """,
                    (balance_minor, normalized_currency, now, card_id),
                )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def apply_yika_balance(
        self,
        card_id: str,
        *,
        balance_minor: int,
        available_balance_minor: int,
        frozen_balance_minor: int,
        currency: str,
        ledger_updated_at: str,
        yika_status: Optional[str] = None,
    ) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        balance_minor = self._nonnegative(balance_minor, "balance_minor")
        available_balance_minor = self._nonnegative(
            available_balance_minor, "available_balance_minor"
        )
        frozen_balance_minor = self._nonnegative(
            frozen_balance_minor, "frozen_balance_minor"
        )
        self._validate_balance_parts(
            balance_minor, available_balance_minor, frozen_balance_minor
        )
        currency = self._currency(currency)
        ledger_updated_at = self._optional_timestamp(
            ledger_updated_at, "ledger_updated_at"
        )
        assert ledger_updated_at is not None
        normalized_status = (
            None if yika_status is None else self._yika_card_status(yika_status)
        )
        checked_at, _checked = self._current_time()
        with self._transaction():
            if normalized_status is None:
                cursor = self._connection.execute(
                    """
                    UPDATE cards
                    SET balance_minor = ?, available_balance_minor = ?,
                        frozen_balance_minor = ?, currency = ?,
                        balance_checked_at = ?, ledger_updated_at = ?,
                        updated_at = ?
                    WHERE card_id = ?
                    """,
                    (
                        balance_minor,
                        available_balance_minor,
                        frozen_balance_minor,
                        currency,
                        checked_at,
                        ledger_updated_at,
                        checked_at,
                        card_id,
                    ),
                )
            else:
                cursor = self._connection.execute(
                    """
                    UPDATE cards
                    SET balance_minor = ?, available_balance_minor = ?,
                        frozen_balance_minor = ?, currency = ?,
                        balance_checked_at = CASE
                            WHEN ? IN ('UNKNOWN', 'FROZEN', 'CANCELED', 'FAILED')
                                THEN NULL
                            ELSE ?
                        END,
                        ledger_updated_at = ?,
                        yika_status = ?,
                        enabled = CASE
                            WHEN ? IN ('UNKNOWN', 'FROZEN', 'CANCELED', 'FAILED') THEN 0
                            ELSE enabled
                        END,
                        updated_at = ?
                    WHERE card_id = ?
                    """,
                    (
                        balance_minor,
                        available_balance_minor,
                        frozen_balance_minor,
                        currency,
                        normalized_status,
                        checked_at,
                        ledger_updated_at,
                        normalized_status,
                        normalized_status,
                        checked_at,
                        card_id,
                    ),
                )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def mark_balance_stale(self, card_id: str) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        with self._transaction():
            cursor = self._connection.execute(
                """
                UPDATE cards SET balance_checked_at = NULL, updated_at = ?
                WHERE card_id = ?
                """,
                (self._now(), card_id),
            )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def sync_yika_card(
        self,
        card_id: str,
        *,
        yika_status: str,
        currency: str = "USD",
    ) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        yika_status = self._yika_card_status(yika_status)
        currency = self._currency(currency)
        try:
            existing = self.get_card(card_id)
        except NotFoundError:
            return self.register_card(
                card_id,
                pool_name=POOL_PUBLIC,
                currency=currency,
                enabled=False,
                yika_status=yika_status,
                _provider_assigned=True,
            )
        with self._transaction():
            cursor = self._connection.execute(
                """
                UPDATE cards
                SET yika_status = ?, currency = ?,
                    balance_checked_at = CASE
                        WHEN ? IN ('UNKNOWN', 'FROZEN', 'CANCELED', 'FAILED')
                            THEN NULL
                        ELSE balance_checked_at
                    END,
                    enabled = CASE
                        WHEN ? IN ('UNKNOWN', 'FROZEN', 'CANCELED', 'FAILED') THEN 0
                        ELSE enabled
                    END,
                    updated_at = ?
                WHERE card_id = ?
                """,
                (
                    yika_status,
                    currency,
                    yika_status,
                    yika_status,
                    self._now(),
                    existing.card_id,
                ),
            )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def set_yika_status(self, card_id: str, status: str) -> CardRecord:
        card = self.get_card(card_id)
        return self.sync_yika_card(
            card.card_id,
            yika_status=status,
            currency=card.currency,
        )

    def create_yika_operation(
        self,
        operation_type: str,
        idempotency_key: str,
        *,
        card_id: Optional[str] = None,
        amount_minor: Optional[int] = None,
        card_bin_code: Optional[str] = None,
        card_alias: Optional[str] = None,
        cardholder_first_name: Optional[str] = None,
        cardholder_last_name: Optional[str] = None,
        per_transaction_limit_minor: Optional[int] = None,
        daily_limit_minor: Optional[int] = None,
        monthly_limit_minor: Optional[int] = None,
    ) -> YikaOperationCreation:
        operation_type = self._yika_operation_type(operation_type)
        idempotency_key = self._idempotency_key(idempotency_key)
        card_id = (
            None
            if card_id is None
            else self._card_id(card_id, provider_assigned=True)
        )
        amount_minor = self._optional_nonnegative(amount_minor, "amount_minor")
        card_bin_code = self._optional_card_bin_code(card_bin_code)
        if operation_type == "OPEN_CARD":
            card_alias = self._card_alias(
                "Managed card" if card_alias is None else card_alias
            )
            cardholder_first_name = self._cardholder_name(
                "" if cardholder_first_name is None else cardholder_first_name,
                "cardholder_first_name",
            )
            cardholder_last_name = self._cardholder_name(
                "" if cardholder_last_name is None else cardholder_last_name,
                "cardholder_last_name",
            )
        elif any(
            value is not None
            for value in (
                card_alias,
                cardholder_first_name,
                cardholder_last_name,
            )
        ):
            raise ValidationError("cardholder fields are only valid for open card")
        per_transaction_limit_minor = self._optional_nonnegative(
            per_transaction_limit_minor, "per_transaction_limit_minor"
        )
        daily_limit_minor = self._optional_nonnegative(
            daily_limit_minor, "daily_limit_minor"
        )
        monthly_limit_minor = self._optional_nonnegative(
            monthly_limit_minor, "monthly_limit_minor"
        )
        parameters = (
            card_id,
            amount_minor,
            card_bin_code,
            card_alias,
            cardholder_first_name,
            cardholder_last_name,
            per_transaction_limit_minor,
            daily_limit_minor,
            monthly_limit_minor,
        )
        self._validate_yika_operation_parameters(operation_type, *parameters)

        with self._transaction():
            existing = self._connection.execute(
                "SELECT * FROM yika_card_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                record = self._yika_operation_from_row(existing)
                if (record.operation_type, *self._operation_parameters(record)) != (
                    operation_type,
                    *parameters,
                ):
                    raise ConflictError("idempotency key belongs to another operation")
                return YikaOperationCreation(record, False)

            if card_id is not None:
                card = self._connection.execute(
                    "SELECT occupied FROM cards WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                if card is None:
                    raise NotFoundError("card does not exist")
                if bool(card["occupied"]):
                    raise ConflictError("occupied card cannot start a YIKA operation")

            now, _parsed_now = self._current_time()
            operation_id = "yop_" + secrets.token_hex(24)
            try:
                # Attempts are reserved durably before provider I/O. A crash
                # may consume a reservation, but can never create a third send.
                self._connection.execute(
                    """
                    INSERT INTO yika_card_operations(
                        operation_id, idempotency_key, operation_type, card_id,
                        status, attempt_count, provider_order_id,
                        provider_request_id, amount_minor, card_bin_code,
                        card_alias, cardholder_first_name, cardholder_last_name,
                        queued_at, per_transaction_limit_minor, daily_limit_minor,
                        monthly_limit_minor, accepted_at, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, 'UNCERTAIN', 1, NULL, NULL,
                        ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?
                    )
                    """,
                    (
                        operation_id,
                        idempotency_key,
                        operation_type,
                        card_id,
                        amount_minor,
                        card_bin_code,
                        card_alias,
                        cardholder_first_name,
                        cardholder_last_name,
                        per_transaction_limit_minor,
                        daily_limit_minor,
                        monthly_limit_minor,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("YIKA operation conflicts with active state") from exc
        return YikaOperationCreation(self.get_yika_operation(operation_id), True)

    def create_yika_open_operations_batch(
        self,
        requests: Sequence[
            tuple[str, Optional[int], str, str, str, str]
        ],
    ) -> tuple[YikaOperationRecord, ...]:
        if isinstance(requests, (str, bytes)) or not 1 <= len(requests) <= 100:
            raise ValidationError("open-card batch size is invalid")
        normalized: list[tuple[str, Optional[int], str, str, str, str]] = []
        seen_keys: set[str] = set()
        for item in requests:
            if type(item) is not tuple or len(item) != 6:
                raise ValidationError("open-card batch item is invalid")
            (
                idempotency_key,
                amount_minor,
                card_bin_code,
                card_alias,
                cardholder_first_name,
                cardholder_last_name,
            ) = item
            idempotency_key = self._idempotency_key(idempotency_key)
            if idempotency_key in seen_keys:
                raise ValidationError("open-card batch keys must be unique")
            seen_keys.add(idempotency_key)
            amount_minor = self._optional_nonnegative(
                amount_minor, "amount_minor"
            )
            card_bin_code = self._optional_card_bin_code(card_bin_code)
            assert card_bin_code is not None
            card_alias = self._card_alias(card_alias)
            cardholder_first_name = self._cardholder_name(
                cardholder_first_name, "cardholder_first_name"
            )
            cardholder_last_name = self._cardholder_name(
                cardholder_last_name, "cardholder_last_name"
            )
            normalized.append(
                (
                    idempotency_key,
                    amount_minor,
                    card_bin_code,
                    card_alias,
                    cardholder_first_name,
                    cardholder_last_name,
                )
            )

        operation_ids: list[str] = []
        _now_text, parsed_now = self._current_time()
        with self._transaction():
            latest_row = self._connection.execute(
                "SELECT MAX(queued_at) AS latest FROM yika_card_operations "
                "WHERE queued_at IS NOT NULL"
            ).fetchone()
            latest = (
                None
                if latest_row is None or latest_row["latest"] is None
                else self._parse_timestamp(latest_row["latest"], "queued_at")
            )
            queue_start = (
                parsed_now
                if latest is None or latest < parsed_now
                else latest + timedelta(microseconds=1)
            )
            placeholders = ",".join("?" for _item in normalized)
            if self._connection.execute(
                "SELECT 1 FROM yika_card_operations "
                f"WHERE idempotency_key IN ({placeholders}) LIMIT 1",
                tuple(item[0] for item in normalized),
            ).fetchone() is not None:
                raise ConflictError("open-card batch key already exists")
            for queue_index, (
                idempotency_key,
                amount_minor,
                card_bin_code,
                card_alias,
                cardholder_first_name,
                cardholder_last_name,
            ) in enumerate(normalized):
                queued_at = self._format_timestamp(
                    queue_start + timedelta(microseconds=queue_index)
                )
                operation_id = "yop_" + secrets.token_hex(24)
                operation_ids.append(operation_id)
                try:
                    self._connection.execute(
                        """
                        INSERT INTO yika_card_operations(
                            operation_id, idempotency_key, operation_type,
                            card_id, status, attempt_count,
                            provider_order_id, provider_request_id,
                            amount_minor, card_bin_code, card_alias,
                            cardholder_first_name, cardholder_last_name,
                            queued_at, per_transaction_limit_minor, daily_limit_minor,
                            monthly_limit_minor, accepted_at,
                            created_at, updated_at
                        ) VALUES (
                            ?, ?, 'OPEN_CARD', NULL, 'QUEUED', 0,
                            NULL, NULL, ?, ?, ?, ?, ?,
                            ?, NULL, NULL, NULL, NULL, ?, ?
                        )
                        """,
                        (
                            operation_id,
                            idempotency_key,
                            amount_minor,
                            card_bin_code,
                            card_alias,
                            cardholder_first_name,
                            cardholder_last_name,
                            queued_at,
                            queued_at,
                            queued_at,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ConflictError(
                        "open-card batch conflicts with active state"
                    ) from exc
        return tuple(self.get_yika_operation(value) for value in operation_ids)

    def claim_next_queued_yika_operation(self) -> Optional[YikaOperationRecord]:
        operation_id: Optional[str] = None
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT operation_id FROM yika_card_operations
                WHERE status = 'QUEUED' AND attempt_count = 0
                ORDER BY created_at, operation_id COLLATE BINARY
                LIMIT 1
                """
            ).fetchone()
            if row is not None:
                operation_id = self._operation_id(row["operation_id"])
                cursor = self._connection.execute(
                    """
                    UPDATE yika_card_operations
                    SET status = 'UNCERTAIN', attempt_count = 1,
                        updated_at = ?
                    WHERE operation_id = ?
                      AND status = 'QUEUED' AND attempt_count = 0
                    """,
                    (self._now(), operation_id),
                )
                if cursor.rowcount != 1:
                    raise ConflictError("queued YIKA operation was claimed")
        if operation_id is None:
            return None
        return self.get_yika_operation(operation_id)

    def prepare_next_queued_yika_retry(self) -> Optional[YikaOperationRecord]:
        """Reserve the one remaining send after a queued worker crash."""

        operation_id: Optional[str] = None
        with self._transaction():
            row = self._connection.execute(
                """
                SELECT operation_id FROM yika_card_operations
                WHERE operation_type = 'OPEN_CARD'
                  AND queued_at IS NOT NULL
                  AND status = 'UNCERTAIN' AND attempt_count = 1
                ORDER BY queued_at, operation_id COLLATE BINARY
                LIMIT 1
                """
            ).fetchone()
            if row is not None:
                operation_id = self._operation_id(row["operation_id"])
                cursor = self._connection.execute(
                    """
                    UPDATE yika_card_operations
                    SET attempt_count = 2, updated_at = ?
                    WHERE operation_id = ?
                      AND operation_type = 'OPEN_CARD'
                      AND queued_at IS NOT NULL
                      AND status = 'UNCERTAIN' AND attempt_count = 1
                    """,
                    (self._now(), operation_id),
                )
                if cursor.rowcount != 1:
                    raise ConflictError("queued YIKA retry was claimed")
        if operation_id is None:
            return None
        return self.get_yika_operation(operation_id)

    def prepare_yika_retry(self, operation_id: str) -> YikaOperationRecord:
        operation_id = self._operation_id(operation_id)
        blocked = False
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM yika_card_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("YIKA operation does not exist")
            operation = self._yika_operation_from_row(row)
            if operation.status != "UNCERTAIN" or operation.attempt_count != 1:
                raise ConflictError("YIKA operation cannot be retried")
            if operation.card_id is not None:
                card = self._connection.execute(
                    "SELECT occupied FROM cards WHERE card_id = ?",
                    (operation.card_id,),
                ).fetchone()
                if card is None:
                    raise NotFoundError("card does not exist")
                blocked = bool(card["occupied"])
            next_status = "MANUAL_REVIEW" if blocked else "UNCERTAIN"
            next_attempt = 1 if blocked else 2
            self._connection.execute(
                """
                UPDATE yika_card_operations
                SET status = ?, attempt_count = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (next_status, next_attempt, self._now(), operation_id),
            )
        if blocked:
            raise ConflictError("occupied card blocks the only YIKA retry")
        return self.get_yika_operation(operation_id)

    def apply_yika_operation_result(
        self,
        operation_id: str,
        status: str,
        *,
        provider_order_id: Optional[str],
        provider_request_id: Optional[str],
        accepted_at: Optional[str],
        opened_card_id: Optional[str] = None,
    ) -> YikaOperationRecord:
        operation_id = self._operation_id(operation_id)
        if status not in ("PENDING", "SUCCEEDED", "FAILED", "MANUAL_REVIEW"):
            raise ValidationError("provider operation status is invalid")
        provider_order_id = self._optional_opaque_ref(
            provider_order_id, "provider_order_id"
        )
        provider_request_id = self._optional_opaque_ref(
            provider_request_id, "provider_request_id"
        )
        accepted_at = self._optional_timestamp(accepted_at, "accepted_at")
        opened_card_id = (
            None
            if opened_card_id is None
            else self._card_id(opened_card_id, provider_assigned=True)
        )
        with self._transaction():
            row = self._connection.execute(
                "SELECT * FROM yika_card_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("YIKA operation does not exist")
            current = self._yika_operation_from_row(row)
            if current.status in ("SUCCEEDED", "FAILED"):
                if (
                    current.status != status
                    or current.provider_order_id != provider_order_id
                    or current.provider_request_id != provider_request_id
                ):
                    raise ConflictError("terminal YIKA result is immutable")
                return current
            if (
                current.provider_order_id is not None
                and provider_order_id != current.provider_order_id
            ):
                raise ConflictError("provider order identity changed")
            if current.operation_type == "OPEN_CARD" and status == "SUCCEEDED":
                if opened_card_id is None:
                    raise ValidationError("successful open result requires card_id")
            elif opened_card_id is not None:
                raise ValidationError("opened_card_id is only valid for open success")
            effective_status = (
                "MANUAL_REVIEW"
                if current.status == "MANUAL_REVIEW" and status == "PENDING"
                else status
            )
            try:
                self._connection.execute(
                    """
                    UPDATE yika_card_operations
                    SET status = ?, provider_order_id = ?,
                        provider_request_id = ?, accepted_at = ?,
                        card_id = COALESCE(?, card_id), updated_at = ?
                    WHERE operation_id = ?
                    """,
                    (
                        effective_status,
                        provider_order_id,
                        provider_request_id,
                        accepted_at,
                        opened_card_id,
                        self._now(),
                        operation_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("provider operation identity conflicts") from exc
        return self.get_yika_operation(operation_id)

    def mark_yika_operation_manual_review(
        self, operation_id: str
    ) -> YikaOperationRecord:
        operation_id = self._operation_id(operation_id)
        with self._transaction():
            cursor = self._connection.execute(
                """
                UPDATE yika_card_operations
                SET status = 'MANUAL_REVIEW', updated_at = ?
                WHERE operation_id = ?
                  AND status IN ('UNCERTAIN', 'PENDING', 'MANUAL_REVIEW')
                """,
                (self._now(), operation_id),
            )
            if cursor.rowcount != 1:
                if self._connection.execute(
                    "SELECT 1 FROM yika_card_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone() is None:
                    raise NotFoundError("YIKA operation does not exist")
                raise ConflictError("terminal YIKA operation cannot change")
        return self.get_yika_operation(operation_id)

    def get_yika_operation(self, operation_id: str) -> YikaOperationRecord:
        self._ensure_open()
        operation_id = self._operation_id(operation_id)
        row = self._connection.execute(
            "SELECT * FROM yika_card_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError("YIKA operation does not exist")
        return self._yika_operation_from_row(row)

    def list_yika_operations(
        self, status: Optional[str] = None
    ) -> list[YikaOperationRecord]:
        self._ensure_open()
        if status is None:
            rows = self._connection.execute(
                """
                SELECT * FROM yika_card_operations
                ORDER BY created_at DESC, operation_id COLLATE BINARY
                """
            ).fetchall()
        else:
            if status not in YIKA_OPERATION_STATUSES:
                raise ValidationError("YIKA operation status is invalid")
            rows = self._connection.execute(
                """
                SELECT * FROM yika_card_operations
                WHERE status = ?
                ORDER BY created_at DESC, operation_id COLLATE BINARY
                """,
                (status,),
            ).fetchall()
        return [self._yika_operation_from_row(row) for row in rows]

    def set_limits(
        self,
        card_id: str,
        *,
        use_limit: Optional[int],
        failure_limit: Optional[int],
    ) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        use_limit = self._optional_nonnegative(use_limit, "use_limit")
        failure_limit = self._optional_nonnegative(
            failure_limit, "failure_limit"
        )
        with self._transaction():
            cursor = self._connection.execute(
                """
                UPDATE cards
                SET use_limit = ?, failure_limit = ?, updated_at = ?
                WHERE card_id = ?
                """,
                (use_limit, failure_limit, self._now(), card_id),
            )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def set_enabled(self, card_id: str, enabled: bool) -> CardRecord:
        return self._set_flag(card_id, "enabled", enabled)

    def _set_flag(self, card_id: str, field: str, value: bool) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        value = self._boolean(value, field)
        if field != "enabled":
            raise ValidationError("unknown flag")
        with self._transaction():
            cursor = self._connection.execute(
                f"UPDATE cards SET {field} = ?, updated_at = ? WHERE card_id = ?",
                (int(value), self._now(), card_id),
            )
            self._require_updated(cursor)
        return self.get_card(card_id)

    def obtain_card(
        self,
        processing_order_ref: str,
        pool_name: str,
        current_lock_ref: Optional[str] = None,
    ) -> Optional[CardLock]:
        candidate_ids = self.order_candidate_card_ids(
            processing_order_ref,
            pool_name,
            current_lock_ref,
        )
        for card_id in candidate_ids:
            claimed = self.claim_candidate(
                processing_order_ref,
                pool_name,
                card_id,
                current_lock_ref,
            )
            if claimed is not None:
                return claimed
        return None

    def order_candidate_card_ids(
        self,
        processing_order_ref: str,
        pool_name: str,
        current_lock_ref: Optional[str] = None,
    ) -> tuple[str, ...]:
        """Return ordered stored-balance candidates without claiming a card."""

        processing_order_ref = self._order_ref(processing_order_ref)
        pool_name = self._pool_name(pool_name, classified_only=True)
        if current_lock_ref is not None:
            current_lock_ref = self._lock_ref(current_lock_ref)
        # The current/completed/candidate reads must share one snapshot.  With
        # three autocommit reads, another connection could claim the card after
        # the first read and before the candidate read, making a concurrent
        # replay of the same order incorrectly return no card.  This short
        # transaction performs no network I/O and is released before the
        # caller refreshes or claims a candidate.
        with self._transaction():
            current = self._connection.execute(
                """
                SELECT card_id, pool_name, card_lock_ref
                FROM cards WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if current is not None:
                if current["pool_name"] != pool_name:
                    raise ConflictError("order category does not match card pool")
                if (
                    current_lock_ref is not None
                    and current["card_lock_ref"] != current_lock_ref
                ):
                    raise ConflictError("current card lock does not match")
                return (
                    self._card_id(current["card_id"], provider_assigned=True),
                )

            completed = self._connection.execute(
                """
                SELECT card_id, result_pool_name, result_lock_ref
                FROM cards WHERE result_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if completed is not None:
                if completed["result_pool_name"] != pool_name:
                    raise ConflictError("order category does not match card pool")
                if (
                    current_lock_ref is not None
                    and completed["result_lock_ref"] != current_lock_ref
                ):
                    raise ConflictError("current card lock does not match")
                return (
                    self._card_id(completed["card_id"], provider_assigned=True),
                )

            if current_lock_ref is not None:
                raise ConflictError("current card lock has no matching claim")

            rows = self._connection.execute(
                """
                SELECT c.card_id
                FROM cards AS c
                JOIN card_pools AS p ON p.pool_name = c.pool_name
                WHERE c.pool_name = ? AND
                """
                + self._stored_candidate_sql()
                + """
                ORDER BY
                    c.success_count ASC,
                    c.failure_count ASC,
                    c.available_balance_minor DESC,
                    c.card_id COLLATE BINARY ASC
                """,
                (pool_name,),
            ).fetchall()
            return tuple(
                self._card_id(row["card_id"], provider_assigned=True)
                for row in rows
            )

    def claim_candidate(
        self,
        processing_order_ref: str,
        pool_name: str,
        card_id: str,
        current_lock_ref: Optional[str] = None,
    ) -> Optional[CardLock]:
        """Atomically claim the exact card after its live balance was saved."""

        processing_order_ref = self._order_ref(processing_order_ref)
        pool_name = self._pool_name(pool_name, classified_only=True)
        card_id = self._card_id(card_id, provider_assigned=True)
        if current_lock_ref is not None:
            current_lock_ref = self._lock_ref(current_lock_ref)
        with self._transaction():
            current = self._connection.execute(
                """
                SELECT card_id, pool_name, card_lock_ref
                FROM cards WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if current is not None:
                if current["pool_name"] != pool_name:
                    raise ConflictError("order category does not match card pool")
                if current["card_id"] != card_id:
                    raise ConflictError("order already holds a different card")
                if (
                    current_lock_ref is not None
                    and current["card_lock_ref"] != current_lock_ref
                ):
                    raise ConflictError("current card lock does not match")
                return CardLock(
                    card_id=card_id,
                    card_lock_ref=self._lock_ref(current["card_lock_ref"]),
                    category=pool_name,
                )

            completed = self._connection.execute(
                """
                SELECT card_id, result_pool_name, result_lock_ref
                FROM cards WHERE result_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if completed is not None:
                if completed["result_pool_name"] != pool_name:
                    raise ConflictError("order category does not match card pool")
                if completed["card_id"] != card_id:
                    raise ConflictError("order completed with a different card")
                if (
                    current_lock_ref is not None
                    and completed["result_lock_ref"] != current_lock_ref
                ):
                    raise ConflictError("current card lock does not match")
                return CardLock(
                    card_id=card_id,
                    card_lock_ref=self._lock_ref(completed["result_lock_ref"]),
                    category=pool_name,
                )

            if current_lock_ref is not None:
                raise ConflictError("current card lock has no matching claim")

            row = self._connection.execute(
                """
                SELECT c.card_id, c.pool_name
                FROM cards AS c
                JOIN card_pools AS p ON p.pool_name = c.pool_name
                WHERE c.card_id = ? AND c.pool_name = ? AND
                """
                + self._stored_candidate_sql(),
                (card_id, pool_name),
            ).fetchone()
            if row is None:
                return None

            actual_pool_name = self._pool_name(
                row["pool_name"], classified_only=True
            )
            card_lock_ref = "lock_" + secrets.token_hex(24)
            now, _now_value = self._current_time()
            try:
                cursor = self._connection.execute(
                    """
                    UPDATE cards
                    SET occupied = 1,
                        occupied_at = ?,
                        processing_order_ref = ?,
                        card_lock_ref = ?,
                        updated_at = ?
                    WHERE card_id = ? AND occupied = 0
                    """,
                    (
                        now,
                        processing_order_ref,
                        card_lock_ref,
                        now,
                        card_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError("card claim could not be created") from exc
            if cursor.rowcount != 1:
                raise ConflictError("card claim changed concurrently")
        return CardLock(
            card_id=card_id,
            card_lock_ref=card_lock_ref,
            category=actual_pool_name,
        )

    def record_outcome(
        self,
        processing_order_ref: str,
        card_lock_ref: str,
        outcome: str,
    ) -> OutcomeReceipt:
        processing_order_ref = self._order_ref(processing_order_ref)
        card_lock_ref = self._lock_ref(card_lock_ref)
        if type(outcome) is not str or outcome not in OUTCOMES:
            raise ValidationError("outcome is invalid")

        with self._transaction():
            completed = self._connection.execute(
                """
                SELECT card_id, result_lock_ref, result_outcome
                FROM cards WHERE result_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if completed is not None:
                if (
                    completed["result_lock_ref"] != card_lock_ref
                    or completed["result_outcome"] != outcome
                ):
                    raise ConflictError("order result does not match prior outcome")
                return self._outcome_receipt(
                    str(completed["card_id"]),
                    card_lock_ref,
                    outcome,
                )

            current = self._connection.execute(
                """
                SELECT card_id, pool_name, card_lock_ref
                FROM cards WHERE processing_order_ref = ?
                """,
                (processing_order_ref,),
            ).fetchone()
            if current is None or current["card_lock_ref"] != card_lock_ref:
                raise ConflictError("order and card lock do not match")

            card_id = str(current["card_id"])
            result_pool_name = str(current["pool_name"])
            now, _now_value = self._current_time()
            if outcome in COUNTED_OUTCOMES:
                counter = (
                    "success_count" if outcome == "success" else "failure_count"
                )
                count_sql = (
                    f"{counter} = {counter} + 1, "
                    "total_use_count = total_use_count + 1,"
                )
            else:
                count_sql = ""
            cursor = self._connection.execute(
                f"""
                UPDATE cards
                SET {count_sql}
                    occupied = 0,
                    occupied_at = NULL,
                    processing_order_ref = NULL,
                    card_lock_ref = NULL,
                    balance_checked_at = NULL,
                    result_pool_name = ?,
                    result_order_ref = ?,
                    result_lock_ref = ?,
                    result_outcome = ?,
                    updated_at = ?
                WHERE card_id = ?
                  AND occupied = 1
                  AND processing_order_ref = ?
                  AND card_lock_ref = ?
                """,
                (
                    result_pool_name,
                    processing_order_ref,
                    card_lock_ref,
                    outcome,
                    now,
                    card_id,
                    processing_order_ref,
                    card_lock_ref,
                ),
            )
            if cursor.rowcount != 1:
                raise ConflictError("order outcome changed concurrently")

        return self._outcome_receipt(
            card_id,
            card_lock_ref,
            outcome,
        )

    def move_card(
        self,
        card_id: str,
        target_pool: str,
        *,
        expected_pool: Optional[str] = None,
    ) -> CardRecord:
        card_id = self._card_id(card_id, provider_assigned=True)
        target_pool = self._pool_name(target_pool)
        if expected_pool is not None:
            expected_pool = self._pool_name(expected_pool)
        with self._transaction():
            row = self._connection.execute(
                "SELECT pool_name, occupied FROM cards WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError("card does not exist")
            current_pool = str(row["pool_name"])
            if bool(row["occupied"]):
                raise ConflictError("occupied card cannot move")
            if expected_pool is not None and current_pool != expected_pool:
                raise ConflictError("card pool changed before move")
            if current_pool == target_pool:
                raise ValidationError("card is already in the target pool")
            cursor = self._connection.execute(
                """
                UPDATE cards SET pool_name = ?, updated_at = ?
                WHERE card_id = ? AND pool_name = ? AND occupied = 0
                """,
                (target_pool, self._now(), card_id, current_pool),
            )
            if cursor.rowcount != 1:
                raise ConflictError("card could not move safely")
        return self.get_card(card_id)

    def move_cards(
        self,
        card_ids: Sequence[str],
        target_pool: str,
        *,
        expected_pool: str,
    ) -> list[CardRecord]:
        if isinstance(card_ids, (str, bytes)) or len(card_ids) == 0:
            raise ValidationError("card batch is invalid")
        normalized_ids = [
            self._card_id(value, provider_assigned=True) for value in card_ids
        ]
        if len(set(normalized_ids)) != len(normalized_ids):
            raise ValidationError("card batch contains duplicates")
        target_pool = self._pool_name(target_pool)
        expected_pool = self._pool_name(expected_pool)
        if target_pool == expected_pool:
            raise ValidationError("cards are already in the target pool")

        now = self._now()
        with self._transaction():
            for card_id in normalized_ids:
                row = self._connection.execute(
                    "SELECT pool_name, occupied FROM cards WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                if row is None:
                    raise NotFoundError("card does not exist")
                if str(row["pool_name"]) != expected_pool:
                    raise ConflictError("card pool changed before batch move")
                if bool(row["occupied"]):
                    raise ConflictError("occupied card cannot move")
            for card_id in normalized_ids:
                cursor = self._connection.execute(
                    """
                    UPDATE cards SET pool_name = ?, updated_at = ?
                    WHERE card_id = ? AND pool_name = ? AND occupied = 0
                    """,
                    (target_pool, now, card_id, expected_pool),
                )
                if cursor.rowcount != 1:
                    raise ConflictError("card batch could not move safely")
        return [self.get_card(card_id) for card_id in normalized_ids]

    def _pool_record(self, pool_name: str) -> PoolRecord:
        return next(pool for pool in self.list_pools() if pool.pool_name == pool_name)

    @staticmethod
    def _eligibility_sql() -> str:
        return MinimalCardPool._stored_candidate_sql()

    @staticmethod
    def _stored_candidate_sql() -> str:
        return """
            c.pool_name <> 'public'
            AND c.currency = 'USD'
            AND c.enabled = 1
            AND c.occupied = 0
            AND c.yika_status = 'ACTIVE'
            AND c.available_balance_minor IS NOT NULL
            AND c.balance_checked_at IS NOT NULL
            AND p.minimum_balance_minor IS NOT NULL
            AND c.available_balance_minor >= p.minimum_balance_minor
            AND (c.use_limit IS NULL OR c.total_use_count < c.use_limit)
            AND (c.failure_limit IS NULL OR c.failure_count < c.failure_limit)
        """

    @classmethod
    def _card_select_sql(cls) -> str:
        return (
            "SELECT c.*, CASE WHEN "
            + cls._eligibility_sql()
            + " THEN 1 ELSE 0 END AS eligible "
            + "FROM cards AS c JOIN card_pools AS p ON p.pool_name = c.pool_name"
        )

    @classmethod
    def _card_from_row(cls, row: sqlite3.Row, cutoff: str) -> CardRecord:
        return CardRecord(
            card_id=cls._card_id(row["card_id"], provider_assigned=True),
            pool_name=str(row["pool_name"]),
            balance_minor=row["balance_minor"],
            currency=str(row["currency"]),
            success_count=int(row["success_count"]),
            failure_count=int(row["failure_count"]),
            total_use_count=int(row["total_use_count"]),
            use_limit=row["use_limit"],
            failure_limit=row["failure_limit"],
            occupied=bool(row["occupied"]),
            enabled=bool(row["enabled"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            occupied_at=row["occupied_at"],
            processing_order_ref=cls._optional_opaque_ref(
                row["processing_order_ref"], "processing_order_ref"
            ),
            card_lock_ref=cls._optional_opaque_ref(
                row["card_lock_ref"], "card_lock_ref"
            ),
            result_pool_name=row["result_pool_name"],
            result_order_ref=cls._optional_opaque_ref(
                row["result_order_ref"], "result_order_ref"
            ),
            result_lock_ref=cls._optional_opaque_ref(
                row["result_lock_ref"], "result_lock_ref"
            ),
            result_outcome=row["result_outcome"],
            available_balance_minor=row["available_balance_minor"],
            frozen_balance_minor=row["frozen_balance_minor"],
            balance_checked_at=row["balance_checked_at"],
            ledger_updated_at=row["ledger_updated_at"],
            yika_status=str(row["yika_status"]),
            balance_fresh=(
                row["balance_checked_at"] is not None
                and str(row["balance_checked_at"]) >= cutoff
            ),
            eligible=bool(row["eligible"]),
        )

    @classmethod
    def _outcome_receipt(
        cls,
        card_id: str,
        card_lock_ref: str,
        outcome: str,
    ) -> OutcomeReceipt:
        return OutcomeReceipt(
            card_id=cls._card_id(card_id, provider_assigned=True),
            card_lock_ref=cls._lock_ref(card_lock_ref),
            outcome=outcome,
            counted=outcome in COUNTED_OUTCOMES,
        )

    def _current_time(self) -> tuple[str, datetime]:
        value = self._now()
        parsed = self._parse_timestamp(value, "current time")
        return self._format_timestamp(parsed), parsed

    def _fresh_cutoff(self) -> str:
        _now_text, parsed = self._current_time()
        return self._format_timestamp(
            parsed - timedelta(seconds=BALANCE_FRESHNESS_SECONDS)
        )

    @staticmethod
    def _parse_timestamp(value: object, field: str) -> datetime:
        if type(value) is not str or not value:
            raise ValidationError(f"{field} must be a UTC timestamp")
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValidationError(f"{field} must be a UTC timestamp") from exc
        if parsed.tzinfo is None:
            raise ValidationError(f"{field} must include a timezone")
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _format_timestamp(value: datetime) -> str:
        return (
            value.astimezone(timezone.utc)
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )

    @classmethod
    def _optional_timestamp(cls, value: object, field: str) -> Optional[str]:
        if value is None:
            return None
        return cls._format_timestamp(cls._parse_timestamp(value, field))

    @staticmethod
    def _validate_balance_parts(
        balance_minor: Optional[int],
        available_balance_minor: Optional[int],
        frozen_balance_minor: Optional[int],
    ) -> None:
        values = (balance_minor, available_balance_minor, frozen_balance_minor)
        if all(value is None for value in values):
            return
        if any(value is None for value in values):
            raise ValidationError("YIKA balances must be complete")
        assert balance_minor is not None
        assert available_balance_minor is not None
        assert frozen_balance_minor is not None
        if balance_minor != available_balance_minor + frozen_balance_minor:
            raise ValidationError("YIKA balances do not reconcile")

    @classmethod
    def _yika_operation_from_row(cls, row: sqlite3.Row) -> YikaOperationRecord:
        return YikaOperationRecord(
            operation_id=cls._operation_id(row["operation_id"]),
            idempotency_key=cls._idempotency_key(row["idempotency_key"]),
            operation_type=str(row["operation_type"]),
            card_id=(
                None
                if row["card_id"] is None
                else cls._card_id(row["card_id"], provider_assigned=True)
            ),
            status=str(row["status"]),
            attempt_count=int(row["attempt_count"]),
            provider_order_id=cls._optional_opaque_ref(
                row["provider_order_id"], "provider_order_id"
            ),
            provider_request_id=cls._optional_opaque_ref(
                row["provider_request_id"], "provider_request_id"
            ),
            amount_minor=row["amount_minor"],
            card_bin_code=cls._optional_card_bin_code(row["card_bin_code"]),
            card_alias=(
                None
                if row["card_alias"] is None
                else cls._card_alias(row["card_alias"])
            ),
            cardholder_first_name=(
                None
                if row["cardholder_first_name"] is None
                else cls._cardholder_name(
                    row["cardholder_first_name"], "cardholder_first_name"
                )
            ),
            cardholder_last_name=(
                None
                if row["cardholder_last_name"] is None
                else cls._cardholder_name(
                    row["cardholder_last_name"], "cardholder_last_name"
                )
            ),
            queued_at=cls._optional_timestamp(row["queued_at"], "queued_at"),
            per_transaction_limit_minor=row["per_transaction_limit_minor"],
            daily_limit_minor=row["daily_limit_minor"],
            monthly_limit_minor=row["monthly_limit_minor"],
            accepted_at=row["accepted_at"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _operation_parameters(
        operation: YikaOperationRecord,
    ) -> tuple[
        Optional[str], Optional[int], Optional[str], Optional[str],
        Optional[str], Optional[str], Optional[int], Optional[int], Optional[int]
    ]:
        return (
            operation.card_id,
            operation.amount_minor,
            operation.card_bin_code,
            operation.card_alias,
            operation.cardholder_first_name,
            operation.cardholder_last_name,
            operation.per_transaction_limit_minor,
            operation.daily_limit_minor,
            operation.monthly_limit_minor,
        )

    @staticmethod
    def _validate_yika_operation_parameters(
        operation_type: str,
        card_id: Optional[str],
        amount_minor: Optional[int],
        card_bin_code: Optional[str],
        card_alias: Optional[str],
        cardholder_first_name: Optional[str],
        cardholder_last_name: Optional[str],
        per_transaction_limit_minor: Optional[int],
        daily_limit_minor: Optional[int],
        monthly_limit_minor: Optional[int],
    ) -> None:
        limits = (
            per_transaction_limit_minor,
            daily_limit_minor,
            monthly_limit_minor,
        )
        if operation_type == "OPEN_CARD":
            valid = (
                card_id is None
                and card_bin_code is not None
                and card_alias is not None
                and cardholder_first_name is not None
                and cardholder_last_name is not None
                and all(value is None for value in limits)
            )
        elif operation_type in ("RECHARGE", "REFUND"):
            valid = (
                card_id is not None
                and amount_minor is not None
                and card_bin_code is None
                and card_alias is None
                and cardholder_first_name is None
                and cardholder_last_name is None
                and all(value is None for value in limits)
            )
        elif operation_type in ("FREEZE", "UNFREEZE"):
            valid = (
                card_id is not None
                and amount_minor is None
                and card_bin_code is None
                and card_alias is None
                and cardholder_first_name is None
                and cardholder_last_name is None
                and all(value is None for value in limits)
            )
        else:
            valid = (
                operation_type == "LIMIT_UPDATE"
                and card_id is not None
                and amount_minor is None
                and card_bin_code is None
                and card_alias is None
                and cardholder_first_name is None
                and cardholder_last_name is None
                and all(value is not None for value in limits)
            )
        if not valid:
            raise ValidationError("YIKA operation parameters are invalid")

    @staticmethod
    def _require_updated(cursor: sqlite3.Cursor) -> None:
        if cursor.rowcount != 1:
            raise NotFoundError("card does not exist")

    @staticmethod
    def _card_id(value: object, *, provider_assigned: bool = False) -> str:
        if type(provider_assigned) is not bool:
            raise ValidationError("provider card identifier flag is invalid")
        if (
            type(value) is not str
            or _CARD_ID_RE.fullmatch(value) is None
            or (
                identifier_has_sensitive_shape(value)
                and not (
                    provider_assigned
                    and _PROVIDER_NUMERIC_CARD_ID_RE.fullmatch(value) is not None
                )
            )
        ):
            raise ValidationError("card_id must be an opaque internal identifier")
        return value

    @staticmethod
    def _order_ref(value: object) -> str:
        if (
            type(value) is not str
            or _OPAQUE_REF_RE.fullmatch(value) is None
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError(
                "processing_order_ref must be an opaque internal identifier"
            )
        return value

    @staticmethod
    def _lock_ref(value: object) -> str:
        if (
            type(value) is not str
            or _OPAQUE_REF_RE.fullmatch(value) is None
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError(
                "card_lock_ref must be an opaque internal identifier"
            )
        return value

    @staticmethod
    def _operation_id(value: object) -> str:
        if (
            type(value) is not str
            or _OPAQUE_REF_RE.fullmatch(value) is None
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError("operation_id is invalid")
        return value

    @staticmethod
    def _idempotency_key(value: object) -> str:
        # Only application-generated keys enter this domain; this is not an
        # assertion about the provider's complete accepted key space.
        if type(value) is not str or _LOCAL_IDEMPOTENCY_KEY_RE.fullmatch(value) is None:
            raise ValidationError("local idempotency_key is invalid")
        return value

    @staticmethod
    def _optional_opaque_ref(value: object, field: str) -> Optional[str]:
        if value is None:
            return None
        if (
            type(value) is not str
            or _OPAQUE_REF_RE.fullmatch(value) is None
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError(f"{field} is invalid")
        return value

    @staticmethod
    def _optional_card_bin_code(value: object) -> Optional[str]:
        if value is None:
            return None
        if (
            type(value) is not str
            or re.fullmatch(r"[0-9]{6}", value) is None
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError("card_bin_code is invalid")
        return value

    @staticmethod
    def _card_alias(value: object) -> str:
        if (
            type(value) is not str
            or not 1 <= len(value) <= 128
            or value != value.strip()
            or any(ord(character) < 32 for character in value)
            or identifier_has_sensitive_shape(value)
        ):
            raise ValidationError("card_alias is invalid")
        return value

    @staticmethod
    def _cardholder_name(value: object, field: str) -> str:
        if (
            type(value) is not str
            or len(value) > 128
            or value != value.strip()
            or any(ord(character) < 32 for character in value)
            or (value != "" and identifier_has_sensitive_shape(value))
        ):
            raise ValidationError(f"{field} is invalid")
        return value

    @staticmethod
    def _yika_card_status(value: object) -> str:
        if type(value) is not str or value not in YIKA_CARD_STATUSES:
            raise ValidationError("YIKA card status is invalid")
        return value

    @staticmethod
    def _yika_operation_type(value: object) -> str:
        if type(value) is not str or value not in YIKA_OPERATION_TYPES:
            raise ValidationError("YIKA operation type is invalid")
        return value

    @staticmethod
    def _pool_name(value: object, *, classified_only: bool = False) -> str:
        allowed = CATEGORY_POOLS if classified_only else POOL_NAMES
        if type(value) is not str or value not in allowed:
            raise ValidationError("pool_name is invalid")
        return value

    @staticmethod
    def _currency(value: object) -> str:
        if value != "USD":
            raise ValidationError("currency must be USD")
        return value

    @staticmethod
    def _nonnegative(value: object, field: str) -> int:
        if type(value) is not int or value < 0:
            raise ValidationError(f"{field} must be a nonnegative integer")
        return value

    @classmethod
    def _optional_nonnegative(
        cls, value: object, field: str
    ) -> Optional[int]:
        if value is None:
            return None
        return cls._nonnegative(value, field)

    @staticmethod
    def _boolean(value: object, field: str) -> bool:
        if type(value) is not bool:
            raise ValidationError(f"{field} must be boolean")
        return value

    def _ensure_open(self) -> None:
        if self._closed:
            raise MinimalCardPoolError("minimal card-pool domain is closed")
        if self._unusable_reason is not None:
            raise OperationUncertain(
                "SQLite transaction outcome is uncertain; domain is unusable"
            )


__all__ = [
    "BALANCE_FRESHNESS_SECONDS",
    "CATEGORY_POOLS",
    "COUNTED_OUTCOMES",
    "MIGRATION_PATHS",
    "OUTCOMES",
    "POOL_NAMES",
    "POOL_PUBLIC",
    "UNCOUNTED_OUTCOMES",
    "YIKA_CARD_STATUSES",
    "YIKA_OPERATION_STATUSES",
    "YIKA_OPERATION_TYPES",
    "CardLock",
    "CardRecord",
    "ConflictError",
    "MinimalCardPool",
    "MinimalCardPoolError",
    "NotFoundError",
    "OperationUncertain",
    "OutcomeReceipt",
    "PoolRecord",
    "SchemaError",
    "ValidationError",
    "YikaOperationCreation",
    "YikaOperationRecord",
    "identifier_has_sensitive_shape",
]
