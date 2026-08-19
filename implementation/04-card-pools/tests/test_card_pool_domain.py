from __future__ import annotations

import inspect
import queue
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from card_pool_domain import (
    DECISION_WAITING_RESOURCE,
    ERROR_REQUEST_RETIRED,
    REASON_MANUAL_REQUEUE,
    CardPoolDomain,
    CardPoolError,
    ConflictError,
    DisabledNotificationAdapter,
    InvalidTransitionError,
    MockNotificationAdapter,
    NoEligibleCardError,
    OrderResourceAdapter,
    ResourceRequest,
    ValidationError,
)


TEST_DIRECTORY = Path(__file__).resolve().parent


class TickingClock:
    def __init__(self) -> None:
        self.tick = 0

    def __call__(self) -> datetime:
        self.tick += 1
        return datetime(2026, 8, 8, tzinfo=timezone.utc) + timedelta(
            microseconds=self.tick
        )


class FaultInjectingConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.inner = connection
        self.begin_then_raise_once = False
        self.fail_commit_once = False
        self.commit_then_raise_once = False
        self.fail_rollback_once = False
        self.leave_transaction_on_rollback_once = False

    @property
    def in_transaction(self) -> bool:
        return self.inner.in_transaction

    @property
    def isolation_level(self):
        return self.inner.isolation_level

    @isolation_level.setter
    def isolation_level(self, value) -> None:
        self.inner.isolation_level = value

    @property
    def row_factory(self):
        return self.inner.row_factory

    @row_factory.setter
    def row_factory(self, value) -> None:
        self.inner.row_factory = value

    def execute(self, sql: str, *args, **kwargs):
        statement = sql.strip().upper()
        if statement == "BEGIN IMMEDIATE" and self.begin_then_raise_once:
            self.begin_then_raise_once = False
            self.inner.execute(sql, *args, **kwargs)
            raise sqlite3.OperationalError("synthetic begin failure")
        if statement == "COMMIT" and self.fail_commit_once:
            self.fail_commit_once = False
            raise sqlite3.OperationalError("synthetic commit failure")
        if statement == "COMMIT" and self.commit_then_raise_once:
            self.commit_then_raise_once = False
            self.inner.execute(sql, *args, **kwargs)
            raise sqlite3.OperationalError("synthetic uncertain commit outcome")
        if statement == "ROLLBACK" and self.fail_rollback_once:
            self.fail_rollback_once = False
            raise sqlite3.OperationalError("synthetic rollback failure")
        if statement == "ROLLBACK" and self.leave_transaction_on_rollback_once:
            self.leave_transaction_on_rollback_once = False
            return self.inner.execute("SELECT 1")
        return self.inner.execute(sql, *args, **kwargs)

    def close(self) -> None:
        self.inner.close()


class CardPoolDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = CardPoolDomain.open(":memory:", clock=TickingClock())

    def tearDown(self) -> None:
        self.domain.close()

    def register(
        self,
        resource_ref: str,
        *,
        pool_name: str = "plus",
        balance_status: str = "ok",
        balance_minor: int | None = 100,
        max_success: int = 10,
        failure_limit: int = 10,
    ):
        return self.domain.register_card(
            resource_ref,
            pool_name=pool_name,
            balance_status=balance_status,
            balance_minor=balance_minor,
            max_success=max_success,
            failure_limit=failure_limit,
            actor="synthetic-test",
            reason="synthetic fixture",
        )

    def reserve(self, suffix: str, *, category: str = "plus"):
        return self.domain.reserve(
            processing_order_ref=f"processing-{suffix}",
            category=category,
            dispatch_seq=int(suffix) if suffix.isdigit() else 1,
            request_id=f"request-{suffix}",
        )

    def test_migration_is_repeatable_and_public_has_no_balance_floor(self) -> None:
        self.domain.apply_migrations()
        rows = self.domain.connection.execute(
            "SELECT pool_name, minimum_balance_minor FROM card_pools ORDER BY pool_name"
        ).fetchall()
        self.assertEqual(
            {row["pool_name"] for row in rows},
            {"public", "plus", "pro_5x", "pro_20x"},
        )
        public = next(row for row in rows if row["pool_name"] == "public")
        self.assertIsNone(public["minimum_balance_minor"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.domain.connection.execute(
                "UPDATE card_pools SET minimum_balance_minor = 0 WHERE pool_name = 'public'"
            )
        with self.assertRaises(ValidationError):
            self.domain.get_minimum_balance("public")

    def test_v1_forward_migration_backfills_usage_and_binding_states(self) -> None:
        migrations = CardPoolDomain._discover_migrations()
        version, _path, sql_v1, checksum = migrations[0]
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "v1-forward.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(sql_v1)
            connection.execute(
                """
                CREATE TABLE schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    checksum TEXT
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                (version, "2026-08-08T00:00:00Z", checksum),
            )
            cursor = connection.execute(
                """
                INSERT INTO cards (
                    resource_ref, pool_name, balance_minor, balance_status,
                    balance_checked_at, success_count, failure_count,
                    max_success, failure_limit, limit_paused,
                    created_at, updated_at
                ) VALUES (
                    'legacy-resource', 'plus', 100, 'ok',
                    '2026-08-08T00:00:00Z', 2, 1, 5, 5, 0,
                    '2026-08-08T00:00:00Z', '2026-08-08T00:00:00Z'
                )
                """
            )
            card_id = int(cursor.lastrowid)
            reservation = connection.execute(
                """
                INSERT INTO reservations (
                    request_id, processing_order_ref, category, dispatch_seq,
                    card_id, status, reserved_at, pending_result_at,
                    released_at, completed_at
                ) VALUES (
                    'legacy-reserved-request', 'legacy-reserved-order',
                    'plus', 7, ?, 'completed',
                    '2026-08-08T00:00:00Z', '2026-08-08T00:00:01Z',
                    '2026-08-08T00:00:02Z', '2026-08-08T00:00:02Z'
                )
                """,
                (card_id,),
            )
            reservation_id = int(reservation.lastrowid)
            connection.execute(
                """
                INSERT INTO reservation_results (
                    reservation_id, outcome, success_count_after,
                    failure_count_after, limit_paused_after, recorded_at
                ) VALUES (?, 'failure', 2, 1, 0, '2026-08-08T00:00:02Z')
                """,
                (reservation_id,),
            )
            connection.execute(
                """
                INSERT INTO resource_request_bindings VALUES (
                    'legacy-reserved-request', 'legacy-reserved-order',
                    'plus', 7, '2026-08-08T00:00:00Z'
                )
                """
            )
            connection.execute(
                """
                INSERT INTO resource_request_bindings VALUES (
                    'legacy-waiting-request', 'legacy-waiting-order',
                    'plus', 8, '2026-08-08T00:00:00Z'
                )
                """
            )
            connection.commit()

            domain = CardPoolDomain(connection)
            try:
                domain.apply_migrations()
                migrated = domain.get_card(card_id)
                self.assertEqual((migrated.use_count, migrated.max_use), (2, 5))
                result = domain.connection.execute(
                    "SELECT use_count_after FROM reservation_results"
                ).fetchone()
                self.assertEqual(result[0], 2)
                states = {
                    row["request_id"]: row["state"]
                    for row in domain.connection.execute(
                        "SELECT request_id, state FROM resource_request_bindings"
                    )
                }
                self.assertEqual(states["legacy-reserved-request"], "reserved")
                self.assertEqual(
                    states["legacy-waiting-request"], "active_waiting"
                )

                adapter = OrderResourceAdapter(domain)
                retired = adapter.retire(
                    ResourceRequest(
                        processing_order_ref="legacy-waiting-order",
                        category="plus",
                        dispatch_seq=8,
                        request_id="legacy-waiting-request",
                    ),
                    REASON_MANUAL_REQUEUE,
                )
                self.assertEqual(retired.status, DECISION_WAITING_RESOURCE)
                self.assertEqual(retired.reason_code, ERROR_REQUEST_RETIRED)
                replacement = adapter.reserve(
                    ResourceRequest(
                        processing_order_ref="legacy-waiting-order",
                        category="plus",
                        dispatch_seq=9,
                        request_id="legacy-requeue-request",
                    )
                )
                self.assertIsNotNone(replacement.status)
                self.assertEqual(
                    domain.connection.execute(
                        """
                        SELECT COUNT(*) FROM resource_request_bindings
                        WHERE processing_order_ref = 'legacy-waiting-order'
                        """
                    ).fetchone()[0],
                    2,
                )
                lifecycle = {
                    row["request_id"]: row["state"]
                    for row in domain.connection.execute(
                        """
                        SELECT request_id, state FROM resource_request_bindings
                        WHERE processing_order_ref = 'legacy-waiting-order'
                        """
                    )
                }
                self.assertEqual(lifecycle["legacy-waiting-request"], "retired")
                self.assertEqual(lifecycle["legacy-requeue-request"], "reserved")
                domain.apply_migrations()
            finally:
                connection.close()

    def test_migration_rejects_checksum_mismatch_and_unknown_version(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            checksum_db = Path(directory) / "checksum.sqlite3"
            with CardPoolDomain.open(checksum_db) as domain:
                domain.connection.execute(
                    """
                    UPDATE schema_migrations SET checksum = 'tampered'
                    WHERE version = '001_card_pool_domain'
                    """
                )
                with self.assertRaises(CardPoolError):
                    domain.apply_migrations()

            unknown_db = Path(directory) / "unknown.sqlite3"
            with CardPoolDomain.open(unknown_db) as domain:
                domain.connection.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at, checksum)
                    VALUES ('999_unknown', '2026-08-08T00:00:00Z', 'unknown')
                    """
                )
                with self.assertRaises(CardPoolError):
                    domain.apply_migrations()

    def test_commit_failure_rolls_back_and_domain_remains_usable(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = FaultInjectingConnection(raw)
        domain = CardPoolDomain(connection, clock=TickingClock())
        try:
            domain.apply_migrations()
            connection.fail_commit_once = True
            with self.assertRaises(sqlite3.OperationalError):
                domain.register_card(
                    "rolled-back-resource",
                    max_use=5,
                    failure_limit=5,
                    actor="synthetic-test",
                    reason="commit failure",
                )
            self.assertEqual(
                domain.connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0],
                0,
            )
            created = domain.register_card(
                "usable-after-rollback",
                max_use=5,
                failure_limit=5,
                actor="synthetic-test",
                reason="rollback succeeded",
            )
            self.assertEqual(created.resource_ref, "usable-after-rollback")
        finally:
            raw.close()

    def test_begin_failure_rolls_back_and_domain_remains_usable(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = FaultInjectingConnection(raw)
        domain = CardPoolDomain(connection, clock=TickingClock())
        try:
            domain.apply_migrations()
            connection.begin_then_raise_once = True
            with self.assertRaises(sqlite3.OperationalError):
                domain.register_card(
                    "begin-failed-resource",
                    max_use=5,
                    failure_limit=5,
                    actor="synthetic-test",
                    reason="begin failure",
                )
            self.assertFalse(raw.in_transaction)
            created = domain.register_card(
                "usable-after-begin-failure",
                max_use=5,
                failure_limit=5,
                actor="synthetic-test",
                reason="begin rollback succeeded",
            )
            self.assertEqual(created.resource_ref, "usable-after-begin-failure")
        finally:
            raw.close()

    def test_commit_and_rollback_failure_permanently_poison_domain(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = FaultInjectingConnection(raw)
        domain = CardPoolDomain(connection, clock=TickingClock())
        try:
            domain.apply_migrations()
            connection.fail_commit_once = True
            connection.fail_rollback_once = True
            with self.assertRaises(CardPoolError):
                domain.register_card(
                    "poisoned-resource",
                    max_use=5,
                    failure_limit=5,
                    actor="synthetic-test",
                    reason="commit and rollback failure",
                )
            with self.assertRaises(CardPoolError):
                _ = domain.connection
            with self.assertRaises(CardPoolError):
                domain.get_minimum_balance("plus")
        finally:
            raw.close()

    def test_uncertain_commit_outcome_permanently_blocks_connection_reuse(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = FaultInjectingConnection(raw)
        domain = CardPoolDomain(connection, clock=TickingClock())
        try:
            domain.apply_migrations()
            connection.commit_then_raise_once = True
            with self.assertRaises(CardPoolError):
                domain.register_card(
                    "uncertain-commit-resource",
                    max_use=5,
                    failure_limit=5,
                    actor="synthetic-test",
                    reason="uncertain commit outcome",
                )
            self.assertFalse(raw.in_transaction)
            with self.assertRaises(CardPoolError):
                _ = domain.connection
        finally:
            raw.close()

    def test_rollback_must_end_transaction_or_domain_is_blocked(self) -> None:
        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = FaultInjectingConnection(raw)
        domain = CardPoolDomain(connection, clock=TickingClock())
        try:
            domain.apply_migrations()
            connection.fail_commit_once = True
            connection.leave_transaction_on_rollback_once = True
            with self.assertRaises(CardPoolError):
                domain.register_card(
                    "incomplete-rollback-resource",
                    max_use=5,
                    failure_limit=5,
                    actor="synthetic-test",
                    reason="rollback left transaction active",
                )
            self.assertTrue(raw.in_transaction)
            with self.assertRaises(CardPoolError):
                _ = domain.connection
            raw.execute("ROLLBACK")
        finally:
            raw.close()

    def test_concurrent_initializers_apply_each_migration_once(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "concurrent-migrations.sqlite3"
            barrier = threading.Barrier(4)
            outcomes: queue.Queue[tuple[str, object]] = queue.Queue()

            def initialize() -> None:
                try:
                    barrier.wait(timeout=5)
                    with CardPoolDomain.open(database) as domain:
                        versions = domain.connection.execute(
                            "SELECT version FROM schema_migrations ORDER BY rowid"
                        ).fetchall()
                        outcomes.put(("ok", tuple(row[0] for row in versions)))
                except Exception as exc:  # pragma: no cover - assertion reports it
                    outcomes.put(("error", repr(exc)))

            threads = [threading.Thread(target=initialize) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            observed = [outcomes.get_nowait() for _ in threads]
            self.assertEqual([kind for kind, _ in observed], ["ok"] * 4, observed)
            expected = tuple(
                version for version, _path, _sql, _checksum
                in CardPoolDomain._discover_migrations()
            )
            self.assertTrue(all(value == expected for _, value in observed))
            with CardPoolDomain.open(database, initialize=False) as verifier:
                self.assertEqual(
                    verifier.connection.execute(
                        "SELECT COUNT(*) FROM schema_migrations"
                    ).fetchone()[0],
                    len(expected),
                )
                self.assertEqual(
                    verifier.connection.execute("PRAGMA integrity_check").fetchone()[0],
                    "ok",
                )

    def test_reserve_contract_has_only_the_four_frozen_inputs(self) -> None:
        parameters = inspect.signature(CardPoolDomain.reserve).parameters
        self.assertEqual(
            list(parameters),
            [
                "self",
                "processing_order_ref",
                "category",
                "dispatch_seq",
                "request_id",
            ],
        )
        self.assertNotIn("order_source", parameters)

    def test_balance_floor_is_inclusive_and_bad_balance_is_ineligible(self) -> None:
        self.domain.set_minimum_balance(
            "plus", 100, actor="synthetic-test", reason="boundary fixture"
        )
        self.domain.set_minimum_balance(
            "pro_5x", 500, actor="synthetic-test", reason="independent floor"
        )
        exact = self.register("resource-exact", balance_minor=100)
        self.register("resource-low", balance_minor=99)
        self.register(
            "resource-missing", balance_status="missing", balance_minor=None
        )
        self.register("resource-error", balance_status="error", balance_minor=None)
        pro_below = self.register(
            "resource-pro-below", pool_name="pro_5x", balance_minor=499
        )
        pro_exact = self.register(
            "resource-pro-exact", pool_name="pro_5x", balance_minor=500
        )

        eligible = self.domain.list_eligible_cards("plus")
        self.assertEqual([card.id for card in eligible], [exact.id])
        self.assertEqual(
            [card.id for card in self.domain.list_eligible_cards("pro_5x")],
            [pro_exact.id],
        )
        self.assertNotIn(pro_below.id, [card.id for card in eligible])

    def test_public_is_never_selectable_and_categories_do_not_borrow(self) -> None:
        self.register("resource-public", pool_name="public")
        pro = self.register("resource-pro", pool_name="pro_5x")
        self.assertEqual(self.domain.list_eligible_cards("plus"), [])
        with self.assertRaises(ValidationError):
            self.domain.list_eligible_cards("public")
        with self.assertRaises(NoEligibleCardError):
            self.reserve("1", category="plus")

        reservation = self.reserve("2", category="pro_5x")
        self.assertEqual(reservation.card_id, pro.id)

    def test_selection_order_matches_verified_existing_order(self) -> None:
        cards = [
            self.register("resource-1", balance_minor=1000),
            self.register("resource-2", balance_minor=1000),
            self.register("resource-3", balance_minor=500),
            self.register("resource-4", balance_minor=900),
            self.register("resource-5", balance_minor=900),
        ]
        synthetic_counts = [(1, 0), (0, 2), (0, 1), (0, 1), (0, 1)]
        for card, (success_count, failure_count) in zip(cards, synthetic_counts):
            self.domain.connection.execute(
                """
                UPDATE cards
                SET use_count = ?, success_count = ?, failure_count = ?
                WHERE id = ?
                """,
                (success_count, success_count, failure_count, card.id),
            )

        eligible = self.domain.list_eligible_cards("plus")
        self.assertEqual(
            [card.id for card in eligible],
            [cards[3].id, cards[4].id, cards[2].id, cards[1].id, cards[0].id],
        )

    def test_move_is_atomic_audited_and_preserves_history(self) -> None:
        card = self.register("resource-move", pool_name="public")
        self.domain.connection.execute(
            """
            UPDATE cards
            SET use_count = 3, success_count = 3, failure_count = 2
            WHERE id = ?
            """,
            (card.id,),
        )
        move = self.domain.move_card(
            card.id,
            "pro_20x",
            actor="admin-opaque",
            reason="approved synthetic move",
        )
        moved = self.domain.get_card(card.id)
        self.assertEqual((move.from_pool, move.to_pool), ("public", "pro_20x"))
        self.assertEqual((moved.use_count, moved.success_count, moved.failure_count), (3, 3, 2))
        second = self.domain.move_card(
            card.id,
            "plus",
            actor="admin-opaque",
            reason="approved cross-category synthetic move",
        )
        self.assertEqual((second.from_pool, second.to_pool), ("pro_20x", "plus"))
        self.assertEqual(len(self.domain.list_pool_moves(card.id)), 2)
        final = self.domain.get_card(card.id)
        self.assertEqual((final.use_count, final.success_count, final.failure_count), (3, 3, 2))

    def test_move_rejects_lease_pending_occupancy_and_non_idle_state(self) -> None:
        leased = self.register("resource-leased")
        reservation = self.reserve("11")
        with self.assertRaises(InvalidTransitionError):
            self.domain.move_card(
                leased.id, "public", actor="admin", reason="must fail"
            )
        self.domain.mark_pending_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
        )
        with self.assertRaises(InvalidTransitionError):
            self.domain.move_card(
                leased.id, "public", actor="admin", reason="must fail"
            )
        self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="success",
        )
        self.domain.move_card(
            leased.id, "public", actor="admin", reason="completed result"
        )

        occupied = self.register("resource-occupied", pool_name="public")
        self.domain.set_occupied(
            occupied.id, True, actor="admin", reason="synthetic occupancy"
        )
        with self.assertRaises(InvalidTransitionError):
            self.domain.move_card(
                occupied.id, "plus", actor="admin", reason="must fail"
            )
        self.domain.set_occupied(
            occupied.id, False, actor="admin", reason="synthetic release"
        )
        self.domain.set_operational_state(
            occupied.id, "maintenance", actor="admin", reason="synthetic state"
        )
        with self.assertRaises(InvalidTransitionError):
            self.domain.move_card(
                occupied.id, "plus", actor="admin", reason="must fail"
            )
        self.assertEqual(self.domain.list_pool_moves(occupied.id), [])

    def test_request_and_order_reservation_idempotency(self) -> None:
        card = self.register("resource-idempotency")
        first = self.domain.reserve(
            processing_order_ref="processing-A",
            category="plus",
            dispatch_seq=7,
            request_id="request-A",
        )
        replay = self.domain.reserve(
            processing_order_ref="processing-A",
            category="plus",
            dispatch_seq=7,
            request_id="request-A",
        )
        self.assertEqual(first.card_id, card.id)
        self.assertEqual(replay.id, first.id)
        self.assertTrue(replay.idempotent_replay)

        with self.assertRaises(ConflictError):
            self.domain.reserve(
                processing_order_ref="processing-A",
                category="plus",
                dispatch_seq=8,
                request_id="request-A",
            )
        with self.assertRaises(ConflictError):
            self.domain.reserve(
                processing_order_ref="processing-A",
                category="plus",
                dispatch_seq=7,
                request_id="request-B",
            )
        count = self.domain.connection.execute(
            "SELECT COUNT(*) FROM reservations"
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_released_history_override_rejects_completed_history(self) -> None:
        self.register("resource-completed-history")
        reservation = self.domain.reserve(
            processing_order_ref="processing-completed-history",
            category="plus",
            dispatch_seq=17,
            request_id="request-completed-history",
        )
        self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="success",
        )

        with self.assertRaises(ConflictError):
            with self.domain._transaction():
                self.domain._reserve_in_transaction(
                    processing_order_ref=reservation.processing_order_ref,
                    category=reservation.category,
                    dispatch_seq=reservation.dispatch_seq,
                    request_id="request-after-completed-history",
                    now=self.domain._now(),
                    allow_released_order_history=True,
                )
        self.assertEqual(
            self.domain.connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE processing_order_ref = ?",
                (reservation.processing_order_ref,),
            ).fetchone()[0],
            1,
        )

    def test_release_requires_matching_pair_and_pending_result_fails_closed(self) -> None:
        self.register("resource-release")
        reservation = self.reserve("21")
        with self.assertRaises(ConflictError):
            self.domain.release(
                processing_order_ref="processing-wrong",
                request_id=reservation.request_id,
            )
        pending = self.domain.mark_pending_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
        )
        self.assertEqual(pending.status, "pending_result")
        with self.assertRaises(InvalidTransitionError):
            self.domain.release(
                processing_order_ref=reservation.processing_order_ref,
                request_id=reservation.request_id,
            )
        completed = self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="failure",
        )
        self.assertEqual(completed.failure_count, 1)
        with self.assertRaises(InvalidTransitionError):
            self.domain.release(
                processing_order_ref=reservation.processing_order_ref,
                request_id=reservation.request_id,
            )

    def test_success_and_failure_are_separate_and_result_is_idempotent(self) -> None:
        card = self.register("resource-counts", max_success=5, failure_limit=5)
        success_reservation = self.reserve("31")
        success = self.domain.record_result(
            processing_order_ref=success_reservation.processing_order_ref,
            request_id=success_reservation.request_id,
            outcome="success",
        )
        self.assertEqual((success.use_count, success.success_count, success.failure_count), (1, 1, 0))

        failure_reservation = self.reserve("32")
        failure = self.domain.record_result(
            processing_order_ref=failure_reservation.processing_order_ref,
            request_id=failure_reservation.request_id,
            outcome="failure",
        )
        self.assertEqual((failure.use_count, failure.success_count, failure.failure_count), (1, 1, 1))
        replay = self.domain.record_result(
            processing_order_ref=failure_reservation.processing_order_ref,
            request_id=failure_reservation.request_id,
            outcome="failure",
        )
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(
            (
                self.domain.get_card(card.id).use_count,
                self.domain.get_card(card.id).success_count,
                self.domain.get_card(card.id).failure_count,
            ),
            (1, 1, 1),
        )
        with self.assertRaises(ConflictError):
            self.domain.record_result(
                processing_order_ref=failure_reservation.processing_order_ref,
                request_id=failure_reservation.request_id,
                outcome="success",
            )

    def test_max_success_and_max_use_are_strict_success_limit_aliases(self) -> None:
        card = self.domain.register_card(
            "resource-max-use-alias",
            pool_name="plus",
            balance_status="ok",
            balance_minor=100,
            max_use=4,
            max_success=4,
            failure_limit=4,
            actor="synthetic-test",
            reason="alias fixture",
        )
        self.assertEqual((card.max_use, card.max_success), (4, 4))
        with self.assertRaises(ValidationError):
            self.domain.register_card(
                "resource-conflicting-alias",
                max_use=4,
                max_success=5,
                failure_limit=4,
                actor="synthetic-test",
                reason="must reject",
            )
        with self.assertRaises(ValidationError):
            self.domain.update_limits(
                card.id,
                max_use=6,
                max_success=7,
                actor="synthetic-test",
                reason="must reject",
            )

    def test_failure_does_not_consume_success_use_and_success_limit_pauses(self) -> None:
        card = self.register(
            "resource-total-use", max_success=1, failure_limit=10
        )
        reservation = self.reserve("total-use")
        first = self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="failure",
        )
        replay = self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="failure",
        )
        self.assertEqual(
            (first.use_count, first.success_count, first.failure_count),
            (0, 0, 1),
        )
        self.assertFalse(first.limit_paused)
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(replay.use_count, 0)
        self.assertEqual([item.id for item in self.domain.list_eligible_cards("plus")], [card.id])

        success_reservation = self.reserve("success-use-limit")
        success = self.domain.record_result(
            processing_order_ref=success_reservation.processing_order_ref,
            request_id=success_reservation.request_id,
            outcome="success",
        )
        self.assertEqual(
            (success.use_count, success.success_count, success.failure_count),
            (1, 1, 1),
        )
        self.assertTrue(success.limit_paused)
        event = next(
            event
            for event in self.domain.list_events()
            if event.event_type == "card_limit_reached"
        )
        self.assertEqual(event.payload["reached"], ["max_success"])

        raised = self.domain.update_limits(
            card.id,
            max_use=2,
            actor="synthetic-test",
            reason="raise successful-use allowance",
        )
        self.assertTrue(raised.limit_paused)
        recovered = self.domain.recover_from_limit(
            card.id,
            actor="synthetic-test",
            reason="explicit recovery",
        )
        self.assertEqual(
            (recovered.use_count, recovered.success_count, recovered.failure_count),
            (1, 1, 1),
        )
        self.assertFalse(recovered.limit_paused)

    def test_limit_pause_survives_limit_raise_until_explicit_recovery(self) -> None:
        card = self.register("resource-limit", max_success=1, failure_limit=5)
        reservation = self.reserve("41")
        result = self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="success",
        )
        self.assertTrue(result.limit_paused)
        self.assertEqual(self.domain.list_eligible_cards("plus"), [])
        with self.assertRaises(InvalidTransitionError):
            self.domain.recover_from_limit(
                card.id, actor="admin", reason="limit still reached"
            )

        raised = self.domain.update_limits(
            card.id,
            max_success=2,
            actor="admin",
            reason="approved synthetic increase",
        )
        self.assertTrue(raised.limit_paused)
        self.assertEqual(self.domain.list_eligible_cards("plus"), [])
        recovered = self.domain.recover_from_limit(
            card.id, actor="admin", reason="explicit synthetic recovery"
        )
        self.assertFalse(recovered.limit_paused)
        self.assertEqual((recovered.success_count, recovered.failure_count), (1, 0))
        self.assertEqual([item.id for item in self.domain.list_eligible_cards("plus")], [card.id])
        limit_events = [
            event
            for event in self.domain.list_events()
            if event.event_type == "card_limit_reached"
        ]
        self.assertEqual(len(limit_events), 1)

    def test_failure_limit_pause_preserves_failure_history(self) -> None:
        card = self.register("resource-failure-limit", max_success=5, failure_limit=1)
        reservation = self.reserve("51")
        result = self.domain.record_result(
            processing_order_ref=reservation.processing_order_ref,
            request_id=reservation.request_id,
            outcome="failure",
        )
        self.assertEqual((result.use_count, result.success_count, result.failure_count), (0, 0, 1))
        self.assertTrue(result.limit_paused)
        self.domain.update_limits(
            card.id,
            failure_limit=2,
            actor="admin",
            reason="approved synthetic increase",
        )
        self.assertTrue(self.domain.get_card(card.id).limit_paused)
        recovered = self.domain.recover_from_limit(
            card.id, actor="admin", reason="explicit synthetic recovery"
        )
        self.assertEqual((recovered.success_count, recovered.failure_count), (0, 1))

    def test_lowering_a_limit_persists_pause_and_emits_one_event(self) -> None:
        card = self.register("resource-lowered-limit", max_success=5, failure_limit=5)
        self.domain.connection.execute(
            "UPDATE cards SET use_count = 2, success_count = 2 WHERE id = ?",
            (card.id,),
        )
        lowered = self.domain.update_limits(
            card.id,
            max_success=2,
            actor="admin",
            reason="approved synthetic decrease",
        )
        self.assertTrue(lowered.limit_paused)
        self.assertEqual(self.domain.list_eligible_cards("plus"), [])
        self.domain.update_limits(
            card.id,
            max_success=2,
            actor="admin",
            reason="idempotent synthetic setting",
        )
        limit_events = [
            event
            for event in self.domain.list_events()
            if event.event_type == "card_limit_reached"
        ]
        self.assertEqual(len(limit_events), 1)
        self.assertEqual(limit_events[0].payload["merged_count"], 2)

    def test_historical_counters_cannot_decrease_even_via_raw_sql(self) -> None:
        card = self.register("resource-monotonic")
        self.domain.connection.execute(
            """
            UPDATE cards
            SET use_count = 2, success_count = 2, failure_count = 3
            WHERE id = ?
            """,
            (card.id,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.domain.connection.execute(
                """
                UPDATE cards
                SET use_count = 1, failure_count = 0
                WHERE id = ?
                """,
                (card.id,),
            )
        current = self.domain.get_card(card.id)
        self.assertEqual((current.use_count, current.success_count, current.failure_count), (2, 2, 3))

    def test_no_eligible_event_is_demand_driven_deduplicated_and_recovers_once(self) -> None:
        with self.assertRaises(NoEligibleCardError):
            self.reserve("61")
        with self.assertRaises(NoEligibleCardError):
            self.reserve("62")
        no_card_events = [
            event
            for event in self.domain.list_events()
            if event.event_type == "category_no_eligible_card"
        ]
        self.assertEqual(len(no_card_events), 1)
        self.assertEqual(no_card_events[0].payload["merged_count"], 2)
        incident = self.domain.connection.execute(
            """
            SELECT occurrence_count FROM event_incidents
            WHERE incident_type = 'category_no_eligible_card'
              AND category = 'plus' AND status = 'open'
            """
        ).fetchone()
        self.assertEqual(incident["occurrence_count"], 2)

        card = self.register("resource-recovery")
        events = self.domain.list_events()
        self.assertEqual(
            [event.event_type for event in events],
            ["category_no_eligible_card", "category_resource_recovered"],
        )
        self.domain.update_balance(card.id, status="ok", balance_minor=200)
        recovery_events = [
            event
            for event in self.domain.list_events()
            if event.event_type == "category_resource_recovered"
        ]
        self.assertEqual(len(recovery_events), 1)

        self.domain.set_occupied(
            card.id, True, actor="admin", reason="synthetic occupancy"
        )
        with self.assertRaises(NoEligibleCardError):
            self.reserve("63")
        self.domain.set_occupied(
            card.id, False, actor="admin", reason="synthetic release"
        )
        event_types = [event.event_type for event in self.domain.list_events()]
        self.assertEqual(event_types.count("category_no_eligible_card"), 2)
        self.assertEqual(event_types.count("category_resource_recovered"), 2)

    def test_balance_anomaly_dedup_survives_reopen(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "synthetic.sqlite3"
            with CardPoolDomain.open(database, clock=TickingClock()) as domain:
                card = domain.register_card(
                    "resource-balance-incident",
                    pool_name="public",
                    balance_status="missing",
                    balance_minor=None,
                    max_success=10,
                    failure_limit=10,
                    actor="synthetic-test",
                    reason="synthetic fixture",
                )
                domain.update_balance(card.id, status="error")
                anomaly_events = [
                    event
                    for event in domain.list_events()
                    if event.event_type == "card_balance_anomaly"
                ]
                self.assertEqual(len(anomaly_events), 1)

            with CardPoolDomain.open(database, clock=TickingClock()) as reopened:
                reopened.update_balance(card.id, status="error")
                self.assertEqual(
                    len(
                        [
                            event
                            for event in reopened.list_events()
                            if event.event_type == "card_balance_anomaly"
                        ]
                    ),
                    1,
                )
                reopened.update_balance(card.id, status="ok", balance_minor=100)
                reopened.update_balance(card.id, status="missing")
                self.assertEqual(
                    len(
                        [
                            event
                            for event in reopened.list_events()
                            if event.event_type == "card_balance_anomaly"
                        ]
                    ),
                    2,
                )

    def test_notification_adapters_are_disabled_or_mock_only(self) -> None:
        self.assertIsInstance(self.domain.notification_adapter, DisabledNotificationAdapter)
        self.register(
            "resource-disabled-notification",
            pool_name="public",
            balance_status="error",
            balance_minor=None,
        )
        self.assertEqual(self.domain.dispatch_notifications(), 1)
        self.assertEqual(self.domain.list_events()[0].notification_state, "disabled")

        mock = MockNotificationAdapter()
        self.domain.notification_adapter = mock
        card = self.domain.get_card(1)
        self.domain.update_balance(card.id, status="ok", balance_minor=100)
        self.domain.update_balance(card.id, status="missing")
        self.assertEqual(self.domain.dispatch_notifications(), 1)
        self.assertEqual(len(mock.events), 1)
        self.assertEqual(mock.events[0].event_type, "card_balance_anomaly")
        self.assertEqual(
            self.domain.list_events(notification_state="mocked")[0].id,
            mock.events[0].id,
        )

    def test_two_concurrent_orders_cannot_reserve_the_same_card(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "concurrent.sqlite3"
            with CardPoolDomain.open(database) as initializer:
                initializer.register_card(
                    "resource-concurrent",
                    pool_name="plus",
                    balance_status="ok",
                    balance_minor=100,
                    max_success=10,
                    failure_limit=10,
                    actor="synthetic-test",
                    reason="synthetic fixture",
                )

            barrier = threading.Barrier(2)
            outcomes: queue.Queue[tuple[str, object]] = queue.Queue()

            def worker(number: int) -> None:
                try:
                    with CardPoolDomain.open(database, initialize=False) as domain:
                        barrier.wait(timeout=5)
                        reservation = domain.reserve(
                            processing_order_ref=f"processing-concurrent-{number}",
                            category="plus",
                            dispatch_seq=number,
                            request_id=f"request-concurrent-{number}",
                        )
                        outcomes.put(("reserved", reservation.card_id))
                except NoEligibleCardError:
                    outcomes.put(("unavailable", number))
                except Exception as exc:  # pragma: no cover - reported by assertion
                    outcomes.put(("error", repr(exc)))

            threads = [threading.Thread(target=worker, args=(number,)) for number in (1, 2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            observed = [outcomes.get_nowait(), outcomes.get_nowait()]
            self.assertEqual([kind for kind, _ in observed].count("reserved"), 1)
            self.assertEqual([kind for kind, _ in observed].count("unavailable"), 1)
            self.assertNotIn("error", [kind for kind, _ in observed])
            with CardPoolDomain.open(database, initialize=False) as verifier:
                active = verifier.connection.execute(
                    "SELECT COUNT(*) FROM reservations WHERE status IN ('reserved', 'pending_result')"
                ).fetchone()[0]
                self.assertEqual(active, 1)

    def test_concurrent_failure_replay_does_not_increment_success_use(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "concurrent-result.sqlite3"
            with CardPoolDomain.open(database) as initializer:
                card = initializer.register_card(
                    "resource-concurrent-result",
                    pool_name="plus",
                    balance_status="ok",
                    balance_minor=100,
                    max_use=10,
                    failure_limit=10,
                    actor="synthetic-test",
                    reason="concurrent result fixture",
                )
                reservation = initializer.reserve(
                    processing_order_ref="processing-concurrent-result",
                    category="plus",
                    dispatch_seq=1,
                    request_id="request-concurrent-result",
                )

            barrier = threading.Barrier(2)
            outcomes: queue.Queue[tuple[str, object]] = queue.Queue()

            def worker() -> None:
                try:
                    with CardPoolDomain.open(database, initialize=False) as domain:
                        barrier.wait(timeout=5)
                        result = domain.record_result(
                            processing_order_ref=reservation.processing_order_ref,
                            request_id=reservation.request_id,
                            outcome="failure",
                        )
                        outcomes.put(
                            ("result", (result.use_count, result.idempotent_replay))
                        )
                except Exception as exc:  # pragma: no cover - assertion reports it
                    outcomes.put(("error", repr(exc)))

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            observed = [outcomes.get_nowait(), outcomes.get_nowait()]
            self.assertEqual([kind for kind, _ in observed], ["result", "result"])
            values = [value for _, value in observed]
            self.assertEqual([value[0] for value in values], [0, 0])
            self.assertEqual(sorted(value[1] for value in values), [False, True])
            with CardPoolDomain.open(database, initialize=False) as verifier:
                current = verifier.get_card(card.id)
                self.assertEqual(
                    (current.use_count, current.success_count, current.failure_count),
                    (0, 0, 1),
                )


if __name__ == "__main__":
    unittest.main()
