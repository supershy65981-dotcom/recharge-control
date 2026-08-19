from __future__ import annotations

import queue
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import fields
from pathlib import Path

from card_pool_domain import (
    DECISION_RESERVED,
    DECISION_WAITING_RESOURCE,
    ERROR_DOMAIN_ERROR,
    ERROR_IDEMPOTENCY_CONFLICT,
    ERROR_INVALID_REQUEST,
    ERROR_INVALID_RESERVATION_STATE,
    ERROR_REQUEST_RETIRED,
    ERROR_REQUEST_SUPERSEDED,
    ERROR_RESERVATION_MISMATCH,
    REASON_MANUAL_REQUEUE,
    REASON_NO_ELIGIBLE_RESOURCE,
    CardPoolDomain,
    OrderResourceAdapter,
    ReservationDecision,
    ResourceContractError,
    ResourceRequest,
)


TEST_DIRECTORY = Path(__file__).resolve().parent


class CommitFailOnceConnection:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.inner = connection
        self.fail_commit_once = False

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
        if sql.strip().upper() == "COMMIT" and self.fail_commit_once:
            self.fail_commit_once = False
            raise sqlite3.OperationalError("synthetic adapter commit failure")
        return self.inner.execute(sql, *args, **kwargs)


class OrderResourceAdapterIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = CardPoolDomain.open(":memory:")
        self.adapter = OrderResourceAdapter(self.domain)

    def tearDown(self) -> None:
        self.domain.close()

    @staticmethod
    def request(suffix: str, *, category: str = "plus", dispatch_seq: int = 1):
        return ResourceRequest(
            processing_order_ref=f"processing-adapter-{suffix}",
            category=category,
            dispatch_seq=dispatch_seq,
            request_id=f"request-adapter-{suffix}",
        )

    def register_eligible(self, resource_ref: str = "internal-resource-marker"):
        return self.domain.register_card(
            resource_ref,
            pool_name="plus",
            balance_status="ok",
            balance_minor=100,
            max_success=10,
            failure_limit=10,
            actor="synthetic-test",
            reason="adapter integration fixture",
        )

    def test_waiting_resource_is_a_normal_two_status_decision(self) -> None:
        request = self.request("waiting")
        decision = self.adapter.reserve(request)

        self.assertEqual(decision.status, DECISION_WAITING_RESOURCE)
        self.assertEqual(decision.reason_code, REASON_NO_ELIGIBLE_RESOURCE)
        self.assertIsNone(decision.reservation_ref)
        self.assertIsNone(decision.resource_ref)
        self.assertIn(
            decision.status, {DECISION_RESERVED, DECISION_WAITING_RESOURCE}
        )

    def test_success_and_idempotent_replay_use_exactly_four_fields(self) -> None:
        self.assertEqual(
            [field.name for field in fields(ResourceRequest)],
            ["processing_order_ref", "category", "dispatch_seq", "request_id"],
        )
        self.assertEqual(
            [field.name for field in fields(ReservationDecision)],
            ["status", "reservation_ref", "resource_ref", "reason_code"],
        )
        internal = self.register_eligible()
        request = self.request("success", dispatch_seq=7)

        first = self.adapter.reserve(request)
        replay = self.adapter.reserve(request)

        self.assertEqual(first.status, DECISION_RESERVED)
        self.assertEqual(replay.status, DECISION_RESERVED)
        self.assertEqual(first, replay)
        self.assertIsNone(first.reason_code)
        self.assertTrue(first.reservation_ref.startswith("reservation_"))
        self.assertTrue(first.resource_ref.startswith("resource_"))
        self.assertNotEqual(first.resource_ref, internal.resource_ref)
        for opaque_ref in (first.reservation_ref, first.resource_ref):
            self.assertNotIn(request.processing_order_ref, opaque_ref)
            self.assertNotIn(request.request_id, opaque_ref)
            self.assertNotIn(internal.resource_ref, opaque_ref)

        counts = self.domain.connection.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM reservations),
              (SELECT COUNT(*) FROM opaque_reservation_refs),
              (SELECT COUNT(*) FROM opaque_card_refs)
            """
        ).fetchone()
        self.assertEqual(tuple(counts), (1, 1, 1))

    def test_waiting_request_binds_all_four_fields_before_resource_exists(self) -> None:
        request = self.request("binding", dispatch_seq=11)
        waiting = self.adapter.reserve(request)
        self.assertEqual(waiting.status, DECISION_WAITING_RESOURCE)

        changed = ResourceRequest(
            processing_order_ref=request.processing_order_ref,
            category=request.category,
            dispatch_seq=12,
            request_id=request.request_id,
        )
        with self.assertRaises(ResourceContractError) as changed_error:
            self.adapter.reserve(changed)
        self.assertEqual(
            changed_error.exception.reason_code, ERROR_IDEMPOTENCY_CONFLICT
        )

        self.register_eligible("internal-resource-after-wait")
        reserved = self.adapter.reserve(request)
        self.assertEqual(reserved.status, DECISION_RESERVED)

    def test_waiting_request_cannot_be_requeued_with_a_new_request_id(self) -> None:
        original = self.request("requeue", dispatch_seq=11)
        self.assertEqual(
            self.adapter.reserve(original).status, DECISION_WAITING_RESOURCE
        )
        requeue = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-requeue-new",
        )
        with self.assertRaises(ResourceContractError) as mismatch:
            self.adapter.reserve(requeue)
        self.assertEqual(mismatch.exception.reason_code, ERROR_RESERVATION_MISMATCH)
        binding = self.domain.connection.execute(
            """
            SELECT request_id, state FROM resource_request_bindings
            WHERE processing_order_ref = ?
            """,
            (original.processing_order_ref,),
        ).fetchone()
        self.assertEqual(tuple(binding), (original.request_id, "active_waiting"))

    def test_manual_retire_allows_one_new_dispatch_and_terminal_replay(self) -> None:
        original = self.request("manual-retire", dispatch_seq=11)
        waiting = self.adapter.reserve(original)
        self.assertEqual(waiting.reason_code, REASON_NO_ELIGIBLE_RESOURCE)

        retired = self.adapter.retire(original, REASON_MANUAL_REQUEUE)
        self.assertEqual(
            retired,
            ReservationDecision(
                status=DECISION_WAITING_RESOURCE,
                reservation_ref=None,
                resource_ref=None,
                reason_code=ERROR_REQUEST_RETIRED,
            ),
        )
        self.assertEqual(
            self.adapter.retire(original, REASON_MANUAL_REQUEUE), retired
        )

        before = self.domain.connection.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM reservations),
              (SELECT COUNT(*) FROM domain_events),
              (SELECT COUNT(*) FROM resource_request_bindings)
            """
        ).fetchone()
        self.assertEqual(self.adapter.reserve(original), retired)
        after = self.domain.connection.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM reservations),
              (SELECT COUNT(*) FROM domain_events),
              (SELECT COUNT(*) FROM resource_request_bindings)
            """
        ).fetchone()
        self.assertEqual(tuple(after), tuple(before))

        with self.assertRaises(ResourceContractError) as retired_release:
            self.adapter.release(original, "reservation_terminal_replay_marker")
        self.assertEqual(
            retired_release.exception.reason_code, ERROR_REQUEST_RETIRED
        )

        same_dispatch = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-manual-retire-same-dispatch",
        )
        with self.assertRaises(ResourceContractError) as same_dispatch_error:
            self.adapter.reserve(same_dispatch)
        self.assertEqual(
            same_dispatch_error.exception.reason_code, ERROR_RESERVATION_MISMATCH
        )

        wrong_category = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category="pro_5x",
            dispatch_seq=12,
            request_id="request-adapter-manual-retire-wrong-category",
        )
        with self.assertRaises(ResourceContractError) as category_error:
            self.adapter.reserve(wrong_category)
        self.assertEqual(
            category_error.exception.reason_code, ERROR_RESERVATION_MISMATCH
        )

        replacement = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=12,
            request_id="request-adapter-manual-retire-replacement",
        )
        replacement_waiting = self.adapter.reserve(replacement)
        self.assertEqual(
            replacement_waiting.reason_code, REASON_NO_ELIGIBLE_RESOURCE
        )
        rows = {
            row["request_id"]: row
            for row in self.domain.connection.execute(
                """
                SELECT * FROM resource_request_bindings
                WHERE processing_order_ref = ?
                """,
                (original.processing_order_ref,),
            )
        }
        self.assertEqual(rows[original.request_id]["state"], "retired")
        self.assertEqual(
            rows[original.request_id]["retired_reason"], REASON_MANUAL_REQUEUE
        )
        self.assertEqual(
            rows[original.request_id]["retired_successor_request_id"],
            replacement.request_id,
        )
        self.assertEqual(rows[replacement.request_id]["state"], "active_waiting")
        with self.assertRaises(sqlite3.IntegrityError):
            self.domain.connection.execute(
                """
                UPDATE resource_request_bindings
                SET retired_successor_request_id = NULL
                WHERE request_id = ?
                """,
                (original.request_id,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.domain.connection.execute(
                """
                UPDATE resource_request_bindings
                SET retired_at = '2099-01-01T00:00:00Z'
                WHERE request_id = ?
                """,
                (original.request_id,),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.domain.connection.execute(
                "DELETE FROM resource_request_bindings WHERE request_id = ?",
                (original.request_id,),
            )

    def test_manual_retire_rejects_any_order_reservation_history(self) -> None:
        self.register_eligible("internal-manual-retire-history")
        original = self.request("manual-retire-history", dispatch_seq=14)
        reserved = self.adapter.reserve(original)
        with self.assertRaises(ResourceContractError) as reserved_error:
            self.adapter.retire(original, REASON_MANUAL_REQUEUE)
        self.assertEqual(
            reserved_error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )

        self.adapter.release(original, reserved.reservation_ref)
        card_id = self.domain.connection.execute(
            "SELECT card_id FROM reservations WHERE request_id = ?",
            (original.request_id,),
        ).fetchone()[0]
        self.domain.update_balance(card_id, status="error")
        replacement = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-manual-retire-history-replacement",
        )
        self.assertEqual(
            self.adapter.reserve(replacement).reason_code,
            REASON_NO_ELIGIBLE_RESOURCE,
        )
        with self.assertRaises(ResourceContractError) as history_error:
            self.adapter.retire(replacement, REASON_MANUAL_REQUEUE)
        self.assertEqual(
            history_error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )
        binding = self.domain.connection.execute(
            "SELECT state FROM resource_request_bindings WHERE request_id = ?",
            (replacement.request_id,),
        ).fetchone()
        self.assertEqual(binding["state"], "active_waiting")

    def test_release_allows_one_atomic_request_rotation_and_old_replay_fails(self) -> None:
        self.register_eligible("internal-resource-after-compensation")
        original = self.request("compensated", dispatch_seq=11)
        first = self.adapter.reserve(original)
        self.assertEqual(first.status, DECISION_RESERVED)

        before_release = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-before-release",
        )
        with self.assertRaises(ResourceContractError) as active_error:
            self.adapter.reserve(before_release)
        self.assertEqual(
            active_error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )

        self.assertIsNone(self.adapter.release(original, first.reservation_ref))
        rotated = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-compensated-new",
        )
        second = self.adapter.reserve(rotated)
        self.assertEqual(second.status, DECISION_RESERVED)
        self.assertNotEqual(second.reservation_ref, first.reservation_ref)
        self.assertEqual(
            self.domain.connection.execute(
                "SELECT COUNT(*) FROM reservations"
            ).fetchone()[0],
            2,
        )
        states = {
            row["request_id"]: row["state"]
            for row in self.domain.connection.execute(
                """
                SELECT request_id, state FROM resource_request_bindings
                WHERE processing_order_ref = ?
                """,
                (original.processing_order_ref,),
            )
        }
        self.assertEqual(states[original.request_id], "superseded")
        self.assertEqual(states[rotated.request_id], "reserved")
        superseded = self.adapter.reserve(original)
        self.assertEqual(
            superseded,
            ReservationDecision(
                status=DECISION_WAITING_RESOURCE,
                reservation_ref=None,
                resource_ref=None,
                reason_code=ERROR_REQUEST_SUPERSEDED,
            ),
        )

    def test_occupied_card_blocks_rotation_after_release(self) -> None:
        card = self.register_eligible("internal-occupied-after-release")
        original = self.request("occupied-rotation", dispatch_seq=21)
        first = self.adapter.reserve(original)
        self.domain.set_occupied(
            card.id,
            True,
            actor="synthetic-test",
            reason="synthetic post-reservation occupancy",
        )
        self.adapter.release(original, first.reservation_ref)
        rotated = ResourceRequest(
            processing_order_ref=original.processing_order_ref,
            category=original.category,
            dispatch_seq=original.dispatch_seq,
            request_id="request-adapter-occupied-rotation-new",
        )
        with self.assertRaises(ResourceContractError) as blocked:
            self.adapter.reserve(rotated)
        self.assertEqual(blocked.exception.reason_code, ERROR_INVALID_RESERVATION_STATE)
        self.domain.set_occupied(
            card.id,
            False,
            actor="synthetic-test",
            reason="synthetic occupancy cleared",
        )
        self.assertEqual(self.adapter.reserve(rotated).status, DECISION_RESERVED)

    def test_balance_and_limit_shortages_share_the_wait_reason(self) -> None:
        self.domain.set_minimum_balance(
            "pro_5x", 100, actor="synthetic-test", reason="adapter floor"
        )
        self.domain.register_card(
            "internal-balance-error",
            pool_name="plus",
            balance_status="error",
            balance_minor=None,
            max_success=10,
            failure_limit=10,
            actor="synthetic-test",
            reason="adapter integration fixture",
        )
        self.domain.register_card(
            "internal-low-balance",
            pool_name="pro_5x",
            balance_status="ok",
            balance_minor=99,
            max_success=10,
            failure_limit=10,
            actor="synthetic-test",
            reason="adapter integration fixture",
        )
        self.domain.register_card(
            "internal-limit-paused",
            pool_name="pro_20x",
            balance_status="ok",
            balance_minor=100,
            max_success=0,
            failure_limit=10,
            actor="synthetic-test",
            reason="adapter integration fixture",
        )

        for suffix, category in (
            ("balance-error", "plus"),
            ("low-balance", "pro_5x"),
            ("limit", "pro_20x"),
        ):
            with self.subTest(category=category):
                decision = self.adapter.reserve(
                    self.request(suffix, category=category)
                )
                self.assertEqual(decision.status, DECISION_WAITING_RESOURCE)
                self.assertEqual(
                    decision.reason_code, REASON_NO_ELIGIBLE_RESOURCE
                )

    def test_release_validates_binding_and_is_idempotent_with_no_status(self) -> None:
        self.register_eligible("internal-release-resource")
        request = self.request("release")
        decision = self.adapter.reserve(request)

        wrong_request = ResourceRequest(
            processing_order_ref=request.processing_order_ref,
            category=request.category,
            dispatch_seq=request.dispatch_seq + 1,
            request_id=request.request_id,
        )
        with self.assertRaises(ResourceContractError) as mismatch:
            self.adapter.release(wrong_request, decision.reservation_ref)
        self.assertEqual(
            mismatch.exception.reason_code, ERROR_RESERVATION_MISMATCH
        )
        self.assertIsNone(self.adapter.release(request, decision.reservation_ref))
        self.assertIsNone(self.adapter.release(request, decision.reservation_ref))
        self.assertEqual(
            self.domain.get_reservation(request.request_id).status, "released"
        )

    def test_pending_result_cannot_be_discarded_by_adapter_release(self) -> None:
        self.register_eligible("internal-pending-resource")
        request = self.request("pending")
        decision = self.adapter.reserve(request)
        self.domain.mark_pending_result(
            processing_order_ref=request.processing_order_ref,
            request_id=request.request_id,
        )
        with self.assertRaises(ResourceContractError) as error:
            self.adapter.release(request, decision.reservation_ref)
        self.assertEqual(
            error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )

    def test_completed_result_cannot_be_released_or_rotated(self) -> None:
        self.register_eligible("internal-completed-resource")
        request = self.request("completed", dispatch_seq=23)
        decision = self.adapter.reserve(request)
        self.domain.record_result(
            processing_order_ref=request.processing_order_ref,
            request_id=request.request_id,
            outcome="success",
        )

        with self.assertRaises(ResourceContractError) as release_error:
            self.adapter.release(request, decision.reservation_ref)
        self.assertEqual(
            release_error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )
        binding = self.domain.connection.execute(
            "SELECT state FROM resource_request_bindings WHERE request_id = ?",
            (request.request_id,),
        ).fetchone()
        self.assertEqual(binding["state"], "reserved")

        rotated = ResourceRequest(
            processing_order_ref=request.processing_order_ref,
            category=request.category,
            dispatch_seq=request.dispatch_seq,
            request_id="request-adapter-completed-new",
        )
        with self.assertRaises(ResourceContractError) as rotation_error:
            self.adapter.reserve(rotated)
        self.assertEqual(
            rotation_error.exception.reason_code, ERROR_INVALID_RESERVATION_STATE
        )
        self.assertEqual(
            self.domain.connection.execute(
                "SELECT COUNT(*) FROM reservations WHERE processing_order_ref = ?",
                (request.processing_order_ref,),
            ).fetchone()[0],
            1,
        )

    def test_reserve_internal_validation_and_sqlite_errors_are_domain_error(self) -> None:
        with CardPoolDomain.open(":memory:") as validation_domain:
            validation_domain._clock = lambda: ""
            adapter = OrderResourceAdapter(validation_domain)
            with self.assertRaises(ResourceContractError) as validation_error:
                adapter.reserve(self.request("internal-validation"))
            self.assertEqual(
                validation_error.exception.reason_code, ERROR_DOMAIN_ERROR
            )

        with CardPoolDomain.open(":memory:") as persistence_domain:
            persistence_domain.connection.execute(
                "DROP TABLE resource_request_bindings"
            )
            adapter = OrderResourceAdapter(persistence_domain)
            with self.assertRaises(ResourceContractError) as persistence_error:
                adapter.reserve(self.request("sqlite-reserve"))
            self.assertEqual(
                persistence_error.exception.reason_code, ERROR_DOMAIN_ERROR
            )

        with CardPoolDomain.open(":memory:") as runtime_domain:
            adapter = OrderResourceAdapter(runtime_domain)

            def fail_reservation(**_kwargs):
                raise RuntimeError("synthetic internal reservation failure")

            runtime_domain._reserve_in_transaction = fail_reservation
            with self.assertRaises(ResourceContractError) as runtime_error:
                adapter.reserve(self.request("runtime-reserve"))
            self.assertEqual(runtime_error.exception.reason_code, ERROR_DOMAIN_ERROR)
            self.assertFalse(runtime_domain.connection.in_transaction)
            self.assertEqual(
                runtime_domain.connection.execute(
                    "SELECT COUNT(*) FROM resource_request_bindings"
                ).fetchone()[0],
                0,
            )

        raw = sqlite3.connect(":memory:", isolation_level=None)
        connection = CommitFailOnceConnection(raw)
        commit_domain = CardPoolDomain(connection)
        try:
            commit_domain.apply_migrations()
            adapter = OrderResourceAdapter(commit_domain)
            request = self.request("commit-failure")
            connection.fail_commit_once = True
            with self.assertRaises(ResourceContractError) as commit_error:
                adapter.reserve(request)
            self.assertEqual(commit_error.exception.reason_code, ERROR_DOMAIN_ERROR)
            self.assertFalse(raw.in_transaction)
            self.assertEqual(
                raw.execute("SELECT COUNT(*) FROM resource_request_bindings").fetchone()[0],
                0,
            )
            self.assertEqual(adapter.reserve(request).status, DECISION_WAITING_RESOURCE)
        finally:
            raw.close()

    def test_release_internal_validation_and_sqlite_errors_are_domain_error(self) -> None:
        with CardPoolDomain.open(":memory:") as validation_domain:
            adapter = OrderResourceAdapter(validation_domain)
            validation_domain.register_card(
                "internal-release-validation",
                pool_name="plus",
                balance_status="ok",
                balance_minor=100,
                max_use=10,
                failure_limit=10,
                actor="synthetic-test",
                reason="release validation fixture",
            )
            request = self.request("release-internal-validation")
            decision = adapter.reserve(request)
            validation_domain._clock = lambda: ""
            with self.assertRaises(ResourceContractError) as validation_error:
                adapter.release(request, decision.reservation_ref)
            self.assertEqual(
                validation_error.exception.reason_code, ERROR_DOMAIN_ERROR
            )

        with CardPoolDomain.open(":memory:") as persistence_domain:
            adapter = OrderResourceAdapter(persistence_domain)
            persistence_domain.register_card(
                "internal-release-persistence",
                pool_name="plus",
                balance_status="ok",
                balance_minor=100,
                max_use=10,
                failure_limit=10,
                actor="synthetic-test",
                reason="release persistence fixture",
            )
            request = self.request("release-sqlite")
            decision = adapter.reserve(request)
            persistence_domain.connection.execute(
                "DROP TABLE opaque_reservation_refs"
            )
            with self.assertRaises(ResourceContractError) as persistence_error:
                adapter.release(request, decision.reservation_ref)
            self.assertEqual(
                persistence_error.exception.reason_code, ERROR_DOMAIN_ERROR
            )

        with CardPoolDomain.open(":memory:") as runtime_domain:
            adapter = OrderResourceAdapter(runtime_domain)
            runtime_domain.register_card(
                "internal-release-runtime",
                pool_name="plus",
                balance_status="ok",
                balance_minor=100,
                max_use=10,
                failure_limit=10,
                actor="synthetic-test",
                reason="release runtime fixture",
            )
            request = self.request("release-runtime")
            decision = adapter.reserve(request)

            def fail_release(**_kwargs):
                raise RuntimeError("synthetic internal release failure")

            runtime_domain._release_in_transaction = fail_release
            with self.assertRaises(ResourceContractError) as runtime_error:
                adapter.release(request, decision.reservation_ref)
            self.assertEqual(runtime_error.exception.reason_code, ERROR_DOMAIN_ERROR)
            self.assertFalse(runtime_domain.connection.in_transaction)

    def test_request_type_is_strict_and_opaque_refs_survive_reopen(self) -> None:
        with self.assertRaises(ResourceContractError) as invalid:
            self.adapter.reserve(  # type: ignore[arg-type]
                {
                    "processing_order_ref": "processing-extra",
                    "category": "plus",
                    "dispatch_seq": 1,
                    "request_id": "request-extra",
                    "order_source": "mall",
                }
            )
        self.assertEqual(invalid.exception.reason_code, ERROR_INVALID_REQUEST)

        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "adapter-persistence.sqlite3"
            request = self.request("persistent")
            with CardPoolDomain.open(database) as first_domain:
                first_domain.register_card(
                    "internal-persistent-resource",
                    pool_name="plus",
                    balance_status="ok",
                    balance_minor=100,
                    max_success=10,
                    failure_limit=10,
                    actor="synthetic-test",
                    reason="adapter persistence fixture",
                )
                first = OrderResourceAdapter(first_domain).reserve(request)

            with CardPoolDomain.open(database) as reopened_domain:
                replay = OrderResourceAdapter(reopened_domain).reserve(request)
                self.assertEqual(replay, first)

    def test_wire_waiting_success_and_idempotent_replay(self) -> None:
        payload = {
            "processing_order_ref": "processing-wire",
            "category": "plus",
            "dispatch_seq": 29,
            "request_id": "request-wire",
        }
        waiting = self.adapter.reserve_payload(payload)
        self.assertEqual(
            waiting,
            {
                "status": DECISION_WAITING_RESOURCE,
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REASON_NO_ELIGIBLE_RESOURCE,
            },
        )

        self.register_eligible("internal-wire-resource")
        first = self.adapter.reserve_payload(payload)
        replay = self.adapter.reserve_payload(dict(payload))
        self.assertEqual(set(first), {
            "status",
            "reservation_ref",
            "resource_ref",
            "reason_code",
        })
        self.assertEqual(first["status"], DECISION_RESERVED)
        self.assertIsNone(first["reason_code"])
        self.assertEqual(replay, first)

        with self.assertRaises(ValueError):
            ReservationDecision(
                status=DECISION_RESERVED,
                reservation_ref="",
                resource_ref="resource_valid",
                reason_code=None,
            )
        with self.assertRaises(ValueError):
            ReservationDecision(
                status=DECISION_WAITING_RESOURCE,
                reservation_ref=None,
                resource_ref=None,
                reason_code=None,
            )

    def test_wire_rejects_missing_extra_and_wrong_type_fields(self) -> None:
        valid = {
            "processing_order_ref": "processing-wire-invalid",
            "category": "plus",
            "dispatch_seq": 3,
            "request_id": "request-wire-invalid",
        }
        invalid_payloads = [
            {key: value for key, value in valid.items() if key != "category"},
            {**valid, "order_source": "mall"},
            {**valid, "dispatch_seq": True},
            {**valid, "dispatch_seq": "3"},
            {**valid, "category": "public"},
            [valid],
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ResourceContractError) as error:
                    self.adapter.reserve_payload(payload)  # type: ignore[arg-type]
                self.assertEqual(error.exception.reason_code, ERROR_INVALID_REQUEST)

    def test_wire_retire_requires_five_fields_and_returns_terminal_decision(self) -> None:
        request_payload = {
            "processing_order_ref": "processing-wire-retire",
            "category": "plus",
            "dispatch_seq": 30,
            "request_id": "request-wire-retire",
        }
        self.assertEqual(
            self.adapter.reserve_payload(request_payload)["reason_code"],
            REASON_NO_ELIGIBLE_RESOURCE,
        )
        command = {**request_payload, "reason_code": REASON_MANUAL_REQUEUE}
        expected = {
            "status": DECISION_WAITING_RESOURCE,
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": ERROR_REQUEST_RETIRED,
        }
        self.assertEqual(self.adapter.retire_payload(command), expected)
        self.assertEqual(self.adapter.retire_payload(dict(command)), expected)
        self.assertEqual(self.adapter.reserve_payload(request_payload), expected)

        for invalid_payload in (
            request_payload,
            {**command, "reason_code": "OTHER"},
            {**command, "reason_code": None},
            {**command, "reservation_ref": "not-accepted"},
        ):
            with self.subTest(payload=invalid_payload):
                with self.assertRaises(ResourceContractError) as error:
                    self.adapter.retire_payload(invalid_payload)
                self.assertEqual(error.exception.reason_code, ERROR_INVALID_REQUEST)

    def test_wire_release_requires_exactly_five_fields_and_is_idempotent(self) -> None:
        self.register_eligible("internal-wire-release")
        request_payload = {
            "processing_order_ref": "processing-wire-release",
            "category": "plus",
            "dispatch_seq": 31,
            "request_id": "request-wire-release",
        }
        reserved = self.adapter.reserve_payload(request_payload)
        release_payload = {
            **request_payload,
            "reservation_ref": reserved["reservation_ref"],
        }
        self.assertIsNone(self.adapter.release_payload(release_payload))
        self.assertIsNone(self.adapter.release_payload(dict(release_payload)))

        for invalid_payload in (
            request_payload,
            {**release_payload, "resource_ref": reserved["resource_ref"]},
            {**release_payload, "reservation_ref": None},
        ):
            with self.subTest(payload=invalid_payload):
                with self.assertRaises(ResourceContractError) as error:
                    self.adapter.release_payload(invalid_payload)
                self.assertEqual(error.exception.reason_code, ERROR_INVALID_REQUEST)

    def test_concurrent_manual_requeue_creates_only_one_current_binding(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "manual-requeue-concurrency.sqlite3"
            original = ResourceRequest(
                processing_order_ref="processing-manual-requeue-race",
                category="plus",
                dispatch_seq=1,
                request_id="request-manual-requeue-race-original",
            )
            candidates = (
                ResourceRequest(
                    processing_order_ref=original.processing_order_ref,
                    category=original.category,
                    dispatch_seq=2,
                    request_id="request-manual-requeue-race-a",
                ),
                ResourceRequest(
                    processing_order_ref=original.processing_order_ref,
                    category=original.category,
                    dispatch_seq=3,
                    request_id="request-manual-requeue-race-b",
                ),
            )
            with CardPoolDomain.open(database) as initializer:
                adapter = OrderResourceAdapter(initializer)
                self.assertEqual(
                    adapter.reserve(original).reason_code,
                    REASON_NO_ELIGIBLE_RESOURCE,
                )
                self.assertEqual(
                    adapter.retire(original, REASON_MANUAL_REQUEUE).reason_code,
                    ERROR_REQUEST_RETIRED,
                )

            barrier = threading.Barrier(2)
            outcomes: queue.Queue[tuple[str, str]] = queue.Queue()

            def worker(request: ResourceRequest) -> None:
                try:
                    with CardPoolDomain.open(database, initialize=False) as domain:
                        barrier.wait(timeout=5)
                        decision = OrderResourceAdapter(domain).reserve(request)
                        outcomes.put((request.request_id, decision.reason_code or ""))
                except ResourceContractError as exc:
                    outcomes.put((request.request_id, exc.reason_code))
                except Exception as exc:  # pragma: no cover - assertion reports it
                    outcomes.put((request.request_id, f"unexpected:{exc!r}"))

            threads = [
                threading.Thread(target=worker, args=(candidate,))
                for candidate in candidates
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            observed = [outcomes.get_nowait(), outcomes.get_nowait()]
            self.assertEqual(
                [value for _request_id, value in observed].count(
                    REASON_NO_ELIGIBLE_RESOURCE
                ),
                1,
                observed,
            )
            self.assertEqual(
                [value for _request_id, value in observed].count(
                    ERROR_RESERVATION_MISMATCH
                ),
                1,
                observed,
            )
            winner = next(
                request_id
                for request_id, value in observed
                if value == REASON_NO_ELIGIBLE_RESOURCE
            )
            with CardPoolDomain.open(database, initialize=False) as verifier:
                self.assertEqual(
                    verifier.connection.execute(
                        """
                        SELECT COUNT(*) FROM resource_request_bindings
                        WHERE processing_order_ref = ?
                          AND state IN ('active_waiting', 'reserved', 'released')
                        """,
                        (original.processing_order_ref,),
                    ).fetchone()[0],
                    1,
                )
                retired = verifier.connection.execute(
                    """
                    SELECT retired_successor_request_id
                    FROM resource_request_bindings
                    WHERE request_id = ? AND state = 'retired'
                    """,
                    (original.request_id,),
                ).fetchone()
                self.assertEqual(retired["retired_successor_request_id"], winner)
                self.assertEqual(
                    verifier.connection.execute(
                        "SELECT COUNT(*) FROM reservations"
                    ).fetchone()[0],
                    0,
                )

    def test_concurrent_post_release_rotations_create_only_one_new_reservation(self) -> None:
        with tempfile.TemporaryDirectory(dir=TEST_DIRECTORY) as directory:
            database = Path(directory) / "binding-concurrency.sqlite3"
            original = ResourceRequest(
                processing_order_ref="processing-binding-race",
                category="plus",
                dispatch_seq=1,
                request_id="request-binding-race-original",
            )
            requeue = ResourceRequest(
                processing_order_ref=original.processing_order_ref,
                category=original.category,
                dispatch_seq=original.dispatch_seq,
                request_id="request-binding-race-requeue",
            )
            competing = ResourceRequest(
                processing_order_ref=original.processing_order_ref,
                category=original.category,
                dispatch_seq=original.dispatch_seq,
                request_id="request-binding-race-competing",
            )
            with CardPoolDomain.open(database) as initializer:
                initializer.register_card(
                    "resource-binding-race",
                    pool_name="plus",
                    balance_status="ok",
                    balance_minor=100,
                    max_use=10,
                    failure_limit=10,
                    actor="synthetic-test",
                    reason="binding concurrency fixture",
                )
                adapter = OrderResourceAdapter(initializer)
                first = adapter.reserve(original)
                self.assertEqual(first.status, DECISION_RESERVED)
                adapter.release(original, first.reservation_ref)

            barrier = threading.Barrier(2)
            outcomes: queue.Queue[str] = queue.Queue()

            def worker(request: ResourceRequest) -> None:
                try:
                    with CardPoolDomain.open(database, initialize=False) as domain:
                        barrier.wait(timeout=5)
                        outcomes.put(OrderResourceAdapter(domain).reserve(request).status)
                except ResourceContractError as exc:
                    outcomes.put(exc.reason_code)
                except Exception as exc:  # pragma: no cover - assertion reports it
                    outcomes.put(f"unexpected:{exc!r}")

            threads = [
                threading.Thread(target=worker, args=(requeue,)),
                threading.Thread(target=worker, args=(competing,)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

            observed = [outcomes.get_nowait(), outcomes.get_nowait()]
            self.assertEqual(observed.count(DECISION_RESERVED), 1)
            self.assertTrue(
                all(
                    outcome
                    in {
                        DECISION_RESERVED,
                        ERROR_INVALID_RESERVATION_STATE,
                    }
                    for outcome in observed
                ),
                observed,
            )
            with CardPoolDomain.open(database, initialize=False) as verifier:
                self.assertEqual(
                    verifier.connection.execute(
                        "SELECT COUNT(*) FROM reservations"
                    ).fetchone()[0],
                    2,
                )
                self.assertEqual(
                    verifier.connection.execute(
                        """
                        SELECT COUNT(*) FROM resource_request_bindings
                        WHERE state = 'reserved'
                        """
                    ).fetchone()[0],
                    1,
                )
                old_adapter = OrderResourceAdapter(verifier)
                self.assertEqual(
                    old_adapter.reserve(original),
                    ReservationDecision(
                        status=DECISION_WAITING_RESOURCE,
                        reservation_ref=None,
                        resource_ref=None,
                        reason_code=ERROR_REQUEST_SUPERSEDED,
                    ),
                )


if __name__ == "__main__":
    unittest.main()
