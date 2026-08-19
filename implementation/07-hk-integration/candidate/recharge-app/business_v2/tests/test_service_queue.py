from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Mapping
from typing import Any


RECHARGE_APP_ROOT = Path(__file__).resolve().parents[2]
if str(RECHARGE_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(RECHARGE_APP_ROOT))

from business_v2 import BusinessService, SagaIncomplete
from business_v2.cdk_domain import OutOfStock
from business_v2.order_queue import (
    InvalidTransition,
    MANUAL_REQUEUE_REASON,
    OrderQueue,
    OrderQueueError,
    REQUEST_BINDING_CURRENT,
    REQUEST_BINDING_RETIRED,
    REQUEST_BINDING_SUPERSEDED,
    REQUEST_SUPERSEDED_REASON,
)


FAKE_CODES = (
    "ssSERVICEQUEUEFAKE001",
    "ssSERVICEQUEUEFAKE002",
    "ssSERVICEQUEUEFAKE003",
    "ssSERVICEQUEUEFAKE004",
)


def _waiting_resource() -> dict[str, object]:
    return {
        "status": "WAITING_RESOURCE",
        "reservation_ref": None,
        "resource_ref": None,
        "reason_code": "NO_ELIGIBLE_RESOURCE",
    }


def _reserved(sequence: int) -> dict[str, object]:
    return {
        "status": "RESERVED",
        "reservation_ref": f"reservation-{sequence}",
        "resource_ref": f"resource-{sequence}",
        "reason_code": None,
    }


class _FailOnce:
    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.failed = False

    def __call__(self, stage: str) -> None:
        if stage == self.stage and not self.failed:
            self.failed = True
            raise RuntimeError(f"injected failure at {stage}")


class _ShortageThenReserveGateway:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def reserve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = dict(request)
        self.requests.append(payload)
        if payload["processing_order_ref"] == "processing-shortage-1":
            return _waiting_resource()
        return _reserved(len(self.requests))

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"release was not expected: {dict(request)!r}")

    def retire(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"retire was not expected: {dict(request)!r}")


class _CompensatingGateway:
    def __init__(
        self,
        release_behavior: Callable[[Mapping[str, Any]], object],
    ) -> None:
        self.release_behavior = release_behavior
        self.reserve_requests: list[dict[str, Any]] = []
        self.release_requests: list[dict[str, Any]] = []

    def reserve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.reserve_requests.append(dict(request))
        return _reserved(len(self.reserve_requests))

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = dict(request)
        self.release_requests.append(payload)
        response = self.release_behavior(payload)
        return response  # type: ignore[return-value]

    def retire(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"retire was not expected: {dict(request)!r}")


class _TerminalReservationGateway:
    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        self.reserve_requests: list[dict[str, Any]] = []

    def reserve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.reserve_requests.append(dict(request))
        return {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": self.reason_code,
        }

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"release was not expected: {dict(request)!r}")

    def retire(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"retire was not expected: {dict(request)!r}")


