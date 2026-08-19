from __future__ import annotations

import re
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from minimal_cdk_domain import (  # noqa: E402
    CATEGORIES,
    STATUSES,
    STORE_AUTO_ISSUE_NOTE,
    CdkNotFound,
    ConfirmationRequired,
    DuplicateCode,
    InvalidCategory,
    InvalidCode,
    InvalidState,
    MinimalCdkDomain,
    OrderNotFound,
    OutOfStock,
    ReservationExpired,
    ReservationNotExpired,
    SchemaConflict,
    VersionConflict,
)


class MinimalCdkDomainTests(unittest.TestCase):
    NOW = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.db_path = Path(self._temporary_directory.name) / "synthetic.sqlite3"
        self.domain = MinimalCdkDomain(self.db_path)
        self.domain.initialize()

    def tearDown(self) -> None:
        self.domain.close()
        self._temporary_directory.cleanup()

    def _generate(self, category: str, *codes: str):
        values = iter(codes)
        return self.domain.generate_codes(
            category,
            len(codes),
            code_factory=lambda: next(values),
            now=self.NOW,
        )

    def _manual_issue(
        self,
        code: str,
        *,
        category: str = "plus",
        suffix: str = "one",
    ):
        self._generate(category, code)
        return self.domain.acquire_manual_batch(
            f"manual-{suffix}",
            category,
            1,
            f"operator-{suffix}",
            "synthetic manual issue",
            now=self.NOW,
        )

    def _consume(self, code: str, suffix: str):
        self._manual_issue(code, suffix=suffix)
        return self.domain.consume_for_processing_order(
            code,
            f"processing-{suffix}",
            now=self.NOW + timedelta(minutes=1),
        )

    def _success(self, code: str, suffix: str):
        self._consume(code, suffix)
        self.domain.mark_processing(
            f"processing-{suffix}", now=self.NOW + timedelta(minutes=2)
        )
        return self.domain.mark_success(
            f"processing-{suffix}", now=self.NOW + timedelta(minutes=3)
        )

    def test_empty_schema_is_one_table_idempotent_and_rejects_old_shape(self):
        self.domain.initialize()
        with closing(sqlite3.connect(self.db_path)) as connection:
            tables = connection.execute(
                """
                SELECT name FROM sqlite_schema
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name
                """
            ).fetchall()
            sql = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'cdks'"
            ).fetchone()[0]
            user_version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual([("cdks",)], tables)
        self.assertEqual(0, user_version)
        for value in (*CATEGORIES, *STATUSES):
            self.assertIn(f"'{value}'", sql)
        for forbidden in ("available", "locked", "issued", "redeemed", "disabled"):
            self.assertNotIn(f"'{forbidden}'", sql)

        old_path = Path(self._temporary_directory.name) / "old.sqlite3"
        with closing(sqlite3.connect(old_path)) as connection:
            connection.execute(
                "CREATE TABLE cdks (id INTEGER PRIMARY KEY, status TEXT DEFAULT 'available')"
            )
        old = MinimalCdkDomain(old_path)
        try:
            with self.assertRaises(SchemaConflict):
                old.initialize()
        finally:
            old.close()

    def test_reservation_constraint_is_sqlite_337_compatible_and_exact(self):
        migration = Path(__file__).resolve().parents[1] / "minimal_cdk_migration.sql"
        source = migration.read_text(encoding="utf-8")
        self.assertNotIn("unixepoch", source.casefold())
        self.assertIn("julianday", source.casefold())

        def insert_reservation(
            suffix: str,
            reserved_at: str,
            reserved_until: str,
        ) -> None:
            with closing(sqlite3.connect(self.db_path)) as connection:
                connection.execute(
                    """
                    INSERT INTO cdks (
                        code, category, status,
                        store_order_ref, store_order_item_no,
                        reserved_at, reserved_until,
                        created_at, updated_at
                    ) VALUES (?, 'plus', 'unused', ?, 1, ?, ?, ?, ?)
                    """,
                    (
                        f"SQLITE-337-{suffix}",
                        f"store-{suffix}",
                        reserved_at,
                        reserved_until,
                        reserved_at,
                        reserved_at,
                    ),
                )
                connection.commit()

        for suffix, start, end in (
            (
                "EXACT-FRACTION",
                "2026-08-10T08:00:00.123456Z",
                "2026-08-10T08:05:00.123456Z",
            ),
            (
                "EXACT-YEAR",
                "2026-12-31T23:58:00.999999Z",
                "2027-01-01T00:03:00.999999Z",
            ),
        ):
            with self.subTest(valid=suffix):
                insert_reservation(suffix, start, end)

        invalid = (
            (
                "SHORT-MICROSECOND",
                "2026-08-10T08:00:00.123456Z",
                "2026-08-10T08:05:00.123455Z",
            ),
            (
                "LONG-MICROSECOND",
                "2026-08-10T08:00:00.123456Z",
                "2026-08-10T08:05:00.123457Z",
            ),
            (
                "SHORT-SECOND",
                "2026-08-10T08:00:00.123456Z",
                "2026-08-10T08:04:59.123456Z",
            ),
            (
                "LONG-SECOND",
                "2026-08-10T08:00:00.123456Z",
                "2026-08-10T08:05:01.123456Z",
            ),
            (
                "NONCANONICAL-TEXT",
                "2026-08-10 08:00:00.123456Z",
                "2026-08-10 08:05:00.123456Z",
            ),
            (
                "NONCANONICAL-ZONE",
                "2026-08-10T08:00:00.123456+00:00",
                "2026-08-10T08:05:00.123456+00:00",
            ),
        )
        for suffix, start, end in invalid:
            with self.subTest(invalid=suffix):
                with self.assertRaises(sqlite3.IntegrityError):
                    insert_reservation(suffix, start, end)

    def test_generation_uses_customer_format_and_exact_binary_identity(self):
        generated = self.domain.generate_codes("plus", 1_000, now=self.NOW)
        self.assertEqual(1_000, len(generated))
        self.assertTrue(all(item.status == "unused" for item in generated))
        with closing(sqlite3.connect(self.db_path)) as connection:
            raw = [row[0] for row in connection.execute("SELECT code FROM cdks ORDER BY id")]
        self.assertEqual(1_000, len(set(raw)))
        self.assertTrue(all(re.fullmatch(r"SS[A-Z0-9]{19}", code) for code in raw))
        self.assertTrue(all(re.search(r"[A-Z]", code[2:]) for code in raw))
        self.assertTrue(all(re.search(r"[0-9]", code[2:]) for code in raw))

        case_items = self._generate("pro_5x", "Case-SYNTH", "case-SYNTH")
        self.assertEqual(2, len(case_items))
        trimmed = self._generate("pro_20x", "  Trim-SYNTH  ")[0]
        self.assertEqual("pro_20x", trimmed.category)
        with self.assertRaises(DuplicateCode):
            self._generate("plus", "Trim-SYNTH")
        with self.assertRaises(InvalidCategory):
            self.domain.generate_codes("other", 1, code_factory=lambda: "X")

    def test_generation_retries_same_batch_and_historical_code_collisions(self):
        historical = "SSAAAAAAAAAAAAAAAAAA1"
        first = "SSBBBBBBBBBBBBBBBBBB2"
        second = "SSCCCCCCCCCCCCCCCCCC3"
        self._generate("plus", historical)
        values = iter((historical, first, first, second))

        generated = self.domain.generate_codes(
            "pro_5x",
            2,
            code_factory=lambda: next(values),
            now=self.NOW,
        )

        with closing(sqlite3.connect(self.db_path)) as connection:
            actual = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT code FROM cdks WHERE category = 'pro_5x' ORDER BY id"
                )
            )
        self.assertEqual((first, second), actual)

    def test_database_unique_constraint_remains_the_final_collision_guard(self):
        code = "SSDDDDDDDDDDDDDDDDDD4"
        self._generate("plus", code)
        with closing(sqlite3.connect(self.db_path)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO cdks (code, category, status, created_at, updated_at)
                    VALUES (?, 'pro_20x', 'unused', 'x', 'x')
                    """,
                    (code,),
                )

    def test_manual_batch_registers_then_reveals_atomically_and_replays(self):
        self._generate("plus", "MANUAL-A", "MANUAL-B", "MANUAL-C")
        batch = self.domain.acquire_manual_batch(
            "manual-batch-1",
            "plus",
            2,
            "operator-1",
            "approved synthetic handoff",
            now=self.NOW,
        )
        replay = self.domain.acquire_manual_batch(
            "manual-batch-1",
            "plus",
            2,
            "operator-1",
            "approved synthetic handoff",
            now=self.NOW + timedelta(hours=1),
        )
        self.assertEqual(batch, replay)
        self.assertEqual(["MANUAL-A", "MANUAL-B"], [item.code for item in batch.codes])
        self.assertNotIn("MANUAL-A", repr(batch))
        self.assertNotIn("MANUAL-B", repr(batch.codes))

        rows = self.domain.list_codes(issued=True).items
        self.assertEqual(2, len(rows))
        self.assertTrue(all(row.status == "unused" for row in rows))
        self.assertTrue(all(row.issue_source == "manual" for row in rows))
        inventory = {row.category: row for row in self.domain.inventory(now=self.NOW)}
        self.assertEqual(1, inventory["plus"].stock)
        self.assertEqual(2, inventory["plus"].issued_unused)

        with self.assertRaises(InvalidState):
            self.domain.acquire_manual_batch(
                "manual-batch-1", "plus", 1, "operator-1", now=self.NOW
            )
        with self.assertRaises(InvalidState):
            self.domain.acquire_manual_batch(
                "manual-batch-1", "plus", 2, "operator-other", now=self.NOW
            )

    def test_manual_batch_shortage_rolls_back_every_registration(self):
        self._generate("plus", "SHORTAGE-A")
        with self.assertRaises(OutOfStock):
            self.domain.acquire_manual_batch(
                "shortage-batch", "plus", 2, "operator", now=self.NOW
            )
        item = self.domain.list_codes().items[0]
        self.assertIsNone(item.issued_at)
        self.assertEqual(1, self.domain.inventory(now=self.NOW)[0].stock)

    def test_concurrent_manual_batches_never_overlap_or_partially_register(self):
        self._generate("plus", "RACE-A", "RACE-B", "RACE-C")
        barrier = Barrier(2)

        def acquire(suffix: str):
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                batch = domain.acquire_manual_batch(
                    f"race-{suffix}", "plus", 2, f"operator-{suffix}", now=self.NOW
                )
                return "issued", tuple(item.id for item in batch.codes)
            except OutOfStock:
                return "out", ()
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(acquire, ("one", "two")))
        self.assertEqual(1, sum(result[0] == "issued" for result in results))
        self.assertEqual(1, sum(result[0] == "out" for result in results))
        self.assertEqual(2, self.domain.list_codes(issued=True).total)
        self.assertEqual(1, self.domain.inventory(now=self.NOW)[0].stock)

    def test_store_reservation_is_ordered_multi_item_five_minutes_and_idempotent(self):
        self._generate("pro_5x", "STORE-A", "STORE-B", "STORE-C")
        batch = self.domain.reserve_store_batch(
            "store-order-1", "pro_5x", 2, now=self.NOW
        )
        replay = self.domain.reserve_store_batch(
            "store-order-1", "pro_5x", 2, now=self.NOW + timedelta(minutes=1)
        )
        self.assertEqual(batch, replay)
        self.assertEqual(2, batch.quantity)
        self.assertEqual(
            self.NOW + timedelta(minutes=5),
            datetime.fromisoformat(batch.reserved_until.replace("Z", "+00:00")),
        )
        self.assertEqual([1, 2], [item.store_order_item_no for item in batch.items])
        self.assertTrue(all(item.status == "unused" for item in batch.items))
        self.assertTrue(all(item.issued_at is None for item in batch.items))
        self.assertNotIn("STORE-A", repr(batch))
        inventory = {row.category: row for row in self.domain.inventory(now=self.NOW)}
        self.assertEqual(2, inventory["pro_5x"].reserved)
        self.assertEqual(1, inventory["pro_5x"].stock)

        with self.assertRaises(InvalidState):
            self.domain.reserve_store_batch(
                "store-order-1", "pro_5x", 1, now=self.NOW
            )
        with self.assertRaises(InvalidState):
            self.domain.reserve_store_batch(
                "store-order-1", "plus", 2, now=self.NOW
            )

    def test_store_reservation_shortage_is_all_or_nothing(self):
        self._generate("pro_20x", "STORE-SHORT-A")
        with self.assertRaises(OutOfStock):
            self.domain.reserve_store_batch(
                "store-short", "pro_20x", 2, now=self.NOW
            )
        self.assertEqual(0, self.domain.list_codes(reserved=True, now=self.NOW).total)
        self.assertEqual(1, self.domain.inventory(now=self.NOW)[2].stock)

    def test_store_delivery_registers_original_batch_with_fixed_note_and_replays(self):
        self._generate("plus", "DELIVER-A", "DELIVER-B")
        reserved = self.domain.reserve_store_batch(
            "store-delivery", "plus", 2, now=self.NOW
        )
        delivered = self.domain.deliver_store_batch(
            "store-delivery", now=self.NOW + timedelta(minutes=1)
        )
        replay = self.domain.deliver_store_batch(
            "store-delivery", now=self.NOW + timedelta(days=1)
        )
        self.assertEqual(delivered, replay)
        self.assertEqual([item.id for item in reserved.items], [item.id for item in delivered.codes])
        self.assertEqual(["DELIVER-A", "DELIVER-B"], [item.code for item in delivered.codes])
        self.assertEqual(STORE_AUTO_ISSUE_NOTE, delivered.issue_note)
        self.assertEqual("store-delivery", delivered.issued_to)
        self.assertNotIn("DELIVER-A", repr(delivered))

        rows = self.domain.list_codes(issued=True).items
        self.assertTrue(all(row.status == "unused" for row in rows))
        self.assertTrue(all(row.issue_source == "store" for row in rows))
        self.assertTrue(all(row.issue_note == STORE_AUTO_ISSUE_NOTE for row in rows))
        self.assertTrue(all(row.store_order_ref is None for row in rows))
        inventory = self.domain.inventory(now=self.NOW)[0]
        self.assertEqual(0, inventory.stock)
        self.assertEqual(2, inventory.issued_unused)
        with self.assertRaises(InvalidState):
            self.domain.reserve_store_batch(
                "store-delivery", "plus", 2, now=self.NOW
            )

    def test_timeout_release_is_whole_group_and_delivery_release_race_has_one_winner(self):
        self._generate("plus", "TIME-A", "TIME-B", "TIME-C", "TIME-D")
        self.domain.reserve_store_batch("store-timeout", "plus", 2, now=self.NOW)
        deadline = self.NOW + timedelta(minutes=5)
        with self.assertRaises(ReservationNotExpired):
            self.domain.release_store_reservation(
                "store-timeout", now=deadline - timedelta(microseconds=1)
            )
        with self.assertRaises(ReservationExpired):
            self.domain.deliver_store_batch("store-timeout", now=deadline)
        released = self.domain.release_store_reservation(
            "store-timeout", now=deadline
        )
        self.assertEqual(2, released.quantity)
        self.assertEqual(4, self.domain.inventory(now=deadline)[0].stock)

        self.domain.reserve_store_batch("store-race", "plus", 2, now=deadline)
        race_deadline = deadline + timedelta(minutes=5)
        barrier = Barrier(2)

        def deliver():
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                return "delivered", domain.deliver_store_batch(
                    "store-race", now=race_deadline
                ).quantity
            except (OrderNotFound, InvalidState, ReservationExpired):
                return "blocked", 0
            finally:
                domain.close()

        def release():
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                return "released", domain.release_store_reservation(
                    "store-race", now=race_deadline
                ).quantity
            except (OrderNotFound, InvalidState):
                return "blocked", 0
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = (executor.submit(deliver), executor.submit(release))
            results = [future.result() for future in futures]
        self.assertEqual(1, sum(result[0] in {"delivered", "released"} for result in results))
        self.assertEqual(1, sum(result[0] == "blocked" for result in results))

    def test_expired_reservation_cleanup_releases_the_entire_old_group(self):
        self._generate("plus", "EXPIRE-A", "EXPIRE-B", "EXPIRE-C")
        self.domain.reserve_store_batch("store-expired", "plus", 2, now=self.NOW)
        batch = self.domain.acquire_manual_batch(
            "after-expiry",
            "plus",
            1,
            "operator-expiry",
            now=self.NOW + timedelta(minutes=5),
        )
        self.assertEqual("EXPIRE-A", batch.codes[0].code)
        self.assertEqual(
            0,
            self.domain.list_codes(
                reserved=True, now=self.NOW + timedelta(minutes=5)
            ).total,
        )
        self.assertTrue(
            all(item.store_order_ref is None for item in self.domain.list_codes().items)
        )
        self.assertEqual(
            2, self.domain.inventory(now=self.NOW + timedelta(minutes=5))[0].stock
        )

    def test_submit_is_trimmed_binary_exact_registered_only_and_idempotent(self):
        self._manual_issue("MiXeD-SYNTH", category="pro_20x", suffix="mixed")
        self._generate("plus", "UNREGISTERED-SYNTH")
        with self.assertRaises(CdkNotFound) as mismatch:
            self.domain.resolve_customer_code("mixed-synth")
        self.assertNotIn("mixed-synth", str(mismatch.exception))
        with self.assertRaises(CdkNotFound):
            self.domain.resolve_customer_code("UNREGISTERED-SYNTH")
        with self.assertRaises(InvalidState):
            self.domain.consume_for_processing_order(
                "UNREGISTERED-SYNTH", "processing-unregistered", now=self.NOW
            )

        consumed = self.domain.consume_for_processing_order(
            " \tMiXeD-SYNTH\r\n", "processing-mixed", now=self.NOW
        )
        replay = self.domain.consume_for_processing_order(
            "MiXeD-SYNTH", "processing-mixed", now=self.NOW + timedelta(hours=1)
        )
        self.assertEqual(consumed, replay)
        self.assertEqual("pro_20x", consumed.category)
        self.assertTrue(consumed.is_consumed)
        self.assertNotIn("MiXeD-SYNTH", repr(consumed))
        with self.assertRaises(InvalidState):
            self.domain.consume_for_processing_order(
                "MiXeD-SYNTH", "processing-other", now=self.NOW
            )

    def test_shared_transaction_port_rolls_back_session_or_order_failure(self):
        self._manual_issue("TX-SYNTH", suffix="tx")
        with self.assertRaises(RuntimeError):
            self.domain.consume_for_processing_order_in_transaction(
                "TX-SYNTH", "processing-tx", now=self.NOW
            )

        with self.assertRaisesRegex(RuntimeError, "synthetic 03 persistence failure"):
            with self.domain.integration_transaction():
                self.domain.consume_for_processing_order_in_transaction(
                    "TX-SYNTH", "processing-tx", now=self.NOW
                )
                raise RuntimeError("synthetic 03 persistence failure")
        self.assertFalse(self.domain.resolve_customer_code("TX-SYNTH").is_consumed)

        with self.domain.integration_transaction():
            result = self.domain.consume_for_processing_order_in_transaction(
                "TX-SYNTH", "processing-tx", now=self.NOW
            )
        self.assertTrue(result.is_consumed)

        self._manual_issue("CALLER-CONNECTION-SYNTH", suffix="caller-connection")
        caller_connection = sqlite3.connect(self.db_path, isolation_level=None)
        shared = MinimalCdkDomain.from_connection(caller_connection)
        try:
            with shared.integration_transaction():
                shared_result = shared.consume_for_processing_order_in_transaction(
                    "CALLER-CONNECTION-SYNTH",
                    "processing-caller-connection",
                    now=self.NOW,
                )
            shared.close()
            self.assertTrue(shared_result.is_consumed)
            self.assertEqual(
                "submitted",
                caller_connection.execute(
                    "SELECT status FROM cdks WHERE processing_order_ref = ?",
                    ("processing-caller-connection",),
                ).fetchone()[0],
            )
        finally:
            caller_connection.close()

    def test_shared_transaction_port_resolves_attached_cdks_and_obeys_caller(self):
        self._manual_issue("TX-ATTACHED-COMMIT", suffix="attached-commit")
        self._manual_issue("TX-ATTACHED-ROLLBACK", suffix="attached-rollback")
        coordinator_path = Path(self._temporary_directory.name) / "coordinator.sqlite3"
        connection = sqlite3.connect(coordinator_path, isolation_level=None)
        self.assertEqual(
            [],
            connection.execute(
                """
                SELECT name FROM main.sqlite_schema
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall(),
        )
        connection.execute("ATTACH DATABASE ? AS cdk_owner", (str(self.db_path),))
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            self.assertIsNone(
                connection.execute(
                    "SELECT name FROM main.sqlite_schema WHERE name = 'cdks'"
                ).fetchone()
            )
            self.assertEqual(
                "cdks",
                connection.execute(
                    "SELECT name FROM cdk_owner.sqlite_schema WHERE name = 'cdks'"
                ).fetchone()["name"],
            )

            connection.execute("BEGIN IMMEDIATE")
            committed = shared.consume_for_processing_order_in_transaction(
                "TX-ATTACHED-COMMIT",
                "processing-attached-commit",
                now=self.NOW,
            )
            self.assertTrue(committed.is_consumed)
            self.assertTrue(connection.in_transaction)
            self.assertEqual(
                "submitted",
                connection.execute(
                    "SELECT status FROM cdks WHERE code = ?",
                    ("TX-ATTACHED-COMMIT",),
                ).fetchone()["status"],
            )
            connection.commit()
            self.assertFalse(connection.in_transaction)

            connection.execute("BEGIN IMMEDIATE")
            rolled_back = shared.consume_for_processing_order_in_transaction(
                "TX-ATTACHED-ROLLBACK",
                "processing-attached-rollback",
                now=self.NOW,
            )
            self.assertTrue(rolled_back.is_consumed)
            self.assertTrue(connection.in_transaction)
            connection.rollback()
            self.assertFalse(connection.in_transaction)
            self.assertEqual(
                "unused",
                connection.execute(
                    "SELECT status FROM cdks WHERE code = ?",
                    ("TX-ATTACHED-ROLLBACK",),
                ).fetchone()["status"],
            )
        finally:
            if connection.in_transaction:
                connection.rollback()
            shared.close()
            connection.close()

        self.assertTrue(
            self.domain.resolve_customer_code("TX-ATTACHED-COMMIT").is_consumed
        )
        self.assertFalse(
            self.domain.resolve_customer_code("TX-ATTACHED-ROLLBACK").is_consumed
        )

    def test_processing_state_machine_and_failed_terminal_are_strict(self):
        self._consume("FLOW-SYNTH", "flow")
        processing = self.domain.mark_processing("processing-flow", now=self.NOW)
        manual = self.domain.mark_manual_required("processing-flow", now=self.NOW)
        resumed = self.domain.mark_processing("processing-flow", now=self.NOW)
        success = self.domain.mark_success("processing-flow", now=self.NOW)
        self.assertEqual(
            ["processing", "manual_required", "processing", "success"],
            [processing.status, manual.status, resumed.status, success.status],
        )
        with self.assertRaises(InvalidState):
            self.domain.mark_failed("processing-flow", "TOO_LATE", now=self.NOW)

        self._consume("FAIL-SYNTH", "fail")
        failed = self.domain.mark_failed(
            "processing-fail", "SYNTHETIC_FAILURE", now=self.NOW
        )
        replay = self.domain.mark_failed(
            "processing-fail", "SYNTHETIC_FAILURE", now=self.NOW
        )
        self.assertEqual(failed, replay)
        self.assertEqual("failed", failed.status)
        with self.assertRaises(InvalidState):
            self.domain.mark_failed("processing-fail", "CHANGED", now=self.NOW)
        with self.assertRaises(InvalidState):
            self.domain.mark_processing("processing-fail", now=self.NOW)

    def test_unused_physical_delete_uses_normal_confirmation_and_reduces_counts(self):
        self._manual_issue("DELETE-REGISTERED", suffix="delete-registered")
        registered = self.domain.list_codes(issued=True).items[0]
        unregistered = self._generate("plus", "DELETE-UNREGISTERED")[0]
        before = self.domain.inventory(now=self.NOW)[0].total

        plan = self.domain.prepare_delete(registered.id, now=self.NOW)
        self.assertEqual("normal", plan.confirmation_level)
        self.assertFalse(plan.requires_processing_order_delete)
        with self.assertRaises(ConfirmationRequired):
            self.domain.delete_code(
                registered.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=False,
                now=self.NOW,
            )
        with self.assertRaises(VersionConflict):
            self.domain.delete_code(
                registered.id,
                expected_updated_at="stale-version",
                confirm=True,
                now=self.NOW,
            )
        deleted = self.domain.delete_code(
            registered.id,
            expected_updated_at=plan.expected_updated_at,
            confirm=True,
            now=self.NOW,
        )
        self.assertEqual("unused", deleted.former_status)
        self.assertEqual(before - 1, self.domain.inventory(now=self.NOW)[0].total)
        with self.assertRaises(CdkNotFound):
            self.domain.resolve_customer_code("DELETE-REGISTERED")

        unregistered_plan = self.domain.prepare_delete(unregistered.id, now=self.NOW)
        self.domain.delete_code(
            unregistered.id,
            expected_updated_at=unregistered_plan.expected_updated_at,
            confirm=True,
            now=self.NOW,
        )
        regenerated = self._generate("plus", "DELETE-UNREGISTERED")[0]
        self.assertNotEqual(unregistered.id, regenerated.id)

    def test_prepare_delete_by_code_is_binary_exact_code_free_and_unused_only(self):
        code = "SSEEEEEEEEEEEEEEEEEE5"
        batch = self._manual_issue(code, suffix="delete-by-code")
        registered_id = batch.codes[0].id

        plan = self.domain.prepare_delete_by_code(code, now=self.NOW)

        self.assertEqual(registered_id, plan.cdk_id)
        self.assertEqual("unused", plan.status)
        self.assertEqual("normal", plan.confirmation_level)
        self.assertNotIn(code, repr(plan))
        with self.assertRaises(CdkNotFound):
            self.domain.prepare_delete_by_code(code.lower(), now=self.NOW)

        self.domain.consume_for_processing_order(
            code,
            "processing-delete-by-code",
            now=self.NOW + timedelta(minutes=1),
        )
        with self.assertRaises(InvalidState):
            self.domain.prepare_delete_by_code(code, now=self.NOW)

    def test_prepare_delete_by_code_clears_expired_but_rejects_active_reservation(self):
        code = "SSFFFFFFFFFFFFFFFFFF6"
        self._generate("plus", code)
        self.domain.reserve_store_batch("delete-by-code", "plus", 1, now=self.NOW)

        with self.assertRaises(InvalidState):
            self.domain.prepare_delete_by_code(code, now=self.NOW)

        plan = self.domain.prepare_delete_by_code(
            code,
            now=self.NOW + timedelta(seconds=301),
        )
        self.assertEqual("unused", plan.status)
        self.assertEqual("normal", plan.confirmation_level)

    def test_active_reservation_and_active_processing_cannot_be_deleted(self):
        self._generate("plus", "DELETE-RESERVED")
        reserved = self.domain.reserve_store_batch(
            "delete-reservation", "plus", 1, now=self.NOW
        ).items[0]
        with self.assertRaises(InvalidState):
            self.domain.prepare_delete(reserved.id, now=self.NOW)

        self._consume("DELETE-ACTIVE", "delete-active")
        active = self.domain.list_codes(status="submitted").items[0]
        with self.assertRaises(InvalidState):
            self.domain.prepare_delete(active.id, now=self.NOW)
        self.domain.mark_processing("processing-delete-active", now=self.NOW)
        with self.assertRaises(InvalidState):
            self.domain.prepare_delete(active.id, now=self.NOW)
        self.domain.mark_manual_required("processing-delete-active", now=self.NOW)
        with self.assertRaises(InvalidState):
            self.domain.prepare_delete(active.id, now=self.NOW)

    def test_success_delete_requires_second_confirmation_and_exact_03_reference(self):
        success = self._success("DELETE-SUCCESS", "delete-success")
        plan = self.domain.prepare_delete(success.id, now=self.NOW)
        self.assertEqual("second", plan.confirmation_level)
        self.assertTrue(plan.requires_processing_order_delete)
        self.assertEqual("processing-delete-success", plan.processing_order_ref)

        with self.assertRaises(ConfirmationRequired):
            self.domain.delete_code(
                success.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=True,
                now=self.NOW,
            )
        with self.assertRaises(InvalidState):
            self.domain.delete_code(
                success.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=True,
                confirm_used=True,
                deleted_processing_order_ref="processing-wrong",
                now=self.NOW,
            )
        result = self.domain.delete_code(
            success.id,
            expected_updated_at=plan.expected_updated_at,
            confirm=True,
            confirm_used=True,
            deleted_processing_order_ref="processing-delete-success",
            now=self.NOW,
        )
        self.assertEqual("processing-delete-success", result.processing_order_ref)
        self.assertEqual(0, self.domain.list_codes(status="success").total)

    def test_failed_delete_requires_second_confirmation_and_exact_03_reference(self):
        self._consume("DELETE-FAILED", "delete-failed")
        failed = self.domain.mark_failed(
            "processing-delete-failed", "SYNTHETIC_FAILURE", now=self.NOW
        )
        plan = self.domain.prepare_delete(failed.id, now=self.NOW)
        self.assertEqual("second", plan.confirmation_level)
        self.assertTrue(plan.requires_processing_order_delete)
        self.assertEqual("processing-delete-failed", plan.processing_order_ref)

        with self.assertRaises(ConfirmationRequired):
            self.domain.delete_code(
                failed.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=True,
                now=self.NOW,
            )
        result = self.domain.delete_code(
            failed.id,
            expected_updated_at=plan.expected_updated_at,
            confirm=True,
            confirm_used=True,
            deleted_processing_order_ref="processing-delete-failed",
            now=self.NOW,
        )
        self.assertEqual("processing-delete-failed", result.processing_order_ref)
        self.assertEqual(0, self.domain.list_codes(status="failed").total)

    def test_delete_in_transaction_requires_active_caller_transaction(self):
        item = self._generate("plus", "DELETE-TX-REQUIRES-ACTIVE")[0]
        plan = self.domain.prepare_delete(item.id, now=self.NOW)
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            with self.assertRaisesRegex(
                RuntimeError, "active caller-owned transaction"
            ):
                shared.delete_code_in_transaction(
                    item.id,
                    expected_updated_at=plan.expected_updated_at,
                    confirm=True,
                    now=self.NOW,
                )
            self.assertFalse(connection.in_transaction)
        finally:
            shared.close()
            connection.close()
        self.assertEqual(1, self.domain.list_codes().total)

    def test_delete_in_transaction_commits_only_when_attached_caller_commits(self):
        item = self._generate("plus", "DELETE-TX-ATTACHED-COMMIT")[0]
        plan = self.domain.prepare_delete(item.id, now=self.NOW)
        coordinator_path = Path(self._temporary_directory.name) / "coordinator.sqlite3"
        connection = sqlite3.connect(coordinator_path, isolation_level=None)
        connection.execute("ATTACH DATABASE ? AS cdk_owner", (str(self.db_path),))
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = shared.delete_code_in_transaction(
                item.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=True,
                now=self.NOW,
            )
            self.assertEqual(item.id, result.cdk_id)
            self.assertTrue(connection.in_transaction)
            self.assertIsNone(
                connection.execute(
                    "SELECT id FROM cdks WHERE id = ?", (item.id,)
                ).fetchone()
            )
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
            shared.close()
            connection.close()
        self.assertEqual(0, self.domain.list_codes().total)

    def test_delete_in_transaction_leaves_synthetic_failure_for_caller_rollback(self):
        item = self._generate("plus", "DELETE-TX-CALLER-ROLLBACK")[0]
        plan = self.domain.prepare_delete(item.id, now=self.NOW)
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            shared.delete_code_in_transaction(
                item.id,
                expected_updated_at=plan.expected_updated_at,
                confirm=True,
                now=self.NOW,
            )
            self.assertTrue(connection.in_transaction)
            self.assertIsNone(
                connection.execute(
                    "SELECT id FROM cdks WHERE id = ?", (item.id,)
                ).fetchone()
            )
            try:
                raise RuntimeError("synthetic host failure after 01 delete")
            except RuntimeError:
                self.assertTrue(connection.in_transaction)
                connection.rollback()
        finally:
            if connection.in_transaction:
                connection.rollback()
            shared.close()
            connection.close()
        self.assertEqual(item.id, self.domain.list_codes().items[0].id)

    def test_delete_in_transaction_preserves_outer_transaction_on_validation_errors(self):
        success = self._success("DELETE-TX-SECOND", "delete-tx-second")
        unused = self._generate("plus", "DELETE-TX-STALE")[0]
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(VersionConflict):
                shared.delete_code_in_transaction(
                    unused.id,
                    expected_updated_at="stale-version",
                    confirm=True,
                    now=self.NOW,
                )
            self.assertTrue(connection.in_transaction)
            connection.rollback()

            success_plan = self.domain.prepare_delete(success.id, now=self.NOW)
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(ConfirmationRequired):
                shared.delete_code_in_transaction(
                    success.id,
                    expected_updated_at=success_plan.expected_updated_at,
                    confirm=True,
                    deleted_processing_order_ref=success_plan.processing_order_ref,
                    now=self.NOW,
                )
            self.assertTrue(connection.in_transaction)
            connection.rollback()

            connection.execute("BEGIN IMMEDIATE")
            deleted = shared.delete_code_in_transaction(
                success.id,
                expected_updated_at=success_plan.expected_updated_at,
                confirm=True,
                confirm_used=True,
                deleted_processing_order_ref=success_plan.processing_order_ref,
                now=self.NOW,
            )
            self.assertEqual(success_plan.processing_order_ref, deleted.processing_order_ref)
            self.assertTrue(connection.in_transaction)
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
            shared.close()
            connection.close()
        self.assertEqual((unused.id,), tuple(item.id for item in self.domain.list_codes().items))

    def test_delete_in_transaction_rejects_active_and_keeps_trigger_guard(self):
        self._consume("DELETE-TX-ACTIVE", "delete-tx-active")
        active = self.domain.list_codes(status="submitted").items[0]
        connection = sqlite3.connect(self.db_path, isolation_level=None)
        shared = MinimalCdkDomain.from_connection(connection)
        try:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(InvalidState):
                shared.delete_code_in_transaction(
                    active.id,
                    expected_updated_at=active.updated_at,
                    confirm=True,
                    confirm_used=True,
                    deleted_processing_order_ref=active.processing_order_ref,
                    now=self.NOW,
                )
            self.assertTrue(connection.in_transaction)
            connection.rollback()

            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("DELETE FROM cdks WHERE id = ?", (active.id,))
            self.assertTrue(connection.in_transaction)
            connection.rollback()
        finally:
            if connection.in_transaction:
                connection.rollback()
            shared.close()
            connection.close()
        self.assertEqual(1, self.domain.list_codes().total)

    def test_failed_code_cannot_be_replaced_or_reused(self):
        self._consume("PERMANENT-FAIL", "permanent-fail")
        failed = self.domain.mark_failed(
            "processing-permanent-fail", "SYNTHETIC_FAILURE", now=self.NOW
        )
        with self.assertRaises(DuplicateCode):
            self._generate("pro_5x", "PERMANENT-FAIL")

        self._manual_issue("UPDATE-REPLACE-TARGET", suffix="update-replace")
        update_target = next(
            item
            for item in self.domain.list_codes(issued=True).items
            if item.issue_batch_ref == "manual-update-replace"
        )

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("PRAGMA recursive_triggers = OFF")
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute(
                    """
                    INSERT OR REPLACE INTO cdks (
                        code, category, status, created_at, updated_at
                    ) VALUES ('PERMANENT-FAIL', 'plus', 'unused', 'x', 'x')
                    """
                )
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute(
                    """
                    INSERT OR REPLACE INTO cdks (
                        id, code, category, status,
                        issued_at, issued_to, issue_source,
                        issue_batch_ref, issue_item_no,
                        processing_order_ref, created_at, updated_at,
                        submitted_at, failed_at, failure_reason
                    ) VALUES (
                        999999, 'DIFFERENT-SYNTH', 'plus', 'failed',
                        '2026-08-10T08:00:00.000000Z', 'synthetic-owner', 'manual',
                        'different-batch', 1,
                        'processing-permanent-fail',
                        '2026-08-10T08:00:00.000000Z',
                        '2026-08-10T08:00:00.000000Z',
                        '2026-08-10T08:00:00.000000Z',
                        '2026-08-10T08:00:00.000000Z', 'SYNTHETIC_FAILURE'
                    )
                    """
                )
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("DELETE FROM cdks WHERE id = ?", (failed.id,))
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute(
                    "UPDATE cdks SET status = 'unused' WHERE id = ?", (failed.id,)
                )
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute(
                    """
                    UPDATE OR REPLACE cdks
                    SET status = 'submitted', processing_order_ref = ?,
                        submitted_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        "processing-permanent-fail",
                        "2026-08-10T08:00:00.000000Z",
                        "2026-08-10T08:00:00.000000Z",
                        update_target.id,
                    ),
                )
            self.assertEqual(
                ("failed", "processing-permanent-fail"),
                connection.execute(
                    "SELECT status, processing_order_ref FROM cdks WHERE id = ?",
                    (failed.id,),
                ).fetchone(),
            )

    def test_raw_delete_fails_closed_without_domain_confirmation(self):
        item = self._generate("plus", "RAW-DELETE")[0]
        with closing(sqlite3.connect(self.db_path)) as connection:
            with self.assertRaises(sqlite3.DatabaseError):
                connection.execute("DELETE FROM cdks WHERE id = ?", (item.id,))
        self.assertEqual(1, self.domain.list_codes().total)

    def test_free_text_metadata_cannot_echo_a_stored_or_future_code(self):
        self._generate("plus", "METADATA-SECRET-SYNTH")
        with self.assertRaisesRegex(ValueError, "metadata must not contain a CDK"):
            self.domain.acquire_manual_batch(
                "metadata-batch",
                "plus",
                1,
                "operator METADATA-SECRET-SYNTH",
                now=self.NOW,
            )
        self.domain.acquire_manual_batch(
            "metadata-safe", "plus", 1, "safe-operator", now=self.NOW
        )
        self.domain.consume_for_processing_order(
            "METADATA-SECRET-SYNTH", "metadata-processing", now=self.NOW
        )
        with self.assertRaisesRegex(ValueError, "metadata must not contain a CDK"):
            self.domain.mark_failed(
                "metadata-processing", "reason METADATA-SECRET-SYNTH", now=self.NOW
            )

        self._generate("plus", "FUTURE-CODE-HOLDER")
        self.domain.acquire_manual_batch(
            "future-holder-batch",
            "plus",
            1,
            "future-holder-operator",
            "future NEW-FUTURE-CODE value",
            now=self.NOW,
        )
        with self.assertRaisesRegex(InvalidCode, "stored metadata"):
            self._generate("plus", "NEW-FUTURE-CODE")

    def test_inventory_and_pages_are_code_free_and_filter_independent_dimensions(self):
        self._generate("plus", "PAGE-STOCK", "PAGE-RESERVED", "PAGE-ISSUED")
        self.domain.reserve_store_batch("page-order", "plus", 1, now=self.NOW)
        self.domain.acquire_manual_batch(
            "page-manual", "plus", 1, "page-operator", now=self.NOW
        )
        inventory = {row.category: row for row in self.domain.inventory(now=self.NOW)}
        self.assertEqual(set(CATEGORIES), set(inventory))
        self.assertEqual(3, inventory["plus"].total)
        self.assertEqual(1, inventory["plus"].stock)
        self.assertEqual(1, inventory["plus"].reserved)
        self.assertEqual(1, inventory["plus"].issued_unused)
        self.assertEqual(0, inventory["pro_5x"].total)

        reserved = self.domain.list_codes(reserved=True, now=self.NOW)
        issued = self.domain.list_codes(issued=True)
        stock_like = self.domain.list_codes(issued=False, reserved=False, now=self.NOW)
        self.assertEqual((1, 1, 1), (reserved.total, issued.total, stock_like.total))
        for payload in (
            asdict(reserved),
            asdict(issued),
            asdict(stock_like),
            [asdict(row) for row in inventory.values()],
        ):
            rendered = repr(payload)
            self.assertNotIn("PAGE-STOCK", rendered)
            self.assertNotIn("PAGE-RESERVED", rendered)
            self.assertNotIn("PAGE-ISSUED", rendered)
            self.assertNotRegex(rendered, r"['\"]code['\"]\s*:")

    def test_schema_rejects_partial_registration_bad_reservation_and_bad_status(self):
        timestamp = self.NOW.isoformat().replace("+00:00", "Z")
        with closing(sqlite3.connect(self.db_path)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO cdks (
                        code, category, status, issued_at, created_at, updated_at
                    ) VALUES ('PARTIAL-ISSUE', 'plus', 'unused', ?, ?, ?)
                    """,
                    (timestamp, timestamp, timestamp),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO cdks (
                        code, category, status, store_order_ref,
                        store_order_item_no, reserved_at, reserved_until,
                        created_at, updated_at
                    ) VALUES (
                        'BAD-LOCK', 'plus', 'unused', 'order', 1, ?, ?, ?, ?
                    )
                    """,
                    (
                        timestamp,
                        (self.NOW + timedelta(seconds=301)).isoformat().replace(
                            "+00:00", "Z"
                        ),
                        timestamp,
                        timestamp,
                    ),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT INTO cdks (
                        code, category, status, created_at, updated_at
                    ) VALUES ('BAD-STATUS', 'plus', 'issued', ?, ?)
                    """,
                    (timestamp, timestamp),
                )

    def test_concurrent_store_batches_are_disjoint_and_all_or_nothing(self):
        self._generate("plus", "GROUP-A", "GROUP-B", "GROUP-C", "GROUP-D")
        barrier = Barrier(2)

        def reserve(order_ref: str):
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                batch = domain.reserve_store_batch(
                    order_ref, "plus", 3, now=self.NOW
                )
                return "reserved", tuple(item.id for item in batch.items)
            except OutOfStock:
                return "out", ()
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(reserve, ("group-one", "group-two")))
        self.assertEqual(1, sum(result[0] == "reserved" for result in results))
        self.assertEqual(1, sum(result[0] == "out" for result in results))
        winner = next(result[1] for result in results if result[0] == "reserved")
        self.assertEqual(3, len(set(winner)))
        inventory = self.domain.inventory(now=self.NOW)[0]
        self.assertEqual(3, inventory.reserved)
        self.assertEqual(1, inventory.stock)


if __name__ == "__main__":
    unittest.main()
