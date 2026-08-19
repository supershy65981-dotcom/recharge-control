"""Isolated business-v2 card-pool control plane for the recharge console.

The legacy console database is opened read-only and queried through a fixed
column allowlist.  Card-pool migrations always run against the separate v2
database.  This module does not schedule orders, start workers, contain a
network balance-provider implementation, or send notifications.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from balance_provider import (
    BalanceBatch,
    BalanceProvider,
    BalanceProviderError,
    DisabledBalanceProvider,
)
from card_pool_domain import (
    CATEGORY_POOLS,
    CardPoolDomain,
    CardPoolError,
    ConflictError,
    DisabledNotificationAdapter,
    InvalidTransitionError,
    MockNotificationAdapter,
    NotFoundError,
    NotificationAdapter,
    OrderResourceAdapter,
    ResourceContractError,
    ValidationError,
)


BASE_DIR = Path(__file__).resolve().parent
CARD_POOL_V2_DB_PATH = Path(
    os.environ.get("CARD_POOL_V2_DB_PATH", BASE_DIR / "card_pool_v2.sqlite3")
)
BUSINESS_V2_CONSOLE_PATH = BASE_DIR / "business_v2_console.html"

LEGACY_CARD_COLUMNS = (
    "id",
    "enabled",
    "use_count",
    "success_count",
    "fail_count",
    "max_use",
    "failure_limit",
)
VIEWS = ("all", "plus", "pro_5x", "pro_20x", "public")
POOL_PAGE_VIEWS = ("public", "plus", "pro_5x", "pro_20x")
CARD_POOL_HTTP_CONTRACT_VERSION = "card-pool-metadata.v1"
RESOURCE_PREFIX = "/api/business-v2/resource/"
class BusinessV2ControlError(RuntimeError):
    """Stable control-plane error that contains no legacy secrets."""


class LegacySchemaError(BusinessV2ControlError):
    """Legacy cards metadata is missing or internally inconsistent."""


class OrderSourceUnavailable(BusinessV2ControlError):
    """Order execution sources are deliberately out of scope for this phase."""


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _nonnegative_int(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise BusinessV2ControlError(f"{field} must be a nonnegative integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip().isdigit():
        result = int(value.strip())
    else:
        raise BusinessV2ControlError(f"{field} must be a nonnegative integer")
    if result < 0:
        raise BusinessV2ControlError(f"{field} must be a nonnegative integer")
    return result


def _positive_int(value: object, field: str) -> int:
    result = _nonnegative_int(value, field)
    if result <= 0:
        raise BusinessV2ControlError(f"{field} must be a positive integer")
    return result


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BusinessV2ControlError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_payload(
    payload: object, expected_keys: frozenset[str], *, name: str = "payload"
) -> Mapping[str, object]:
    if not isinstance(payload, Mapping) or set(payload) != expected_keys:
        raise BusinessV2ControlError(f"{name} has invalid fields")
    return payload


def _strict_query(
    query: object, allowed_keys: frozenset[str]
) -> Mapping[str, object]:
    if not isinstance(query, Mapping) or not set(query).issubset(allowed_keys):
        raise BusinessV2ControlError("query has invalid fields")
    return query


class BusinessV2Control:
    """Own the isolated v2 database and its narrow legacy metadata bridge."""

    def __init__(
        self,
        legacy_db_path: os.PathLike[str] | str,
        pool_db_path: os.PathLike[str] | str = CARD_POOL_V2_DB_PATH,
    ) -> None:
        self.legacy_db_path = _resolved(Path(legacy_db_path))
        self.pool_db_path = _resolved(Path(pool_db_path))
        if self.legacy_db_path == self.pool_db_path:
            raise BusinessV2ControlError(
                "card-pool v2 database must be separate from the legacy database"
            )

    @contextmanager
    def _domain(
        self, notification_adapter: Optional[NotificationAdapter] = None
    ) -> Iterator[CardPoolDomain]:
        self.pool_db_path.parent.mkdir(parents=True, exist_ok=True)
        domain = CardPoolDomain.open(
            self.pool_db_path, notification_adapter=notification_adapter
        )
        try:
            self._ensure_integration_schema(domain)
            yield domain
        finally:
            domain.close()

    @staticmethod
    def _ensure_integration_schema(domain: CardPoolDomain) -> None:
        with domain._transaction():
            domain.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS legacy_card_bindings (
                    pool_card_id INTEGER PRIMARY KEY
                        REFERENCES cards(id) ON DELETE CASCADE,
                    legacy_card_id INTEGER NOT NULL UNIQUE
                        CHECK (legacy_card_id > 0)
                )
                """
            )
        legacy_columns = [
            row["name"]
            for row in domain.connection.execute(
                "PRAGMA table_info(legacy_card_bindings)"
            ).fetchall()
        ]
        if legacy_columns != ["pool_card_id", "legacy_card_id"]:
            raise BusinessV2ControlError("legacy binding schema is not safe")

    def initialize(self) -> dict[str, object]:
        with self._domain() as domain:
            versions = [
                row["version"]
                for row in domain.connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY rowid"
                ).fetchall()
            ]
        return {
            "ok": True,
            "database": self.pool_db_path.name,
            "migrations": versions,
        }

    def _read_legacy_cards(self) -> list[dict[str, int]]:
        if not self.legacy_db_path.is_file():
            raise LegacySchemaError("legacy database is not available")
        uri = self.legacy_db_path.as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(cards)").fetchall()
            }
            missing = set(LEGACY_CARD_COLUMNS) - columns
            if missing:
                raise LegacySchemaError("legacy cards metadata columns are incomplete")
            query = "SELECT " + ", ".join(LEGACY_CARD_COLUMNS) + " FROM cards ORDER BY id"
            rows = connection.execute(query).fetchall()
        finally:
            connection.close()

        cards: list[dict[str, int]] = []
        for row in rows:
            item = {field: _nonnegative_int(row[field], field) for field in LEGACY_CARD_COLUMNS}
            if item["id"] <= 0 or item["enabled"] not in (0, 1):
                raise LegacySchemaError("legacy card id or enabled state is invalid")
            if item["use_count"] != item["success_count"] + item["fail_count"]:
                raise LegacySchemaError("legacy card counters are inconsistent")
            cards.append(item)
        return cards

    def _opaque_legacy_resource_ref(self, legacy_card_id: int) -> str:
        material = (
            "recharge-control-business-v2\x00"
            + self.legacy_db_path.as_posix()
            + "\x00"
            + str(legacy_card_id)
        ).encode("utf-8")
        return "legacy_" + hashlib.sha256(material).hexdigest()

    def _ensure_binding(
        self,
        domain: CardPoolDomain,
        legacy: Mapping[str, int],
    ) -> tuple[int, bool]:
        existing = domain.connection.execute(
            "SELECT pool_card_id FROM legacy_card_bindings WHERE legacy_card_id = ?",
            (legacy["id"],),
        ).fetchone()
        if existing is not None:
            return int(existing["pool_card_id"]), False

        resource_ref = self._opaque_legacy_resource_ref(legacy["id"])
        row = domain.connection.execute(
            "SELECT id FROM cards WHERE resource_ref = ?", (resource_ref,)
        ).fetchone()
        if row is None:
            card = domain.register_card(
                resource_ref,
                pool_name="public",
                balance_status="missing",
                max_use=legacy["max_use"],
                failure_limit=legacy["failure_limit"],
                actor="legacy-metadata-sync",
                reason="initialize opaque legacy card binding",
            )
            pool_card_id = card.id
        else:
            pool_card_id = int(row["id"])

        try:
            with domain._transaction():
                domain.connection.execute(
                    """
                    INSERT INTO legacy_card_bindings(pool_card_id, legacy_card_id)
                    VALUES (?, ?)
                    """,
                    (pool_card_id, legacy["id"]),
                )
        except sqlite3.IntegrityError:
            raced = domain.connection.execute(
                "SELECT pool_card_id FROM legacy_card_bindings WHERE legacy_card_id = ?",
                (legacy["id"],),
            ).fetchone()
            if raced is None:
                raise
            pool_card_id = int(raced["pool_card_id"])
        return pool_card_id, True

    @staticmethod
    def _backfill_legacy_metadata(
        domain: CardPoolDomain,
        pool_card_id: int,
        legacy: Mapping[str, int],
    ) -> bool:
        current = domain.connection.execute(
            """
            SELECT operational_state, use_count, success_count, failure_count,
                   max_use, failure_limit, limit_paused
            FROM cards WHERE id = ?
            """,
            (pool_card_id,),
        ).fetchone()
        if current is None:
            raise LegacySchemaError("legacy binding points to a missing pool card")

        success_count = max(int(current["success_count"]), legacy["success_count"])
        failure_count = max(int(current["failure_count"]), legacy["fail_count"])
        use_count = success_count
        if use_count < int(current["use_count"]):
            raise LegacySchemaError(
                "card-pool domain must be upgraded to successful-use semantics"
            )

        state = str(current["operational_state"])
        desired_state = state
        if state != "retired":
            desired_state = "idle" if legacy["enabled"] else "maintenance"
        reached = (
            use_count >= int(current["max_use"])
            or failure_count >= int(current["failure_limit"])
        )
        paused = bool(current["limit_paused"] or reached)
        changed = (
            use_count != int(current["use_count"])
            or success_count != int(current["success_count"])
            or failure_count != int(current["failure_count"])
            or desired_state != state
            or paused != bool(current["limit_paused"])
        )
        if not changed:
            return False

        now = domain._now()
        with domain._transaction():
            domain.connection.execute(
                """
                UPDATE cards
                SET operational_state = ?, use_count = ?, success_count = ?,
                    failure_count = ?, limit_paused = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    desired_state,
                    use_count,
                    success_count,
                    failure_count,
                    int(paused),
                    now,
                    pool_card_id,
                ),
            )
            if paused:
                domain._open_limit_incident(
                    pool_card_id,
                    domain.connection.execute(
                        "SELECT pool_name FROM cards WHERE id = ?", (pool_card_id,)
                    ).fetchone()["pool_name"],
                    now,
                )
        return True

    def sync_legacy_cards(self) -> dict[str, object]:
        legacy_cards = self._read_legacy_cards()
        created = 0
        updated = 0
        with self._domain() as domain:
            for legacy in legacy_cards:
                pool_card_id, was_created = self._ensure_binding(domain, legacy)
                created += int(was_created)
                updated += int(
                    self._backfill_legacy_metadata(domain, pool_card_id, legacy)
                )
        return {
            "ok": True,
            "scanned": len(legacy_cards),
            "created": created,
            "updated": updated,
        }

    def sync_category_balances(
        self,
        category: object,
        provider: Optional[BalanceProvider] = None,
    ) -> dict[str, object]:
        """Apply one generic category snapshot and isolate provider failures."""

        category = _required_text(category, "category")
        if category not in CATEGORY_POOLS:
            raise BusinessV2ControlError("category is invalid")
        active_provider = provider or DisabledBalanceProvider()
        legacy_sync = self.sync_legacy_cards()
        provider_state = "ready"
        observations: dict[str, object] = {}
        try:
            batch = active_provider.read_category(category)
            if type(batch) is not BalanceBatch or batch.category != category:
                raise BalanceProviderError("provider batch is invalid")
            provider_state = batch.state
            for observation in batch.observations:
                if observation.resource_key in observations:
                    raise BalanceProviderError("provider returned duplicate resource keys")
                observations[observation.resource_key] = observation
        except Exception:
            provider_state = "error"
            observations = {}

        updated = 0
        anomalies = 0
        missing = 0
        unknown_observations = 0
        with self._domain() as domain:
            rows = domain.connection.execute(
                "SELECT id, resource_ref FROM cards WHERE pool_name = ? ORDER BY id",
                (category,),
            ).fetchall()
            known_keys = {str(row["resource_ref"]) for row in rows}
            unknown_observations = len(set(observations) - known_keys)
            now = domain._now()
            with domain._transaction():
                for row in rows:
                    card_id = int(row["id"])
                    observation = observations.get(str(row["resource_ref"]))
                    if provider_state == "error":
                        status, balance_minor = "error", None
                    elif provider_state == "disabled" or observation is None:
                        status, balance_minor = "missing", None
                    else:
                        status = observation.status
                        balance_minor = observation.balance_minor
                    domain.connection.execute(
                        """
                        UPDATE cards
                        SET balance_minor = ?, balance_status = ?,
                            balance_checked_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (balance_minor, status, now, now, card_id),
                    )
                    if status == "ok":
                        domain._resolve_incident(
                            "card_balance_anomaly", f"card:{card_id}", now
                        )
                        updated += 1
                    else:
                        domain._open_balance_incident(card_id, category, status, now)
                        anomalies += 1
                        missing += int(status == "missing")
                domain._reconcile_category(category, now)
        return {
            "ok": provider_state != "error",
            "contract_version": CARD_POOL_HTTP_CONTRACT_VERSION,
            "category": category,
            "provider_state": provider_state,
            "legacy_sync": legacy_sync,
            "updated": updated,
            "anomalies": anomalies,
            "missing": missing,
            "unknown_observations": unknown_observations,
        }

    @staticmethod
    def _view(value: object) -> str:
        view = str(value or "all").strip().lower()
        if view not in VIEWS:
            raise BusinessV2ControlError("unknown card-pool view")
        return view

    @staticmethod
    def _card_query() -> str:
        return """
            SELECT
                c.id,
                binding.legacy_card_id,
                c.pool_name,
                c.operational_state,
                c.occupied,
                c.balance_minor,
                c.balance_status,
                c.balance_checked_at,
                c.use_count,
                c.success_count,
                c.failure_count,
                c.max_use,
                c.failure_limit,
                c.limit_paused,
                c.created_at,
                c.updated_at,
                pool.minimum_balance_minor,
                EXISTS (
                    SELECT 1 FROM reservations AS reservation
                    WHERE reservation.card_id = c.id
                      AND reservation.status IN ('reserved', 'pending_result')
                ) AS has_active_reservation
            FROM cards AS c
            JOIN card_pools AS pool ON pool.pool_name = c.pool_name
            LEFT JOIN legacy_card_bindings AS binding ON binding.pool_card_id = c.id
        """

    @staticmethod
    def _safe_card(row: sqlite3.Row) -> dict[str, object]:
        active = bool(row["has_active_reservation"])
        threshold = row["minimum_balance_minor"]
        eligible = bool(
            row["pool_name"] in CATEGORY_POOLS
            and row["operational_state"] == "idle"
            and not row["occupied"]
            and not row["limit_paused"]
            and row["use_count"] < row["max_use"]
            and row["failure_count"] < row["failure_limit"]
            and row["balance_status"] == "ok"
            and row["balance_minor"] is not None
            and threshold is not None
            and row["balance_minor"] >= threshold
            and not active
        )
        if row["pool_name"] == "public":
            safety_state = "public"
        elif row["operational_state"] != "idle":
            safety_state = str(row["operational_state"])
        elif row["occupied"] or active:
            safety_state = "occupied"
        elif row["limit_paused"]:
            safety_state = "limit_paused"
        elif row["balance_status"] != "ok":
            safety_state = "balance_" + str(row["balance_status"])
        elif row["balance_minor"] < threshold:
            safety_state = "below_minimum"
        else:
            safety_state = "ready"
        return {
            "id": int(row["id"]),
            "legacy_card_id": (
                int(row["legacy_card_id"])
                if row["legacy_card_id"] is not None
                else None
            ),
            "pool": row["pool_name"],
            "operational_state": row["operational_state"],
            "occupied": bool(row["occupied"] or active),
            "balance_minor": row["balance_minor"],
            "balance_status": row["balance_status"],
            "balance_checked_at": row["balance_checked_at"],
            "minimum_balance_minor": threshold,
            "use_count": int(row["use_count"]),
            "success_count": int(row["success_count"]),
            "failure_count": int(row["failure_count"]),
            "max_use": int(row["max_use"]),
            "failure_limit": int(row["failure_limit"]),
            "limit_paused": bool(row["limit_paused"]),
            "eligible": eligible,
            "safety_state": safety_state,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_cards(self, view: str = "all") -> dict[str, object]:
        view = self._view(view)
        with self._domain() as domain:
            query = self._card_query()
            parameters: tuple[object, ...] = ()
            if view != "all":
                query += " WHERE c.pool_name = ?"
                parameters = (view,)
            query += " ORDER BY c.pool_name, c.id"
            cards = [
                self._safe_card(row)
                for row in domain.connection.execute(query, parameters).fetchall()
            ]
        return {
            "ok": True,
            "contract_version": CARD_POOL_HTTP_CONTRACT_VERSION,
            "view": view,
            "cards": cards,
        }

    def pool_status(self) -> dict[str, object]:
        with self._domain() as domain:
            rows = domain.connection.execute(
                """
                SELECT pool.pool_name, pool.minimum_balance_minor,
                       COUNT(card.id) AS card_count,
                       SUM(CASE WHEN card.operational_state = 'idle' THEN 1 ELSE 0 END)
                           AS idle_count
                FROM card_pools AS pool
                LEFT JOIN cards AS card ON card.pool_name = pool.pool_name
                GROUP BY pool.pool_name, pool.minimum_balance_minor
                ORDER BY CASE pool.pool_name
                    WHEN 'public' THEN 0 WHEN 'plus' THEN 1
                    WHEN 'pro_5x' THEN 2 ELSE 3 END
                """
            ).fetchall()
        return {
            "ok": True,
            "contract_version": CARD_POOL_HTTP_CONTRACT_VERSION,
            "pools": [
                {
                    "pool": row["pool_name"],
                    "minimum_balance_minor": row["minimum_balance_minor"],
                    "card_count": int(row["card_count"]),
                    "idle_count": int(row["idle_count"] or 0),
                }
                for row in rows
            ],
        }

    def list_events(self, limit: int = 100) -> dict[str, object]:
        limit = min(_positive_int(limit, "limit"), 500)
        with self._domain() as domain:
            rows = domain.connection.execute(
                """
                SELECT id, event_type, category, card_id, payload_json,
                       notification_state, created_at, delivered_at
                FROM domain_events ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return {
            "ok": True,
            "contract_version": CARD_POOL_HTTP_CONTRACT_VERSION,
            "delivery": "outbox_only",
            "events": [
                {
                    "id": int(row["id"]),
                    "event_type": row["event_type"],
                    "category": row["category"],
                    "card_id": row["card_id"],
                    "payload": json.loads(row["payload_json"]),
                    "notification_state": row["notification_state"],
                    "created_at": row["created_at"],
                    "delivered_at": row["delivered_at"],
                }
                for row in rows
            ],
        }

    def consume_notification_outbox(
        self, mode: object = "disabled", *, limit: object = 100
    ) -> dict[str, object]:
        mode = _required_text(mode, "mode")
        if mode == "disabled":
            adapter: NotificationAdapter = DisabledNotificationAdapter()
            notification_state = "disabled"
        elif mode == "mock":
            adapter = MockNotificationAdapter()
            notification_state = "mocked"
        else:
            raise BusinessV2ControlError(
                "notification mode must be disabled or mock"
            )
        maximum = min(_positive_int(limit, "limit"), 500)
        with self._domain(notification_adapter=adapter) as domain:
            consumed = domain.dispatch_notifications(limit=maximum)
        return {
            "ok": True,
            "contract_version": CARD_POOL_HTTP_CONTRACT_VERSION,
            "mode": mode,
            "notification_state": notification_state,
            "consumed": consumed,
        }

    def list_order_view(
        self,
        reader: Callable[[Mapping[str, object]], Mapping[str, object]],
        view: object = "all",
        *,
        status: object | None = None,
        limit: object = 100,
        offset: object = 0,
    ) -> dict[str, object]:
        del reader, view, status, limit, offset
        raise OrderSourceUnavailable("order source is offline in this phase")

    def _safe_card_by_id(self, domain: CardPoolDomain, card_id: int) -> dict[str, object]:
        query = self._card_query() + " WHERE c.id = ?"
        row = domain.connection.execute(query, (card_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"card not found: {card_id}")
        return self._safe_card(row)

    def move_card(
        self, card_id: object, target_pool: object, *, actor: object, reason: object
    ) -> dict[str, object]:
        card_id = _positive_int(card_id, "card_id")
        target = _required_text(target_pool, "target_pool")
        with self._domain() as domain:
            move = domain.move_card(
                card_id,
                target,
                actor=_required_text(actor, "actor"),
                reason=_required_text(reason, "reason"),
            )
            card = self._safe_card_by_id(domain, card_id)
        return {"ok": True, "move": asdict(move), "card": card}

    def set_minimum_balance(
        self, category: object, amount: object, *, actor: object, reason: object
    ) -> dict[str, object]:
        with self._domain() as domain:
            value = domain.set_minimum_balance(
                _required_text(category, "category"),
                _nonnegative_int(amount, "minimum_balance_minor"),
                actor=_required_text(actor, "actor"),
                reason=_required_text(reason, "reason"),
            )
        return {
            "ok": True,
            "category": str(category),
            "minimum_balance_minor": value,
        }

    def update_limits(
        self,
        card_id: object,
        *,
        max_use: object | None,
        failure_limit: object | None,
        actor: object,
        reason: object,
    ) -> dict[str, object]:
        card_id = _positive_int(card_id, "card_id")
        maximum = None if max_use is None else _nonnegative_int(max_use, "max_use")
        failures = (
            None
            if failure_limit is None
            else _nonnegative_int(failure_limit, "failure_limit")
        )
        with self._domain() as domain:
            domain.update_limits(
                card_id,
                max_use=maximum,
                failure_limit=failures,
                actor=_required_text(actor, "actor"),
                reason=_required_text(reason, "reason"),
            )
            card = self._safe_card_by_id(domain, card_id)
        return {"ok": True, "card": card}

    def recover_card(
        self, card_id: object, *, actor: object, reason: object
    ) -> dict[str, object]:
        card_id = _positive_int(card_id, "card_id")
        with self._domain() as domain:
            before = domain.get_card(card_id)
            domain.recover_from_limit(
                card_id,
                actor=_required_text(actor, "actor"),
                reason=_required_text(reason, "reason"),
            )
            after = domain.get_card(card_id)
            card = self._safe_card_by_id(domain, card_id)
        if (
            before.use_count,
            before.success_count,
            before.failure_count,
        ) != (after.use_count, after.success_count, after.failure_count):
            raise BusinessV2ControlError("manual recovery changed historical counters")
        return {"ok": True, "card": card}

    def set_operational_state(
        self, card_id: object, state: object, *, actor: object, reason: object
    ) -> dict[str, object]:
        card_id = _positive_int(card_id, "card_id")
        with self._domain() as domain:
            domain.set_operational_state(
                card_id,
                _required_text(state, "state"),
                actor=_required_text(actor, "actor"),
                reason=_required_text(reason, "reason"),
            )
            card = self._safe_card_by_id(domain, card_id)
        return {"ok": True, "card": card}

    def reserve_payload(self, payload: Mapping[str, object]) -> dict[str, object]:
        with self._domain() as domain:
            return OrderResourceAdapter(domain).reserve_payload(payload)

    def release_payload(self, payload: Mapping[str, object]) -> None:
        with self._domain() as domain:
            OrderResourceAdapter(domain).release_payload(payload)

    def retire_payload(self, payload: Mapping[str, object]) -> dict[str, object]:
        with self._domain() as domain:
            return OrderResourceAdapter(domain).retire_payload(payload)


def _send_json(handler: Any, status: int, payload: Mapping[str, object]) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _send_html(handler: Any, body: str) -> None:
    raw = body.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _send_empty(handler: Any, status: int = 204) -> None:
    handler.send_response(status)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _safe_error(handler: Any, error: BaseException) -> None:
    if isinstance(error, ResourceContractError):
        if error.reason_code == "INVALID_REQUEST":
            status = 400
        elif error.reason_code == "DOMAIN_ERROR":
            status = 500
        else:
            status = 409
        _send_json(handler, status, {"ok": False, "error": error.reason_code})
        return
    if isinstance(error, NotFoundError):
        _send_json(handler, 404, {"ok": False, "error": "NOT_FOUND"})
        return
    if isinstance(error, OrderSourceUnavailable):
        _send_json(
            handler,
            503,
            {
                "ok": False,
                "error": "ORDER_SOURCE_OFFLINE",
                "status": "OUT_OF_SCOPE_THIS_PHASE",
            },
        )
        return
    if isinstance(error, (ConflictError, InvalidTransitionError)):
        _send_json(handler, 409, {"ok": False, "error": "CONFLICT"})
        return
    if isinstance(error, (BusinessV2ControlError, ValidationError, ValueError)):
        _send_json(handler, 400, {"ok": False, "error": "INVALID_REQUEST"})
        return
    _send_json(handler, 500, {"ok": False, "error": "DOMAIN_ERROR"})


def _controller(
    legacy_db_path: os.PathLike[str] | str,
    pool_db_path: os.PathLike[str] | str | None,
) -> BusinessV2Control:
    return BusinessV2Control(
        legacy_db_path,
        CARD_POOL_V2_DB_PATH if pool_db_path is None else pool_db_path,
    )


def dispatch_get(
    handler: Any,
    path: str,
    query: Optional[Mapping[str, object]] = None,
    *,
    legacy_db_path: os.PathLike[str] | str,
    pool_db_path: os.PathLike[str] | str | None = None,
    order_reader: Optional[
        Callable[[Mapping[str, object]], Mapping[str, object]]
    ] = None,
) -> bool:
    page_path = path.rstrip("/")
    valid_pages = {"/business-v2"} | {
        f"/business-v2/{view}" for view in POOL_PAGE_VIEWS
    }
    if page_path in valid_pages:
        try:
            _send_html(handler, BUSINESS_V2_CONSOLE_PATH.read_text(encoding="utf-8"))
        except BaseException as error:
            _safe_error(handler, error)
        return True
    if path.startswith("/business-v2/"):
        return False
    if not path.startswith("/api/business-v2/"):
        return False

    values = dict(query or {})
    control = _controller(legacy_db_path, pool_db_path)
    try:
        if path == "/api/business-v2/health":
            _strict_query(values, frozenset())
            _send_json(handler, 200, control.initialize())
        elif path == "/api/business-v2/pools":
            _strict_query(values, frozenset())
            _send_json(handler, 200, control.pool_status())
        elif path == "/api/business-v2/events":
            _strict_query(values, frozenset({"limit"}))
            _send_json(handler, 200, control.list_events(values.get("limit", 100)))
        elif path == "/api/business-v2/cards":
            _strict_query(values, frozenset({"view"}))
            view = str(values.get("view", "public"))
            if view not in POOL_PAGE_VIEWS:
                raise BusinessV2ControlError("unknown card-pool page")
            _send_json(handler, 200, control.list_cards(view))
        elif path.startswith("/api/business-v2/cards/"):
            _strict_query(values, frozenset())
            view = path.rsplit("/", 1)[-1]
            if view not in POOL_PAGE_VIEWS:
                raise BusinessV2ControlError("unknown card-pool page")
            _send_json(handler, 200, control.list_cards(view))
        elif path == "/api/business-v2/orders":
            del order_reader
            raise OrderSourceUnavailable("order source is offline in this phase")
        else:
            return False
    except BaseException as error:
        _safe_error(handler, error)
    return True


def dispatch_post(
    handler: Any,
    path: str,
    *,
    read_json: Callable[[], Mapping[str, object]],
    legacy_db_path: os.PathLike[str] | str,
    pool_db_path: os.PathLike[str] | str | None = None,
    balance_provider: Optional[BalanceProvider] = None,
) -> bool:
    route_fields = {
        "/api/business-v2/sync-legacy": frozenset(),
        "/api/business-v2/cards/move": frozenset(
            {"card_id", "target_pool", "actor", "reason"}
        ),
        "/api/business-v2/cards/limits": frozenset(
            {"card_id", "max_use", "failure_limit", "actor", "reason"}
        ),
        "/api/business-v2/cards/recover": frozenset(
            {"card_id", "actor", "reason"}
        ),
        "/api/business-v2/cards/state": frozenset(
            {"card_id", "state", "actor", "reason"}
        ),
        "/api/business-v2/pools/minimum-balance": frozenset(
            {"category", "minimum_balance_minor", "actor", "reason"}
        ),
        "/api/business-v2/pools/balance-sync": frozenset({"category"}),
        "/api/business-v2/events/consume": frozenset({"mode", "limit"}),
        "/api/business-v2/resource/reserve": frozenset(
            {"processing_order_ref", "category", "dispatch_seq", "request_id"}
        ),
        "/api/business-v2/resource/retire": frozenset(
            {
                "processing_order_ref",
                "category",
                "dispatch_seq",
                "request_id",
                "reason_code",
            }
        ),
        "/api/business-v2/resource/release": frozenset(
            {
                "processing_order_ref",
                "category",
                "dispatch_seq",
                "request_id",
                "reservation_ref",
            }
        ),
    }
    if path not in route_fields:
        return False
    control = _controller(legacy_db_path, pool_db_path)
    try:
        payload = _strict_payload(read_json(), route_fields[path])
        if path == "/api/business-v2/sync-legacy":
            result = control.sync_legacy_cards()
        elif path == "/api/business-v2/cards/move":
            result = control.move_card(
                payload.get("card_id"),
                payload.get("target_pool"),
                actor=payload.get("actor"),
                reason=payload.get("reason"),
            )
        elif path == "/api/business-v2/cards/limits":
            result = control.update_limits(
                payload.get("card_id"),
                max_use=payload.get("max_use"),
                failure_limit=payload.get("failure_limit"),
                actor=payload.get("actor"),
                reason=payload.get("reason"),
            )
        elif path == "/api/business-v2/cards/recover":
            result = control.recover_card(
                payload.get("card_id"),
                actor=payload.get("actor"),
                reason=payload.get("reason"),
            )
        elif path == "/api/business-v2/cards/state":
            result = control.set_operational_state(
                payload.get("card_id"),
                payload.get("state"),
                actor=payload.get("actor"),
                reason=payload.get("reason"),
            )
        elif path == "/api/business-v2/pools/minimum-balance":
            result = control.set_minimum_balance(
                payload.get("category"),
                payload.get("minimum_balance_minor"),
                actor=payload.get("actor"),
                reason=payload.get("reason"),
            )
        elif path == "/api/business-v2/pools/balance-sync":
            result = control.sync_category_balances(
                payload.get("category"), balance_provider
            )
        elif path == "/api/business-v2/events/consume":
            result = control.consume_notification_outbox(
                payload.get("mode"), limit=payload.get("limit")
            )
        elif path == "/api/business-v2/resource/reserve":
            result = control.reserve_payload(payload)
        elif path == "/api/business-v2/resource/release":
            control.release_payload(payload)
            _send_empty(handler)
            return True
        else:
            result = control.retire_payload(payload)
        _send_json(handler, 200, result)
    except BaseException as error:
        _safe_error(handler, error)
    return True


def is_resource_endpoint(path: str) -> bool:
    return path.startswith(RESOURCE_PREFIX)


__all__ = [
    "BUSINESS_V2_CONSOLE_PATH",
    "BusinessV2Control",
    "BusinessV2ControlError",
    "CARD_POOL_HTTP_CONTRACT_VERSION",
    "CARD_POOL_V2_DB_PATH",
    "LEGACY_CARD_COLUMNS",
    "LegacySchemaError",
    "OrderSourceUnavailable",
    "POOL_PAGE_VIEWS",
    "dispatch_get",
    "dispatch_post",
    "is_resource_endpoint",
]