class _RetirementGateway:
    def __init__(self, response: object) -> None:
        self.response = response
        self.reserve_requests: list[dict[str, Any]] = []
        self.retire_requests: list[dict[str, Any]] = []

    def reserve(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.reserve_requests.append(dict(request))
        return _waiting_resource()

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        raise AssertionError(f"release was not expected: {dict(request)!r}")

    def retire(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.retire_requests.append(dict(request))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response  # type: ignore[return-value]


class BusinessServiceQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.database_path = Path(self.temporary_directory.name) / "business-v2.sqlite3"
        self.services: list[BusinessService] = []
        self.queues: list[OrderQueue] = []
        self.addCleanup(self._close_resources)

    def _close_resources(self) -> None:
        for queue in reversed(self.queues):
            queue.close()
        for service in reversed(self.services):
            service.close()

    def _service(
        self,
        *,
        checkpoint: Callable[[str], None] | None = None,
        codes: tuple[str, ...] = FAKE_CODES,
        initialize: bool = True,
    ) -> BusinessService:
        code_iterator = iter(codes)
        service = BusinessService(
            self.database_path,
            checkpoint=checkpoint,
            code_factory=lambda: next(code_iterator),
            timeout_seconds=10.0,
        )
        self.services.append(service)
        if initialize:
            service.initialize()
        return service

    def _queue(self, database_path: Path | None = None) -> OrderQueue:
        queue = OrderQueue(database_path or self.database_path, timeout=10.0)
        self.queues.append(queue)
        queue.migrate()
        return queue

    def _issue_code(
        self,
        service: BusinessService,
        *,
        code: str = FAKE_CODES[0],
        category: str = "plus",
        suffix: str = "1",
    ) -> str:
        batch = service.generate_codes(category, 1)
        self.assertEqual(batch.count, 1)
        service.lock_store_order(
            f"store-order-{suffix}",
            category,
            time.time() + 3600,
            f"lock-{suffix}",
        )
        issue = service.issue_store_order(f"store-order-{suffix}", f"issue-{suffix}")
        self.assertEqual(issue["code"], code)
        return code

    def _counts(self) -> dict[str, int]:
        tables = (
            "processing_submissions",
            "business_v2_submission_sagas",
            "processing_orders",
            "business_v2_saga_events",
        )
        with closing(sqlite3.connect(self.database_path)) as connection:
            return {
                table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in tables
            }

    def _run_two_threads(
        self,
        first: Callable[[], object],
        second: Callable[[], object],
    ) -> tuple[list[object], list[BaseException]]:
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        results: list[object] = []
        errors: list[BaseException] = []

        def run(operation: Callable[[], object]) -> None:
            try:
                barrier.wait(timeout=5.0)
                result = operation()
            except BaseException as error:
                with lock:
                    errors.append(error)
            else:
                with lock:
                    results.append(result)

        threads = (
            threading.Thread(target=run, args=(first,)),
            threading.Thread(target=run, args=(second,)),
        )
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)
        self.assertFalse(any(thread.is_alive() for thread in threads), "worker thread hung")
        return results, errors

    @staticmethod
    def _install_claim_failure(database_path: Path) -> None:
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute(
                """
                CREATE TRIGGER test_fail_processing_claim
                BEFORE UPDATE OF status ON processing_orders
                WHEN NEW.status = 'processing'
                BEGIN
                    SELECT RAISE(ABORT, 'injected local claim failure');
                END
                """
            )

    @staticmethod
    def _remove_claim_failure(database_path: Path) -> None:
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute("DROP TRIGGER test_fail_processing_claim")

    @staticmethod
    def _install_pointer_failure(database_path: Path) -> None:
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute(
                """
                CREATE TRIGGER test_fail_supersede_pointer
                BEFORE UPDATE OF resource_request_id ON processing_orders
                WHEN OLD.resource_request_id IS NOT NULL
                 AND OLD.resource_request_id IS NOT NEW.resource_request_id
                 AND EXISTS (
                     SELECT 1 FROM resource_request_bindings AS binding
                     WHERE binding.request_id = OLD.resource_request_id
                       AND binding.state = 'SUPERSEDED'
                 )
                BEGIN
                    SELECT RAISE(ABORT, 'injected pointer update failure');
                END
                """
            )

    @staticmethod
    def _remove_pointer_failure(database_path: Path) -> None:
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute("DROP TRIGGER test_fail_supersede_pointer")

    def test_after_cdk_submit_retry_converges_to_one_complete_saga(self) -> None:
        checkpoint = _FailOnce("after_cdk_submit")
        service = self._service(checkpoint=checkpoint)
        code = self._issue_code(service)

        with self.assertRaises(SagaIncomplete) as raised:
            service.submit_cdk(code, "processing-saga-1", "submit-saga-1")
        self.assertEqual(raised.exception.stage, "after_cdk_submit")
        self.assertEqual(
            self._counts(),
            {
                "processing_submissions": 1,
                "business_v2_submission_sagas": 0,
                "processing_orders": 0,
                "business_v2_saga_events": 0,
            },
        )

        outcome = service.submit_cdk(code, "processing-saga-1", "submit-saga-1")

        self.assertEqual(outcome.saga_state, "complete")
        self.assertEqual(outcome.original_global_seq, outcome.dispatch_seq)
        self.assertEqual(
            self._counts(),
            {
                "processing_submissions": 1,
                "business_v2_submission_sagas": 1,
                "processing_orders": 1,
                "business_v2_saga_events": 3,
            },
        )
        with closing(sqlite3.connect(self.database_path)) as connection:
            stages = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT state FROM business_v2_saga_events ORDER BY event_id"
                )
            )
        self.assertEqual(stages, ("cdk_submitted", "queue_created", "complete"))

    def test_after_queue_create_retry_reuses_order_and_sequence(self) -> None:
        checkpoint = _FailOnce("after_queue_create")
        service = self._service(checkpoint=checkpoint)
        code = self._issue_code(service)

        with self.assertRaises(SagaIncomplete) as raised:
            service.submit_cdk(code, "processing-saga-2", "submit-saga-2")
        self.assertEqual(raised.exception.stage, "after_queue_create")
        with closing(sqlite3.connect(self.database_path)) as connection:
            before_order = connection.execute(
                """
                SELECT original_global_seq, dispatch_seq
                FROM processing_orders
                WHERE processing_order_ref = 'processing-saga-2'
                """
            ).fetchone()
            before_sequence = connection.execute(
                """
                SELECT current_value FROM order_queue_sequence
                WHERE sequence_name = 'global_dispatch'
                """
            ).fetchone()[0]
        self.assertIsNotNone(before_order)

        outcome = service.submit_cdk(code, "processing-saga-2", "submit-saga-2")

        with closing(sqlite3.connect(self.database_path)) as connection:
            after_order = connection.execute(
                """
                SELECT original_global_seq, dispatch_seq
                FROM processing_orders
                WHERE processing_order_ref = 'processing-saga-2'
                """
            ).fetchone()
            after_sequence = connection.execute(
                """
                SELECT current_value FROM order_queue_sequence
                WHERE sequence_name = 'global_dispatch'
                """
            ).fetchone()[0]
        self.assertEqual(outcome.saga_state, "complete")
        self.assertEqual(after_order, before_order)
        self.assertEqual(after_sequence, before_sequence)
        self.assertEqual(before_sequence, 1)
        self.assertEqual(self._counts()["processing_orders"], 1)
        self.assertEqual(self._counts()["business_v2_saga_events"], 3)

    def test_two_thread_lock_race_has_one_winner_and_one_out_of_stock(self) -> None:
        setup_service = self._service()
        setup_service.generate_codes("plus", 1)
        first_service = self._service(initialize=False)
        second_service = self._service(initialize=False)
        deadline = time.time() + 3600

        results, errors = self._run_two_threads(
            lambda: first_service.lock_store_order(
                "store-lock-race-1", "plus", deadline, "lock-race-1"
            ),
            lambda: second_service.lock_store_order(
                "store-lock-race-2", "plus", deadline, "lock-race-2"
            ),
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OutOfStock)
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM cdk_codes WHERE status = 'locked'"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM store_order_locks").fetchone()[0],
                1,
            )

    def test_concurrent_identical_submissions_converge_to_one_order(self) -> None:
        setup_service = self._service()
        code = self._issue_code(setup_service, suffix="concurrent")
        first_service = self._service(initialize=False)
        second_service = self._service(initialize=False)

        results, errors = self._run_two_threads(
            lambda: first_service.submit_cdk(
                code, "processing-concurrent", "submit-concurrent"
            ),
            lambda: second_service.submit_cdk(
                code, "processing-concurrent", "submit-concurrent"
            ),
        )

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        outcomes = list(results)
        self.assertTrue(all(outcome.saga_state == "complete" for outcome in outcomes))
        self.assertEqual(
            {outcome.original_global_seq for outcome in outcomes},
            {outcomes[0].original_global_seq},
        )
        self.assertEqual(self._counts()["processing_submissions"], 1)
        self.assertEqual(self._counts()["business_v2_submission_sagas"], 1)
        self.assertEqual(self._counts()["processing_orders"], 1)
        self.assertEqual(self._counts()["business_v2_saga_events"], 3)

    def test_old_half_built_saga_schema_is_forward_repaired(self) -> None:
        service = self._service()
        code = self._issue_code(service, suffix="legacy-schema")
        service.submit_cdk(code, "processing-legacy-schema", "submit-legacy-schema")

        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.row_factory = sqlite3.Row
            saga = connection.execute(
                """
                SELECT * FROM business_v2_submission_sagas
                WHERE processing_order_ref = 'processing-legacy-schema'
                """
            ).fetchone()
            self.assertIsNotNone(saga)
            for trigger in (
                "business_v2_saga_identity_immutable",
                "business_v2_saga_state_monotonic",
                "business_v2_saga_no_delete",
                "business_v2_saga_event_no_update",
                "business_v2_saga_event_no_delete",
            ):
                connection.execute(f'DROP TRIGGER IF EXISTS "{trigger}"')
            connection.execute("DROP TABLE business_v2_saga_events")
            connection.execute("DROP TABLE business_v2_submission_sagas")
            connection.execute(
                """
                CREATE TABLE business_v2_submission_sagas (
                    processing_order_ref TEXT PRIMARY KEY,
                    submission_request_id TEXT NOT NULL UNIQUE,
                    queue_request_id TEXT NOT NULL UNIQUE,
                    cdk_id INTEGER NOT NULL UNIQUE,
                    category TEXT NOT NULL,
                    state TEXT NOT NULL,
                    legacy_order_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE business_v2_saga_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    processing_order_ref TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO business_v2_submission_sagas(
                    processing_order_ref, submission_request_id,
                    queue_request_id, cdk_id, category, state,
                    legacy_order_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    saga["processing_order_ref"],
                    saga["submission_idempotency_key"],
                    saga["queue_request_id"],
                    saga["cdk_id"],
                    saga["category"],
                    saga["state"],
                    "legacy-local-only",
                    saga["created_at"],
                    saga["updated_at"],
                ),
            )
            connection.commit()

        repaired_service = self._service(initialize=False)
        repaired_service.initialize()

        with closing(sqlite3.connect(self.database_path)) as connection:
            columns = {
                str(row[1])
                for row in connection.execute(
                    'PRAGMA table_info("business_v2_submission_sagas")'
                )
            }
            repaired = connection.execute(
                """
                SELECT submission_idempotency_key, state
                FROM business_v2_submission_sagas
                WHERE processing_order_ref = 'processing-legacy-schema'
                """
            ).fetchone()
            stages = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT state FROM business_v2_saga_events ORDER BY event_id"
                )
            )
        self.assertIn("submission_idempotency_key", columns)
        self.assertNotIn("submission_request_id", columns)
        self.assertNotIn("legacy_order_id", columns)
        self.assertEqual(repaired, ("submit-legacy-schema", "complete"))
        self.assertEqual(stages, ("cdk_submitted", "queue_created", "complete"))

    def test_v3_to_v4_repair_restores_frozen_binding_schema(self) -> None:
        database_path = Path(self.temporary_directory.name) / "queue-v3.sqlite3"
        queue = self._queue(database_path)
        queue.create_order("processing-v3-repair", "plus", "create-v3-repair")
        waiting_gateway = _RetirementGateway({})
        self.assertIsNone(queue.schedule_next(waiting_gateway, "schedule-v3-repair"))
        old_request_id = str(
            queue.get_order("processing-v3-repair").resource_request_id
        )

        with closing(sqlite3.connect(database_path)) as connection:
            for trigger in (
                "trg_resource_request_binding_identity_immutable",
                "trg_resource_request_binding_state_forward_only",
                "trg_resource_request_binding_terminal_immutable",
                "trg_resource_request_binding_no_delete",
                "trg_processing_order_current_request",
            ):
                connection.execute(f'DROP TRIGGER IF EXISTS "{trigger}"')
            connection.execute("DROP TABLE resource_request_bindings")
            connection.execute(
                "DELETE FROM order_queue_schema_migrations WHERE version = 4"
            )
            connection.commit()

        migration_path = (
            Path(__file__).resolve().parents[1]
            / "migrations"
            / "004_resource_request_supersede.forward-repair.sql"
        )
        with closing(sqlite3.connect(database_path)) as connection:
            connection.executescript(migration_path.read_text(encoding="utf-8"))

        queue.migrate()

        with closing(sqlite3.connect(database_path)) as connection:
            table_sql = str(
                connection.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'resource_request_bindings'"
                ).fetchone()[0]
            )
            compact_sql = "".join(table_sql.split()).lower()
            triggers = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                )
            }
            migrations = tuple(
                connection.execute(
                    "SELECT version, name FROM order_queue_schema_migrations "
                    "ORDER BY version"
                )
            )
            binding = connection.execute(
                "SELECT state, reason_code FROM resource_request_bindings "
                "WHERE request_id = ?",
                (old_request_id,),
            ).fetchone()
            self.assertIn("andreason_code='manual_requeue'", compact_sql)
            self.assertIn("deferrableinitiallydeferred", compact_sql)
            self.assertIn(
                "trg_resource_request_binding_terminal_immutable",
                triggers,
            )
            self.assertEqual(
                migrations,
                (
                    (1, "initial_order_queue_domain"),
                    (2, "add_opaque_resource_ref"),
                    (3, "add_per_order_resource_request_id"),
                    (4, "add_resource_request_binding_lifecycle"),
                ),
            )
            self.assertEqual(binding, (REQUEST_BINDING_CURRENT, "NO_ELIGIBLE_RESOURCE"))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE processing_orders SET resource_request_id = NULL "
                    "WHERE processing_order_ref = 'processing-v3-repair'"
                )
            connection.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE resource_request_bindings "
                    "SET state = 'RETIRED', reason_code = 'OTHER' "
                    "WHERE request_id = ?",
                    (old_request_id,),
                )
            connection.rollback()

        retired_gateway = _RetirementGateway(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "REQUEST_RETIRED",
            }
        )
        queue.requeue_order(
            "processing-v3-repair",
            "manual-v3-repair",
            retired_gateway,
        )
        with closing(sqlite3.connect(database_path)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE resource_request_bindings SET reason_code = 'OTHER' "
                    "WHERE request_id = ?",
                    (old_request_id,),
                )
            connection.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "DELETE FROM resource_request_bindings WHERE request_id = ?",
                    (old_request_id,),
                )
            connection.rollback()

    def test_resource_shortage_preserves_global_and_dispatch_order(self) -> None:
        queue = self._queue()
        created = tuple(
            queue.create_order(order_ref, category, f"create-{index}")
            for index, (order_ref, category) in enumerate(
                (
                    ("processing-shortage-1", "plus"),
                    ("processing-shortage-2", "pro_5x"),
                    ("processing-shortage-3", "pro_20x"),
                ),
                start=1,
            )
        )
        gateway = _ShortageThenReserveGateway()

        claimed = queue.schedule_next(gateway, "schedule-shortage")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.processing_order_ref, "processing-shortage-2")
        for request in gateway.requests:
            self.assertEqual(
                set(request),
                {
                    "processing_order_ref",
                    "category",
                    "dispatch_seq",
                    "request_id",
                },
            )
            self.assertNotIn("reason_code", request)
        first = queue.get_order("processing-shortage-1")
        self.assertEqual(first.status, "waiting_resource")
        self.assertEqual(first.original_global_seq, created[0].original_global_seq)
        self.assertEqual(first.dispatch_seq, created[0].dispatch_seq)
        visible = queue.list_dispatch_queue()
        self.assertEqual(
            [order.processing_order_ref for order in visible],
            ["processing-shortage-1", "processing-shortage-3"],
        )
        self.assertEqual(
            [order.dispatch_seq for order in visible],
            sorted(order.original_global_seq for order in visible),
        )

    def test_terminal_reservation_reasons_require_manual_review(self) -> None:
        for index, reason_code in enumerate(
            ("REQUEST_SUPERSEDED", "REQUEST_RETIRED"),
            start=1,
        ):
            with self.subTest(reason_code=reason_code):
                database_path = (
                    Path(self.temporary_directory.name) / f"terminal-{index}.sqlite3"
                )
                queue = self._queue(database_path)
                original = queue.create_order(
                    f"processing-terminal-{index}",
                    "plus",
                    f"create-terminal-{index}",
                )
                gateway = _TerminalReservationGateway(reason_code)

                scheduled = queue.schedule_next(gateway, f"schedule-terminal-{index}")

                self.assertIsNone(scheduled)
                self.assertEqual(len(gateway.reserve_requests), 1)
                held = queue.get_order(f"processing-terminal-{index}")
                self.assertEqual(held.status, "manual_required")
                self.assertEqual(held.original_global_seq, original.original_global_seq)
                self.assertEqual(held.dispatch_seq, original.dispatch_seq)
                self.assertIsNotNone(held.resource_request_id)
                binding = queue.resource_request_binding(str(held.resource_request_id))
                self.assertEqual(binding.state, REQUEST_BINDING_CURRENT)
                self.assertEqual(binding.reason_code, reason_code)
                self.assertEqual(queue.list_dispatch_queue(), [])

    def test_manual_requeue_requires_confirmed_retirement(self) -> None:
        database_path = Path(self.temporary_directory.name) / "manual-requeue.sqlite3"
        queue = self._queue(database_path)
        original = queue.create_order(
            "processing-manual-requeue",
            "plus",
            "create-manual-requeue",
        )
        retired_response = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "REQUEST_RETIRED",
        }
        gateway = _RetirementGateway(retired_response)
        self.assertIsNone(queue.schedule_next(gateway, "schedule-manual-requeue"))
        waiting = queue.get_order("processing-manual-requeue")
        old_request_id = str(waiting.resource_request_id)

        requeued = queue.requeue_order(
            "processing-manual-requeue",
            "manual-requeue-request",
            gateway,
        )

        self.assertEqual(len(gateway.retire_requests), 1)
        self.assertEqual(
            gateway.retire_requests[0],
            {
                "processing_order_ref": "processing-manual-requeue",
                "category": "plus",
                "dispatch_seq": waiting.dispatch_seq,
                "request_id": old_request_id,
                "reason_code": MANUAL_REQUEUE_REASON,
            },
        )
        self.assertNotIn("reservation_ref", gateway.retire_requests[0])
        self.assertEqual(requeued.status, "queued")
        self.assertEqual(requeued.original_global_seq, original.original_global_seq)
        self.assertGreater(requeued.dispatch_seq, original.dispatch_seq)
        self.assertNotEqual(requeued.resource_request_id, old_request_id)
        old_binding = queue.resource_request_binding(old_request_id)
        new_binding = queue.resource_request_binding(str(requeued.resource_request_id))
        self.assertEqual(old_binding.state, REQUEST_BINDING_RETIRED)
        self.assertEqual(old_binding.reason_code, MANUAL_REQUEUE_REASON)
        self.assertEqual(new_binding.state, REQUEST_BINDING_CURRENT)

        replay = queue.requeue_order(
            "processing-manual-requeue",
            "manual-requeue-request",
            gateway,
        )
        self.assertEqual(replay, requeued)
        self.assertEqual(len(gateway.retire_requests), 1)

    def test_concurrent_manual_requeue_keeps_one_current_binding(self) -> None:
        database_path = Path(self.temporary_directory.name) / "requeue-race.sqlite3"
        queue = self._queue(database_path)
        queue.create_order("processing-requeue-race", "plus", "create-requeue-race")
        retired_response = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "REQUEST_RETIRED",
        }
        gateway = _RetirementGateway(retired_response)
        self.assertIsNone(queue.schedule_next(gateway, "schedule-requeue-race"))

        results, errors = self._run_two_threads(
            lambda: queue.requeue_order(
                "processing-requeue-race",
                "manual-requeue-race-1",
                gateway,
            ),
            lambda: queue.requeue_order(
                "processing-requeue-race",
                "manual-requeue-race-2",
                gateway,
            ),
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], InvalidTransition)
        self.assertEqual(len(gateway.retire_requests), 1)
        with closing(sqlite3.connect(database_path)) as connection:
            states = dict(
                connection.execute(
                    "SELECT state, COUNT(*) FROM resource_request_bindings "
                    "GROUP BY state"
                )
            )
        self.assertEqual(states[REQUEST_BINDING_CURRENT], 1)
        self.assertEqual(states[REQUEST_BINDING_RETIRED], 1)

    def test_failed_retirement_keeps_waiting_request_identity(self) -> None:
        failures = (
            None,
            {"status": "WAITING_RESOURCE"},
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "NO_ELIGIBLE_RESOURCE",
            },
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "REQUEST_RETIRED",
                "unexpected": True,
            },
            RuntimeError("retirement unavailable"),
        )
        for index, response in enumerate(failures, start=1):
            with self.subTest(response=type(response).__name__):
                database_path = (
                    Path(self.temporary_directory.name) / f"retire-failure-{index}.sqlite3"
                )
                queue = self._queue(database_path)
                original = queue.create_order(
                    f"processing-retire-failure-{index}",
                    "plus",
                    f"create-retire-failure-{index}",
                )
                gateway = _RetirementGateway(response)
                self.assertIsNone(
                    queue.schedule_next(gateway, f"schedule-retire-failure-{index}")
                )
                waiting = queue.get_order(f"processing-retire-failure-{index}")
                old_request_id = str(waiting.resource_request_id)

                with self.assertRaises(InvalidTransition):
                    queue.requeue_order(
                        f"processing-retire-failure-{index}",
                        f"requeue-retire-failure-{index}",
                        gateway,
                    )

                unchanged = queue.get_order(f"processing-retire-failure-{index}")
                self.assertEqual(unchanged.status, "waiting_resource")
                self.assertEqual(unchanged.original_global_seq, original.original_global_seq)
                self.assertEqual(unchanged.dispatch_seq, original.dispatch_seq)
                self.assertEqual(unchanged.resource_request_id, old_request_id)
                binding = queue.resource_request_binding(old_request_id)
                self.assertEqual(binding.state, REQUEST_BINDING_CURRENT)
                self.assertEqual(binding.reason_code, "NO_ELIGIBLE_RESOURCE")
                self.assertEqual(len(gateway.retire_requests), 1)
                with closing(sqlite3.connect(database_path)) as connection:
                    self.assertEqual(
                        connection.execute(
                            "SELECT COUNT(*) FROM resource_request_bindings"
                        ).fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        connection.execute(
                            """
                            SELECT current_value FROM order_queue_sequence
                            WHERE sequence_name = 'global_dispatch'
                            """
                        ).fetchone()[0],
                        original.dispatch_seq,
                    )

    def test_confirmed_compensation_rotates_request_on_same_dispatch_seq(self) -> None:
        queue = self._queue()
        original = queue.create_order("processing-compensated", "plus", "create-compensated")
        self._install_claim_failure(self.database_path)

        def confirm_superseded(request: Mapping[str, Any]) -> object:
            return {
                "status": "RELEASED",
                "active_lease": False,
                "active_occupancy": False,
                "pending_result": False,
                "reason_code": "REQUEST_SUPERSEDED",
                "superseded_request_id": request["request_id"],
                "current_request_id": request["supersede_request_id"],
            }

        gateway = _CompensatingGateway(confirm_superseded)
        with self.assertRaises(sqlite3.IntegrityError):
            queue.schedule_next(gateway, "schedule-compensated-first")

        self.assertEqual(len(gateway.reserve_requests), 1)
        self.assertEqual(len(gateway.release_requests), 1)
        old_request_id = gateway.reserve_requests[0]["request_id"]
        release_request = gateway.release_requests[0]
        self.assertEqual(
            set(release_request),
            {
                "processing_order_ref",
                "category",
                "dispatch_seq",
                "request_id",
                "reservation_ref",
                "supersede_request_id",
            },
        )
        new_request_id = release_request["supersede_request_id"]
        self.assertNotEqual(new_request_id, old_request_id)

        after_compensation = queue.get_order("processing-compensated")
        self.assertEqual(after_compensation.status, "queued")
        self.assertEqual(after_compensation.original_global_seq, original.original_global_seq)
        self.assertEqual(after_compensation.dispatch_seq, original.dispatch_seq)
        self.assertEqual(after_compensation.resource_request_id, new_request_id)
        old_binding = queue.resource_request_binding(str(old_request_id))
        new_binding = queue.resource_request_binding(str(new_request_id))
        self.assertEqual(old_binding.state, REQUEST_BINDING_SUPERSEDED)
        self.assertEqual(old_binding.superseded_by_request_id, new_request_id)
        self.assertEqual(old_binding.reason_code, REQUEST_SUPERSEDED_REASON)
        self.assertEqual(new_binding.state, REQUEST_BINDING_CURRENT)
        with closing(sqlite3.connect(self.database_path)) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE resource_request_bindings SET reason_code = 'OTHER' "
                    "WHERE request_id = ?",
                    (old_request_id,),
                )
            connection.rollback()
            self.assertEqual(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM resource_request_bindings
                    WHERE processing_order_ref = 'processing-compensated'
                      AND state = 'CURRENT'
                    """
                ).fetchone()[0],
                1,
            )

        self._remove_claim_failure(self.database_path)
        claimed = queue.schedule_next(gateway, "schedule-compensated-retry")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.dispatch_seq, original.dispatch_seq)
        self.assertEqual(claimed.resource_request_id, new_request_id)
        self.assertEqual(len(gateway.reserve_requests), 2)
        self.assertEqual(gateway.reserve_requests[1]["request_id"], new_request_id)

    def test_confirmed_supersede_pointer_failure_is_forward_repaired(self) -> None:
        database_path = Path(self.temporary_directory.name) / "pointer-repair.sqlite3"
        queue = self._queue(database_path)
        queue.create_order("processing-pointer-repair", "plus", "create-pointer-repair")
        waiting_gateway = _RetirementGateway({})
        self.assertIsNone(queue.schedule_next(waiting_gateway, "wait-pointer-repair"))
        waiting = queue.get_order("processing-pointer-repair")
        old_request_id = str(waiting.resource_request_id)
        self.assertEqual(queue.restore_category("plus", "restore-pointer-repair"), 1)
        self._install_claim_failure(database_path)
        self._install_pointer_failure(database_path)

        def confirm_superseded(request: Mapping[str, Any]) -> object:
            return {
                "status": "RELEASED",
                "active_lease": False,
                "active_occupancy": False,
                "pending_result": False,
                "reason_code": "REQUEST_SUPERSEDED",
                "superseded_request_id": request["request_id"],
                "current_request_id": request["supersede_request_id"],
            }

        gateway = _CompensatingGateway(confirm_superseded)
        with self.assertRaises(OrderQueueError):
            queue.schedule_next(gateway, "schedule-pointer-failure")

        new_request_id = str(gateway.release_requests[0]["supersede_request_id"])
        interrupted = queue.get_order("processing-pointer-repair")
        self.assertEqual(interrupted.resource_request_id, old_request_id)
        self.assertEqual(
            queue.resource_request_binding(old_request_id).state,
            REQUEST_BINDING_SUPERSEDED,
        )
        self.assertEqual(
            queue.resource_request_binding(new_request_id).state,
            REQUEST_BINDING_CURRENT,
        )

        self._remove_pointer_failure(database_path)
        self._remove_claim_failure(database_path)
        queue.migrate()

        repaired = queue.get_order("processing-pointer-repair")
        self.assertEqual(repaired.resource_request_id, new_request_id)
        self.assertEqual(repaired.dispatch_seq, waiting.dispatch_seq)
        claimed = queue.schedule_next(gateway, "schedule-pointer-retry")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.resource_request_id, new_request_id)
        self.assertEqual(gateway.reserve_requests[-1]["request_id"], new_request_id)
        with closing(sqlite3.connect(database_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM resource_request_bindings "
                    "WHERE processing_order_ref = 'processing-pointer-repair' "
                    "AND state = 'CURRENT'"
                ).fetchone()[0],
                1,
            )

    def test_uncertain_compensation_keeps_current_request_and_requires_manual_review(
        self,
    ) -> None:
        def release_exception(_request: Mapping[str, Any]) -> object:
            raise RuntimeError("release unavailable")

        def no_response(_request: Mapping[str, Any]) -> object:
            return None

        def malformed(_request: Mapping[str, Any]) -> object:
            return {"status": "SUPERSEDED"}

        def uncertain(request: Mapping[str, Any]) -> object:
            return {
                "status": "UNCERTAIN",
                "active_lease": False,
                "active_occupancy": False,
                "pending_result": False,
                "reason_code": "LEASE_STATE_UNKNOWN",
                "superseded_request_id": request["request_id"],
                "current_request_id": None,
            }

        def active_lease(request: Mapping[str, Any]) -> object:
            return {
                "status": "RELEASED",
                "active_lease": True,
                "active_occupancy": False,
                "pending_result": False,
                "reason_code": "REQUEST_SUPERSEDED",
                "superseded_request_id": request["request_id"],
                "current_request_id": request["supersede_request_id"],
            }

        cases = (
            ("exception", release_exception),
            ("none", no_response),
            ("malformed", malformed),
            ("uncertain", uncertain),
            ("active-lease", active_lease),
        )
        for index, (name, behavior) in enumerate(cases, start=1):
            with self.subTest(case=name):
                database_path = Path(self.temporary_directory.name) / f"uncertain-{index}.sqlite3"
                queue = self._queue(database_path)
                original = queue.create_order(
                    f"processing-uncertain-{index}",
                    "plus",
                    f"create-uncertain-{index}",
                )
                self._install_claim_failure(database_path)
                gateway = _CompensatingGateway(behavior)

                with self.assertRaises(sqlite3.IntegrityError):
                    queue.schedule_next(gateway, f"schedule-uncertain-{index}")

                old_request_id = str(gateway.reserve_requests[0]["request_id"])
                proposed_request_id = str(
                    gateway.release_requests[0]["supersede_request_id"]
                )
                held = queue.get_order(f"processing-uncertain-{index}")
                self.assertEqual(held.status, "manual_required")
                self.assertEqual(held.dispatch_seq, original.dispatch_seq)
                self.assertEqual(held.resource_request_id, old_request_id)
                binding = queue.resource_request_binding(old_request_id)
                self.assertEqual(binding.state, REQUEST_BINDING_CURRENT)
                self.assertTrue(str(binding.reason_code).startswith("COMPENSATION_"))
                with closing(sqlite3.connect(database_path)) as connection:
                    self.assertEqual(
                        connection.execute(
                            """
                            SELECT COUNT(*) FROM resource_request_bindings
                            WHERE processing_order_ref = ?
                            """,
                            (f"processing-uncertain-{index}",),
                        ).fetchone()[0],
                        1,
                    )
                    self.assertEqual(
                        connection.execute(
                            """
                            SELECT COUNT(*) FROM resource_request_bindings
                            WHERE request_id = ?
                            """,
                            (proposed_request_id,),
                        ).fetchone()[0],
                        0,
                    )
                with self.assertRaises(InvalidTransition):
                    queue.requeue_order(
                        f"processing-uncertain-{index}",
                        f"generic-requeue-{index}",
                        gateway,
                    )


if __name__ == "__main__":
    unittest.main()
