from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from minimal_card_pool import (
    CardLock,
    MIGRATION_PATHS,
    POOL_NAMES,
    UNCOUNTED_OUTCOMES,
    ConflictError,
    MinimalCardPool,
    MinimalCardPoolError,
    OperationUncertain,
    SchemaError,
    ValidationError,
)


EXPECTED_CARD_COLUMNS = (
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
    "occupied_at",
    "processing_order_ref",
    "card_lock_ref",
    "result_pool_name",
    "result_order_ref",
    "result_lock_ref",
    "result_outcome",
    "available_balance_minor",
    "frozen_balance_minor",
    "balance_checked_at",
    "ledger_updated_at",
    "yika_status",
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
        self.value = datetime(2026, 8, 8, tzinfo=timezone.utc)

    def __call__(self) -> str:
        return timestamp(self.value)


class FaultConnection:
    def __init__(self, inner: sqlite3.Connection) -> None:
        self.inner = inner
        self.commit_failure: str | None = None
        self.rollback_failure = False

    @property
    def in_transaction(self) -> bool:
        return self.inner.in_transaction

    def commit(self) -> None:
        failure = self.commit_failure
        self.commit_failure = None
        if failure == "before":
            raise sqlite3.OperationalError("synthetic commit-before failure")
        if failure == "after":
            self.inner.commit()
            raise sqlite3.OperationalError("synthetic commit-after failure")
        self.inner.commit()

    def rollback(self) -> None:
        if self.rollback_failure:
            raise sqlite3.OperationalError("synthetic rollback failure")
        self.inner.rollback()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

class MinimalCardPoolSchemaTests(unittest.TestCase):
    def test_fresh_migration_creates_v4_with_exactly_three_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "minimal.sqlite3"
            with MinimalCardPool.open(database) as domain:
                tables = {
                    row[0]
                    for row in domain.connection.execute(
                        "SELECT name FROM sqlite_schema "
                        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                }
                self.assertEqual(
                    {"card_pools", "cards", "yika_card_operations"}, tables
                )
                self.assertEqual(
                    POOL_NAMES,
                    tuple(pool.pool_name for pool in domain.list_pools()),
                )
                columns = tuple(
                    row["name"]
                    for row in domain.connection.execute("PRAGMA table_info(cards)")
                )
                self.assertEqual(EXPECTED_CARD_COLUMNS, columns)
                self.assertEqual(
                    4,
                    domain.connection.execute("PRAGMA user_version").fetchone()[0],
                )

    def test_v1_forward_migration_preserves_metadata_and_occupancy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "v1.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(MIGRATION_PATHS[1].read_text(encoding="utf-8"))
            connection.executemany(
                """
                INSERT INTO cards(
                    card_id, pool_name, balance_minor, currency,
                    success_count, failure_count, total_use_count,
                    use_limit, failure_limit, occupied, enabled,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        "card_v1-free", "plus", 500, "USD", 3, 2, 5,
                        20, 8, 0, 1, "2026-08-08T00:00:00Z",
                        "2026-08-08T00:01:00Z",
                    ),
                    (
                        "x" * 128, "pro_5x", 900, "USD", 7, 1, 8,
                        None, 4, 1, 1, "2026-08-08T00:00:00Z",
                        "2026-08-08T00:02:00Z",
                    ),
                    (
                        "card_v1-eur", "plus", 900, "EUR", 0, 0, 0,
                        None, None, 0, 1, "2026-08-08T00:00:00Z",
                        "2026-08-08T00:03:00Z",
                    ),
                ),
            )
            connection.commit()
            connection.close()

            with MinimalCardPool.open(database) as domain:
                free = domain.get_card("card_v1-free")
                self.assertEqual((500, 3, 2, 5, False), (
                    free.balance_minor,
                    free.success_count,
                    free.failure_count,
                    free.total_use_count,
                    free.occupied,
                ))
                self.assertEqual("UNKNOWN", free.yika_status)
                self.assertFalse(free.eligible)
                busy = domain.get_card("x" * 128)
                self.assertTrue(busy.occupied)
                self.assertTrue(busy.processing_order_ref.startswith("legacy_order_"))
                self.assertTrue(busy.card_lock_ref.startswith("legacy_lock_"))
                self.assertLessEqual(len(busy.processing_order_ref), 128)
                self.assertLessEqual(len(busy.card_lock_ref), 128)
                self.assertIsNone(busy.result_pool_name)
                self.assertIsNone(busy.result_outcome)
                self.assertEqual((7, 1, 8), (
                    busy.success_count,
                    busy.failure_count,
                    busy.total_use_count,
                ))
                eur = domain.get_card("card_v1-eur")
                self.assertEqual("EUR", eur.currency)
                self.assertFalse(eur.eligible)
                self.assertNotIn(
                    "card_v1-eur",
                    [card.card_id for card in domain.list_eligible_cards("plus")],
                )

            repair = MIGRATION_PATHS[2].parent / "FORWARD_REPAIR.md"
            self.assertIn("Do not drop tables", repair.read_text(encoding="utf-8"))

    def test_failed_v2_migration_rolls_back_then_forward_repairs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "repair.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(MIGRATION_PATHS[1].read_text(encoding="utf-8"))
            connection.execute(
                """
                INSERT INTO cards(
                    card_id, pool_name, balance_minor, currency,
                    success_count, failure_count, total_use_count,
                    use_limit, failure_limit, occupied, enabled,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "card_repair-occupied", "plus", 900, "USD",
                    4, 2, 6, 20, 8, 1, 1,
                    "2026-08-08T00:00:00Z",
                    "2026-08-08T00:02:00Z",
                ),
            )
            connection.commit()
            connection.close()
            broken = Path(directory) / "broken-v2.sql"
            original = MIGRATION_PATHS[2]
            real_v2 = original.read_text(encoding="utf-8")
            prefix, marker, suffix = real_v2.rpartition("COMMIT;")
            self.assertEqual("COMMIT;", marker)
            self.assertEqual("", suffix.strip())
            broken.write_text(
                prefix + "THIS IS NOT SQL;\nCOMMIT;\n",
                encoding="utf-8",
            )
            MIGRATION_PATHS[2] = broken
            try:
                with self.assertRaises(SchemaError):
                    MinimalCardPool.open(database)
            finally:
                MIGRATION_PATHS[2] = original
            check = sqlite3.connect(database)
            try:
                self.assertEqual(1, check.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(13, len(check.execute("PRAGMA table_info(cards)").fetchall()))
                self.assertEqual(
                    {"ix_cards_pool_eligibility"},
                    {
                        row[0]
                        for row in check.execute(
                            "SELECT name FROM sqlite_schema "
                            "WHERE type='index' AND name NOT LIKE 'sqlite_%'"
                        )
                    },
                )
                self.assertEqual(
                    (
                        "card_repair-occupied",
                        "plus",
                        900,
                        "USD",
                        4,
                        2,
                        6,
                        1,
                    ),
                    check.execute(
                        """
                        SELECT card_id, pool_name, balance_minor, currency,
                               success_count, failure_count, total_use_count,
                               occupied
                        FROM cards
                        """
                    ).fetchone(),
                )
            finally:
                check.close()
            with MinimalCardPool.open(database) as repaired:
                self.assertEqual(4, repaired.connection.execute("PRAGMA user_version").fetchone()[0])
                card = repaired.get_card("card_repair-occupied")
                self.assertEqual((4, 2, 6, True), (
                    card.success_count,
                    card.failure_count,
                    card.total_use_count,
                    card.occupied,
                ))
                self.assertTrue(card.processing_order_ref.startswith("legacy_order_"))
                self.assertTrue(card.card_lock_ref.startswith("legacy_lock_"))

    def test_incompatible_database_is_rejected_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "old.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE legacy_marker(value TEXT)")
            connection.commit()
            connection.close()
            with self.assertRaises(SchemaError):
                MinimalCardPool.open(database)
            check = sqlite3.connect(database)
            try:
                self.assertEqual(
                    {"legacy_marker"},
                    {
                        row[0]
                        for row in check.execute(
                            "SELECT name FROM sqlite_schema WHERE type='table'"
                        )
                    },
                )
            finally:
                check.close()

    def test_missing_business_unique_index_fails_v3_schema_gate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "missing-index.sqlite3"
            MinimalCardPool.open(database).close()
            connection = sqlite3.connect(database)
            connection.execute(
                "DROP INDEX ux_yika_card_operations_active_card"
            )
            connection.commit()
            connection.close()
            with self.assertRaisesRegex(SchemaError, "unique index"):
                MinimalCardPool.open(database)


class MinimalCardPoolTransactionFailureTests(unittest.TestCase):
    def domain_with_faults(
        self, database: Path
    ) -> tuple[MinimalCardPool, FaultConnection, sqlite3.Connection]:
        MinimalCardPool.open(database).close()
        raw = sqlite3.connect(database, isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        proxy = FaultConnection(raw)
        return MinimalCardPool(proxy), proxy, raw

    def test_commit_before_failure_rolls_back_and_is_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain, proxy, raw = self.domain_with_faults(
                Path(directory) / "commit-before.sqlite3"
            )
            try:
                proxy.commit_failure = "before"
                with self.assertRaisesRegex(
                    MinimalCardPoolError, "failed before commit"
                ):
                    domain.set_minimum_balance("plus", 123)
                self.assertFalse(raw.in_transaction)
                self.assertEqual(
                    0,
                    raw.execute(
                        "SELECT minimum_balance_minor FROM card_pools "
                        "WHERE pool_name = 'plus'"
                    ).fetchone()[0],
                )
                self.assertEqual(
                    123,
                    domain.set_minimum_balance(
                        "plus", 123
                    ).minimum_balance_minor,
                )
            finally:
                domain.close()

    def test_constraint_failure_is_normalized_and_connection_remains_usable(self) -> None:
        with MinimalCardPool.open() as domain:
            domain.register_card("card_duplicate")
            with self.assertRaises(ConflictError):
                domain.register_card("card_duplicate")
            self.assertFalse(domain.connection.in_transaction)
            self.assertEqual(
                "card_duplicate", domain.get_card("card_duplicate").card_id
            )

    def test_commit_after_failure_poison_domain_as_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain, proxy, raw = self.domain_with_faults(
                Path(directory) / "commit-after.sqlite3"
            )
            try:
                proxy.commit_failure = "after"
                with self.assertRaises(OperationUncertain):
                    domain.set_minimum_balance("plus", 456)
                self.assertEqual(
                    456,
                    raw.execute(
                        "SELECT minimum_balance_minor FROM card_pools "
                        "WHERE pool_name = 'plus'"
                    ).fetchone()[0],
                )
                with self.assertRaises(OperationUncertain):
                    domain.assert_usable()
                with self.assertRaises(OperationUncertain):
                    _ = domain.connection
            finally:
                domain.close()

    def test_rollback_failure_poison_domain_as_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            domain, proxy, _raw = self.domain_with_faults(
                Path(directory) / "rollback-failure.sqlite3"
            )
            try:
                proxy.commit_failure = "before"
                proxy.rollback_failure = True
                with self.assertRaises(OperationUncertain):
                    domain.set_minimum_balance("plus", 789)
                with self.assertRaises(OperationUncertain):
                    domain.list_pools()
            finally:
                domain.close()


class MinimalCardPoolBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = MutableClock()
        self.domain = MinimalCardPool.open(now=self.clock)

    def tearDown(self) -> None:
        self.domain.close()

    def register_eligible(self, card_id: str, **kwargs: object) -> None:
        values: dict[str, object] = {
            "pool_name": "plus",
            "balance_minor": 500,
        }
        values.update(kwargs)
        self.domain.register_card(card_id, **values)

    def test_eligibility_uses_floor_limits_occupancy_and_usd(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.domain.register_card("card_public", balance_minor=1000)
        self.register_eligible("card_eligible", balance_minor=100)
        self.domain.register_card("card_unknown", pool_name="plus", balance_minor=None)
        self.domain.register_card("card_low", pool_name="plus", balance_minor=99)
        self.domain.register_card(
            "card_disabled", pool_name="plus", balance_minor=100, enabled=False
        )
        self.domain.register_card(
            "card_occupied", pool_name="plus", balance_minor=100, occupied=True
        )
        self.domain.register_card(
            "card_use-limit", pool_name="plus", balance_minor=100, use_limit=0
        )
        self.domain.register_card(
            "card_failure-limit",
            pool_name="plus",
            balance_minor=100,
            failure_limit=0,
        )
        self.assertEqual(
            ["card_eligible"],
            [card.card_id for card in self.domain.list_eligible_cards("plus")],
        )
        self.assertEqual(0, self.domain.eligible_count("public"))

    def test_obtain_is_order_idempotent_and_excludes_occupied_card(self) -> None:
        self.register_eligible("card_one")
        first = self.domain.obtain_card("order_001", "plus")
        self.assertIsNotNone(first)
        replay = self.domain.obtain_card("order_001", "plus")
        self.assertEqual(first, replay)
        self.assertIsNone(self.domain.obtain_card("order_002", "plus"))
        assert first is not None
        self.assertEqual("plus", first.category)
        card = self.domain.get_card(first.card_id)
        self.assertTrue(card.occupied)
        self.assertEqual("order_001", card.processing_order_ref)
        self.assertEqual(first.card_lock_ref, card.card_lock_ref)

    def test_selection_order_is_preserved(self) -> None:
        self.register_eligible(
            "card_more-success", success_count=1, total_use_count=1
        )
        self.register_eligible("card_lower-balance", balance_minor=400)
        self.register_eligible("card_higher-balance", balance_minor=800)
        lock = self.domain.obtain_card("order_sort", "plus")
        assert lock is not None
        self.assertEqual("card_higher-balance", lock.card_id)

    def test_order_candidates_use_saved_balance_without_twenty_second_cutoff(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.register_eligible("card_saved", balance_minor=500)
        self.clock.value += timedelta(hours=1)

        stale = self.domain.list_eligible_cards("plus")
        self.assertEqual(["card_saved"], [card.card_id for card in stale])
        self.assertFalse(stale[0].balance_fresh)
        self.assertEqual(
            ("card_saved",),
            self.domain.order_candidate_card_ids("order_saved", "plus"),
        )
        lock = self.domain.claim_candidate(
            "order_saved", "plus", "card_saved"
        )
        self.assertIsNotNone(lock)

    def test_order_candidate_floor_is_rechecked_when_exact_card_is_claimed(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.register_eligible("card_floor", balance_minor=500)
        self.assertEqual(
            ("card_floor",),
            self.domain.order_candidate_card_ids("order_floor", "plus"),
        )

        self.domain.set_minimum_balance("plus", 600)
        self.assertIsNone(
            self.domain.claim_candidate(
                "order_floor", "plus", "card_floor"
            )
        )
        self.assertFalse(self.domain.get_card("card_floor").occupied)

    def test_exact_candidate_claim_rechecks_pool_and_competition(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.register_eligible("card_exact", balance_minor=500)
        self.assertEqual(
            ("card_exact",),
            self.domain.order_candidate_card_ids("order_exact", "plus"),
        )

        winner = self.domain.claim_candidate(
            "order_winner", "plus", "card_exact"
        )
        self.assertIsNotNone(winner)
        self.assertIsNone(
            self.domain.claim_candidate(
                "order_exact", "plus", "card_exact"
            )
        )
        assert winner is not None
        self.assertEqual(
            winner,
            self.domain.claim_candidate(
                "order_winner", "plus", "card_exact", winner.card_lock_ref
            ),
        )

    def test_success_and_card_failure_count_and_release(self) -> None:
        self.register_eligible("card_counted")
        success_lock = self.domain.obtain_card("order_success", "plus")
        assert success_lock is not None
        success = self.domain.record_outcome(
            "order_success", success_lock.card_lock_ref, "success"
        )
        self.assertTrue(success.counted)
        self.assertEqual("success", success.outcome)
        after_success = self.domain.get_card("card_counted")
        self.assertEqual((1, 0, 1, False), (
            after_success.success_count,
            after_success.failure_count,
            after_success.total_use_count,
            after_success.occupied,
        ))

        # A released card remains unavailable until its post-order balance
        # refresh succeeds; stale pre-order balance must never select it.
        self.assertFalse(after_success.balance_fresh)
        self.assertIsNone(
            self.domain.obtain_card("order_before-refresh", "plus")
        )
        self.domain.apply_yika_balance(
            "card_counted",
            balance_minor=500,
            available_balance_minor=500,
            frozen_balance_minor=0,
            currency="USD",
            ledger_updated_at=self.clock(),
            yika_status="ACTIVE",
        )

        failure_lock = self.domain.obtain_card("order_card-failure", "plus")
        assert failure_lock is not None
        self.domain.record_outcome(
            "order_card-failure", failure_lock.card_lock_ref, "card_failure"
        )
        after_failure = self.domain.get_card("card_counted")
        self.assertEqual((1, 1, 2, False), (
            after_failure.success_count,
            after_failure.failure_count,
            after_failure.total_use_count,
            after_failure.occupied,
        ))
        self.assertFalse(after_failure.balance_fresh)

    def test_outcome_replay_is_idempotent_and_mismatch_fails_closed(self) -> None:
        self.register_eligible("card_idempotent")
        lock = self.domain.obtain_card("order_retry", "plus")
        assert lock is not None
        first = self.domain.record_outcome(
            "order_retry", lock.card_lock_ref, "success"
        )
        second = self.domain.record_outcome(
            "order_retry", lock.card_lock_ref, "success"
        )
        self.assertEqual(first, second)
        self.assertEqual(lock, self.domain.obtain_card("order_retry", "plus"))
        self.assertEqual(1, self.domain.get_card("card_idempotent").total_use_count)
        with self.assertRaises(ConflictError):
            self.domain.record_outcome(
                "order_retry", "lock_stale", "success"
            )
        with self.assertRaises(ConflictError):
            self.domain.record_outcome(
                "order_retry", lock.card_lock_ref, "card_failure"
            )
        with self.assertRaises(ConflictError):
            self.domain.record_outcome(
                "order_other", lock.card_lock_ref, "success"
            )
        self.assertEqual(1, self.domain.get_card("card_idempotent").total_use_count)

    def test_non_card_failures_release_immediately_without_count(self) -> None:
        for index, outcome in enumerate(UNCOUNTED_OUTCOMES):
            card_id = f"card_uncounted-{index}"
            order_ref = f"order_uncounted-{index}"
            self.register_eligible(card_id)
            lock = self.domain.obtain_card(order_ref, "plus")
            assert lock is not None
            first = self.domain.record_outcome(
                order_ref, lock.card_lock_ref, outcome
            )
            replay = self.domain.record_outcome(
                order_ref, lock.card_lock_ref, outcome
            )
            self.assertEqual(first, replay)
            selected_card_id = lock.card_id
            card = self.domain.get_card(selected_card_id)
            self.assertEqual((0, 0, 0, False), (
                card.success_count,
                card.failure_count,
                card.total_use_count,
                card.occupied,
            ))
            self.assertFalse(first.counted)
            self.assertEqual(outcome, card.result_outcome)

    def test_manual_stage_is_no_outcome_call_and_keeps_card_occupied(self) -> None:
        self.register_eligible("card_manual")
        lock = self.domain.obtain_card("order_manual", "plus")
        assert lock is not None
        card = self.domain.get_card(lock.card_id)
        self.assertEqual((True, 0, 0, 0), (
            card.occupied,
            card.success_count,
            card.failure_count,
            card.total_use_count,
        ))
        self.assertEqual("order_manual", card.processing_order_ref)

    def test_same_order_cross_category_and_stale_current_lock_fail_closed(self) -> None:
        self.register_eligible("card_category")
        lock = self.domain.obtain_card("order_category", "plus")
        assert lock is not None
        with self.assertRaises(ConflictError):
            self.domain.obtain_card("order_category", "pro_5x", lock.card_lock_ref)
        with self.assertRaises(ConflictError):
            self.domain.obtain_card("order_category", "plus", "lock_stale")
        with self.assertRaises(ConflictError):
            self.domain.obtain_card("order_missing", "plus", "lock_missing")

    def test_completed_replay_uses_original_category_after_card_moves(self) -> None:
        self.register_eligible("card_result-category")
        lock = self.domain.obtain_card("order_result-category", "plus")
        assert lock is not None
        self.domain.record_outcome(
            "order_result-category", lock.card_lock_ref, "success"
        )
        moved = self.domain.move_card(
            lock.card_id, "pro_5x", expected_pool="plus"
        )
        self.assertEqual("pro_5x", moved.pool_name)
        replay = self.domain.obtain_card(
            "order_result-category", "plus", lock.card_lock_ref
        )
        self.assertEqual(lock, replay)
        self.assertEqual("plus", replay.category)
        with self.assertRaises(ConflictError):
            self.domain.obtain_card(
                "order_result-category", "pro_5x", lock.card_lock_ref
            )
        with self.assertRaises(ConflictError):
            self.domain.obtain_card(
                "order_result-category", "plus", "lock_stale"
            )

    def test_limits_stop_selection_at_exact_threshold(self) -> None:
        self.register_eligible(
            "card_limited",
            success_count=1,
            failure_count=1,
            total_use_count=2,
            use_limit=3,
            failure_limit=3,
        )
        lock = self.domain.obtain_card("order_limit", "plus")
        assert lock is not None
        self.domain.record_outcome(
            "order_limit", lock.card_lock_ref, "card_failure"
        )
        reached = self.domain.get_card("card_limited")
        self.assertEqual((1, 2, 3), (
            reached.success_count,
            reached.failure_count,
            reached.total_use_count,
        ))
        self.assertFalse(reached.eligible)

    def test_move_requires_free_card_and_preserves_history(self) -> None:
        self.register_eligible(
            "card_movable",
            success_count=4,
            failure_count=2,
            total_use_count=6,
            use_limit=12,
            failure_limit=5,
        )
        lock = self.domain.obtain_card("order_move", "plus")
        assert lock is not None
        with self.assertRaises(ConflictError):
            self.domain.move_card("card_movable", "pro_5x", expected_pool="plus")
        self.domain.record_outcome("order_move", lock.card_lock_ref, "success")
        original = self.domain.get_card("card_movable")
        moved = self.domain.move_card(
            "card_movable", "pro_5x", expected_pool="plus"
        )
        self.assertEqual("pro_5x", moved.pool_name)
        for field in (
            "balance_minor", "currency", "success_count", "failure_count",
            "total_use_count", "use_limit", "failure_limit", "enabled",
            "created_at", "result_order_ref", "result_lock_ref",
            "result_pool_name", "result_outcome",
        ):
            self.assertEqual(getattr(original, field), getattr(moved, field))

    def test_batch_move_is_ordered_atomic_and_preserves_enabled(self) -> None:
        self.register_eligible("card_batch_b")
        self.register_eligible("card_batch_a")
        self.domain.set_enabled("card_batch_b", False)

        moved = self.domain.move_cards(
            ("card_batch_b", "card_batch_a"),
            "pro_5x",
            expected_pool="plus",
        )
        self.assertEqual(
            ["card_batch_b", "card_batch_a"],
            [card.card_id for card in moved],
        )
        self.assertEqual([False, True], [card.enabled for card in moved])

        lock = self.domain.obtain_card("order_batch", "pro_5x")
        assert lock is not None
        before = {
            card_id: self.domain.get_card(card_id).pool_name
            for card_id in ("card_batch_b", "card_batch_a")
        }
        with self.assertRaises(ConflictError):
            self.domain.move_cards(
                ("card_batch_b", "card_batch_a"),
                "pro_20x",
                expected_pool="pro_5x",
            )
        self.assertEqual(
            before,
            {
                card_id: self.domain.get_card(card_id).pool_name
                for card_id in ("card_batch_b", "card_batch_a")
            },
        )
        with self.assertRaises(ValidationError):
            self.domain.move_cards(
                ("card_batch_b", "card_batch_b"),
                "plus",
                expected_pool="pro_5x",
            )

    def test_validation_rejects_invalid_values_and_non_usd_updates(self) -> None:
        with self.assertRaises(ValidationError):
            self.domain.set_minimum_balance("public", 0)
        with self.assertRaises(ValidationError):
            self.domain.set_minimum_balance("plus", -1)
        with self.assertRaises(ValidationError):
            self.domain.register_card("bad id", balance_minor=0)
        with self.assertRaises(ValidationError):
            self.domain.register_card("card_eur", balance_minor=0, currency="EUR")
        self.register_eligible("card_usd")
        with self.assertRaises(ValidationError):
            self.domain.set_balance("card_usd", 10, currency="EUR")
        with self.assertRaises(ValidationError):
            self.domain.record_outcome("order", "lock", "failure")


class MinimalSensitiveIdentifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = MinimalCardPool.open(
            now=lambda: "2026-08-09T00:00:00Z"
        )

    def tearDown(self) -> None:
        self.domain.close()

    def test_sensitive_shapes_are_rejected_before_card_persistence(self) -> None:
        sensitive_values = (
            "4111111111111111",
            "4242-4242-4242-4242",
            "123",
            "1-2-3",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
            "session:secret",
            "sessionid:secret",
            "jsessionid:secret",
            "phpsessid:secret",
            "connect.sid:secret",
            "cookie:secret",
            "bearer:secret",
            "authorization:secret",
            "token:secret",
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
        )
        for value in sensitive_values:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    self.domain.register_card(value)
                with self.assertRaises(ValidationError):
                    self.domain.create_yika_operation(
                        "OPEN_CARD",
                        "yik_" + "9" * 48,
                        card_bin_code=value,
                    )
        self.assertEqual(
            0,
            self.domain.connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0],
        )
        self.assertEqual(
            0,
            self.domain.connection.execute(
                "SELECT COUNT(*) FROM yika_card_operations"
            ).fetchone()[0],
        )

    def test_provider_numeric_card_id_requires_sync_and_unknown_disables(self) -> None:
        provider_card_id = "4111" + "1" * 12
        with self.assertRaises(ValidationError):
            self.domain.register_card(provider_card_id)

        synced = self.domain.sync_yika_card(
            provider_card_id, yika_status="ACTIVE", currency="USD"
        )
        self.assertEqual(provider_card_id, synced.card_id)
        self.assertFalse(synced.enabled)
        self.domain.set_enabled(provider_card_id, True)
        unavailable = self.domain.sync_yika_card(
            provider_card_id, yika_status="UNKNOWN", currency="USD"
        )
        self.assertEqual("UNKNOWN", unavailable.yika_status)
        self.assertFalse(unavailable.enabled)

    def test_sensitive_references_are_rejected_before_domain_writes(self) -> None:
        self.domain.register_card(
            "card_safe", pool_name="plus", balance_minor=500
        )
        for value in (
            "4111111111111111",
            "123",
            "session:secret",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
            *REQUIRED_SENSITIVE_SHAPES,
        ):
            with self.subTest(field="processing_order_ref", value=value):
                with self.assertRaises(ValidationError):
                    self.domain.obtain_card(value, "plus")
            with self.subTest(field="card_lock_ref", value=value):
                with self.assertRaises(ValidationError):
                    self.domain.obtain_card("order_safe", "plus", value)
        self.assertFalse(self.domain.get_card("card_safe").occupied)

        creation = self.domain.create_yika_operation(
            "FREEZE", "yik_" + "a" * 48, card_id="card_safe"
        )
        invalid_provider_pairs = (
            ("4111111111111111", "provider_request_safe"),
            ("provider_order_safe", "123"),
            ("session:secret", "provider_request_safe"),
            *(
                (value, "provider_request_safe")
                for value in REQUIRED_SENSITIVE_SHAPES
            ),
        )
        for provider_order_id, provider_request_id in invalid_provider_pairs:
            with self.subTest(
                provider_order_id=provider_order_id,
                provider_request_id=provider_request_id,
            ):
                with self.assertRaises(ValidationError):
                    self.domain.apply_yika_operation_result(
                        creation.operation.operation_id,
                        "PENDING",
                        provider_order_id=provider_order_id,
                        provider_request_id=provider_request_id,
                        accepted_at="2026-08-09T00:00:00Z",
                    )
        operation = self.domain.get_yika_operation(creation.operation.operation_id)
        self.assertEqual(("UNCERTAIN", None, None), (
            operation.status,
            operation.provider_order_id,
            operation.provider_request_id,
        ))
        with self.assertRaises(ValidationError):
            self.domain.get_yika_operation("123")

    def test_valid_existing_opaque_identifiers_remain_accepted(self) -> None:
        numeric = self.domain.register_card("832500000000001")
        named = self.domain.register_card(
            "card_failure-session", pool_name="plus", balance_minor=500
        )
        self.assertEqual("832500000000001", numeric.card_id)
        lock = self.domain.obtain_card("order_session-retry", "plus")
        self.assertEqual(named.card_id, lock.card_id)
        receipt = self.domain.record_outcome(
            "order_session-retry", lock.card_lock_ref, "success"
        )
        self.assertTrue(receipt.counted)

        creation = self.domain.create_yika_operation(
            "FREEZE", "yik_" + "b" * 48, card_id=numeric.card_id
        )
        operation = self.domain.apply_yika_operation_result(
            creation.operation.operation_id,
            "PENDING",
            provider_order_id="provider_order_001",
            provider_request_id="legacy_request_001",
            accepted_at="2026-08-09T00:00:00Z",
        )
        self.assertEqual(
            ("provider_order_001", "legacy_request_001"),
            (operation.provider_order_id, operation.provider_request_id),
        )

    def test_schema_open_rejects_sensitive_persisted_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            card_database = Path(directory) / "card-sensitive.sqlite3"
            with MinimalCardPool.open(card_database) as domain:
                domain.register_card("card_safe")
            connection = sqlite3.connect(card_database)
            for value in REQUIRED_SENSITIVE_SHAPES:
                with self.subTest(field="card_id", value=value):
                    connection.execute(
                        "UPDATE cards SET card_id = ?", (value,)
                    )
                    connection.commit()
                    with self.assertRaises(SchemaError):
                        MinimalCardPool.open(card_database)
                    connection.execute(
                        "UPDATE cards SET card_id = 'card_safe'"
                    )
                    connection.commit()
            connection.close()

            operation_database = Path(directory) / "operation-sensitive.sqlite3"
            with MinimalCardPool.open(operation_database) as domain:
                domain.register_card("card_safe")
                domain.create_yika_operation(
                    "FREEZE", "yik_" + "c" * 48, card_id="card_safe"
                )
            connection = sqlite3.connect(operation_database)
            connection.execute(
                "UPDATE yika_card_operations "
                "SET provider_order_id = 'session:secret'"
            )
            connection.commit()
            connection.close()
            with self.assertRaises(SchemaError):
                MinimalCardPool.open(operation_database)

            bin_database = Path(directory) / "bin-sensitive.sqlite3"
            with MinimalCardPool.open(bin_database) as domain:
                domain.create_yika_operation(
                    "OPEN_CARD",
                    "yik_" + "8" * 48,
                    card_bin_code="991004",
                )
            connection = sqlite3.connect(bin_database)
            for value in ("4111111111111111", *REQUIRED_SENSITIVE_SHAPES):
                with self.subTest(field="card_bin_code", value=value):
                    connection.execute(
                        "UPDATE yika_card_operations SET card_bin_code = ?",
                        (value,),
                    )
                    connection.commit()
                    with self.assertRaises(SchemaError):
                        MinimalCardPool.open(bin_database)
                    connection.execute(
                        "UPDATE yika_card_operations SET card_bin_code = '991004'"
                    )
                    connection.commit()
            connection.close()

    def test_post_open_tampering_cannot_return_identifier_records(self) -> None:
        with MinimalCardPool.open() as domain:
            domain.register_card("card_tampered")
            for value in REQUIRED_SENSITIVE_SHAPES:
                with self.subTest(dto="card", value=value):
                    domain.connection.execute(
                        "UPDATE cards SET card_id = ?", (value,)
                    )
                    with self.assertRaises(ValidationError):
                        domain.list_all_cards()
                    domain.connection.execute(
                        "UPDATE cards SET card_id = 'card_tampered'"
                    )

        with MinimalCardPool.open() as domain:
            domain.register_card(
                "card_claim", pool_name="plus", balance_minor=500
            )
            lock = domain.obtain_card("order_claim", "plus")
            domain.connection.execute(
                "UPDATE cards SET card_lock_ref = '4242424242424242' "
                "WHERE card_id = ?",
                (lock.card_id,),
            )
            with self.assertRaises(ValidationError):
                domain.obtain_card("order_claim", "plus")

        with MinimalCardPool.open() as domain:
            domain.register_card("card_operation")
            creation = domain.create_yika_operation(
                "FREEZE", "yik_" + "d" * 48, card_id="card_operation"
            )
            for value in REQUIRED_SENSITIVE_SHAPES:
                with self.subTest(dto="provider_request_id", value=value):
                    domain.connection.execute(
                        "UPDATE yika_card_operations "
                        "SET provider_request_id = ? WHERE operation_id = ?",
                        (value, creation.operation.operation_id),
                    )
                    with self.assertRaises(ValidationError):
                        domain.list_yika_operations()
                    domain.connection.execute(
                        "UPDATE yika_card_operations "
                        "SET provider_request_id = NULL WHERE operation_id = ?",
                        (creation.operation.operation_id,),
                    )

        with MinimalCardPool.open() as domain:
            creation = domain.create_yika_operation(
                "OPEN_CARD",
                "yik_" + "7" * 48,
                card_bin_code="991004",
            )
            for value in REQUIRED_SENSITIVE_SHAPES:
                with self.subTest(dto="card_bin_code", value=value):
                    domain.connection.execute(
                        "UPDATE yika_card_operations "
                        "SET card_bin_code = ? WHERE operation_id = ?",
                        (value, creation.operation.operation_id),
                    )
                    with self.assertRaises(ValidationError):
                        domain.list_yika_operations()
                    domain.connection.execute(
                        "UPDATE yika_card_operations "
                        "SET card_bin_code = '991004' WHERE operation_id = ?",
                        (creation.operation.operation_id,),
                    )

    def test_identifier_bearing_domain_repr_is_redacted(self) -> None:
        card = self.domain.register_card(
            "card_repr_secret", pool_name="plus", balance_minor=500
        )
        lock = self.domain.obtain_card("order_repr_secret", "plus")
        receipt = self.domain.record_outcome(
            "order_repr_secret", lock.card_lock_ref, "success"
        )
        creation = self.domain.create_yika_operation(
            "FREEZE", "yik_" + "e" * 48, card_id=card.card_id
        )
        checks = (
            (card.card_id, card),
            (lock.card_lock_ref, lock),
            (receipt.card_id, receipt),
            (creation.operation.operation_id, creation.operation),
            (creation.operation.idempotency_key, creation),
        )
        for value, record in checks:
            with self.subTest(record=type(record).__name__):
                self.assertNotIn(value, repr(record))


class MinimalCardPoolConcurrencyTests(unittest.TestCase):
    def _run_workers(self, count: int, worker) -> list[BaseException]:
        barrier = threading.Barrier(count)
        errors: list[BaseException] = []

        def guarded() -> None:
            try:
                barrier.wait()
                worker()
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=guarded) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return errors

    def test_concurrent_same_order_claim_returns_one_identical_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "same-order.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card("card_shared", pool_name="plus", balance_minor=500)
            results = []

            def claim() -> None:
                with MinimalCardPool.open(database) as domain:
                    results.append(domain.obtain_card("order_shared", "plus"))

            self.assertEqual([], self._run_workers(6, claim))
            self.assertEqual(6, len(results))
            self.assertIsNotNone(results[0])
            self.assertTrue(all(result == results[0] for result in results))

    def test_same_order_candidate_snapshot_cannot_miss_a_concurrent_claim(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "same-order-snapshot.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card("card_shared", pool_name="plus", balance_minor=500)

            first_read = threading.Event()
            claimant_done = threading.Event()
            results: list[CardLock | None] = []
            errors: list[BaseException] = []

            def first() -> None:
                try:
                    with MinimalCardPool.open(database) as domain:
                        paused = False

                        def trace(statement: str) -> None:
                            nonlocal paused
                            if (
                                not paused
                                and "FROM cards WHERE processing_order_ref" in statement
                            ):
                                paused = True
                                first_read.set()
                                claimant_done.wait(0.25)

                        domain.connection.set_trace_callback(trace)
                        results.append(domain.obtain_card("order_shared", "plus"))
                except BaseException as exc:
                    errors.append(exc)

            def second() -> None:
                try:
                    if not first_read.wait(1.0):
                        raise AssertionError("first candidate read was not observed")
                    with MinimalCardPool.open(database) as domain:
                        results.append(domain.obtain_card("order_shared", "plus"))
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    claimant_done.set()

            threads = [threading.Thread(target=first), threading.Thread(target=second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2.0)
                self.assertFalse(thread.is_alive())

            self.assertEqual([], errors)
            self.assertEqual(2, len(results))
            self.assertIsNotNone(results[0])
            self.assertTrue(all(result == results[0] for result in results))

    def test_concurrent_different_orders_have_one_winner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "different-orders.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card("card_shared", pool_name="plus", balance_minor=500)
            results = []
            order_counter = iter(range(6))
            counter_lock = threading.Lock()

            def claim() -> None:
                with counter_lock:
                    number = next(order_counter)
                with MinimalCardPool.open(database) as domain:
                    results.append(domain.obtain_card(f"order_{number}", "plus"))

            self.assertEqual([], self._run_workers(6, claim))
            self.assertEqual(1, len([result for result in results if result is not None]))

    def test_concurrent_duplicate_outcome_counts_once_without_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "outcome.sqlite3"
            with MinimalCardPool.open(database) as creator:
                creator.register_card("card_result", pool_name="plus", balance_minor=500)
                lock = creator.obtain_card("order_result", "plus")
                assert lock is not None
            receipts = []

            def finish() -> None:
                with MinimalCardPool.open(database) as domain:
                    receipts.append(
                        domain.record_outcome(
                            "order_result", lock.card_lock_ref, "success"
                        )
                    )

            self.assertEqual([], self._run_workers(6, finish))
            self.assertEqual(6, len(receipts))
            self.assertTrue(all(receipt == receipts[0] for receipt in receipts))
            with MinimalCardPool.open(database) as check:
                card = check.get_card("card_result")
                self.assertEqual((1, 0, 1, False), (
                    card.success_count,
                    card.failure_count,
                    card.total_use_count,
                    card.occupied,
                ))


if __name__ == "__main__":
    unittest.main()
