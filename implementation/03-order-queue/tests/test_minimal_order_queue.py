from __future__ import annotations

import json
import hashlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields
from pathlib import Path
from unittest.mock import patch

from minimal_order_queue import (
    CATEGORIES,
    FAILURE_CATEGORIES,
    STATUSES,
    CdkAlreadyConsumed,
    ImmutableOrderConflict,
    InvalidCategory,
    InvalidOrderReference,
    InvalidSession,
    InvalidTransition,
    MinimalOrderQueue,
    OrderSessionJson,
    OrderNotFound,
    SchemaError,
)


BASE_TIME_MS = 1_800_000_000_000


def synthetic_session(email: str, marker: str = "one") -> str:
    payload = {
        "user": {"email": email, "marker": marker},
        "account": {"id": f"synthetic-account-{marker}"},
        "accessToken": f"synthetic.{marker}.signature",
        "sessionToken": "",
        "unknown": {"preserve": [marker, 7]},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


class MinimalOrderQueueTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_directory.name) / "orders.sqlite3"
        self.queue = MinimalOrderQueue(self.database_path)
        self.queue.migrate()

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    def create(
        self,
        reference: str = "order-1",
        cdk: str = "Synthetic-CDK-1",
        category: str = "plus",
        session_json: str | None = None,
        now_ms: int = BASE_TIME_MS,
    ):
        return self.queue.create_order(
            reference,
            cdk,
            category,
            session_json or synthetic_session(f"{reference}@example.test"),
            now_ms=now_ms,
        )

    def raw_row(self, reference: str) -> sqlite3.Row:
        connection = sqlite3.connect(self.database_path)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM processing_orders WHERE processing_order_ref = ?",
                (reference,),
            ).fetchone()
            assert row is not None
            return row
        finally:
            connection.close()

    def create_legacy_session_clear_database(self, path: Path) -> tuple[str, str]:
        active_session = synthetic_session("legacy-active@example.test", "active")
        lost_terminal_session = synthetic_session(
            "legacy-terminal@example.test", "terminal"
        )
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                self.queue.legacy_migration_path.read_text(encoding="utf-8")
            )
            connection.execute(
                """
                INSERT INTO processing_orders (
                    processing_order_ref, cdk_code, cdk_consumed_at, category,
                    status, session_json, session_digest, account_name,
                    account_plan, email, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "legacy-active",
                    "Legacy-Active-CDK",
                    "2027-01-15T08:00:00Z",
                    "plus",
                    "waiting_resource",
                    active_session,
                    hashlib.sha256(active_session.encode("utf-8")).hexdigest(),
                    "legacy-active@example.test",
                    "free",
                    "legacy-active@example.test",
                    "2027-01-15T08:00:00Z",
                    "2027-01-15T08:00:00Z",
                ),
            )
            connection.execute(
                """
                INSERT INTO processing_orders (
                    processing_order_ref, cdk_code, cdk_consumed_at, category,
                    status, session_json, session_digest, account_name,
                    account_plan, email, result_summary, finished_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "legacy-terminal",
                    "Legacy-Terminal-CDK",
                    "2027-01-15T08:00:00Z",
                    "pro_5x",
                    "succeeded",
                    hashlib.sha256(
                        lost_terminal_session.encode("utf-8")
                    ).hexdigest(),
                    "legacy-terminal@example.test",
                    "free",
                    "legacy-terminal@example.test",
                    "provider_success",
                    "2027-01-15T08:01:00Z",
                    "2027-01-15T08:00:00Z",
                    "2027-01-15T08:01:00Z",
                ),
            )
            connection.commit()
        finally:
            connection.close()
        return active_session, lost_terminal_session

    def test_migration_is_idempotent_and_creates_exactly_one_table(self) -> None:
        self.queue.migrate()
        connection = sqlite3.connect(self.database_path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                    """
                )
            }
            columns = tuple(
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(processing_orders)"
                )
            )
        finally:
            connection.close()
        self.assertEqual(tables, {"processing_orders"})
        self.assertEqual(
            columns,
            (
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
            ),
        )

    def test_migration_atomically_upgrades_legacy_session_clear_schema(self) -> None:
        path = Path(self.temp_directory.name) / "legacy-session.sqlite3"
        active_session, _lost_terminal_session = (
            self.create_legacy_session_clear_database(path)
        )

        queue = MinimalOrderQueue(path)
        queue.migrate()
        queue.migrate()

        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT * FROM processing_orders ORDER BY dispatch_seq"
            ).fetchall()
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
        finally:
            connection.close()
        self.assertEqual(tables, {"processing_orders"})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["session_json"], active_session)
        self.assertEqual(rows[0]["status"], "waiting_resource")
        self.assertIsNone(rows[1]["session_json"])
        self.assertEqual(rows[1]["status"], "succeeded")
        self.assertEqual(rows[1]["result_summary"], "provider_success")

    def test_migration_upgrades_exact_previous_manual_resolution_trigger(self) -> None:
        path = Path(self.temp_directory.name) / "previous-manual-resolution.sqlite3"
        previous_script = self.queue.previous_migration_path.read_text(
            encoding="utf-8"
        )
        connection = sqlite3.connect(path)
        try:
            connection.executescript(previous_script)
        finally:
            connection.close()

        queue = MinimalOrderQueue(path)
        queue.migrate()
        queue.migrate()
        created = queue.create_order(
            "previous-failed",
            "Previous-Failed-CDK",
            "plus",
            synthetic_session("previous-failed@example.test"),
            now_ms=BASE_TIME_MS,
        )
        queue.resolve_manually(
            created.processing_order_ref, "failed", now_ms=BASE_TIME_MS + 1
        )
        resolved = queue.resolve_manually(
            created.processing_order_ref, "succeeded", now_ms=BASE_TIME_MS + 2
        )
        self.assertEqual(resolved.status, "succeeded")

    def test_migration_rejects_unknown_previous_trigger_drift(self) -> None:
        path = Path(self.temp_directory.name) / "previous-trigger-drift.sqlite3"
        previous_script = self.queue.previous_migration_path.read_text(
            encoding="utf-8"
        ).replace(
            "invalid minimal order status transition",
            "unknown drifted transition",
            1,
        )
        connection = sqlite3.connect(path)
        try:
            connection.executescript(previous_script)
        finally:
            connection.close()
        with self.assertRaises(SchemaError):
            MinimalOrderQueue(path).migrate()

    def test_legacy_session_upgrade_rolls_back_every_ddl_change_on_failure(self) -> None:
        path = Path(self.temp_directory.name) / "legacy-rollback.sqlite3"
        active_session, _lost_terminal_session = (
            self.create_legacy_session_clear_database(path)
        )
        queue = MinimalOrderQueue(path)
        original_upgrade = queue._upgrade_legacy_session_schema

        def fail_after_rebuild(connection, script):
            original_upgrade(connection, script)
            raise RuntimeError("synthetic failure after rebuild")

        with patch.object(
            queue,
            "_upgrade_legacy_session_schema",
            side_effect=fail_after_rebuild,
        ):
            with self.assertRaises(RuntimeError):
                queue.migrate()

        legacy_queue = MinimalOrderQueue(
            path,
            migration_path=queue.legacy_migration_path,
            legacy_migration_path=queue.legacy_migration_path,
        )
        legacy_queue.migrate()
        connection = sqlite3.connect(path)
        try:
            retained = connection.execute(
                "SELECT session_json FROM processing_orders "
                "WHERE processing_order_ref='legacy-active'"
            ).fetchone()[0]
            scratch = connection.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type='table' "
                "AND name='_03_processing_orders_session_clear_legacy'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(retained, active_session)
        self.assertEqual(scratch, 0)

    def test_migration_rejects_an_extra_or_legacy_table(self) -> None:
        path = Path(self.temp_directory.name) / "drift.sqlite3"
        connection = sqlite3.connect(path)
        try:
            connection.execute("CREATE TABLE unexpected(value TEXT)")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(SchemaError):
            MinimalOrderQueue(path).migrate()

    def test_migration_allows_only_the_other_four_frozen_owner_tables(self) -> None:
        connection = sqlite3.connect(self.database_path)
        try:
            for table in ("cdks", "card_pools", "cards", "yika_card_operations"):
                connection.execute(f"CREATE TABLE {table}(synthetic_id TEXT)")
            connection.commit()
        finally:
            connection.close()
        self.queue.migrate()
        self.assertEqual(self.queue.list_public_queue(), ())

    def test_migration_never_drops_a_same_named_other_owner_object(self) -> None:
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute("CREATE TABLE cdks(synthetic_id TEXT)")
            connection.execute(
                "DROP INDEX idx_minimal_processing_orders_status_dispatch"
            )
            connection.execute(
                "CREATE INDEX idx_minimal_processing_orders_status_dispatch "
                "ON cdks(synthetic_id)"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(SchemaError):
            self.queue.migrate()
        connection = sqlite3.connect(self.database_path)
        try:
            owner = connection.execute(
                "SELECT tbl_name FROM sqlite_master "
                "WHERE type='index' "
                "AND name='idx_minimal_processing_orders_status_dispatch'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(owner, "cdks")

    def test_migration_rejects_incomplete_unique_binary_and_literal_constraints(
        self,
    ) -> None:
        cases = (
            (
                "missing-card-unique",
                "card_key TEXT UNIQUE COLLATE BINARY",
                "card_key TEXT COLLATE BINARY",
            ),
            (
                "nocase-cdk",
                "cdk_code TEXT NOT NULL UNIQUE COLLATE BINARY",
                "cdk_code TEXT NOT NULL UNIQUE COLLATE NOCASE",
            ),
            (
                "literal-case",
                "category IN ('plus', 'pro_5x', 'pro_20x')",
                "category IN ('PLUS', 'pro_5x', 'pro_20x')",
            ),
        )
        canonical_script = self.queue.migration_path.read_text(encoding="utf-8")
        for name, old, new in cases:
            with self.subTest(name=name):
                path = Path(self.temp_directory.name) / f"{name}.sqlite3"
                drifted_script = canonical_script.replace(old, new, 1)
                self.assertNotEqual(drifted_script, canonical_script)
                connection = sqlite3.connect(path)
                try:
                    connection.executescript(drifted_script)
                finally:
                    connection.close()

                queue = MinimalOrderQueue(path)
                with self.assertRaises(SchemaError):
                    queue.migrate()
                with self.assertRaises(SchemaError):
                    queue.list_public_queue()

    def test_migration_rejects_every_unknown_explicit_index(self) -> None:
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "CREATE UNIQUE INDEX rogue_status_unique "
                "ON processing_orders(status)"
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaises(SchemaError):
            self.queue.migrate()
        with self.assertRaises(SchemaError):
            self.queue.list_public_queue()

    def test_create_persists_consumed_cdk_category_and_exact_session(self) -> None:
        raw_session = synthetic_session("full.email@example.test", "exact") + "\n"
        created = self.create(
            cdk="  Case-Sensitive-CDK  ",
            category="pro_5x",
            session_json=raw_session,
        )
        row = self.raw_row(created.processing_order_ref)
        self.assertEqual(row["cdk_code"], "Case-Sensitive-CDK")
        self.assertEqual(row["category"], "pro_5x")
        self.assertEqual(row["session_json"], raw_session)
        self.assertEqual(
            row["session_digest"],
            hashlib.sha256(raw_session.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(row["account_name"], "full.email@example.test")
        self.assertEqual(row["account_plan"], "free")
        self.assertEqual(row["email"], "full.email@example.test")
        self.assertIsNone(row["result_summary"])
        self.assertEqual(row["status"], "waiting_resource")
        self.assertNotIn("exact", repr(created))

    def test_create_replay_is_exact_and_cdk_can_be_consumed_only_once(self) -> None:
        session = synthetic_session("same@example.test")
        original = self.create(session_json=session)
        replay = self.create(session_json=session)
        self.assertEqual(replay, original)
        with self.assertRaises(ImmutableOrderConflict):
            self.create(session_json=synthetic_session("changed@example.test"))
        with self.assertRaises(CdkAlreadyConsumed):
            self.create(
                reference="order-2",
                cdk="Synthetic-CDK-1",
                session_json=synthetic_session("other@example.test"),
            )

    def test_session_cdk_category_sequence_and_rows_are_database_immutable(self) -> None:
        self.create()
        statements = (
            "UPDATE processing_orders SET session_json = '{}'",
            "UPDATE processing_orders SET session_json = NULL",
            "UPDATE processing_orders SET session_digest = '" + "0" * 64 + "'",
            "UPDATE processing_orders SET account_name = 'other'",
            "UPDATE processing_orders SET account_plan = 'plus'",
            "UPDATE processing_orders SET cdk_code = 'Other-CDK'",
            "UPDATE processing_orders SET category = 'pro_20x'",
            "UPDATE processing_orders SET dispatch_seq = 9",
            "UPDATE processing_orders SET processing_order_ref = 'other'",
            "DELETE FROM processing_orders",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                connection = sqlite3.connect(self.database_path)
                try:
                    with self.assertRaises(sqlite3.DatabaseError):
                        connection.execute(statement)
                    connection.rollback()
                finally:
                    connection.close()
        self.assertEqual(self.raw_row("order-1")["cdk_code"], "Synthetic-CDK-1")

        row = self.raw_row("order-1")
        replacement = tuple(row)
        connection = sqlite3.connect(self.database_path)
        try:
            placeholders = ",".join("?" for _ in replacement)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    f"INSERT OR REPLACE INTO processing_orders VALUES ({placeholders})",
                    replacement,
                )
            connection.rollback()
        finally:
            connection.close()
        self.assertEqual(self.raw_row("order-1")["session_json"], row["session_json"])

    def test_category_and_session_validation_fail_before_insert(self) -> None:
        for category in ("Plus", "pro5", "", None):
            with self.subTest(category=category):
                with self.assertRaises(InvalidCategory):
                    self.queue.create_order(
                        "invalid-category",
                        "Synthetic-CDK-X",
                        category,  # type: ignore[arg-type]
                        synthetic_session("invalid@example.test"),
                    )
        invalid_sessions = (
            "not-json",
            "[]",
            json.dumps({"user": {}, "account": {"id": "a"}, "accessToken": "x"}),
            json.dumps({"user": {"email": "a@b"}, "account": {}, "accessToken": "x"}),
        )
        for raw in invalid_sessions:
            with self.subTest(raw=raw):
                with self.assertRaises(InvalidSession):
                    self.queue.create_order(
                        "invalid-session",
                        "Synthetic-CDK-Y",
                        "plus",
                        raw,
                    )

    def test_concurrent_creation_allocates_one_global_increasing_sequence(self) -> None:
        categories = CATEGORIES * 8

        def create(index: int) -> int:
            return self.queue.create_order(
                f"concurrent-{index}",
                f"Synthetic-CDK-{index}",
                categories[index],
                synthetic_session(f"user-{index}@example.test", str(index)),
                now_ms=BASE_TIME_MS + index,
            ).dispatch_seq

        with ThreadPoolExecutor(8) as pool:
            sequences = list(pool.map(create, range(len(categories))))
        self.assertEqual(sorted(sequences), list(range(1, len(categories) + 1)))
        self.assertEqual(
            [order.dispatch_seq for order in self.queue.list_public_queue()],
            list(range(1, len(categories) + 1)),
        )

    def test_public_category_and_exact_cdk_customer_views(self) -> None:
        first = self.create(
            "first",
            "AbC-CDK",
            "plus",
            synthetic_session("first.full@example.test"),
        )
        self.create(
            "second",
            "second-CDK",
            "pro_20x",
            synthetic_session("second@example.test"),
            BASE_TIME_MS + 1,
        )
        self.assertEqual(
            [item.processing_order_ref for item in self.queue.list_public_queue()],
            ["first", "second"],
        )
        self.assertEqual(self.queue.list_by_category("plus"), (first,))
        customer = self.queue.lookup_customer_by_cdk("  AbC-CDK ")
        self.assertEqual(customer.email, "first.full@example.test")
        self.assertEqual(customer.category, "plus")
        self.assertEqual(customer.status, "processing")
        with self.assertRaises(OrderNotFound):
            self.queue.lookup_customer_by_cdk("abc-cdk")

    def test_customer_projection_by_ref_maps_all_internal_statuses(self) -> None:
        expected_statuses = {
            "waiting_resource": "processing",
            "ready_to_submit": "processing",
            "submitting": "processing",
            "provider_processing": "processing",
            "manual_review": "manual_review",
            "succeeded": "success",
            "failed": "failed",
        }

        for index, (internal_status, customer_status) in enumerate(
            expected_statuses.items()
        ):
            with self.subTest(internal_status=internal_status):
                with tempfile.TemporaryDirectory() as directory:
                    queue = MinimalOrderQueue(Path(directory) / "orders.sqlite3")
                    queue.migrate()
                    reference = f"projection-{internal_status}"
                    queue.create_order(
                        reference,
                        f"Projection-CDK-{index}",
                        "pro_20x",
                        synthetic_session(f"{internal_status}@example.test"),
                        now_ms=BASE_TIME_MS,
                    )
                    if internal_status in {
                        "ready_to_submit",
                        "submitting",
                        "provider_processing",
                        "manual_review",
                    }:
                        queue.mark_ready_to_submit(
                            reference,
                            f"synthetic-lock-{index}",
                            now_ms=BASE_TIME_MS + 1,
                        )
                    if internal_status in {
                        "submitting",
                        "provider_processing",
                        "manual_review",
                    }:
                        queue.begin_submission(reference, now_ms=BASE_TIME_MS + 2)
                    if internal_status == "provider_processing":
                        queue.accept_provider_creation(
                            reference,
                            f"synthetic-provider-{index}",
                            f"DIRECT-synthetic-key-{index}",
                            now_ms=BASE_TIME_MS + 3,
                        )
                    elif internal_status == "manual_review":
                        queue.mark_submission_manual(
                            reference,
                            now_ms=BASE_TIME_MS + 3,
                        )
                    elif internal_status in {"succeeded", "failed"}:
                        queue.resolve_manually(
                            reference,
                            internal_status,
                            now_ms=BASE_TIME_MS + 1,
                        )

                    projected = queue.get_customer_order_by_ref(reference)
                    self.assertEqual(projected.customer_status, customer_status)

    def test_customer_projection_by_ref_is_exact_sensitive_free_and_read_only(
        self,
    ) -> None:
        processing = self.create(
            "projection-exact",
            "Projection-CDK-Exact",
            "pro_20x",
            synthetic_session("full.customer.address@example.test"),
        )
        before = tuple(self.raw_row("projection-exact"))
        with patch.object(
            self.queue,
            "lookup_customer_by_cdk",
            side_effect=AssertionError("ref projection must not query by CDK"),
        ) as cdk_lookup:
            projected = self.queue.get_customer_order_by_ref("projection-exact")
        cdk_lookup.assert_not_called()
        after = tuple(self.raw_row("projection-exact"))

        self.assertEqual(
            tuple(field.name for field in fields(projected)),
            (
                "processing_order_ref",
                "email",
                "category",
                "created_at",
                "customer_status",
            ),
        )
        self.assertEqual(
            asdict(projected),
            {
                "processing_order_ref": "projection-exact",
                "email": "full.customer.address@example.test",
                "category": "pro_20x",
                "created_at": processing.created_at,
                "customer_status": "processing",
            },
        )
        self.assertEqual(after, before)
        forbidden = {
            "session_json",
            "cdk_code",
            "failure_category",
            "provider_order_no",
            "card_key",
            "card_lock_ref",
        }
        self.assertTrue(forbidden.isdisjoint(asdict(projected)))
        for name in forbidden:
            self.assertFalse(hasattr(projected, name))

    def test_customer_session_match_is_exact_read_only_and_value_free(self) -> None:
        raw_session = synthetic_session("session-match@example.test")
        self.create(
            "session-match-order",
            "Session-Match-CDK",
            "plus",
            raw_session,
        )
        before = tuple(self.raw_row("session-match-order"))
        self.assertTrue(
            self.queue.customer_session_matches(
                "session-match-order",
                raw_session,
            )
        )
        self.assertFalse(
            self.queue.customer_session_matches(
                "session-match-order",
                synthetic_session("different@example.test"),
            )
        )
        self.assertEqual(before, tuple(self.raw_row("session-match-order")))

    def test_customer_session_projection_is_one_read_only_snapshot(self) -> None:
        raw_session = synthetic_session("session-snapshot@example.test")
        created = self.create(
            "session-snapshot-order",
            "Session-Snapshot-CDK",
            "pro_5x",
            raw_session,
        )
        before = tuple(self.raw_row("session-snapshot-order"))

        projected = self.queue.get_customer_order_for_session(
            "session-snapshot-order",
            raw_session,
        )
        rejected = self.queue.get_customer_order_for_session(
            "session-snapshot-order",
            synthetic_session("different-snapshot@example.test"),
        )

        self.assertIsNotNone(projected)
        assert projected is not None
        self.assertEqual("session-snapshot-order", projected.processing_order_ref)
        self.assertEqual("session-snapshot@example.test", projected.email)
        self.assertEqual("pro_5x", projected.category)
        self.assertEqual(created.created_at, projected.created_at)
        self.assertEqual("processing", projected.customer_status)
        self.assertIsNone(rejected)
        self.assertEqual(before, tuple(self.raw_row("session-snapshot-order")))
        self.assertFalse(hasattr(projected, "session_json"))
        self.assertFalse(hasattr(projected, "session_digest"))

    def test_admin_session_lookup_is_exact_all_statuses_read_only_and_repr_safe(
        self,
    ) -> None:
        statuses = ("waiting_resource", "manual_review", "failed", "succeeded")
        for index, status in enumerate(statuses):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                queue = MinimalOrderQueue(Path(directory) / "orders.sqlite3")
                queue.migrate()
                reference = f"admin-session-{status}"
                raw = synthetic_session(f"{status}@example.test", f"secret-{index}")
                queue.create_order(
                    reference,
                    f"Admin-Session-CDK-{index}",
                    "plus",
                    raw,
                    now_ms=BASE_TIME_MS,
                )
                if status == "manual_review":
                    queue.mark_ready_to_submit(
                        reference, f"admin-lock-{index}", now_ms=BASE_TIME_MS + 1
                    )
                    queue.begin_submission(reference, now_ms=BASE_TIME_MS + 2)
                    queue.mark_submission_manual(reference, now_ms=BASE_TIME_MS + 3)
                elif status in {"failed", "succeeded"}:
                    queue.resolve_manually(
                        reference, status, now_ms=BASE_TIME_MS + 1
                    )
                before = queue.get_order(reference)
                session = queue.get_order_session_json(reference)
                self.assertIsInstance(session, OrderSessionJson)
                self.assertEqual(session.processing_order_ref, reference)
                self.assertEqual(session.session_json, raw)
                self.assertNotIn("secret", repr(session))
                self.assertEqual(before, queue.get_order(reference))
                self.assertTrue(
                    all(
                        not hasattr(public_order, "session_json")
                        for public_order in queue.list_public_queue()
                    )
                )
        with self.assertRaises(OrderNotFound):
            self.queue.get_order_session_json("missing-order")

    def test_customer_projection_by_ref_isolates_orders(self) -> None:
        first = self.create(
            "projection-first",
            "Projection-CDK-First",
            "plus",
            synthetic_session("first.full@example.test"),
        )
        second = self.create(
            "projection-second",
            "Projection-CDK-Second",
            "pro_5x",
            synthetic_session("second.full@example.test"),
            BASE_TIME_MS + 1,
        )

        first_projection = self.queue.get_customer_order_by_ref(
            "projection-first"
        )
        second_projection = self.queue.get_customer_order_by_ref(
            "projection-second"
        )
        self.assertEqual(first_projection.processing_order_ref, "projection-first")
        self.assertEqual(first_projection.email, "first.full@example.test")
        self.assertEqual(first_projection.category, "plus")
        self.assertEqual(first_projection.created_at, first.created_at)
        self.assertEqual(second_projection.processing_order_ref, "projection-second")
        self.assertEqual(second_projection.email, "second.full@example.test")
        self.assertEqual(second_projection.category, "pro_5x")
        self.assertEqual(second_projection.created_at, second.created_at)

    def test_customer_projection_by_ref_validates_and_requires_exact_ref(self) -> None:
        with self.assertRaises(OrderNotFound):
            self.queue.get_customer_order_by_ref("missing-processing-order")
        for invalid_reference in ("", " ", " order-1", "order-1 ", None, 7):
            with self.subTest(invalid_reference=invalid_reference):
                with self.assertRaises(InvalidOrderReference):
                    self.queue.get_customer_order_by_ref(
                        invalid_reference  # type: ignore[arg-type]
                    )

    def test_submission_identity_is_written_once_and_starts_poll_clock(self) -> None:
        self.create()
        ready = self.queue.mark_ready_to_submit(
            "order-1", "synthetic-lock-1", now_ms=BASE_TIME_MS + 100
        )
        self.assertEqual(ready.status, "ready_to_submit")
        submission = self.queue.begin_submission(
            "order-1", now_ms=BASE_TIME_MS + 200
        )
        self.assertEqual(submission.card_lock_ref, "synthetic-lock-1")
        with self.assertRaises(InvalidTransition):
            self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS + 201)
        accepted = self.queue.accept_provider_creation(
            "order-1",
            "synthetic-provider-order",
            "DIRECT-synthetic-key",
            now_ms=BASE_TIME_MS + 300,
        )
        self.assertEqual(accepted.status, "provider_processing")
        row = self.raw_row("order-1")
        self.assertEqual(row["create_attempted"], 1)
        self.assertEqual(row["next_poll_at_ms"], BASE_TIME_MS + 3_300)
        self.assertEqual(row["poll_deadline_at_ms"], BASE_TIME_MS + 300_300)
        connection = sqlite3.connect(self.database_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE processing_orders SET card_key = 'DIRECT-other'"
                )
            connection.rollback()
        finally:
            connection.close()

    def test_later_order_cannot_bypass_head_through_prepare_or_begin(self) -> None:
        self.create("head", "Head-CDK", "plus")
        self.create(
            "later",
            "Later-CDK",
            "pro_5x",
            synthetic_session("later@example.test"),
            BASE_TIME_MS + 1,
        )
        with self.assertRaises(InvalidTransition):
            self.queue.mark_ready_to_submit(
                "later",
                "later-lock",
                now_ms=BASE_TIME_MS + 2,
            )
        self.assertEqual(self.queue.get_order("later").status, "waiting_resource")

        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                """
                UPDATE processing_orders
                SET status = 'ready_to_submit', card_lock_ref = 'later-lock'
                WHERE processing_order_ref = 'later'
                """
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(InvalidTransition):
            self.queue.mark_ready_to_submit(
                "later",
                "later-lock",
                now_ms=BASE_TIME_MS + 3,
            )
        with self.assertRaises(InvalidTransition):
            self.queue.begin_submission("later", now_ms=BASE_TIME_MS + 4)
        self.assertEqual(self.queue.get_order("later").status, "ready_to_submit")

    def test_migrate_rejects_same_named_index_and_trigger_definition_drift(
        self,
    ) -> None:
        connection = sqlite3.connect(self.database_path)
        try:
            connection.executescript(
                """
                DROP INDEX uq_minimal_processing_orders_single_active;
                CREATE INDEX uq_minimal_processing_orders_single_active
                ON processing_orders(status);
                DROP TRIGGER trg_minimal_processing_orders_no_delete;
                CREATE TRIGGER trg_minimal_processing_orders_no_delete
                BEFORE DELETE ON processing_orders
                BEGIN
                    SELECT 1;
                END;
                """
            )
        finally:
            connection.close()

        with self.assertRaises(SchemaError):
            self.queue.migrate()
        connection = sqlite3.connect(self.database_path)
        try:
            index_sql = connection.execute(
                """
                SELECT sql FROM sqlite_master
                WHERE type = 'index'
                  AND name = 'uq_minimal_processing_orders_single_active'
                """
            ).fetchone()[0]
            trigger_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'trg_minimal_processing_orders_no_delete'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertNotIn("WHERE status IN", index_sql)
        self.assertIn("SELECT 1", trigger_sql)

    def test_poll_schedule_changes_after_thirty_seconds(self) -> None:
        self.create()
        self.queue.mark_ready_to_submit("order-1", "lock-1", now_ms=BASE_TIME_MS)
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS)
        self.queue.accept_provider_creation(
            "order-1", "provider-1", "DIRECT-key-1", now_ms=BASE_TIME_MS
        )
        with self.assertRaises(ValueError):
            self.queue.record_provider_progress(
                "order-1",
                4,
                now_ms=BASE_TIME_MS + 1,
            )
        connection = sqlite3.connect(self.database_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    UPDATE processing_orders SET provider_retry_attempt = 4
                    WHERE processing_order_ref = 'order-1'
                    """
                )
            connection.rollback()
        finally:
            connection.close()
        self.queue.record_provider_progress(
            "order-1", 1, now_ms=BASE_TIME_MS + 3_000
        )
        self.assertEqual(
            self.queue.polling_data().next_poll_at_ms,  # type: ignore[union-attr]
            BASE_TIME_MS + 6_000,
        )
        self.queue.record_provider_progress(
            "order-1", 1, now_ms=BASE_TIME_MS + 30_000
        )
        self.assertEqual(
            self.queue.polling_data().next_poll_at_ms,  # type: ignore[union-attr]
            BASE_TIME_MS + 40_000,
        )

    def test_first_failed_requires_same_attempt_recheck_after_three_seconds(self) -> None:
        self.create()
        self.queue.mark_ready_to_submit("order-1", "lock-1", now_ms=BASE_TIME_MS)
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS)
        self.queue.accept_provider_creation(
            "order-1", "provider-1", "DIRECT-key-1", now_ms=BASE_TIME_MS
        )
        first, confirmed = self.queue.record_provider_failed(
            "order-1", 1, "card", now_ms=BASE_TIME_MS + 3_000
        )
        self.assertFalse(confirmed)
        self.assertEqual(first.status, "provider_processing")
        early, confirmed = self.queue.record_provider_failed(
            "order-1", 1, "card", now_ms=BASE_TIME_MS + 5_999
        )
        self.assertFalse(confirmed)
        self.assertEqual(early.status, "provider_processing")
        final, confirmed = self.queue.record_provider_failed(
            "order-1", 1, "card", now_ms=BASE_TIME_MS + 6_000
        )
        self.assertTrue(confirmed)
        self.assertEqual(final.status, "failed")
        self.assertEqual(final.failure_category, "card")

    def test_manual_result_is_immediate_terminal_and_unknown_is_default(self) -> None:
        created = self.create()
        failed = self.queue.resolve_manually(
            created.processing_order_ref,
            "failed",
            now_ms=BASE_TIME_MS + 10,
        )
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.failure_category, "unknown")
        customer = self.queue.lookup_customer_by_cdk("Synthetic-CDK-1")
        self.assertEqual(customer.status, "failed")
        succeeded = self.queue.resolve_manually(
            created.processing_order_ref,
            "succeeded",
            now_ms=BASE_TIME_MS + 20,
        )
        self.assertEqual(succeeded.status, "succeeded")
        row = self.raw_row(created.processing_order_ref)
        self.assertIsNone(row["failure_category"])
        self.assertEqual(row["result_summary"], "manual_success")
        self.assertEqual(
            FAILURE_CATEGORIES,
            ("card", "session", "provider", "unknown"),
        )

    def test_manual_resolution_allows_only_waiting_manual_review_and_failed(self) -> None:
        blocked_statuses = (
            "ready_to_submit",
            "submitting",
            "provider_processing",
            "succeeded",
        )
        for index, status in enumerate(blocked_statuses):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                queue = MinimalOrderQueue(Path(directory) / "orders.sqlite3")
                queue.migrate()
                reference = f"blocked-{status}"
                queue.create_order(
                    reference,
                    f"Blocked-CDK-{index}",
                    "plus",
                    synthetic_session(f"{status}@example.test"),
                    now_ms=BASE_TIME_MS,
                )
                if status != "succeeded":
                    queue.mark_ready_to_submit(
                        reference, f"blocked-lock-{index}", now_ms=BASE_TIME_MS + 1
                    )
                if status in {"submitting", "provider_processing"}:
                    queue.begin_submission(reference, now_ms=BASE_TIME_MS + 2)
                if status == "provider_processing":
                    queue.accept_provider_creation(
                        reference,
                        f"provider-{index}",
                        f"DIRECT-key-{index}",
                        now_ms=BASE_TIME_MS + 3,
                    )
                elif status == "succeeded":
                    queue.resolve_manually(
                        reference, "succeeded", now_ms=BASE_TIME_MS + 1
                    )
                with self.assertRaises(InvalidTransition):
                    queue.resolve_manually(
                        reference,
                        "failed" if status == "succeeded" else "succeeded",
                        now_ms=BASE_TIME_MS + 10,
                    )
                self.assertEqual(queue.get_order(reference).status, status)

    def test_reported_failed_card_outcome_rejects_success_override(self) -> None:
        self.create()
        self.queue.mark_ready_to_submit(
            "order-1", "reported-lock", now_ms=BASE_TIME_MS + 1
        )
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS + 2)
        self.queue.mark_submission_manual("order-1", now_ms=BASE_TIME_MS + 3)
        self.queue.resolve_manually(
            "order-1", "failed", "card", now_ms=BASE_TIME_MS + 4
        )
        self.queue.mark_card_outcome_reported("order-1")
        with self.assertRaises(InvalidTransition):
            self.queue.resolve_manually(
                "order-1", "succeeded", now_ms=BASE_TIME_MS + 5
            )
        self.assertIsNone(self.queue.card_outcome_for("order-1"))
        row = self.raw_row("order-1")
        self.assertEqual(row["card_outcome_reported"], 1)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["failure_category"], "card")
        self.assertEqual(row["result_summary"], "manual_failed:card")

    def test_session_raw_is_permanently_retained_for_manual_and_terminal_states(self) -> None:
        cases = ("manual_review", "succeeded", "failed")
        for index, target in enumerate(cases):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                queue = MinimalOrderQueue(Path(directory) / "orders.sqlite3")
                queue.migrate()
                reference = f"clear-{target}"
                raw = synthetic_session(f"{target}@example.test", str(index))
                queue.create_order(
                    reference,
                    f"Clear-CDK-{index}",
                    "plus",
                    raw,
                    now_ms=BASE_TIME_MS,
                )
                if target == "manual_review":
                    queue.mark_ready_to_submit(
                        reference, f"lock-{index}", now_ms=BASE_TIME_MS + 1
                    )
                    queue.begin_submission(reference, now_ms=BASE_TIME_MS + 2)
                    queue.mark_submission_manual(
                        reference, now_ms=BASE_TIME_MS + 3
                    )
                else:
                    queue.resolve_manually(
                        reference, target, now_ms=BASE_TIME_MS + 1
                    )
                connection = sqlite3.connect(queue.database_path)
                connection.row_factory = sqlite3.Row
                try:
                    row = connection.execute(
                        "SELECT * FROM processing_orders WHERE processing_order_ref = ?",
                        (reference,),
                    ).fetchone()
                finally:
                    connection.close()
                assert row is not None
                self.assertEqual(row["session_json"], raw)
                self.assertEqual(
                    row["session_digest"],
                    hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                )
                self.assertIsNotNone(row["result_summary"])
                self.assertEqual(row["account_plan"], "free")

    def test_terminal_idempotent_replay_preserves_raw_session_and_uses_digest(self) -> None:
        raw = synthetic_session("digest-replay@example.test")
        original = self.queue.create_order(
            "digest-replay",
            "Digest-Replay-CDK",
            "plus",
            raw,
            now_ms=BASE_TIME_MS,
        )
        self.queue.resolve_manually(
            "digest-replay", "succeeded", now_ms=BASE_TIME_MS + 1
        )
        replay = self.queue.create_order(
            "digest-replay",
            "Digest-Replay-CDK",
            "plus",
            raw,
            now_ms=BASE_TIME_MS + 2,
        )
        self.assertEqual(replay.processing_order_ref, original.processing_order_ref)
        self.assertEqual(replay.status, "succeeded")
        self.assertEqual(self.raw_row("digest-replay")["session_json"], raw)
        with self.assertRaises(ImmutableOrderConflict):
            self.queue.create_order(
                "digest-replay",
                "Digest-Replay-CDK",
                "plus",
                raw + "\n",
                now_ms=BASE_TIME_MS + 3,
            )

    def test_insert_order_in_transaction_never_commits_outer_unit_of_work(self) -> None:
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        raw = synthetic_session("atomic@example.test")
        try:
            connection.execute("BEGIN IMMEDIATE")
            self.queue.insert_order_in_transaction(
                connection,
                "atomic-order",
                "Atomic-CDK",
                "pro_5x",
                raw,
                account_name="Atomic Customer",
                account_plan="Free",
                email="atomic@example.test",
                now_ms=BASE_TIME_MS,
            )
            self.assertTrue(connection.in_transaction)
            connection.rollback()
            with self.assertRaises(OrderNotFound):
                self.queue.get_order("atomic-order")

            connection.execute("BEGIN IMMEDIATE")
            self.queue.insert_order_in_transaction(
                connection,
                "atomic-order",
                "Atomic-CDK",
                "pro_5x",
                raw,
                account_name="Atomic Customer",
                account_plan="free",
                email="atomic@example.test",
                now_ms=BASE_TIME_MS,
            )
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(self.queue.get_order("atomic-order").dispatch_seq, 1)

    def test_01_confirmed_delete_is_transactional_and_sequence_never_reuses(
        self,
    ) -> None:
        first = self.create("delete-first", "Delete-CDK-1", "plus")
        second = self.create(
            "delete-second",
            "Delete-CDK-2",
            "pro_5x",
            synthetic_session("delete-second@example.test"),
            BASE_TIME_MS + 1,
        )
        self.queue.resolve_manually(
            second.processing_order_ref,
            "succeeded",
            now_ms=BASE_TIME_MS + 2,
        )

        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            self.queue.delete_order_in_transaction(
                connection, second.processing_order_ref
            )
            self.assertTrue(connection.in_transaction)
            connection.rollback()
            self.assertEqual(
                self.queue.get_order(second.processing_order_ref).status,
                "succeeded",
            )

            connection.execute("BEGIN IMMEDIATE")
            self.queue.delete_order_in_transaction(
                connection, second.processing_order_ref
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(OrderNotFound):
            self.queue.get_order(second.processing_order_ref)
        self.assertEqual(self.queue.get_order(first.processing_order_ref), first)

        third = self.queue.create_order(
            "delete-third",
            "Delete-CDK-3",
            "pro_20x",
            synthetic_session("delete-third@example.test"),
            now_ms=BASE_TIME_MS + 3,
        )
        self.assertEqual(second.dispatch_seq, 2)
        self.assertEqual(third.dispatch_seq, 3)

    def test_01_confirmed_delete_rejects_an_automatically_active_order(self) -> None:
        self.create("delete-active", "Delete-Active-CDK", "plus")
        connection = sqlite3.connect(self.database_path, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            with self.assertRaises(InvalidTransition):
                self.queue.delete_order_in_transaction(connection, "delete-active")
            connection.rollback()
        finally:
            connection.close()
        self.assertEqual(self.queue.get_order("delete-active").status, "waiting_resource")

    def test_new_order_rejects_nonfree_profile_without_writing(self) -> None:
        with self.assertRaises(InvalidSession):
            self.queue.create_order(
                "nonfree",
                "Nonfree-CDK",
                "plus",
                synthetic_session("nonfree@example.test"),
                account_name="Nonfree Customer",
                account_plan="plus",
                email="nonfree@example.test",
            )
        self.assertEqual(self.queue.list_public_queue(), ())

    def test_migrate_rejects_legacy_table_without_changing_its_row(
        self,
    ) -> None:
        path = Path(self.temp_directory.name) / "legacy.sqlite3"
        columns = (
            "processing_order_ref",
            "cdk_code",
            "cdk_consumed_at",
            "category",
            "dispatch_seq",
            "status",
            "session_json",
            "email",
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
        raw = synthetic_session("legacy@example.test", "legacy")
        values = (
            "legacy-order",
            "Legacy-CDK",
            "2027-01-15T08:00:00.000Z",
            "plus",
            1,
            "succeeded",
            raw,
            "legacy@example.test",
            None,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            1,
            "2027-01-15T08:01:00.000Z",
            "2027-01-15T08:00:00.000Z",
            "2027-01-15T08:01:00.000Z",
        )
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "CREATE TABLE processing_orders ("
                + ", ".join(f"{column} TEXT" for column in columns)
                + ")"
            )
            for table in ("cdks", "card_pools", "cards", "yika_card_operations"):
                connection.execute(f"CREATE TABLE {table}(synthetic_id TEXT)")
            connection.executescript(
                """
                CREATE TRIGGER trg_minimal_processing_orders_dispatch_insert
                BEFORE INSERT ON processing_orders
                WHEN CAST(NEW.dispatch_seq AS INTEGER) <> COALESCE(
                    (SELECT MAX(CAST(dispatch_seq AS INTEGER)) + 1
                     FROM processing_orders),
                    1
                )
                BEGIN
                    SELECT RAISE(ABORT, 'legacy dispatch sequence mismatch');
                END;
                """
            )
            connection.execute(
                "INSERT INTO processing_orders ("
                + ", ".join(columns)
                + ") VALUES ("
                + ", ".join("?" for _ in columns)
                + ")",
                values,
            )
            connection.commit()
        finally:
            connection.close()

        queue = MinimalOrderQueue(path)
        with self.assertRaises(SchemaError):
            queue.migrate()
        connection = sqlite3.connect(path)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute("SELECT * FROM processing_orders").fetchone()
            tables = {
                item[0]
                for item in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
        finally:
            connection.close()
        assert row is not None
        self.assertEqual(
            tables,
            {
                "cdks",
                "processing_orders",
                "card_pools",
                "cards",
                "yika_card_operations",
            },
        )
        self.assertEqual(row["session_json"], raw)
        self.assertNotIn("session_digest", row.keys())

    def test_only_the_seven_frozen_statuses_exist(self) -> None:
        self.assertEqual(
            STATUSES,
            (
                "waiting_resource",
                "ready_to_submit",
                "submitting",
                "provider_processing",
                "manual_review",
                "succeeded",
                "failed",
            ),
        )


if __name__ == "__main__":
    unittest.main()
