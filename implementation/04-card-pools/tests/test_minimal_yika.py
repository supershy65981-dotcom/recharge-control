from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import minimal_card_pool
from minimal_card_pool import (
    ConflictError,
    MinimalCardPool,
    OperationUncertain,
    SchemaError,
    ValidationError,
)
from minimal_card_pool_console import MinimalCardPoolConsole
from minimal_group03_port import CardBalanceUnavailable, MinimalGroup03CardPort
from minimal_integrations import (
    DirectCardMaterial,
    FakeCardProvider,
    FakeWeComExceptionNotifier,
    IntegrationValidationError,
    ProviderBalanceResult,
    ProviderCardSummary,
    ProviderOperationResult,
)
from minimal_yika import (
    FakeYikaTransport,
    ForcedYikaConnectTransport,
    MinimalYikaCoordinator,
    READ_REQUEST_TIMEOUT_SECONDS,
    WRITE_REQUEST_TIMEOUT_SECONDS,
    YIKA_API_HOST,
    YIKA_PROXY_HOST,
    YIKA_PROXY_PORT,
    YikaContractIncomplete,
    YikaAuthenticationRejected,
    YikaHttpProvider,
    YikaOperationRequest,
    YikaPermissionRejected,
    YikaProtocolError,
    YikaProviderDisabled,
    YikaTransportResponse,
    YikaUncertain,
)


REQUIRED_SENSITIVE_SHAPES = (
    "4111 1111 1111 1111",
    "1 2 3",
    "session=synthetic",
    "Bearer synthetic",
    "sk-proj-synthetic",
    "AKIASYNTHETICONLY0000",
    "ghp_synthetic",
    "xoxb-synthetic",
    "AIzaSyntheticOnly000000000000",
    "api_key:synthetic",
    "client_secret:synthetic",
    "access_token:synthetic",
)


def timestamp(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class MutableClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 9, tzinfo=timezone.utc)

    def __call__(self) -> str:
        return timestamp(self.value)


def response(status: int, data: object, *, request_id: str = "req_1") -> YikaTransportResponse:
    body = json.dumps(
        {"requestId": request_id, "code": "OK", "message": "Success", "data": data},
        separators=(",", ":"),
    ).encode()
    return YikaTransportResponse(status, (("Content-Type", "application/json"),), body)


class CommitAfterConnection:
    def __init__(self, inner: sqlite3.Connection) -> None:
        self.inner = inner
        self.fail_after_commit = False

    @property
    def in_transaction(self) -> bool:
        return self.inner.in_transaction

    def commit(self) -> None:
        self.inner.commit()
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise sqlite3.OperationalError("synthetic post-commit failure")

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


