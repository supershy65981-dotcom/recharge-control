from __future__ import annotations

import sqlite3
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

from order_queue import (
    COMPENSATION_PERSISTENCE_FAILED,
    InvalidTransition,
    OrderNotFound,
    OrderQueue,
    OrderQueueError,
    ReservationDecision,
    ReservationProtocolError,
    RELEASE_OUTCOME_UNCERTAIN,
    REQUEST_SUPERSEDED,
    REQUEST_RETIRED,
    RESERVATION_WAITING_REASON,
    RETIRE_REASON_MANUAL_REQUEUE,
    ResourceRetireRequest,
    ResourceRequest,
)


ALLOWED_CATEGORIES = {"plus", "pro_5x", "pro_20x"}


def value(record: Any, field: str) -> Any:
    if isinstance(record, Mapping):
        return record[field]
    return getattr(record, field)


class SyntheticResourceGateway:
    """Thread-safe JSON-wire 04 double with no dependency on 03 value classes."""

    def __init__(self, available: set[str] | None = None) -> None:
        self._available = set(available or set())
        self._lock = threading.Lock()
        self._counter = 0
        self.requests: list[dict[str, Any]] = []
        self.releases: list[dict[str, Any]] = []
        self.retirements: list[dict[str, Any]] = []
        self._request_bindings: dict[str, dict[str, Any]] = {}
        self._order_bindings: dict[str, str] = {}
        self._idempotent_reservations: dict[str, dict[str, Any]] = {}
        self._released_reservations: set[str] = set()
        self._superseded_request_ids: set[str] = set()
        self._retired_request_ids: set[str] = set()
        self._superseded_orders: set[str] = set()
        self._retirement_requests: dict[str, dict[str, Any]] = {}
        self._retirement_responses: dict[str, dict[str, Any]] = {}

    def set_available(self, category: str, available: bool = True) -> None:
        with self._lock:
            if available:
                self._available.add(category)
            else:
                self._available.discard(category)

    def set_order_superseded(self, processing_order_ref: str) -> None:
        with self._lock:
            self._superseded_orders.add(processing_order_ref)

    def reserve(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        request = self._json_round_trip(payload)
        self._assert_request_shape(request)
        with self._lock:
            self.requests.append(request)
            request_id = request["request_id"]
            if (
                request_id in self._superseded_request_ids
                or request["processing_order_ref"] in self._superseded_orders
            ):
                self._superseded_request_ids.add(request_id)
                return self._json_round_trip({
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": REQUEST_SUPERSEDED,
                })
            if request_id in self._retired_request_ids:
                return self._json_round_trip({
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": REQUEST_RETIRED,
                })
            previous_binding = self._request_bindings.get(request_id)
            if previous_binding is not None and previous_binding != request:
                raise AssertionError("request_id was reused with another wire payload")
            previous_order_request = self._order_bindings.get(
                request["processing_order_ref"]
            )
            if previous_order_request not in (None, request_id):
                prior_decision = self._idempotent_reservations.get(
                    previous_order_request
                )
                if (
                    prior_decision is not None
                    and previous_order_request
                    not in self._superseded_request_ids
                    and previous_order_request not in self._retired_request_ids
                ):
                    raise AssertionError(
                        "RESERVATION_MISMATCH: reserved order cannot be rebound"
                    )
            self._request_bindings.setdefault(request_id, request)
            self._order_bindings[request["processing_order_ref"]] = request_id

            previous = self._idempotent_reservations.get(request_id)
            if previous is not None:
                return self._json_round_trip(previous)
            if request["category"] not in self._available:
                return self._json_round_trip({
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": RESERVATION_WAITING_REASON,
                })

            self._counter += 1
            decision = {
                "status": "RESERVED",
                "reservation_ref": f"opaque-reservation-{self._counter}",
                "resource_ref": f"opaque-resource-{self._counter}",
                "reason_code": None,
            }
            self._idempotent_reservations[request_id] = decision
            return self._json_round_trip(decision)

    def release(self, payload: Mapping[str, Any]) -> None:
        payload = self._json_round_trip(payload)
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
            "reservation_ref",
        }
        if not isinstance(payload, Mapping) or set(payload) != expected:
            raise AssertionError("release payload must contain exactly five wire fields")
        self._assert_request_shape(
            {key: payload[key] for key in expected if key != "reservation_ref"}
        )
        reservation_ref = payload["reservation_ref"]
        if not isinstance(reservation_ref, str) or not reservation_ref.strip():
            raise AssertionError("release reservation_ref must be a non-empty string")
        with self._lock:
            self.releases.append(dict(payload))
            self._released_reservations.add(reservation_ref)
            self._superseded_request_ids.add(payload["request_id"])

    def retire(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        request = self._json_round_trip(payload)
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
            "reason_code",
        }
        if set(request) != expected:
            raise AssertionError("retire payload must contain exactly five fields")
        self._assert_request_shape(
            {key: request[key] for key in expected if key != "reason_code"}
        )
        if request["reason_code"] != RETIRE_REASON_MANUAL_REQUEUE:
            raise AssertionError("retire reason must be MANUAL_REQUEUE")

        with self._lock:
            self.retirements.append(request)
            request_id = request["request_id"]
            previous_request = self._retirement_requests.get(request_id)
            if previous_request is not None and previous_request != request:
                raise AssertionError("retire request_id payload changed")
            previous_response = self._retirement_responses.get(request_id)
            if previous_response is not None:
                return self._json_round_trip(previous_response)

            original_request = self._request_bindings.get(request_id)
            expected_original = {
                key: request[key] for key in request if key != "reason_code"
            }
            if original_request != expected_original:
                raise RuntimeError("UNKNOWN_BINDING")
            elif request_id in self._idempotent_reservations:
                raise RuntimeError("EVER_RESERVED")
            else:
                self._retired_request_ids.add(request_id)
                response = {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": REQUEST_RETIRED,
                }
            self._retirement_requests[request_id] = request
            self._retirement_responses[request_id] = response
            return self._json_round_trip(response)

    @staticmethod
    def _json_round_trip(payload: Mapping[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        decoded = json.loads(encoded)
        if not isinstance(decoded, dict):
            raise AssertionError("wire payload must be a JSON object")
        return decoded

    def _assert_request_shape(self, payload: Mapping[str, Any]) -> None:
        self.assert_resource_request_shape(payload)

    @staticmethod
    def assert_resource_request_shape(payload: Mapping[str, Any]) -> None:
        if not isinstance(payload, Mapping):
            raise AssertionError("resource request must be a JSON object mapping")
        actual = set(payload)
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
        }
        if actual != expected:
            raise AssertionError(
                f"ResourceRequest fields must be exactly {sorted(expected)}, got {sorted(actual)}"
            )
        if (
            not isinstance(payload["processing_order_ref"], str)
            or not payload["processing_order_ref"].strip()
            or payload["category"] not in ALLOWED_CATEGORIES
            or not isinstance(payload["dispatch_seq"], int)
            or isinstance(payload["dispatch_seq"], bool)
            or payload["dispatch_seq"] <= 0
            or not isinstance(payload["request_id"], str)
            or not payload["request_id"].strip()
        ):
            raise AssertionError("resource request field types or values are invalid")


class CommitFailConnection(sqlite3.Connection):
    fail_next_commit = False
    rollback_count = 0

    def commit(self) -> None:
        if type(self).fail_next_commit:
            type(self).fail_next_commit = False
            raise sqlite3.OperationalError("synthetic commit failure")
        super().commit()

    def rollback(self) -> None:
        type(self).rollback_count += 1
        super().rollback()


class OrderQueueTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.db_path = Path(self.temp_dir.name) / "orders.sqlite3"
        self.queue = OrderQueue(self.db_path)
        self.queue.migrate()

    def reopen(self) -> OrderQueue:
        return OrderQueue(self.db_path)

    def create(
        self,
        ref: str,
        category: str = "plus",
        command_id: str | None = None,
    ) -> Any:
        return self.queue.create_order(ref, category, command_id or f"create-{ref}")

    def test_migration_is_idempotent(self) -> None:
        self.queue.migrate()
        self.reopen().migrate()

        created = self.create("order-after-repeat-migration")
        self.assertEqual(value(created, "status"), "queued")
        self.assertEqual(len(self.queue.list_orders()), 1)

        connection = sqlite3.connect(self.db_path)
        try:
            versions = {
                row[0]
                for row in connection.execute(
                    "SELECT version FROM order_queue_schema_migrations"
                )
            }
            order_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(processing_orders)"
                )
            }
            indexes = {
                row[1]
                for row in connection.execute(
                    "PRAGMA index_list(processing_orders)"
                )
            }
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            command_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(order_command_idempotency)"
                )
            }
            audit_columns = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(order_state_audit)"
                )
            }
        finally:
            connection.close()
        self.assertTrue({1, 2, 3, 4}.issubset(versions))
        self.assertIn("resource_request_id", order_columns)
        self.assertIn("uq_processing_orders_resource_request", indexes)
        self.assertIn("order_command_idempotency", tables)
        self.assertNotIn("order_request_idempotency", tables)
        self.assertIn("command_id", command_columns)
        self.assertNotIn("request_id", command_columns)
        self.assertIn("command_id", audit_columns)
        self.assertNotIn("request_id", audit_columns)

    def test_migration_repairs_legacy_waiting_request_identity(self) -> None:
        legacy_path = Path(self.temp_dir.name) / "legacy-orders.sqlite3"
        legacy = OrderQueue(legacy_path)
        legacy.migrate()
        legacy.create_order("legacy-waiting", "plus", "legacy-create")
        connection = sqlite3.connect(legacy_path)
        try:
            connection.execute(
                """
                UPDATE processing_orders
                SET status = 'waiting_resource'
                WHERE processing_order_ref = 'legacy-waiting'
                """
            )
            connection.execute(
                """
                INSERT INTO order_state_audit(
                    processing_order_ref, command_id, action, from_status,
                    to_status, old_dispatch_seq, new_dispatch_seq,
                    details_json, created_at
                ) VALUES (
                    'legacy-waiting', 'legacy-resource-request',
                    'resource_unavailable', 'queued', 'waiting_resource',
                    1, 1, '{}', '2026-08-08T00:00:00.000Z'
                )
                """
            )
            connection.execute(
                "DROP INDEX uq_processing_orders_resource_request"
            )
            connection.execute(
                "ALTER TABLE processing_orders DROP COLUMN resource_request_id"
            )
            connection.execute(
                "DELETE FROM order_queue_schema_migrations WHERE version = 3"
            )
            connection.commit()
        finally:
            connection.close()

        legacy.migrate()
        repaired = legacy.get_order("legacy-waiting")
        self.assertEqual(
            repaired.resource_request_id, "legacy-resource-request"
        )

    def test_migration_preserves_legacy_command_idempotency_and_audit(self) -> None:
        created = self.queue.create_order(
            "legacy-command-order", "plus", command_id="legacy-command"
        )
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute("DROP INDEX idx_order_state_audit_command")
            connection.execute(
                """
                ALTER TABLE order_state_audit
                RENAME COLUMN command_id TO request_id
                """
            )
            connection.execute(
                """
                CREATE INDEX idx_order_state_audit_request
                ON order_state_audit(request_id, event_id)
                """
            )
            connection.execute(
                """
                ALTER TABLE order_command_idempotency
                RENAME COLUMN command_id TO request_id
                """
            )
            connection.execute(
                """
                ALTER TABLE order_command_idempotency
                RENAME TO order_request_idempotency
                """
            )
            connection.execute(
                "DELETE FROM order_queue_schema_migrations WHERE version = 4"
            )
            connection.commit()
        finally:
            connection.close()

        self.queue.migrate()
        replayed = self.queue.create_order(
            "legacy-command-order", "plus", command_id="legacy-command"
        )
        self.assertEqual(replayed, created)
        events = self.queue.audit_events("legacy-command-order")
        self.assertEqual([event.command_id for event in events], ["legacy-command"])

    def test_migration_rejects_recorded_schema_drift(self) -> None:
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "DROP INDEX uq_processing_orders_resource_request"
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            OrderQueueError, "uq_processing_orders_resource_request"
        ):
            self.queue.migrate()

    def test_commit_failure_rolls_back_the_order_write(self) -> None:
        CommitFailConnection.fail_next_commit = True
        CommitFailConnection.rollback_count = 0

        def new_connection() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
                factory=CommitFailConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        with mock.patch.object(
            self.queue, "_new_connection", side_effect=new_connection
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic commit failure"
            ):
                self.queue.create_order(
                    "commit-must-rollback", "plus", "commit-failure-request"
                )

        self.assertGreaterEqual(CommitFailConnection.rollback_count, 1)
        with self.assertRaises(OrderNotFound):
            self.queue.get_order("commit-must-rollback")

    def test_resource_request_serializes_to_exact_json_wire_payload(self) -> None:
        request = ResourceRequest(
            processing_order_ref="wire-order",
            category="pro_5x",
            dispatch_seq=17,
            request_id="wire-request",
        )

        payload = request.to_payload()

        self.assertIs(type(payload), dict)
        self.assertEqual(
            payload,
            {
                "processing_order_ref": "wire-order",
                "category": "pro_5x",
                "dispatch_seq": 17,
                "request_id": "wire-request",
            },
        )
        SyntheticResourceGateway.assert_resource_request_shape(payload)

    def test_resource_request_rejects_invalid_wire_values(self) -> None:
        valid: dict[str, Any] = {
            "processing_order_ref": "wire-order",
            "category": "plus",
            "dispatch_seq": 1,
            "request_id": "wire-request",
        }
        malformed = {
            "order-ref-not-string": {**valid, "processing_order_ref": None},
            "order-ref-empty": {**valid, "processing_order_ref": "   "},
            "category-not-string": {**valid, "category": 5},
            "category-not-frozen": {**valid, "category": "PLUS"},
            "dispatch-bool": {**valid, "dispatch_seq": True},
            "dispatch-not-integer": {**valid, "dispatch_seq": "1"},
            "dispatch-zero": {**valid, "dispatch_seq": 0},
            "dispatch-negative": {**valid, "dispatch_seq": -1},
            "request-id-not-string": {**valid, "request_id": None},
            "request-id-empty": {**valid, "request_id": ""},
        }

        for label, fields in malformed.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    ResourceRequest(**fields).to_payload()

    def test_resource_retire_request_serializes_to_exact_five_field_payload(self) -> None:
        request = ResourceRetireRequest(
            processing_order_ref="retire-wire-order",
            category="pro_20x",
            dispatch_seq=23,
            request_id="retire-wire-request",
        )

        self.assertEqual(
            request.to_payload(),
            {
                "processing_order_ref": "retire-wire-order",
                "category": "pro_20x",
                "dispatch_seq": 23,
                "request_id": "retire-wire-request",
                "reason_code": RETIRE_REASON_MANUAL_REQUEUE,
            },
        )
        with self.assertRaises(ValueError):
            ResourceRetireRequest(
                processing_order_ref="retire-wire-order",
                category="pro_20x",
                dispatch_seq=23,
                request_id="retire-wire-request",
                reason_code="NOT_MANUAL_REQUEUE",
            ).to_payload()

    def test_reservation_decision_deserializes_valid_plain_mappings(self) -> None:
        reserved = ReservationDecision.from_payload(
            {
                "status": "RESERVED",
                "reservation_ref": "opaque-reservation",
                "resource_ref": "opaque-resource",
                "reason_code": None,
            }
        )
        waiting = ReservationDecision.from_payload(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": RESERVATION_WAITING_REASON,
            }
        )
        retired = ReservationDecision.from_payload(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REQUEST_RETIRED,
            }
        )

        self.assertEqual(reserved.status, "RESERVED")
        self.assertEqual(reserved.reservation_ref, "opaque-reservation")
        self.assertEqual(reserved.resource_ref, "opaque-resource")
        self.assertIsNone(reserved.reason_code)
        self.assertEqual(waiting.status, "WAITING_RESOURCE")
        self.assertIsNone(waiting.reservation_ref)
        self.assertIsNone(waiting.resource_ref)
        self.assertEqual(waiting.reason_code, RESERVATION_WAITING_REASON)
        self.assertEqual(retired.status, "WAITING_RESOURCE")
        self.assertEqual(retired.reason_code, REQUEST_RETIRED)

    def test_reservation_decision_rejects_non_mapping_extra_and_missing_fields(self) -> None:
        valid = {
            "status": "RESERVED",
            "reservation_ref": "opaque-reservation",
            "resource_ref": "opaque-resource",
            "reason_code": None,
        }
        malformed: list[tuple[str, Any]] = [
            ("not-an-object", [valid]),
            ("extra-field", {**valid, "card_number": "forbidden"}),
        ]
        malformed.extend(
            (f"missing-{field}", {key: item for key, item in valid.items() if key != field})
            for field in valid
        )

        for label, payload in malformed:
            with self.subTest(label=label):
                with self.assertRaises(ReservationProtocolError):
                    ReservationDecision.from_payload(payload)

    def test_reservation_decision_rejects_wrong_types_and_field_combinations(self) -> None:
        malformed = {
            "status-type": {
                "status": 1,
                "reservation_ref": "opaque-reservation",
                "resource_ref": "opaque-resource",
                "reason_code": None,
            },
            "reserved-reference-type": {
                "status": "RESERVED",
                "reservation_ref": 1,
                "resource_ref": "opaque-resource",
                "reason_code": None,
            },
            "reserved-missing-resource": {
                "status": "RESERVED",
                "reservation_ref": "opaque-reservation",
                "resource_ref": None,
                "reason_code": None,
            },
            "reserved-with-reason": {
                "status": "RESERVED",
                "reservation_ref": "opaque-reservation",
                "resource_ref": "opaque-resource",
                "reason_code": "SHOULD_BE_NULL",
            },
            "waiting-with-reference": {
                "status": "WAITING_RESOURCE",
                "reservation_ref": "forbidden-reservation",
                "resource_ref": None,
                "reason_code": RESERVATION_WAITING_REASON,
            },
            "waiting-reason-type": {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": 404,
            },
            "waiting-reason-container-type": {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": [REQUEST_RETIRED],
            },
            "waiting-empty-reason": {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "   ",
            },
            "waiting-nonstandard-reason": {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "RESOURCE_TEMPORARILY_UNAVAILABLE",
            },
            "unknown-status": {
                "status": "AVAILABLE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": None,
            },
        }

        for label, payload in malformed.items():
            with self.subTest(label=label):
                with self.assertRaises(ReservationProtocolError):
                    ReservationDecision.from_payload(payload)

    def test_category_is_fixed_validated_and_immutable(self) -> None:
        with self.assertRaises(ValueError):
            self.create("bad-category", "PLUS")

        order = self.create("fixed-category", "pro_5x")
        original = value(order, "category")
        requeued = self.queue.requeue_order("fixed-category", "admin-requeue-fixed")

        self.assertEqual(original, "pro_5x")
        self.assertEqual(value(requeued, "category"), original)
        self.assertEqual(value(self.queue.get_order("fixed-category"), "category"), original)

        with self.assertRaises((ValueError, sqlite3.IntegrityError)):
            self.queue.create_order("fixed-category", "pro_20x", "changed-category")

    def test_concurrent_creation_allocates_unique_atomic_sequences(self) -> None:
        count = 16
        barrier = threading.Barrier(count)

        def create_one(number: int) -> Any:
            queue = self.reopen()
            barrier.wait()
            return queue.create_order(
                f"parallel-{number}",
                ("plus", "pro_5x", "pro_20x")[number % 3],
                f"parallel-create-{number}",
            )

        with ThreadPoolExecutor(max_workers=count) as executor:
            orders = list(executor.map(create_one, range(count)))

        originals = [value(order, "original_global_seq") for order in orders]
        dispatches = [value(order, "dispatch_seq") for order in orders]
        self.assertEqual(len(set(originals)), count)
        self.assertEqual(sorted(originals), list(range(1, count + 1)))
        self.assertCountEqual(dispatches, originals)
        for order in orders:
            self.assertEqual(
                value(order, "original_global_seq"), value(order, "dispatch_seq")
            )

    def test_concurrent_claim_conditionally_allows_one_winner(self) -> None:
        self.create("single-claim")
        gateway = SyntheticResourceGateway({"plus"})
        barrier = threading.Barrier(2)

        def claim(number: int) -> Any:
            queue = self.reopen()
            barrier.wait()
            return queue.schedule_next(gateway, f"parallel-claim-{number}")

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, range(2)))

        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(value(winners[0], "processing_order_ref"), "single-claim")
        self.assertEqual(value(self.queue.get_order("single-claim"), "status"), "processing")

        claim_transitions = [
            event
            for event in self.queue.audit_events("single-claim")
            if value(event, "from_status") == "queued"
            and value(event, "to_status") == "processing"
        ]
        self.assertEqual(len(claim_transitions), 1)

    def test_post_reservation_database_failure_releases_once(self) -> None:
        self.create("rollback-after-reserve")
        gateway = SyntheticResourceGateway({"plus"})

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=sqlite3.OperationalError("synthetic audit write failure"),
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic audit write failure"
            ) as caught:
                self.queue.schedule_next(gateway, "claim-that-rolls-back")

        self.assertEqual(len(gateway.requests), 1)
        expected_release = dict(gateway.requests[0])
        expected_release["reservation_ref"] = "opaque-reservation-1"
        self.assertEqual(
            gateway.releases,
            [expected_release],
        )
        failed_closed = self.queue.get_order("rollback-after-reserve")
        self.assertEqual(failed_closed.status, "manual_required")
        self.assertEqual(
            failed_closed.resource_request_id,
            gateway.requests[0]["request_id"],
        )
        self.assertNotEqual(
            gateway.requests[0]["request_id"], "claim-that-rolls-back"
        )
        notes = getattr(caught.exception, "__notes__", [])
        self.assertTrue(
            any(
                "compensation persistence failed" in note
                for note in notes
            )
        )
        self.assertTrue(
            any("audit persistence failed" in note for note in notes)
        )
        self.assertNotIn(
            failed_closed.processing_order_ref,
            {
                order.processing_order_ref
                for order in self.queue.list_dispatch_queue()
            },
        )
        old_replay = gateway.reserve(gateway.requests[0])
        self.assertEqual(old_replay["status"], "WAITING_RESOURCE")
        self.assertEqual(old_replay["reason_code"], REQUEST_SUPERSEDED)

    def test_released_reservation_rotates_request_id_and_supersedes(self) -> None:
        self.create("rotate-after-release")
        gateway = SyntheticResourceGateway({"plus"})
        CommitFailConnection.fail_next_commit = True

        def new_connection() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
                factory=CommitFailConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        failed_command_id = "claim-commit-fails"
        with mock.patch.object(
            self.queue, "_new_connection", side_effect=new_connection
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic commit failure"
            ):
                self.queue.schedule_next(
                    gateway, command_id=failed_command_id
                )

        self.assertEqual(len(gateway.releases), 1)
        released_request_id = gateway.requests[0]["request_id"]
        after_failure = self.queue.get_order("rotate-after-release")
        self.assertEqual(after_failure.status, "queued")
        self.assertIsNotNone(after_failure.resource_request_id)
        self.assertNotEqual(
            after_failure.resource_request_id, released_request_id
        )

        rotation = next(
            event
            for event in self.queue.audit_events("rotate-after-release")
            if event.action == "resource_request_superseded_after_release"
        )
        self.assertEqual(rotation.command_id, failed_command_id)
        self.assertEqual(
            rotation.details["previous_resource_request_id"],
            released_request_id,
        )
        self.assertEqual(
            rotation.details["resource_request_id"],
            after_failure.resource_request_id,
        )
        self.assertEqual(rotation.details["reason_code"], REQUEST_SUPERSEDED)

        old_payload = dict(gateway.requests[0])
        new_payload = ResourceRequest(
            processing_order_ref=after_failure.processing_order_ref,
            category=after_failure.category,
            dispatch_seq=after_failure.dispatch_seq,
            request_id=after_failure.resource_request_id,
        ).to_payload()
        race_barrier = threading.Barrier(2)

        def reserve_in_race(payload: Mapping[str, Any]) -> tuple[str, str]:
            race_barrier.wait()
            decision = gateway.reserve(payload)
            result = decision["reason_code"] or decision["status"]
            return payload["request_id"], str(result)

        with ThreadPoolExecutor(max_workers=2) as executor:
            race_results = dict(
                executor.map(reserve_in_race, (old_payload, new_payload))
            )
        self.assertEqual(
            race_results[released_request_id], REQUEST_SUPERSEDED
        )
        self.assertEqual(
            race_results[after_failure.resource_request_id], "RESERVED"
        )

        claimed = self.queue.schedule_next(
            gateway, command_id="claim-after-request-rotation"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(
            gateway.requests[-1]["request_id"],
            after_failure.resource_request_id,
        )
        self.assertEqual(claimed.status, "processing")
        self.assertEqual(claimed.reservation_ref, "opaque-reservation-2")

        old_replay = gateway.reserve(gateway.requests[0])
        self.assertEqual(old_replay["status"], "WAITING_RESOURCE")
        self.assertEqual(old_replay["reason_code"], REQUEST_SUPERSEDED)

    def test_failed_release_moves_to_manual_required_and_keeps_id(self) -> None:
        self.create("keep-request-after-release-failure")
        gateway = SyntheticResourceGateway({"plus"})
        CommitFailConnection.fail_next_commit = True

        def new_connection() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
                factory=CommitFailConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        with mock.patch.object(
            self.queue, "_new_connection", side_effect=new_connection
        ), mock.patch.object(
            gateway,
            "release",
            side_effect=RuntimeError("synthetic release failure"),
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic commit failure"
            ) as caught:
                self.queue.schedule_next(
                    gateway, command_id="claim-with-release-failure"
                )

        notes = getattr(caught.exception, "__notes__", [])
        self.assertTrue(
            any("resource release compensation failed" in note for note in notes)
        )
        original_request_id = gateway.requests[0]["request_id"]
        after_failure = self.queue.get_order(
            "keep-request-after-release-failure"
        )
        self.assertEqual(after_failure.status, "manual_required")
        self.assertEqual(after_failure.resource_request_id, original_request_id)
        self.assertNotIn(
            after_failure.processing_order_ref,
            {
                order.processing_order_ref
                for order in self.queue.list_dispatch_queue()
            },
        )
        uncertain = next(
            event
            for event in self.queue.audit_events(
                "keep-request-after-release-failure"
            )
            if event.action == "resource_release_uncertain"
        )
        self.assertEqual(uncertain.from_status, "queued")
        self.assertEqual(uncertain.to_status, "manual_required")
        self.assertEqual(
            uncertain.details["reason_code"], RELEASE_OUTCOME_UNCERTAIN
        )
        self.assertEqual(
            uncertain.details["resource_request_id"], original_request_id
        )
        with self.assertRaises(InvalidTransition):
            self.queue.requeue_order(
                "keep-request-after-release-failure",
                command_id="forbidden-manual-required-requeue",
            )
        still_manual = self.queue.get_order(
            "keep-request-after-release-failure"
        )
        self.assertEqual(still_manual.status, "manual_required")
        self.assertEqual(still_manual.resource_request_id, original_request_id)

    def test_non_none_release_result_is_uncertain_and_requires_manual_review(self) -> None:
        self.create("uncertain-release-result")
        gateway = SyntheticResourceGateway({"plus"})
        CommitFailConnection.fail_next_commit = True

        def new_connection() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
                factory=CommitFailConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        with mock.patch.object(
            self.queue, "_new_connection", side_effect=new_connection
        ), mock.patch.object(
            gateway, "release", return_value={"status": "UNKNOWN"}
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic commit failure"
            ) as caught:
                self.queue.schedule_next(
                    gateway, command_id="claim-with-uncertain-release"
                )

        notes = getattr(caught.exception, "__notes__", [])
        self.assertTrue(
            any("ReservationProtocolError" in note for note in notes)
        )
        order = self.queue.get_order("uncertain-release-result")
        self.assertEqual(order.status, "manual_required")
        self.assertEqual(
            order.resource_request_id, gateway.requests[0]["request_id"]
        )

    def test_compensation_rotation_never_changes_processing_order(self) -> None:
        self.create("processing-rotation-guard")
        gateway = SyntheticResourceGateway({"plus"})
        claimed = self.queue.schedule_next(
            gateway, command_id="claim-before-rotation-guard"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        assert claimed.resource_request_id is not None
        released_request = ResourceRequest(
            processing_order_ref=claimed.processing_order_ref,
            category=claimed.category,
            dispatch_seq=claimed.dispatch_seq,
            request_id=claimed.resource_request_id,
        )

        releases_before = len(gateway.releases)
        self.queue._best_effort_compensate_reservation(
            gateway,
            released_request,
            claimed.reservation_ref,
            "synthetic-compensation-command",
            original_error=RuntimeError("synthetic original failure"),
        )

        unchanged = self.queue.get_order("processing-rotation-guard")
        self.assertEqual(unchanged.status, "processing")
        self.assertEqual(
            unchanged.resource_request_id, claimed.resource_request_id
        )
        self.assertEqual(len(gateway.releases), releases_before)
        self.assertFalse(
            any(
                event.action
                in {
                    "resource_request_superseded_after_release",
                    "resource_release_uncertain",
                }
                for event in self.queue.audit_events("processing-rotation-guard")
            )
        )

    def test_scheduler_skips_resource_starved_head(self) -> None:
        head = self.create("head-plus", "plus")
        next_order = self.create("next-pro", "pro_5x")
        gateway = SyntheticResourceGateway({"pro_5x"})

        command_id = "scan-with-starved-head"
        claimed = self.queue.schedule_next(gateway, command_id=command_id)

        self.assertEqual(value(claimed, "processing_order_ref"), "next-pro")
        self.assertEqual(value(claimed, "reservation_ref"), "opaque-reservation-1")
        self.assertEqual(value(claimed, "resource_ref"), "opaque-resource-1")
        self.assertEqual(value(self.queue.get_order("head-plus"), "status"), "waiting_resource")
        self.assertIsNone(value(self.queue.get_order("head-plus"), "reservation_ref"))
        self.assertIsNone(value(self.queue.get_order("head-plus"), "resource_ref"))
        self.assertEqual(value(self.queue.get_order("next-pro"), "status"), "processing")
        self.assertLess(value(head, "dispatch_seq"), value(next_order, "dispatch_seq"))
        self.assertEqual(
            [request["category"] for request in gateway.requests],
            ["plus", "pro_5x"],
        )
        resource_request_ids = [
            request["request_id"] for request in gateway.requests
        ]
        self.assertEqual(len(set(resource_request_ids)), 2)
        self.assertNotIn(command_id, resource_request_ids)
        self.assertEqual(
            self.queue.get_order("head-plus").resource_request_id,
            resource_request_ids[0],
        )
        self.assertEqual(claimed.resource_request_id, resource_request_ids[1])
        for request in gateway.requests:
            SyntheticResourceGateway.assert_resource_request_shape(request)
        wait_event = next(
            event
            for event in self.queue.audit_events("head-plus")
            if value(event, "action") == "resource_unavailable"
        )
        self.assertEqual(
            value(wait_event, "details")["reason_code"],
            RESERVATION_WAITING_REASON,
        )

    def test_restore_uses_current_dispatch_order_after_admin_requeue(self) -> None:
        first = self.create("original-first", "plus")
        second = self.create("current-first", "plus")
        original_first_seq = value(first, "original_global_seq")

        moved = self.queue.requeue_order("original-first", "move-original-first-to-tail")
        self.assertEqual(value(moved, "original_global_seq"), original_first_seq)
        self.assertGreater(value(moved, "dispatch_seq"), value(second, "dispatch_seq"))

        unavailable = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(unavailable, "mark-both-waiting"))
        self.assertEqual(value(self.queue.get_order("original-first"), "status"), "waiting_resource")
        self.assertEqual(value(self.queue.get_order("current-first"), "status"), "waiting_resource")

        moved_dispatch = value(self.queue.get_order("original-first"), "dispatch_seq")
        current_dispatch = value(self.queue.get_order("current-first"), "dispatch_seq")
        current_resource_request = self.queue.get_order(
            "current-first"
        ).resource_request_id
        self.queue.restore_category("plus", "plus-resource-restored")

        self.assertEqual(value(self.queue.get_order("original-first"), "dispatch_seq"), moved_dispatch)
        self.assertEqual(value(self.queue.get_order("current-first"), "dispatch_seq"), current_dispatch)

        unavailable.set_available("plus")
        claimed = self.queue.schedule_next(unavailable, "claim-after-restore")
        self.assertEqual(value(claimed, "processing_order_ref"), "current-first")
        self.assertEqual(claimed.resource_request_id, current_resource_request)
        self.assertEqual(
            unavailable.requests[-1]["request_id"], current_resource_request
        )

    def test_waiting_manual_requeue_rotates_resource_request_id(self) -> None:
        self.create("manual-waiting", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(
            self.queue.schedule_next(gateway, "initial-wait-command")
        )
        waiting = self.queue.get_order("manual-waiting")
        original_dispatch = waiting.dispatch_seq
        original_resource_request = waiting.resource_request_id
        self.assertIsNotNone(original_resource_request)

        moved = self.queue.requeue_order(
            "manual-waiting", "manual-tail-command", gateway
        )
        self.assertGreater(moved.dispatch_seq, original_dispatch)
        self.assertIsNotNone(moved.resource_request_id)
        self.assertNotEqual(moved.resource_request_id, original_resource_request)
        self.assertEqual(
            gateway.retirements,
            [
                {
                    "processing_order_ref": "manual-waiting",
                    "category": "plus",
                    "dispatch_seq": original_dispatch,
                    "request_id": original_resource_request,
                    "reason_code": RETIRE_REASON_MANUAL_REQUEUE,
                }
            ],
        )

        gateway.set_available("plus")
        claimed = self.queue.schedule_next(
            gateway, "schedule-after-manual-tail"
        )
        self.assertEqual(claimed.processing_order_ref, "manual-waiting")
        self.assertEqual(claimed.resource_request_id, moved.resource_request_id)
        self.assertEqual(
            gateway.requests[-1]["request_id"], claimed.resource_request_id
        )

    def test_waiting_manual_requeue_replay_does_not_retire_or_allocate_twice(self) -> None:
        self.create("manual-requeue-replay", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(
            self.queue.schedule_next(gateway, "bind-before-requeue-replay")
        )
        waiting = self.queue.get_order("manual-requeue-replay")

        moved_once = self.queue.requeue_order(
            "manual-requeue-replay", "same-manual-requeue", gateway
        )
        moved_twice = self.queue.requeue_order(
            "manual-requeue-replay", "same-manual-requeue", gateway
        )

        self.assertEqual(moved_once, moved_twice)
        self.assertEqual(len(gateway.retirements), 1)
        self.assertGreater(moved_once.dispatch_seq, waiting.dispatch_seq)
        self.assertNotEqual(
            moved_once.resource_request_id, waiting.resource_request_id
        )
        self.assertEqual(
            sum(
                event.command_id == "same-manual-requeue"
                for event in self.queue.audit_events("manual-requeue-replay")
            ),
            1,
        )

    def test_retire_success_then_local_failure_fails_closed_with_old_identity(self) -> None:
        self.create("retired-before-local-failure", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(
            self.queue.schedule_next(gateway, "bind-before-local-failure")
        )
        waiting = self.queue.get_order("retired-before-local-failure")
        assert waiting.resource_request_id is not None

        with mock.patch.object(
            self.queue,
            "_allocate_sequence",
            side_effect=sqlite3.OperationalError("synthetic requeue allocation failure"),
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic requeue allocation failure"
            ):
                self.queue.requeue_order(
                    "retired-before-local-failure",
                    "retire-then-local-failure",
                    gateway,
                )

        failed_closed = self.queue.get_order("retired-before-local-failure")
        self.assertEqual(failed_closed.status, "manual_required")
        self.assertEqual(failed_closed.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(
            failed_closed.resource_request_id, waiting.resource_request_id
        )
        self.assertEqual(len(gateway.retirements), 1)
        failure = next(
            event
            for event in self.queue.audit_events("retired-before-local-failure")
            if event.action == "resource_compensation_failed_closed"
        )
        self.assertEqual(failure.details["reason_code"], REQUEST_RETIRED)

    def test_retire_success_then_commit_failure_fails_closed_with_old_identity(self) -> None:
        self.create("retired-before-commit-failure", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(
            self.queue.schedule_next(gateway, "bind-before-requeue-commit-failure")
        )
        waiting = self.queue.get_order("retired-before-commit-failure")
        assert waiting.resource_request_id is not None
        CommitFailConnection.fail_next_commit = True

        def new_connection() -> sqlite3.Connection:
            connection = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
                factory=CommitFailConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            return connection

        with mock.patch.object(
            self.queue, "_new_connection", side_effect=new_connection
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic commit failure"
            ):
                self.queue.requeue_order(
                    "retired-before-commit-failure",
                    "retire-then-commit-failure",
                    gateway,
                )

        failed_closed = self.queue.get_order("retired-before-commit-failure")
        self.assertEqual(failed_closed.status, "manual_required")
        self.assertEqual(failed_closed.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(
            failed_closed.resource_request_id, waiting.resource_request_id
        )
        self.assertEqual(len(gateway.retirements), 1)
        failure = next(
            event
            for event in self.queue.audit_events("retired-before-commit-failure")
            if event.action == "resource_compensation_failed_closed"
        )
        self.assertEqual(failure.details["reason_code"], REQUEST_RETIRED)

    def test_retire_timeout_rolls_back_and_same_command_can_retry(self) -> None:
        self.create("retire-timeout", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(gateway, "bind-before-timeout"))
        waiting = self.queue.get_order("retire-timeout")

        with mock.patch.object(
            gateway,
            "retire",
            side_effect=TimeoutError("synthetic retire timeout"),
        ) as retire:
            with self.assertRaisesRegex(TimeoutError, "synthetic retire timeout"):
                self.queue.requeue_order(
                    "retire-timeout", "retire-timeout-command", gateway
                )

        self.assertEqual(retire.call_count, 1)
        unchanged = self.queue.get_order("retire-timeout")
        self.assertEqual(unchanged.status, "waiting_resource")
        self.assertEqual(unchanged.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(
            unchanged.resource_request_id, waiting.resource_request_id
        )
        moved = self.queue.requeue_order(
            "retire-timeout", "retire-timeout-command", gateway
        )
        self.assertGreater(moved.dispatch_seq, waiting.dispatch_seq)
        self.assertNotEqual(moved.resource_request_id, waiting.resource_request_id)
        self.assertEqual(len(gateway.retirements), 1)

    def test_non_exact_retire_response_rolls_back_and_can_retry(self) -> None:
        self.create("retire-malformed", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(gateway, "bind-before-malformed"))
        waiting = self.queue.get_order("retire-malformed")
        non_exact = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": RESERVATION_WAITING_REASON,
        }

        with mock.patch.object(gateway, "retire", return_value=non_exact):
            with self.assertRaises(ReservationProtocolError):
                self.queue.requeue_order(
                    "retire-malformed", "retire-malformed-command", gateway
                )

        unchanged = self.queue.get_order("retire-malformed")
        self.assertEqual(unchanged.status, "waiting_resource")
        self.assertEqual(unchanged.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(
            unchanged.resource_request_id, waiting.resource_request_id
        )
        moved = self.queue.requeue_order(
            "retire-malformed", "retire-malformed-command", gateway
        )
        self.assertGreater(moved.dispatch_seq, waiting.dispatch_seq)
        self.assertNotEqual(moved.resource_request_id, waiting.resource_request_id)
        self.assertEqual(len(gateway.retirements), 1)

    def test_retired_and_superseded_bindings_are_distinct_and_scan_continues(self) -> None:
        self.create("retired-head", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(gateway, "bind-retired-head"))
        retired = self.queue.get_order("retired-head")
        assert retired.resource_request_id is not None
        retired_payload = ResourceRetireRequest(
            processing_order_ref=retired.processing_order_ref,
            category=retired.category,
            dispatch_seq=retired.dispatch_seq,
            request_id=retired.resource_request_id,
        ).to_payload()
        self.assertEqual(
            gateway.retire(retired_payload),
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REQUEST_RETIRED,
            },
        )

        self.create("superseded-head", "plus")
        self.create("claimable-tail", "plus")
        self.queue.restore_category("plus", "restore-retired-head")
        gateway.set_order_superseded("superseded-head")
        gateway.set_available("plus")

        claimed = self.queue.schedule_next(gateway, "scan-stale-bindings")

        self.assertEqual(claimed.processing_order_ref, "claimable-tail")
        self.assertEqual(
            self.queue.get_order("retired-head").status, "manual_required"
        )
        self.assertEqual(
            self.queue.get_order("superseded-head").status, "manual_required"
        )
        retired_event = next(
            event
            for event in self.queue.audit_events("retired-head")
            if event.action == "resource_request_retired"
        )
        superseded_event = next(
            event
            for event in self.queue.audit_events("superseded-head")
            if event.action == "resource_request_superseded"
        )
        self.assertEqual(retired_event.details["reason_code"], REQUEST_RETIRED)
        self.assertEqual(
            superseded_event.details["reason_code"], REQUEST_SUPERSEDED
        )

    def test_restored_bound_order_cannot_be_manually_requeued(self) -> None:
        self.create("restored-bound", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(gateway, "bind-before-restore"))
        self.queue.restore_category("plus", "restore-bound-order")

        with self.assertRaises(InvalidTransition):
            self.queue.requeue_order(
                "restored-bound", "forbidden-restored-requeue", gateway
            )
        self.assertEqual(len(gateway.retirements), 0)

    def test_restore_does_not_preempt_processing_order(self) -> None:
        processing = self.create("already-processing", "pro_5x")
        waiting = self.create("waiting-plus", "plus")
        gateway = SyntheticResourceGateway({"pro_5x"})

        first_claim = self.queue.schedule_next(gateway, "claim-pro-before-restore")
        self.assertEqual(value(first_claim, "processing_order_ref"), "already-processing")
        self.assertIsNone(self.queue.schedule_next(gateway, "mark-plus-waiting"))
        waiting_dispatch = value(self.queue.get_order("waiting-plus"), "dispatch_seq")

        self.queue.restore_category("plus", "restore-with-active-processing")

        self.assertEqual(value(self.queue.get_order("already-processing"), "status"), "processing")
        restored = self.queue.get_order("waiting-plus")
        self.assertEqual(value(restored, "status"), "queued")
        self.assertEqual(value(restored, "dispatch_seq"), waiting_dispatch)
        self.assertLess(value(processing, "dispatch_seq"), value(waiting, "dispatch_seq"))

    def test_admin_requeue_moves_to_tail_and_preserves_original_for_audit(self) -> None:
        target = self.create("admin-target", "plus")
        follower = self.create("follower", "pro_20x")
        original = value(target, "original_global_seq")

        moved = self.queue.requeue_order("admin-target", "admin-requeue-once")

        self.assertEqual(value(moved, "status"), "queued")
        self.assertEqual(value(moved, "original_global_seq"), original)
        self.assertGreater(value(moved, "dispatch_seq"), value(follower, "dispatch_seq"))

        events = self.queue.audit_events("admin-target")
        event = next(
            item for item in events if value(item, "command_id") == "admin-requeue-once"
        )
        self.assertEqual(value(event, "original_global_seq"), original)
        self.assertEqual(value(event, "dispatch_seq"), value(moved, "dispatch_seq"))

    def test_create_claim_result_and_requeue_are_idempotent(self) -> None:
        created_once = self.queue.create_order("idempotent", "plus", "create-same")
        created_twice = self.queue.create_order("idempotent", "plus", "create-same")
        self.assertEqual(
            value(created_once, "processing_order_ref"),
            value(created_twice, "processing_order_ref"),
        )
        self.assertEqual(len(self.queue.list_orders()), 1)

        moved_once = self.queue.requeue_order("idempotent", "requeue-same")
        moved_twice = self.queue.requeue_order("idempotent", "requeue-same")
        self.assertEqual(value(moved_once, "dispatch_seq"), value(moved_twice, "dispatch_seq"))

        gateway = SyntheticResourceGateway({"plus"})
        claimed_once = self.queue.schedule_next(gateway, "claim-same")
        claimed_twice = self.queue.schedule_next(gateway, "claim-same")
        self.assertEqual(
            value(claimed_once, "processing_order_ref"),
            value(claimed_twice, "processing_order_ref"),
        )
        self.assertEqual(value(claimed_twice, "status"), "processing")

        completed_once = self.queue.record_result("idempotent", "completed", "result-same")
        completed_twice = self.queue.record_result("idempotent", "completed", "result-same")
        self.assertEqual(value(completed_once, "status"), "completed")
        self.assertEqual(value(completed_twice, "status"), "completed")

        events = self.queue.audit_events("idempotent")
        for command_id in ("create-same", "requeue-same", "claim-same", "result-same"):
            self.assertEqual(
                sum(value(event, "command_id") == command_id for event in events),
                1,
                command_id,
            )

    def test_state_vocabulary_transitions_and_audit(self) -> None:
        paused = self.create("paused-order", "plus")
        paused = self.queue.pause_order("paused-order", "pause-request")
        self.assertEqual(value(paused, "status"), "paused")

        cancelled = self.create("cancelled-order", "pro_5x")
        cancelled = self.queue.cancel_order("cancelled-order", "cancel-request")
        self.assertEqual(value(cancelled, "status"), "cancelled")

        gateway = SyntheticResourceGateway(ALLOWED_CATEGORIES)
        for ref, result_status in (
            ("manual-order", "manual_required"),
            ("completed-order", "completed"),
            ("failed-order", "failed"),
        ):
            self.create(ref, "pro_20x")
            claimed = self.queue.schedule_next(gateway, f"claim-{ref}")
            self.assertEqual(value(claimed, "processing_order_ref"), ref)
            result = self.queue.record_result(ref, result_status, f"result-{ref}")
            self.assertEqual(value(result, "status"), result_status)

        observed = {value(order, "status") for order in self.queue.list_orders()}
        self.assertTrue(
            {"paused", "cancelled", "manual_required", "completed", "failed"}.issubset(
                observed
            )
        )

        pause_events = self.queue.audit_events("paused-order")
        self.assertIn(
            ("queued", "paused", "pause-request"),
            [
                (
                    value(event, "from_status"),
                    value(event, "to_status"),
                    value(event, "command_id"),
                )
                for event in pause_events
            ],
        )

    def test_category_pages_are_filters_over_one_order_collection(self) -> None:
        expected: dict[str, set[str]] = {
            "plus": {"plus-a", "plus-b"},
            "pro_5x": {"pro-5x-a"},
            "pro_20x": {"pro-20x-a"},
        }
        for category, refs in expected.items():
            for ref in refs:
                self.create(ref, category)

        all_orders = self.queue.list_orders()
        self.assertEqual(len(all_orders), 4)
        for category, refs in expected.items():
            filtered = self.queue.list_orders(category=category)
            self.assertEqual(
                {value(order, "processing_order_ref") for order in filtered}, refs
            )

        connection = sqlite3.connect(self.db_path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertFalse(
            {"plus_orders", "pro_5x_orders", "pro_20x_orders"}.intersection(tables)
        )

    def test_dispatch_query_exposes_only_queued_and_waiting(self) -> None:
        self.create("queued-visible", "plus")
        self.create("waiting-visible", "pro_5x")
        self.create("processing-hidden", "pro_20x")
        gateway = SyntheticResourceGateway({"pro_20x"})
        self.assertIsNotNone(self.queue.schedule_next(gateway, "create-mixed-statuses"))

        visible = self.queue.list_dispatch_queue()
        visible_statuses = {value(order, "status") for order in visible}
        visible_refs = {value(order, "processing_order_ref") for order in visible}
        self.assertLessEqual(visible_statuses, {"queued", "waiting_resource"})
        self.assertIn("queued-visible", visible_refs)
        self.assertIn("waiting-visible", visible_refs)
        self.assertNotIn("processing-hidden", visible_refs)

    def test_customer_projection_hides_resource_waiting_state(self) -> None:
        self.create("customer-waiting", "plus")
        gateway = SyntheticResourceGateway()
        self.assertIsNone(self.queue.schedule_next(gateway, "make-customer-wait"))
        self.assertEqual(
            value(self.queue.get_order("customer-waiting"), "status"),
            "waiting_resource",
        )

        projection = self.queue.customer_projection("customer-waiting")
        self.assertEqual(value(projection, "status"), "processing")


if __name__ == "__main__":
    unittest.main()