class MinimalYikaSchemaAndBalanceTests(unittest.TestCase):
    def test_v2_to_v4_preserves_card_as_unknown_and_creates_exact_three_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "v2.sqlite3"
            connection = sqlite3.connect(database)
            root = Path(__file__).resolve().parents[1]
            connection.executescript(
                (root / "minimal_migrations/001_minimal_card_pools.sql").read_text()
            )
            connection.executescript(
                (root / "minimal_migrations/002_atomic_order_lock.sql").read_text()
            )
            connection.execute(
                """
                INSERT INTO cards(
                    card_id, pool_name, balance_minor, currency,
                    success_count, failure_count, total_use_count,
                    occupied, enabled, created_at, updated_at
                ) VALUES ('legacy_card', 'plus', 500, 'USD', 2, 1, 3, 0, 1, ?, ?)
                """,
                ("2026-08-08T00:00:00Z", "2026-08-08T00:00:00Z"),
            )
            connection.commit()
            connection.close()
            with MinimalCardPool.open(database, now=lambda: "2026-08-09T00:00:00Z") as domain:
                self.assertEqual(4, domain.connection.execute("PRAGMA user_version").fetchone()[0])
                tables = {
                    row[0]
                    for row in domain.connection.execute(
                        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                }
                self.assertEqual({"card_pools", "cards", "yika_card_operations"}, tables)
                card = domain.get_card("legacy_card")
                self.assertEqual((2, 1, 3, "UNKNOWN"), (
                    card.success_count,
                    card.failure_count,
                    card.total_use_count,
                    card.yika_status,
                ))
                self.assertFalse(card.balance_fresh)
                self.assertFalse(card.eligible)

    def test_v3_failure_rolls_back_then_official_migration_repairs_forward(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(__file__).resolve().parents[1]
            database = Path(directory) / "repair.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(
                (root / "minimal_migrations/001_minimal_card_pools.sql").read_text(
                    encoding="utf-8"
                )
            )
            connection.executescript(
                (root / "minimal_migrations/002_atomic_order_lock.sql").read_text(
                    encoding="utf-8"
                )
            )
            connection.close()

            official = (
                root / "minimal_migrations/003_yika_card_operations.sql"
            ).read_text(encoding="utf-8")
            failing = Path(directory) / "003_failing.sql"
            failing.write_text(
                official.replace(
                    "PRAGMA user_version = 3;",
                    "THIS_STATEMENT_MUST_FAIL;\nPRAGMA user_version = 3;",
                ),
                encoding="utf-8",
            )
            with patch.dict(minimal_card_pool.MIGRATION_PATHS, {3: failing}):
                with self.assertRaises(SchemaError):
                    MinimalCardPool.open(database)

            connection = sqlite3.connect(database)
            try:
                self.assertEqual(
                    2, connection.execute("PRAGMA user_version").fetchone()[0]
                )
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_schema "
                        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                }
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(cards)")
                }
                self.assertEqual({"card_pools", "cards"}, tables)
                self.assertNotIn("available_balance_minor", columns)
            finally:
                connection.close()

            with MinimalCardPool.open(database) as repaired:
                self.assertEqual(
                    4,
                    repaired.connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0],
                )
                self.assertEqual(
                    {"card_pools", "cards", "yika_card_operations"},
                    {
                        row[0]
                        for row in repaired.connection.execute(
                            "SELECT name FROM sqlite_schema "
                            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )
                    },
                )

    def test_v3_to_v4_preserves_rows_and_adds_only_queue_rebuild_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(__file__).resolve().parents[1]
            database = Path(directory) / "v3-to-v4.sqlite3"
            connection = sqlite3.connect(database)
            for filename in (
                "001_minimal_card_pools.sql",
                "002_atomic_order_lock.sql",
                "003_yika_card_operations.sql",
            ):
                connection.executescript(
                    (root / "minimal_migrations" / filename).read_text(
                        encoding="utf-8"
                    )
                )
            connection.execute(
                """
                INSERT INTO yika_card_operations(
                    operation_id, idempotency_key, operation_type, card_id,
                    status, attempt_count, provider_order_id,
                    provider_request_id, amount_minor, card_bin_code,
                    per_transaction_limit_minor, daily_limit_minor,
                    monthly_limit_minor, accepted_at, created_at, updated_at
                ) VALUES (
                    'legacy_open', ?, 'OPEN_CARD', NULL, 'UNCERTAIN', 1,
                    NULL, NULL, 100, '991004', NULL, NULL, NULL, NULL, ?, ?
                )
                """,
                (
                    "yik_" + "a" * 48,
                    "2026-08-09T00:00:00Z",
                    "2026-08-09T00:00:00Z",
                ),
            )
            connection.commit()
            connection.close()

            with MinimalCardPool.open(database) as domain:
                self.assertEqual(
                    4, domain.connection.execute("PRAGMA user_version").fetchone()[0]
                )
                operation = domain.get_yika_operation("legacy_open")
                self.assertEqual(
                    ("UNCERTAIN", 1, "Managed card", "", "", None),
                    (
                        operation.status,
                        operation.attempt_count,
                        operation.card_alias,
                        operation.cardholder_first_name,
                        operation.cardholder_last_name,
                        operation.queued_at,
                    ),
                )
                self.assertEqual(
                    {"card_pools", "cards", "yika_card_operations"},
                    {
                        row[0]
                        for row in domain.connection.execute(
                            "SELECT name FROM sqlite_schema "
                            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )
                    },
                )

    def test_v4_failure_rolls_back_legacy_rows_then_repairs_forward(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(__file__).resolve().parents[1]
            database = Path(directory) / "v4-rollback.sqlite3"
            connection = sqlite3.connect(database)
            for filename in (
                "001_minimal_card_pools.sql",
                "002_atomic_order_lock.sql",
                "003_yika_card_operations.sql",
            ):
                connection.executescript(
                    (root / "minimal_migrations" / filename).read_text(
                        encoding="utf-8"
                    )
                )
            connection.execute(
                """
                INSERT INTO yika_card_operations(
                    operation_id, idempotency_key, operation_type, card_id,
                    status, attempt_count, provider_order_id,
                    provider_request_id, amount_minor, card_bin_code,
                    per_transaction_limit_minor, daily_limit_minor,
                    monthly_limit_minor, accepted_at, created_at, updated_at
                ) VALUES (
                    'legacy_v4_rollback', ?, 'OPEN_CARD', NULL, 'UNCERTAIN', 1,
                    NULL, NULL, NULL, '991004', NULL, NULL, NULL, NULL, ?, ?
                )
                """,
                (
                    "yik_" + "b" * 48,
                    "2026-08-09T00:00:00Z",
                    "2026-08-09T00:00:00Z",
                ),
            )
            connection.commit()
            connection.close()

            official_path = root / "minimal_migrations/004_yika_operation_queue.sql"
            official = official_path.read_text(encoding="utf-8")
            failing = Path(directory) / "004_failing.sql"
            failing.write_text(
                official.replace(
                    "PRAGMA user_version = 4;",
                    "THIS_STATEMENT_MUST_FAIL;\nPRAGMA user_version = 4;",
                ),
                encoding="utf-8",
            )
            with patch.dict(minimal_card_pool.MIGRATION_PATHS, {4: failing}):
                with self.assertRaises(SchemaError):
                    MinimalCardPool.open(database)

            connection = sqlite3.connect(database)
            try:
                self.assertEqual(
                    3, connection.execute("PRAGMA user_version").fetchone()[0]
                )
                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(yika_card_operations)"
                    )
                }
                self.assertNotIn("card_alias", columns)
                self.assertNotIn("queued_at", columns)
                self.assertEqual(
                    ("legacy_v4_rollback", "UNCERTAIN", 1),
                    connection.execute(
                        "SELECT operation_id, status, attempt_count "
                        "FROM yika_card_operations"
                    ).fetchone(),
                )
                self.assertEqual(
                    {"card_pools", "cards", "yika_card_operations"},
                    {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_schema "
                            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                        )
                    },
                )
            finally:
                connection.close()

            with MinimalCardPool.open(database) as repaired:
                operation = repaired.get_yika_operation("legacy_v4_rollback")
                self.assertEqual(("UNCERTAIN", 1, None), (
                    operation.status, operation.attempt_count, operation.queued_at
                ))

    def test_saved_available_balance_drives_selection_while_freshness_is_display_only(self) -> None:
        clock = MutableClock()
        with MinimalCardPool.open(now=clock) as domain:
            domain.set_minimum_balance("plus", 400)
            domain.register_card("card_a", pool_name="plus", enabled=True)
            domain.apply_yika_balance(
                "card_a",
                balance_minor=1000,
                available_balance_minor=400,
                frozen_balance_minor=600,
                currency="USD",
                ledger_updated_at=clock(),
                yika_status="ACTIVE",
            )
            self.assertTrue(domain.get_card("card_a").eligible)
            clock.value += timedelta(seconds=20)
            self.assertTrue(domain.get_card("card_a").eligible)
            clock.value += timedelta(microseconds=1)
            stale = domain.get_card("card_a")
            self.assertFalse(stale.balance_fresh)
            self.assertTrue(stale.eligible)

    def test_failed_refresh_preserves_values_but_marks_stale(self) -> None:
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            domain.register_card("card_a", pool_name="plus", balance_minor=900)
            provider = FakeCardProvider(error_card_ids=("card_a",))
            result = provider.read_balance("card_a")
            self.assertEqual("ERROR", result.status)
            from minimal_integrations import apply_provider_balance

            apply_provider_balance(domain, provider, "card_a")
            card = domain.get_card("card_a")
            self.assertEqual((900, 900, 0), (
                card.balance_minor,
                card.available_balance_minor,
                card.frozen_balance_minor,
            ))
            self.assertFalse(card.balance_fresh)
            self.assertFalse(card.eligible)

    def test_active_batch_refresh_is_fail_closed_and_preserves_stale_values(self) -> None:
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            for card_id in ("card_ok", "card_error", "card_canceled"):
                domain.register_card(
                    card_id,
                    pool_name="plus",
                    enabled=True,
                    yika_status="ACTIVE",
                )
                domain.apply_yika_balance(
                    card_id,
                    balance_minor=900,
                    available_balance_minor=900,
                    frozen_balance_minor=0,
                    currency="USD",
                    ledger_updated_at="2026-08-09T00:00:00Z",
                    yika_status="ACTIVE",
                )
            domain.sync_yika_card(
                "card_canceled", yika_status="CANCELED", currency="USD"
            )
            provider = FakeCardProvider(
                readings={"card_ok": (1200, "USD")},
                error_card_ids=("card_error",),
                card_statuses={"card_canceled": "CANCELED"},
            )
            results = MinimalYikaCoordinator(
                domain, provider
            ).refresh_active_balances(
                ("card_ok", "card_error", "card_canceled")
            )
            self.assertEqual(
                ("OK", "ERROR", "DISABLED"),
                tuple(result.status for result in results),
            )
            self.assertEqual(1200, domain.get_card("card_ok").available_balance_minor)
            self.assertTrue(domain.get_card("card_ok").balance_fresh)
            self.assertEqual(900, domain.get_card("card_error").available_balance_minor)
            self.assertFalse(domain.get_card("card_error").balance_fresh)
            canceled = domain.get_card("card_canceled")
            self.assertEqual(900, canceled.available_balance_minor)
            self.assertFalse(canceled.balance_fresh)
            self.assertFalse(canceled.enabled)
            self.assertNotIn(
                ("card_balance", "card_canceled"), provider.calls
            )

    def test_global_active_refresh_sweeps_every_pool_and_skips_non_active(self) -> None:
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            domain.register_card(
                "active_plus", pool_name="plus", enabled=True, yika_status="ACTIVE"
            )
            domain.register_card(
                "active_pro", pool_name="pro_5x", enabled=True, yika_status="ACTIVE"
            )
            domain.register_card(
                "inactive_plus", pool_name="plus", enabled=True, yika_status="ACTIVE"
            )
            domain.sync_yika_card(
                "inactive_plus", yika_status="CANCELED", currency="USD"
            )
            provider = FakeCardProvider(
                readings={
                    "active_plus": (101, "USD"),
                    "active_pro": (202, "USD"),
                    "inactive_plus": (303, "USD"),
                },
                card_statuses={"inactive_plus": "CANCELED"},
            )

            results = MinimalYikaCoordinator(
                domain, provider
            ).refresh_all_active_balances()

            self.assertEqual(
                ("active_plus", "active_pro"),
                tuple(result.card_id for result in results),
            )
            self.assertEqual(("OK", "OK"), tuple(result.status for result in results))
            self.assertEqual(101, domain.get_card("active_plus").available_balance_minor)
            self.assertEqual(202, domain.get_card("active_pro").available_balance_minor)
            self.assertIn(("card_balance", "active_plus"), provider.calls)
            self.assertIn(("card_balance", "active_pro"), provider.calls)
            self.assertNotIn(("card_balance", "inactive_plus"), provider.calls)

    def test_global_active_refresh_isolates_local_apply_and_stale_failures(self) -> None:
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            for card_id in ("a_apply_failure", "b_stale_failure", "c_ok"):
                domain.register_card(
                    card_id,
                    pool_name="plus",
                    enabled=True,
                    yika_status="ACTIVE",
                )
            class RecordingErrorProvider(FakeCardProvider):
                def read_balance(self, card_id: str) -> ProviderBalanceResult:
                    if card_id == "b_stale_failure":
                        self._calls.append(("card_balance", card_id))
                        return ProviderBalanceResult("ERROR", card_id)
                    return super().read_balance(card_id)

            provider = RecordingErrorProvider(
                readings={
                    "a_apply_failure": (101, "USD"),
                    "c_ok": (303, "USD"),
                },
            )
            original_apply = domain.apply_yika_balance
            original_mark_stale = domain.mark_balance_stale

            def apply_with_one_failure(card_id: str, **values: object):
                if card_id == "a_apply_failure":
                    raise sqlite3.OperationalError("synthetic apply failure")
                return original_apply(card_id, **values)

            def mark_with_one_failure(card_id: str):
                if card_id == "b_stale_failure":
                    raise sqlite3.OperationalError("synthetic stale failure")
                return original_mark_stale(card_id)

            with (
                patch.object(
                    domain,
                    "apply_yika_balance",
                    side_effect=apply_with_one_failure,
                ),
                patch.object(
                    domain,
                    "mark_balance_stale",
                    side_effect=mark_with_one_failure,
                ),
            ):
                results = MinimalYikaCoordinator(
                    domain, provider
                ).refresh_all_active_balances()

            self.assertEqual(
                ("ERROR", "ERROR", "OK"),
                tuple(result.status for result in results),
            )
            self.assertEqual(
                ("a_apply_failure", "b_stale_failure", "c_ok"),
                tuple(result.card_id for result in results),
            )
            self.assertEqual(
                {
                    ("card_balance", "a_apply_failure"),
                    ("card_balance", "b_stale_failure"),
                    ("card_balance", "c_ok"),
                },
                {
                    call for call in provider.calls if call[0] == "card_balance"
                },
            )
            self.assertEqual(303, domain.get_card("c_ok").available_balance_minor)
            self.assertTrue(domain.get_card("c_ok").balance_fresh)

    def test_card_material_is_ephemeral_and_active_only(self) -> None:
        material = DirectCardMaterial("4111111111111111", 9, 2032, "987")
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            domain.register_card(
                "active_card", pool_name="plus", enabled=True, yika_status="ACTIVE"
            )
            domain.register_card(
                "inactive_card", pool_name="plus", enabled=True, yika_status="ACTIVE"
            )
            domain.sync_yika_card(
                "inactive_card", yika_status="FROZEN", currency="USD"
            )
            provider = FakeCardProvider(
                card_materials={
                    "active_card": material,
                    "inactive_card": material,
                },
                card_statuses={"inactive_card": "FROZEN"},
            )
            coordinator = MinimalYikaCoordinator(domain, provider)

            self.assertIs(material, coordinator.card_material("active_card"))
            self.assertIn(("card_material", "active_card"), provider.calls)
            with self.assertRaises(ValidationError):
                coordinator.card_material("inactive_card")
            self.assertNotIn(("card_material", "inactive_card"), provider.calls)

            database_dump = "\n".join(domain.connection.iterdump())
            self.assertNotIn(material.card_number, database_dump)
            self.assertNotIn(material.cvv, database_dump)

    def test_non_active_detail_refresh_never_reads_balance(self) -> None:
        statuses = ("CANCELED", "UNKNOWN", "FAILED", "FROZEN")
        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            for status in statuses:
                card_id = "card_" + status.casefold()
                domain.register_card(
                    card_id,
                    pool_name="plus",
                    enabled=True,
                    yika_status="ACTIVE",
                )
                domain.apply_yika_balance(
                    card_id,
                    balance_minor=900,
                    available_balance_minor=900,
                    frozen_balance_minor=0,
                    currency="USD",
                    ledger_updated_at="2026-08-09T00:00:00Z",
                    yika_status="ACTIVE",
                )
            provider = FakeCardProvider(
                readings={"card_" + value.casefold(): (1200, "USD") for value in statuses},
                card_statuses={"card_" + value.casefold(): value for value in statuses},
            )
            coordinator = MinimalYikaCoordinator(domain, provider)
            for status in statuses:
                card_id = "card_" + status.casefold()
                summary, balance = coordinator.refresh_card_detail(card_id)
                self.assertEqual(status, summary.yika_status)
                self.assertEqual("DISABLED", balance.status)
                card = domain.get_card(card_id)
                self.assertEqual(900, card.available_balance_minor)
                self.assertFalse(card.balance_fresh)
                self.assertFalse(card.enabled)
                self.assertFalse(card.eligible)
                self.assertNotIn(("card_balance", card_id), provider.calls)


class MinimalYikaOperationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z")
        self.domain.register_card("card_a", pool_name="plus", balance_minor=1000)
        self.domain.register_card("card_b", pool_name="plus", balance_minor=1000)

    def tearDown(self) -> None:
        self.domain.close()

    def test_uncertain_write_reuses_one_key_once_then_manual_review(self) -> None:
        provider = FakeCardProvider(
            operation_script=(YikaUncertain("first"), YikaUncertain("second"))
        )
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        key = coordinator.new_idempotency_key()
        operation = coordinator.submit(
            YikaOperationRequest("FREEZE", key, card_id="card_a")
        )
        self.assertEqual(("MANUAL_REVIEW", 2), (
            operation.status,
            operation.attempt_count,
        ))
        self.assertEqual(
            [key, key],
            [value for name, value in provider.calls if name == "idempotency"],
        )
        replay = coordinator.submit(
            YikaOperationRequest("FREEZE", key, card_id="card_a")
        )
        self.assertEqual(operation, replay)
        self.assertEqual(2, len([name for name, _ in provider.calls if name == "write"]))

    def test_crash_after_first_send_replay_uses_only_remaining_attempt(self) -> None:
        key = "yik_" + "c" * 48
        request = YikaOperationRequest("FREEZE", key, card_id="card_a")
        self.domain.create_yika_operation("FREEZE", key, card_id="card_a")
        accepted = ProviderOperationResult(
            "PENDING",
            "freeze_order",
            "freeze_request",
            "2026-08-09T00:00:00Z",
        )
        provider = FakeCardProvider(operation_script=(accepted, accepted))

        # Simulate a process dying after the first transport response but
        # before its local result transaction starts.
        provider.freeze_card("card_a", key)
        operation = MinimalYikaCoordinator(self.domain, provider).submit(request)

        self.assertEqual(("PENDING", 2), (
            operation.status,
            operation.attempt_count,
        ))
        self.assertEqual(
            [key, key],
            [value for name, value in provider.calls if name == "idempotency"],
        )
        replay = MinimalYikaCoordinator(self.domain, provider).submit(request)
        self.assertEqual(operation, replay)
        self.assertEqual(
            2,
            len([name for name, _value in provider.calls if name == "write"]),
        )

    def test_concurrent_attempt_one_replay_reserves_one_remaining_send(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "attempt-replay.sqlite3"
            key = "yik_" + "d" * 48
            with MinimalCardPool.open(database) as creator:
                creator.register_card(
                    "card_a", pool_name="plus", balance_minor=1000
                )
                creator.create_yika_operation(
                    "FREEZE", key, card_id="card_a"
                )

            provider = FakeCardProvider(
                operation_script=(YikaUncertain("remaining attempt"),)
            )
            request = YikaOperationRequest("FREEZE", key, card_id="card_a")
            barrier = threading.Barrier(6)
            errors: list[BaseException] = []

            def replay() -> None:
                try:
                    barrier.wait()
                    with MinimalCardPool.open(database) as domain:
                        MinimalYikaCoordinator(domain, provider).submit(request)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=replay) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual([], errors)
            self.assertEqual(
                1,
                len([name for name, _value in provider.calls if name == "write"]),
            )
            with MinimalCardPool.open(database) as check:
                operation = check.list_yika_operations()[0]
                self.assertEqual(("MANUAL_REVIEW", 2), (
                    operation.status,
                    operation.attempt_count,
                ))

    def test_commit_uncertainty_blocks_coordinator_before_transport(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "coordinator-poison.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card(
                    "card_a", pool_name="plus", balance_minor=1000
                )
            raw = sqlite3.connect(database, isolation_level=None)
            raw.row_factory = sqlite3.Row
            raw.execute("PRAGMA foreign_keys = ON")
            proxy = CommitAfterConnection(raw)
            domain = MinimalCardPool(proxy)
            provider = FakeCardProvider()
            coordinator = MinimalYikaCoordinator(domain, provider)
            try:
                proxy.fail_after_commit = True
                with self.assertRaises(OperationUncertain):
                    coordinator.submit(
                        YikaOperationRequest(
                            "FREEZE",
                            coordinator.new_idempotency_key(),
                            card_id="card_a",
                        )
                    )
                self.assertEqual((), provider.calls)
                with self.assertRaises(OperationUncertain):
                    coordinator.account_balance()
                self.assertEqual((), provider.calls)
            finally:
                domain.close()

    def test_open_card_initial_amount_is_optional_in_dto_and_storage(self) -> None:
        accepted = ProviderOperationResult(
            "PENDING",
            "open_without_amount",
            "open_request",
            "2026-08-09T00:00:00Z",
        )
        coordinator = MinimalYikaCoordinator(
            self.domain,
            FakeCardProvider(operation_script=(accepted,)),
        )
        operation = coordinator.submit(
            YikaOperationRequest(
                "OPEN_CARD",
                coordinator.new_idempotency_key(),
                card_bin_code="991004",
            )
        )
        self.assertEqual(("PENDING", None), (
            operation.status,
            operation.amount_minor,
        ))

    def test_same_card_has_one_active_write_while_different_cards_can_proceed(self) -> None:
        coordinator = MinimalYikaCoordinator(self.domain, FakeCardProvider())
        first = coordinator.submit(
            YikaOperationRequest(
                "RECHARGE",
                coordinator.new_idempotency_key(),
                card_id="card_a",
                amount_minor=100,
            )
        )
        self.assertEqual("PENDING", first.status)
        with self.assertRaises(ConflictError):
            coordinator.submit(
                YikaOperationRequest(
                    "REFUND",
                    coordinator.new_idempotency_key(),
                    card_id="card_a",
                    amount_minor=50,
                )
            )
        second = coordinator.submit(
            YikaOperationRequest(
                "RECHARGE",
                coordinator.new_idempotency_key(),
                card_id="card_b",
                amount_minor=100,
            )
        )
        self.assertEqual("PENDING", second.status)

    def test_database_concurrency_serializes_same_card_not_different_cards(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "yika-concurrency.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card("card_a", pool_name="plus", balance_minor=1000)
                creator.register_card("card_b", pool_name="plus", balance_minor=1000)

            barrier = threading.Barrier(6)
            outcomes: list[str] = []
            outcome_lock = threading.Lock()

            def same_card_worker(number: int) -> None:
                barrier.wait()
                try:
                    with MinimalCardPool.open(database) as domain:
                        domain.create_yika_operation(
                            "RECHARGE",
                            "yik_" + f"{number:048x}",
                            card_id="card_a",
                            amount_minor=100,
                        )
                    result = "created"
                except ConflictError:
                    result = "conflict"
                with outcome_lock:
                    outcomes.append(result)

            threads = [
                threading.Thread(target=same_card_worker, args=(number,))
                for number in range(1, 7)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(1, outcomes.count("created"))
            self.assertEqual(5, outcomes.count("conflict"))

            with MinimalCardPool.open(database) as domain:
                active = domain.list_yika_operations("UNCERTAIN")
                domain.apply_yika_operation_result(
                    active[0].operation_id,
                    "FAILED",
                    provider_order_id=None,
                    provider_request_id=None,
                    accepted_at=None,
                )

            barrier = threading.Barrier(2)
            outcomes.clear()

            def different_card_worker(card_id: str, digit: str) -> None:
                barrier.wait()
                with MinimalCardPool.open(database) as domain:
                    domain.create_yika_operation(
                        "RECHARGE",
                        "yik_" + digit * 48,
                        card_id=card_id,
                        amount_minor=100,
                    )
                with outcome_lock:
                    outcomes.append(card_id)

            threads = [
                threading.Thread(
                    target=different_card_worker, args=("card_a", "a")
                ),
                threading.Thread(
                    target=different_card_worker, args=("card_b", "b")
                ),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertCountEqual(("card_a", "card_b"), outcomes)

    def test_pending_write_does_not_remove_card_from_customer_selection(self) -> None:
        coordinator = MinimalYikaCoordinator(self.domain, FakeCardProvider())
        coordinator.submit(
            YikaOperationRequest(
                "RECHARGE",
                coordinator.new_idempotency_key(),
                card_id="card_a",
                amount_minor=100,
            )
        )
        lock = self.domain.obtain_card("order_a", "plus")
        self.assertIsNotNone(lock)

    def test_open_success_binds_new_disabled_public_card(self) -> None:
        result = ProviderOperationResult(
            "SUCCEEDED",
            "open_order",
            "open_request",
            "2026-08-09T00:00:00Z",
            "opened_card",
        )
        coordinator = MinimalYikaCoordinator(
            self.domain, FakeCardProvider(operation_script=(result,))
        )
        operation = coordinator.submit(
            YikaOperationRequest(
                "OPEN_CARD",
                coordinator.new_idempotency_key(),
                amount_minor=100,
                card_bin_code="991004",
            )
        )
        card = self.domain.get_card("opened_card")
        self.assertEqual(("SUCCEEDED", "opened_card"), (
            operation.status,
            operation.card_id,
        ))
        self.assertEqual(("public", False), (card.pool_name, card.enabled))

    def test_batch_open_queues_atomically_then_single_executor_consumes(self) -> None:
        first_key = MinimalYikaCoordinator.new_idempotency_key()
        second_key = MinimalYikaCoordinator.new_idempotency_key()
        provider = FakeCardProvider(
            operation_script=(
                ProviderOperationResult(
                    "SUCCEEDED",
                    "open_order_1",
                    "open_request_1",
                    "2026-08-09T00:00:00Z",
                    "opened_batch_1",
                ),
                ProviderOperationResult(
                    "SUCCEEDED",
                    "open_order_2",
                    "open_request_2",
                    "2026-08-09T00:00:00Z",
                    "opened_batch_2",
                ),
            )
        )
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        queued = coordinator.queue_open_batch(
            (
                YikaOperationRequest(
                    "OPEN_CARD", first_key, amount_minor=100,
                    card_bin_code="991004", card_alias="Batch one",
                ),
                YikaOperationRequest(
                    "OPEN_CARD", second_key, amount_minor=None,
                    card_bin_code="991004", card_alias="Batch two",
                ),
            )
        )
        self.assertEqual(
            (("QUEUED", 0), ("QUEUED", 0)),
            tuple((item.status, item.attempt_count) for item in queued),
        )
        self.assertEqual((), provider.calls)

        first = coordinator.execute_queued_once()
        second = coordinator.execute_queued_once()
        self.assertIsNone(coordinator.execute_queued_once())
        assert first is not None and second is not None
        self.assertEqual(("SUCCEEDED", "SUCCEEDED"), (first.status, second.status))
        self.assertEqual(
            ("public", False),
            (
                self.domain.get_card("opened_batch_1").pool_name,
                self.domain.get_card("opened_batch_1").enabled,
            ),
        )
        self.assertEqual(
            ("public", False),
            (
                self.domain.get_card("opened_batch_2").pool_name,
                self.domain.get_card("opened_batch_2").enabled,
            ),
        )
        self.assertEqual(
            [first_key, second_key],
            [value for name, value in provider.calls if name == "idempotency"],
        )

    def test_batch_open_unknown_retries_same_key_once_and_never_partially_inserts(self) -> None:
        provider = FakeCardProvider(
            operation_script=(YikaUncertain("first"), YikaUncertain("second"))
        )
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        key = coordinator.new_idempotency_key()
        queued = coordinator.queue_open_batch(
            (
                YikaOperationRequest(
                    "OPEN_CARD", key, card_bin_code="991004"
                ),
            )
        )
        self.assertEqual("QUEUED", queued[0].status)
        result = coordinator.execute_queued_once()
        assert result is not None
        self.assertEqual(("MANUAL_REVIEW", 2), (result.status, result.attempt_count))
        self.assertEqual(
            [key, key],
            [value for name, value in provider.calls if name == "idempotency"],
        )

        duplicate = coordinator.new_idempotency_key()
        with self.assertRaises(ValidationError):
            coordinator.queue_open_batch(
                (
                    YikaOperationRequest(
                        "OPEN_CARD", duplicate, card_bin_code="991004"
                    ),
                    YikaOperationRequest(
                        "OPEN_CARD", duplicate, card_bin_code="991004"
                    ),
                )
            )
        self.assertEqual(1, len(self.domain.list_yika_operations()))

    def test_claimed_queue_crash_retains_marker_and_uses_only_remaining_send(self) -> None:
        key = MinimalYikaCoordinator.new_idempotency_key()
        first_coordinator = MinimalYikaCoordinator(self.domain, FakeCardProvider())
        queued = first_coordinator.queue_open_batch((
            YikaOperationRequest(
                "OPEN_CARD", key, card_bin_code="991004", card_alias="Crash safe"
            ),
        ))[0]
        self.assertIsNotNone(queued.queued_at)

        claimed = self.domain.claim_next_queued_yika_operation()
        assert claimed is not None
        self.assertEqual(("UNCERTAIN", 1), (claimed.status, claimed.attempt_count))
        self.assertEqual(queued.queued_at, claimed.queued_at)

        provider = FakeCardProvider(operation_script=(
            ProviderOperationResult(
                "SUCCEEDED",
                "open_order_after_crash",
                "open_request_after_crash",
                "2026-08-09T00:00:00Z",
                "opened_after_crash",
            ),
        ))
        recovered = MinimalYikaCoordinator(self.domain, provider).execute_queued_once()
        assert recovered is not None
        self.assertEqual(("SUCCEEDED", 2), (recovered.status, recovered.attempt_count))
        self.assertEqual(queued.queued_at, recovered.queued_at)
        self.assertEqual(
            [key],
            [value for name, value in provider.calls if name == "idempotency"],
        )
        self.assertEqual(("public", False), (
            self.domain.get_card("opened_after_crash").pool_name,
            self.domain.get_card("opened_after_crash").enabled,
        ))

    def test_open_success_without_card_id_enters_manual_without_retry(self) -> None:
        result = ProviderOperationResult(
            "SUCCEEDED", "open_order", "open_request", "2026-08-09T00:00:00Z"
        )
        provider = FakeCardProvider(operation_script=(result,))
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        operation = coordinator.submit(
            YikaOperationRequest(
                "OPEN_CARD",
                coordinator.new_idempotency_key(),
                amount_minor=100,
                card_bin_code="991004",
            )
        )
        self.assertEqual(("MANUAL_REVIEW", 1), (
            operation.status,
            operation.attempt_count,
        ))
        self.assertEqual(1, len([name for name, _ in provider.calls if name == "write"]))

    def test_freeze_disables_and_unfreeze_does_not_reenable(self) -> None:
        freeze_result = ProviderOperationResult(
            "SUCCEEDED", "freeze_order", "freeze_request", "2026-08-09T00:00:00Z"
        )
        provider = FakeCardProvider(operation_script=(freeze_result,))
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        frozen = coordinator.submit(
            YikaOperationRequest(
                "FREEZE", coordinator.new_idempotency_key(), card_id="card_a"
            )
        )
        self.assertEqual("SUCCEEDED", frozen.status)
        self.assertEqual(("FROZEN", False), (
            self.domain.get_card("card_a").yika_status,
            self.domain.get_card("card_a").enabled,
        ))
        unfreeze_result = ProviderOperationResult(
            "SUCCEEDED", "unfreeze_order", "unfreeze_request", "2026-08-09T00:00:00Z"
        )
        provider._operation_script.append(unfreeze_result)
        unfrozen = coordinator.submit(
            YikaOperationRequest(
                "UNFREEZE", coordinator.new_idempotency_key(), card_id="card_a"
            )
        )
        self.assertEqual("SUCCEEDED", unfrozen.status)
        self.assertEqual(("ACTIVE", False), (
            self.domain.get_card("card_a").yika_status,
            self.domain.get_card("card_a").enabled,
        ))

    def test_sync_new_and_external_frozen_preserve_local_history(self) -> None:
        provider = FakeCardProvider(
            card_statuses={"card_a": "FROZEN", "card_new": "ACTIVE"}
        )
        coordinator = MinimalYikaCoordinator(self.domain, provider)
        synced = coordinator.sync_cards()
        self.assertEqual(("card_a", "card_new"), synced)
        existing = self.domain.get_card("card_a")
        new = self.domain.get_card("card_new")
        self.assertEqual(("plus", False, "FROZEN"), (
            existing.pool_name,
            existing.enabled,
            existing.yika_status,
        ))
        self.assertEqual(("public", False, "ACTIVE"), (
            new.pool_name,
            new.enabled,
            new.yika_status,
        ))


class MinimalYikaHttpProviderTests(unittest.TestCase):
    def provider(
        self,
        transport: FakeYikaTransport,
        *,
        enabled: bool = True,
        contract_verified: bool = True,
        host_write_enabled: bool | None = True,
    ) -> YikaHttpProvider:
        return YikaHttpProvider(
            "key_id",
            "secret_value",
            transport,
            enabled=enabled,
            contract_verified=contract_verified,
            host_write_gate=(
                None
                if host_write_enabled is None
                else lambda: host_write_enabled
            ),
            epoch_seconds=lambda: 1_786_227_200,
            nonce=lambda: "a" * 32,
        )

    def test_provider_defaults_closed_and_repr_redacts_credentials(self) -> None:
        transport = FakeYikaTransport()
        provider = self.provider(transport, enabled=False)
        self.assertFalse(provider.enabled)
        self.assertNotIn("key_id", repr(provider))
        self.assertNotIn("secret_value", repr(provider))
        with self.assertRaises(YikaProviderDisabled):
            provider.ping()
        self.assertEqual((), transport.requests)

    def test_sensitive_resource_identifiers_are_rejected_before_transport(self) -> None:
        transport = FakeYikaTransport()
        provider = self.provider(transport)
        for value in (
            "123",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
            "cookie:secret",
            *REQUIRED_SENSITIVE_SHAPES,
            "api_key:synthetic",
            "api-key:synthetic",
            "apikey:synthetic",
            "secret:synthetic",
            "credential:synthetic",
            "password:synthetic",
            "passwd:synthetic",
            "client_secret:synthetic",
            "client-secret:synthetic",
            "sk_live_synthetic",
            "ghp_synthetic",
            "github_pat_synthetic",
        ):
            with self.subTest(value=value):
                with self.assertRaises(YikaProtocolError) as read_error:
                    provider.read_balance(value)
                with self.assertRaises(IntegrationValidationError) as quote_error:
                    provider.quote_fee("OPEN_CARD", value, 100)
                with self.assertRaises(IntegrationValidationError) as open_error:
                    provider.open_card(
                        "yik_" + "6" * 48,
                        value,
                        None,
                        "",
                        "",
                        "",
                    )
                for error in (read_error.exception, quote_error.exception, open_error.exception):
                    self.assertNotIn(value, repr(error))
        self.assertEqual((), transport.requests)

    def test_provider_assigned_numeric_card_id_is_not_misclassified_as_pan(self) -> None:
        provider_card_id = "4111" + "1" * 12
        transport = FakeYikaTransport(
            (
                response(
                    200,
                    [
                        {
                            "cardId": provider_card_id,
                            "maskedCardNumber": "synthetic-mask",
                            "status": "ACTIVATED",
                            "currency": "USD",
                        },
                        {
                            "cardId": "card_unknown_status",
                            "maskedCardNumber": "synthetic-mask",
                            "status": "SUSPENDED",
                            "currency": "USD",
                        },
                    ],
                ),
            )
        )
        cards = self.provider(transport).list_cards()
        self.assertEqual(
            ((provider_card_id, "ACTIVE"), ("card_unknown_status", "UNKNOWN")),
            tuple((card.card_id, card.yika_status) for card in cards),
        )

        malformed = FakeYikaTransport(
            (
                response(
                    200,
                    [
                        {
                            "cardId": "card_bad_status",
                            "status": "active",
                            "currency": "USD",
                        }
                    ],
                ),
            )
        )
        with self.assertRaises(YikaProtocolError):
            self.provider(malformed).list_cards()

        equal_to_pan = FakeYikaTransport(
            (
                response(
                    200,
                    [
                        {
                            "cardId": provider_card_id,
                            "cardNumber": provider_card_id,
                            "status": "ACTIVATED",
                            "currency": "USD",
                        }
                    ],
                ),
            )
        )
        with self.assertRaises(YikaProtocolError):
            self.provider(equal_to_pan).list_cards()

    def test_write_requires_verified_contract_and_injected_host_gate(self) -> None:
        key = "yik_" + "e" * 48
        transport = FakeYikaTransport()
        unverified = self.provider(
            transport,
            contract_verified=False,
            host_write_enabled=True,
        )
        with self.assertRaises(YikaContractIncomplete):
            unverified.open_card(key, "991004", None, "", "", "")
        self.assertEqual((), transport.requests)

        host_closed = self.provider(
            transport,
            contract_verified=True,
            host_write_enabled=None,
        )
        with self.assertRaises(YikaProviderDisabled):
            host_closed.open_card(key, "991004", None, "", "", "")
        self.assertEqual((), transport.requests)

        with MinimalCardPool.open() as domain:
            coordinator = MinimalYikaCoordinator(
                domain,
                FakeCardProvider(contract_verified=False),
            )
            with self.assertRaises(YikaContractIncomplete):
                coordinator.submit(
                    YikaOperationRequest(
                        "OPEN_CARD", key, card_bin_code="991004"
                    )
                )
            self.assertEqual([], domain.list_yika_operations())
            coordinator = MinimalYikaCoordinator(
                domain,
                FakeCardProvider(host_write_enabled=False),
            )
            with self.assertRaises(YikaProviderDisabled):
                coordinator.submit(
                    YikaOperationRequest(
                        "OPEN_CARD", key, card_bin_code="991004"
                    )
                )
            self.assertEqual([], domain.list_yika_operations())

    def test_invalid_provider_dto_is_normalized_to_protocol_error(self) -> None:
        transport = FakeYikaTransport(
            (
                response(
                    200,
                    {
                        "balance": "10.00",
                        "frozenBalance": "2.00",
                        "availableBalance": "9.00",
                        "currency": "USD",
                        "updatedAt": "2026-08-09T00:00:00Z",
                    },
                ),
            )
        )
        with self.assertRaisesRegex(YikaProtocolError, "response is invalid"):
            self.provider(transport).read_account_balance()

    def test_only_fixed_connect_proxy_host_and_port_are_accepted(self) -> None:
        with self.assertRaises(YikaProtocolError):
            ForcedYikaConnectTransport(443)
        transport = ForcedYikaConnectTransport()
        self.assertEqual((YIKA_PROXY_HOST, YIKA_PROXY_PORT), (
            transport.proxy_host,
            transport.proxy_port,
        ))

        class WrongTransport(FakeYikaTransport):
            @property
            def proxy_host(self) -> str:
                return "127.0.0.1"

        with self.assertRaises(YikaProtocolError):
            self.provider(WrongTransport())

    def test_ping_request_has_exact_path_hash_and_hmac_headers(self) -> None:
        transport = FakeYikaTransport(
            (response(200, {"serverTime": "2026-08-09T00:00:00Z", "environment": "PRODUCTION"}),)
        )
        result = self.provider(transport).ping()
        self.assertEqual("PRODUCTION", result.environment)
        request = transport.requests[0]
        headers = dict(request.headers)
        body_hash = hashlib.sha256(b"").hexdigest()
        canonical = "\n".join((
            "GET",
            "/partner-api/v1/ping",
            "",
            body_hash,
            "1786227200",
            "a" * 32,
        ))
        expected = hmac.new(
            b"secret_value", canonical.encode(), hashlib.sha256
        ).hexdigest()
        self.assertEqual("GET", request.method)
        self.assertEqual("/partner-api/v1/ping", request.path)
        self.assertEqual("", request.query)
        self.assertEqual(b"", request.body)
        self.assertEqual(
            {
                "Accept",
                "Host",
                "X-Api-Key",
                "X-Timestamp",
                "X-Nonce",
                "X-Content-SHA256",
                "X-Signature-Version",
                "X-Signature",
            },
            set(headers),
        )
        self.assertNotIn("Authorization", headers)
        self.assertEqual("application/json", headers["Accept"])
        self.assertEqual(YIKA_API_HOST, headers["Host"])
        self.assertEqual("key_id", headers["X-Api-Key"])
        self.assertEqual("1786227200", headers["X-Timestamp"])
        self.assertEqual("a" * 32, headers["X-Nonce"])
        self.assertEqual(body_hash, headers["X-Content-SHA256"])
        self.assertEqual("1", headers["X-Signature-Version"])
        self.assertEqual(expected, headers["X-Signature"])
        self.assertEqual(1.0, READ_REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(READ_REQUEST_TIMEOUT_SECONDS, request.timeout_seconds)

    def test_ping_normalizes_only_valid_iso_server_time_missing_timezone(self) -> None:
        provider_time = "2026-08-11T15:16:17"
        transport = FakeYikaTransport(
            (response(200, {"serverTime": provider_time, "environment": "production"}),)
        )
        result = self.provider(transport).ping()
        self.assertEqual(provider_time + "Z", result.server_time)
        self.assertEqual("production", result.environment)

        malformed = FakeYikaTransport(
            (response(200, {"serverTime": "not-a-time", "environment": "production"}),)
        )
        with self.assertRaises(YikaProtocolError):
            self.provider(malformed).ping()

    def test_ping_normalizes_bounded_high_precision_rfc3339_for_python_310(self) -> None:
        provider_time = (
            "2026-08-11T15:16:17." + "1234567890" * 3 + "12+08:00"
        )
        transport = FakeYikaTransport(
            (response(200, {"serverTime": provider_time, "environment": "production"}),)
        )
        result = self.provider(transport).ping()
        self.assertEqual("2026-08-11T15:16:17.123456+08:00", result.server_time)

        for malformed_time in (
            "2026-08-11T15:16:17.fraction+08:00",
            "2026-08-11T15:16:17.123456789+24:00",
            "2026-08-11T15:16:17."
            + "1" * 65
            + "+08:00",
        ):
            with self.subTest(server_time=malformed_time):
                malformed = FakeYikaTransport(
                    (
                        response(
                            200,
                            {"serverTime": malformed_time, "environment": "production"},
                        ),
                    )
                )
                with self.assertRaises(YikaProtocolError):
                    self.provider(malformed).ping()

    def test_ping_ignores_closed_write_gate_and_classifies_401_and_403(self) -> None:
        allowed = FakeYikaTransport(
            (
                response(
                    200,
                    {
                        "serverTime": "2026-08-09T00:00:00Z",
                        "environment": "PRODUCTION",
                    },
                ),
            )
        )
        self.assertEqual(
            "PRODUCTION",
            self.provider(allowed, host_write_enabled=False).ping().environment,
        )

        rejected = FakeYikaTransport((response(401, {}),))
        with self.assertRaises(YikaAuthenticationRejected):
            self.provider(rejected, host_write_enabled=False).ping()

        forbidden = FakeYikaTransport((response(403, {}),))
        with self.assertRaises(YikaPermissionRejected):
            self.provider(forbidden, host_write_enabled=False).ping()

    def test_known_account_list_sensitive_balance_fee_and_status_parse_strictly(self) -> None:
        card_id = "832500000000001"
        sensitive = {
            "cardId": card_id,
            "pan": "4242424242424242",
            "cvv": "123",
            "expirationDate": "03/29",
            "firstName": "A",
            "lastName": "B",
            "billingCountryCode": "US",
            "billingAddress": "x",
        }
        transport = FakeYikaTransport(
            (
                response(200, {"balance": "10.00", "frozenBalance": "1.00", "availableBalance": "9.00", "currency": "USD", "updatedAt": "2026-08-09T00:00:00Z"}),
                response(200, [{"balance": "10.00", "frozenBalance": "1.00", "availableBalance": "9.00", "currency": "USD", "updatedAt": "2026-08-08T00:00:00Z"}]),
                response(200, [{"cardId": card_id, "maskedCardNumber": "424242******4242", "status": "ACTIVE", "currency": "USD"}]),
                response(200, sensitive),
                response(200, sensitive),
                response(200, {"cardId": card_id, "balance": "3.2400", "frozenBalance": "0.0000", "availableBalance": "3.2400", "currency": "USD", "ledgerUpdatedAt": "2026-08-09T00:00:00Z"}),
                response(200, {"operation": "RECHARGE", "cardBinCode": "424242", "currency": "USD", "amount": "1.00", "totalFeeAmount": "0.10", "accountFeeAmount": "0.10", "cardFeeAmount": "0", "quotedAt": "2026-08-09T00:00:00Z"}),
                response(200, {"orderId": "order_1", "status": "PROCESSING", "acceptedAt": "2026-08-09T00:00:00Z"}),
            )
        )
        provider = self.provider(transport)
        account = provider.read_account_balance()
        ledger = provider.read_account_ledger()
        cards = provider.list_cards()
        material = provider.read_card_material(card_id)
        balance = provider.read_balance(card_id)
        quote_result = provider.quote_fee("RECHARGE", "424242", 100)
        operation = provider.read_operation_status("order_1")
        self.assertEqual((1000, 100, 900), (
            account.balance_minor,
            account.frozen_balance_minor,
            account.available_balance_minor,
        ))
        self.assertEqual((1000, 100, 900, "USD"), (
            ledger[0].balance_minor,
            ledger[0].frozen_balance_minor,
            ledger[0].available_balance_minor,
            ledger[0].currency,
        ))
        self.assertEqual(card_id, cards[0].card_id)
        self.assertIsNotNone(material)
        assert material is not None
        self.assertEqual((3, 2029), (material.exp_month, material.exp_year))
        self.assertEqual((324, 324, 0), (
            balance.balance_minor,
            balance.available_balance_minor,
            balance.frozen_balance_minor,
        ))
        self.assertEqual(10, quote_result.total_fee_minor)
        self.assertEqual("PENDING", operation.status)
        self.assertEqual(
            [
                "/partner-api/v1/account/balance",
                "/partner-api/v1/account/ledger",
                "/partner-api/v1/cards",
                "/partner-api/v1/cards/sensitive-data-inquiries",
                "/partner-api/v1/cards/sensitive-data-inquiries",
                "/partner-api/v1/cards/balance-inquiries",
                "/partner-api/v1/fee-quotes",
                "/partner-api/v1/card-operation-orders/order_1",
            ],
            [request.path for request in transport.requests],
        )

    def test_unconfirmed_limits_and_open_terminal_fail_closed(self) -> None:
        transport = FakeYikaTransport(
            (response(200, {"orderId": "open_1", "status": "SUCCEEDED", "acceptedAt": "2026-08-09T00:00:00Z"}),)
        )
        provider = self.provider(transport)
        with self.assertRaises(YikaContractIncomplete):
            provider.read_limits("card_a")
        with self.assertRaises(YikaContractIncomplete):
            provider.read_open_status("open_1")

    def test_open_omits_empty_optional_names_and_uses_major_usd_amount(self) -> None:
        transport = FakeYikaTransport(
            (
                response(
                    202,
                    {
                        "orderId": "open_1",
                        "status": "PENDING",
                        "acceptedAt": "2026-08-09T00:00:00Z",
                    },
                ),
            )
        )
        provider = self.provider(transport)
        key = "yik_" + "b" * 48
        operation = provider.open_card(
            key, "991004", 324, "Managed card", "", ""
        )
        request = transport.requests[0]
        payload = json.loads(request.body)
        headers = dict(request.headers)
        body_hash = hashlib.sha256(request.body).hexdigest()
        canonical = "\n".join((
            "POST",
            "/partner-api/v1/cards",
            "",
            body_hash,
            "1786227200",
            "a" * 32,
        ))
        expected = hmac.new(
            b"secret_value", canonical.encode(), hashlib.sha256
        ).hexdigest()
        self.assertEqual("PENDING", operation.status)
        self.assertEqual(
            {
                "cardBinCode": "991004",
                "rechargeAmount": 3.24,
                "cardAlias": "Managed card",
            },
            payload,
        )
        self.assertEqual(key, headers["Idempotency-Key"])
        self.assertEqual(expected, headers["X-Signature"])
        self.assertEqual(30.0, WRITE_REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(WRITE_REQUEST_TIMEOUT_SECONDS, request.timeout_seconds)

    def test_open_omits_optional_recharge_amount_when_absent(self) -> None:
        transport = FakeYikaTransport(
            (
                response(
                    202,
                    {
                        "orderId": "open_without_amount",
                        "status": "PENDING",
                        "acceptedAt": "2026-08-09T00:00:00Z",
                    },
                ),
            )
        )
        provider = self.provider(transport)
        provider.open_card(
            "yik_" + "f" * 48,
            "991004",
            None,
            "Managed card",
            "",
            "",
        )
        self.assertEqual(
            {"cardBinCode": "991004", "cardAlias": "Managed card"},
            json.loads(transport.requests[0].body),
        )

    def test_unverifiable_success_response_retries_same_key_once(self) -> None:
        incomplete = response(
            202,
            {
                "status": "PENDING",
                "acceptedAt": "2026-08-09T00:00:00Z",
            },
        )
        unexpected_success = response(
            200,
            {
                "orderId": "open_1",
                "status": "PENDING",
                "acceptedAt": "2026-08-09T00:00:00Z",
            },
        )
        transport = FakeYikaTransport((incomplete, unexpected_success))
        provider = self.provider(transport)
        with MinimalCardPool.open(
            now=lambda: "2026-08-09T00:00:00Z"
        ) as domain:
            coordinator = MinimalYikaCoordinator(domain, provider)
            key = coordinator.new_idempotency_key()
            operation = coordinator.submit(
                YikaOperationRequest(
                    "OPEN_CARD",
                    key,
                    amount_minor=100,
                    card_bin_code="991004",
                )
            )
        self.assertEqual(("MANUAL_REVIEW", 2), (
            operation.status,
            operation.attempt_count,
        ))
        self.assertEqual(2, len(transport.requests))
        self.assertEqual(
            [key, key],
            [dict(request.headers)["Idempotency-Key"] for request in transport.requests],
        )

    def test_sensitive_values_have_no_persistence_or_repr_path(self) -> None:
        material = DirectCardMaterial("4242424242424242", 12, 2030, "123")
        self.assertIs(DirectCardMaterial.__repr__, object.__repr__)
        self.assertFalse(hasattr(material, "__dict__"))
        with MinimalCardPool.open() as domain:
            columns = {
                row["name"].lower()
                for table in ("cards", "yika_card_operations")
                for row in domain.connection.execute(f"PRAGMA table_info({table})")
            }
        forbidden = {
            "pan",
            "card_number",
            "cvv",
            "expiry",
            "expiration_date",
            "exp_month",
            "exp_year",
            "address",
            "billing_address",
            "billing_country_code",
            "request_body",
            "response_body",
            "raw_exception",
        }
        self.assertTrue(columns.isdisjoint(forbidden))

    def test_sensitive_material_stays_out_of_sqlite_html_logs_and_wecom(self) -> None:
        pan = "4111111111111111"
        cvv = "9876"
        card_id = "provider_card_1"
        sensitive = {
            "cardId": card_id,
            "pan": pan,
            "cvv": cvv,
            "expirationDate": "12/29",
        }
        transport = FakeYikaTransport(
            (
                response(200, sensitive, request_id="sensitive_request"),
                response(
                    202,
                    {
                        "orderId": "freeze_order",
                        "status": "PENDING",
                        "acceptedAt": "2026-08-09T00:00:00Z",
                    },
                    request_id="write_request",
                ),
            )
        )
        provider = self.provider(transport)
        material = DirectCardMaterial(pan, 12, 2029, cvv)
        notifier = FakeWeComExceptionNotifier()

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "sensitive-negative.sqlite3"
            with MinimalCardPool.open(database) as domain:
                domain.register_card(
                    card_id, pool_name="plus", balance_minor=1000
                )
                coordinator = MinimalYikaCoordinator(domain, provider)
                operation = coordinator.submit(
                    YikaOperationRequest(
                        "FREEZE",
                        coordinator.new_idempotency_key(),
                        card_id=card_id,
                    )
                )
                notifier.publish(
                    "PROVIDER_API_ERROR",
                    "order_sensitive_probe",
                    "plus",
                    "2026-08-09T00:00:00Z",
                )
                console = MinimalCardPoolConsole(
                    domain,
                    yika=coordinator,
                    authorize=lambda _context: True,
                    verify_csrf=lambda _context: True,
                )
                page = console.handle(
                    "GET",
                    "/console/yika/operations",
                    host_context={},
                )
                request_count = len(transport.requests)
                manual_pan = console.handle(
                    "POST",
                    f"/console/yika/cards/{pan}/freeze",
                    "idempotency_key=" + coordinator.new_idempotency_key(),
                    host_context={},
                )
                self.assertEqual(400, manual_pan.status)
                self.assertEqual(request_count, len(transport.requests))

                stream = io.StringIO()
                logger = logging.getLogger("owner04-sensitive-negative")
                handler = logging.StreamHandler(stream)
                logger.addHandler(handler)
                logger.setLevel(logging.INFO)
                try:
                    logger.info(
                        "material=%r operation=%r request=%r events=%r",
                        material,
                        operation,
                        transport.requests[-1],
                        notifier.events,
                    )
                finally:
                    logger.removeHandler(handler)
                surfaces = page.text + stream.getvalue()

            database_bytes = database.read_bytes()
            for secret in (pan, cvv):
                self.assertNotIn(secret, surfaces)
                self.assertNotIn(secret.encode("ascii"), database_bytes)
                self.assertNotIn(secret, repr(transport.requests[-1]))


class Group03RefreshContractTests(unittest.TestCase):
    def test_post_outcome_refresh_failure_is_stale_without_blocking_report(self) -> None:
        class SequenceProvider(FakeCardProvider):
            def __init__(self) -> None:
                material = DirectCardMaterial("4242424242424242", 12, 2030, "123")
                super().__init__(card_materials={"card_a": material})
                self.balance_calls = 0

            def read_balance(self, card_id: str) -> ProviderBalanceResult:
                self.balance_calls += 1
                if self.balance_calls == 2:
                    return ProviderBalanceResult("ERROR", card_id)
                return ProviderBalanceResult(
                    "OK",
                    card_id,
                    500,
                    0,
                    500,
                    "USD",
                    "2026-08-09T00:00:00Z",
                    "ACTIVE",
                )

        with MinimalCardPool.open(now=lambda: "2026-08-09T00:00:00Z") as domain:
            domain.register_card("card_a", pool_name="plus", balance_minor=500)
            port = MinimalGroup03CardPort(domain, SequenceProvider())
            lock = port.obtain_card("order_a", "plus", None)
            assert lock is not None
            self.assertIsNone(
                port.record_outcome("order_a", lock.lock_ref, True, None)
            )
            card = domain.get_card("card_a")
            self.assertEqual((1, 1, False), (
                card.success_count,
                card.total_use_count,
                card.balance_fresh,
            ))
            self.assertIsNone(
                port.record_outcome("order_a", lock.lock_ref, True, None)
            )
            card = domain.get_card("card_a")
            self.assertEqual((1, 1, True), (
                card.success_count,
                card.total_use_count,
                card.balance_fresh,
            ))


if __name__ == "__main__":
    unittest.main()
