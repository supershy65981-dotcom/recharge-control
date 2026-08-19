from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from card_pool_domain import (
    CardPoolDomain,
    OrderResourceAdapter,
)
from order_queue import (
    OrderQueue,
    ReservationDecision as QueueReservationDecision,
)

from acceptance.constants import ROOT
from acceptance.wire_bridge import (
    DECISION_FIELDS,
    MANUAL_REQUEUE,
    RELEASE_FIELDS,
    REQUEST_FIELDS,
    RETIRE_FIELDS,
    REQUEST_RETIRED,
    REQUEST_SUPERSEDED,
    JsonReservationGateway,
    WireContractError,
    json_round_trip,
    validate_reservation_decision,
)


class ReservationWireBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        work_root = Path(os.environ["ACCEPTANCE_WORK_ROOT"]).resolve(strict=True)
        work_root.relative_to(ROOT.resolve(strict=True))
        self.temporary = tempfile.TemporaryDirectory(dir=work_root)
        directory = Path(self.temporary.name)
        self.card_domain = CardPoolDomain.open(directory / "cards.sqlite3")
        self.queue = OrderQueue(directory / "orders.sqlite3")
        self.queue.migrate()
        self.remote_gateway = OrderResourceAdapter(self.card_domain)
        self.bridge = JsonReservationGateway(self.remote_gateway)

    def tearDown(self) -> None:
        self.queue.close()
        self.card_domain.close()
        self.temporary.cleanup()

    def register_card(self, category: str = "plus") -> None:
        self.card_domain.register_card(
            f"SYN-WIRE-RESOURCE-{category.upper()}-1",
            pool_name=category,
            balance_status="ok",
            balance_minor=1000,
            max_success=10,
            failure_limit=10,
            actor="SYNTHETIC-TEST",
            reason="SYNTHETIC-WIRE-FIXTURE",
        )

    def register_plus_card(self) -> None:
        self.register_card("plus")

    def test_wire_field_sets_are_exact_without_inspecting_local_types(self) -> None:
        self.assertEqual(
            REQUEST_FIELDS,
            ("processing_order_ref", "category", "dispatch_seq", "request_id"),
        )
        self.assertEqual(
            DECISION_FIELDS,
            ("status", "reservation_ref", "resource_ref", "reason_code"),
        )
        self.assertEqual(RELEASE_FIELDS, (*REQUEST_FIELDS, "reservation_ref"))
        self.assertEqual(RETIRE_FIELDS, (*REQUEST_FIELDS, "reason_code"))

        with (ROOT / "schemas" / "reservation-decision-wire.schema.json").open(
            "r", encoding="utf-8"
        ) as handle:
            schema = json.load(handle)
        definitions = schema["$defs"]
        self.assertEqual(set(REQUEST_FIELDS), set(definitions["reserveRequest"]["required"]))
        self.assertEqual(
            set(DECISION_FIELDS),
            set(definitions["reservationDecision"]["oneOf"][0]["required"]),
        )
        self.assertEqual(set(RELEASE_FIELDS), set(definitions["releaseRequest"]["required"]))
        self.assertFalse(definitions["releaseRequest"]["additionalProperties"])
        self.assertNotIn("allOf", definitions["releaseRequest"])
        self.assertEqual(set(RETIRE_FIELDS), set(definitions["retireRequest"]["required"]))
        self.assertEqual(
            MANUAL_REQUEUE,
            definitions["retireRequest"]["properties"]["reason_code"]["const"],
        )
        self.assertNotIn(
            "reservation_ref", definitions["retireRequest"]["properties"]
        )

    def test_reserved_and_waiting_decisions_cross_json_only(self) -> None:
        self.register_plus_card()
        self.queue.create_order("SYN-WIRE-PLUS-1", "plus", "SYN-CREATE-PLUS-1")
        claimed = self.queue.schedule_next(self.bridge, "SYN-SCHEDULE-PLUS-1")
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual("processing", claimed.status)
        self.assertEqual(set(REQUEST_FIELDS), set(self.bridge.last_request_payload or {}))
        self.assertEqual(set(DECISION_FIELDS), set(self.bridge.last_decision_payload or {}))
        self.assertEqual("RESERVED", self.bridge.last_decision_payload["status"])
        self.assertTrue(claimed.reservation_ref)
        self.assertTrue(claimed.resource_ref)

        self.queue.create_order("SYN-WIRE-PRO5-1", "pro_5x", "SYN-CREATE-PRO5-1")
        self.assertIsNone(
            self.queue.schedule_next(self.bridge, "SYN-SCHEDULE-PRO5-1")
        )
        waiting = self.queue.get_order("SYN-WIRE-PRO5-1")
        self.assertEqual("waiting_resource", waiting.status)
        self.assertEqual("WAITING_RESOURCE", self.bridge.last_decision_payload["status"])
        self.assertEqual(
            "NO_ELIGIBLE_RESOURCE",
            self.bridge.last_decision_payload["reason_code"],
        )

    def test_queue_failure_compensates_with_five_field_release_wire(self) -> None:
        self.register_plus_card()
        self.queue.create_order(
            "SYN-WIRE-ROLLBACK-1", "plus", "SYN-CREATE-ROLLBACK-1"
        )
        original_append = self.queue._append_audit
        append_calls = 0

        def fail_first_audit(*args, **kwargs):
            nonlocal append_calls
            append_calls += 1
            if append_calls == 1:
                raise sqlite3.OperationalError("synthetic audit failure")
            return original_append(*args, **kwargs)

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=fail_first_audit,
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic audit failure"):
                self.queue.schedule_next(self.bridge, "SYN-SCHEDULE-ROLLBACK-1")

        self.assertEqual(set(RELEASE_FIELDS), set(self.bridge.last_release_payload or {}))
        resource_request_id = self.bridge.last_release_payload["request_id"]
        self.assertNotEqual("SYN-SCHEDULE-ROLLBACK-1", resource_request_id)
        reservation = self.card_domain.get_reservation(resource_request_id)
        self.assertEqual("released", reservation.status)
        self.assertEqual("queued", self.queue.get_order("SYN-WIRE-ROLLBACK-1").status)

    def test_release_timeout_enters_manual_required_without_a_new_id(self) -> None:
        class TimeoutRemote:
            def __init__(self, delegate):
                self.delegate = delegate

            def reserve_payload(self, request):
                return self.delegate.reserve_payload(request)

            def release_payload(self, request):
                raise TimeoutError("synthetic release timeout")

        self.register_plus_card()
        self.queue.create_order(
            "SYN-WIRE-TIMEOUT-1", "plus", "SYN-CREATE-TIMEOUT-1"
        )
        timeout_bridge = JsonReservationGateway(TimeoutRemote(self.remote_gateway))
        original_append = self.queue._append_audit
        append_calls = 0

        def fail_first_audit(*args, **kwargs):
            nonlocal append_calls
            append_calls += 1
            if append_calls == 1:
                raise sqlite3.OperationalError("synthetic persistence failure")
            return original_append(*args, **kwargs)

        with mock.patch.object(
            self.queue, "_append_audit", side_effect=fail_first_audit
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "synthetic persistence failure"
            ):
                self.queue.schedule_next(timeout_bridge, "SYN-SCHEDULE-TIMEOUT-1")

        order = self.queue.get_order("SYN-WIRE-TIMEOUT-1")
        self.assertEqual("manual_required", order.status)
        self.assertEqual(
            timeout_bridge.last_release_payload["request_id"],
            order.resource_request_id,
        )

    def test_starved_head_uses_distinct_request_ids_and_skips_to_later_pool(self) -> None:
        self.register_card("pro_5x")
        self.queue.create_order(
            "SYN-WIRE-HEAD-PLUS", "plus", "SYN-CREATE-HEAD-PLUS"
        )
        self.queue.create_order(
            "SYN-WIRE-TAIL-PRO5", "pro_5x", "SYN-CREATE-TAIL-PRO5"
        )

        claimed = self.queue.schedule_next(
            self.bridge, "SYN-SCHEDULE-SKIP-STARVED-HEAD"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        head = self.queue.get_order("SYN-WIRE-HEAD-PLUS")
        self.assertEqual("waiting_resource", head.status)
        self.assertEqual("SYN-WIRE-TAIL-PRO5", claimed.processing_order_ref)
        self.assertNotEqual(head.resource_request_id, claimed.resource_request_id)
        self.assertNotEqual(
            "SYN-SCHEDULE-SKIP-STARVED-HEAD", head.resource_request_id
        )
        self.assertNotEqual(
            "SYN-SCHEDULE-SKIP-STARVED-HEAD", claimed.resource_request_id
        )

        bindings = {
            row["processing_order_ref"]: row["request_id"]
            for row in self.card_domain.connection.execute(
                """
                SELECT processing_order_ref, request_id
                FROM resource_request_bindings
                WHERE processing_order_ref IN (?, ?)
                """,
                ("SYN-WIRE-HEAD-PLUS", "SYN-WIRE-TAIL-PRO5"),
            ).fetchall()
        }
        self.assertEqual(
            bindings,
            {
                "SYN-WIRE-HEAD-PLUS": head.resource_request_id,
                "SYN-WIRE-TAIL-PRO5": claimed.resource_request_id,
            },
        )

    def test_restore_reuses_waiting_resource_request_id(self) -> None:
        self.queue.create_order(
            "SYN-WIRE-RESTORE-PLUS", "plus", "SYN-CREATE-RESTORE-PLUS"
        )
        self.assertIsNone(
            self.queue.schedule_next(
                self.bridge, "SYN-SCHEDULE-RESTORE-WAIT"
            )
        )
        waiting = self.queue.get_order("SYN-WIRE-RESTORE-PLUS")
        waiting_request_id = waiting.resource_request_id
        self.assertIsNotNone(waiting_request_id)

        self.register_plus_card()
        self.queue.restore_category("plus", "SYN-RESTORE-PLUS-EVENT")
        claimed = self.queue.schedule_next(
            self.bridge, "SYN-SCHEDULE-AFTER-RESTORE"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual("processing", claimed.status)
        self.assertEqual(waiting_request_id, claimed.resource_request_id)
        self.assertEqual(
            waiting_request_id,
            self.card_domain.get_reservation(waiting_request_id).request_id,
        )

    def test_manual_tail_requeue_rotates_unreserved_request_id(self) -> None:
        class CountingRemote:
            def __init__(self, delegate):
                self.delegate = delegate
                self.retire_calls = 0

            def reserve_payload(self, request):
                return self.delegate.reserve_payload(request)

            def release_payload(self, request):
                return self.delegate.release_payload(request)

            def retire_payload(self, request):
                self.retire_calls += 1
                return self.delegate.retire_payload(request)

        self.queue.create_order(
            "SYN-WIRE-MANUAL-PLUS", "plus", "SYN-CREATE-MANUAL-PLUS"
        )
        self.assertIsNone(
            self.queue.schedule_next(
                self.bridge, "SYN-SCHEDULE-MANUAL-WAIT"
            )
        )
        waiting = self.queue.get_order("SYN-WIRE-MANUAL-PLUS")
        old_request_id = waiting.resource_request_id
        self.assertIsNotNone(old_request_id)
        old_dispatch_seq = waiting.dispatch_seq
        counting_remote = CountingRemote(self.remote_gateway)
        manual_bridge = JsonReservationGateway(counting_remote)

        moved = self.queue.requeue_order(
            "SYN-WIRE-MANUAL-PLUS", "SYN-MANUAL-TAIL-COMMAND", manual_bridge
        )
        self.assertGreater(moved.dispatch_seq, old_dispatch_seq)
        self.assertIsNotNone(moved.resource_request_id)
        self.assertNotEqual(old_request_id, moved.resource_request_id)
        self.assertEqual(
            {
                "processing_order_ref": "SYN-WIRE-MANUAL-PLUS",
                "category": "plus",
                "dispatch_seq": old_dispatch_seq,
                "request_id": old_request_id,
                "reason_code": MANUAL_REQUEUE,
            },
            manual_bridge.last_retire_payload,
        )
        self.assertEqual(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REQUEST_RETIRED,
            },
            manual_bridge.last_retire_decision_payload,
        )
        replayed = self.queue.requeue_order(
            "SYN-WIRE-MANUAL-PLUS", "SYN-MANUAL-TAIL-COMMAND", manual_bridge
        )
        self.assertEqual(moved.dispatch_seq, replayed.dispatch_seq)
        self.assertEqual(moved.resource_request_id, replayed.resource_request_id)
        self.assertEqual(1, counting_remote.retire_calls)

        self.register_plus_card()
        claimed = self.queue.schedule_next(
            self.bridge, "SYN-SCHEDULE-AFTER-MANUAL-TAIL"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(moved.resource_request_id, claimed.resource_request_id)
        self.assertEqual(moved.dispatch_seq, claimed.dispatch_seq)
        self.assertEqual(
            claimed.resource_request_id,
            self.card_domain.get_reservation(
                claimed.resource_request_id
            ).request_id,
        )
        retired_replay = self.remote_gateway.reserve_payload(
            {
                "processing_order_ref": "SYN-WIRE-MANUAL-PLUS",
                "category": "plus",
                "dispatch_seq": old_dispatch_seq,
                "request_id": old_request_id,
            }
        )
        self.assertEqual(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REQUEST_RETIRED,
            },
            retired_replay,
        )

    def test_retire_timeout_leaves_old_waiting_binding_unchanged(self) -> None:
        class TimeoutRetireRemote:
            def __init__(self, delegate):
                self.delegate = delegate

            def reserve_payload(self, request):
                return self.delegate.reserve_payload(request)

            def release_payload(self, request):
                return self.delegate.release_payload(request)

            def retire_payload(self, request):
                raise TimeoutError("synthetic retire timeout")

        order_ref = "SYN-WIRE-RETIRE-TIMEOUT"
        self.queue.create_order(order_ref, "plus", "SYN-CREATE-RETIRE-TIMEOUT")
        self.assertIsNone(
            self.queue.schedule_next(self.bridge, "SYN-SCHEDULE-RETIRE-TIMEOUT")
        )
        before = self.queue.get_order(order_ref)
        self.assertEqual("waiting_resource", before.status)
        self.assertIsNotNone(before.resource_request_id)
        timeout_bridge = JsonReservationGateway(
            TimeoutRetireRemote(self.remote_gateway)
        )

        with self.assertRaisesRegex(TimeoutError, "synthetic retire timeout"):
            self.queue.requeue_order(
                order_ref, "SYN-MANUAL-RETIRE-TIMEOUT", timeout_bridge
            )

        after = self.queue.get_order(order_ref)
        self.assertEqual(before.status, after.status)
        self.assertEqual(before.dispatch_seq, after.dispatch_seq)
        self.assertEqual(before.resource_request_id, after.resource_request_id)
        old_replay = self.remote_gateway.reserve_payload(
            {
                "processing_order_ref": order_ref,
                "category": "plus",
                "dispatch_seq": before.dispatch_seq,
                "request_id": before.resource_request_id,
            }
        )
        self.assertEqual("NO_ELIGIBLE_RESOURCE", old_replay["reason_code"])

    def test_fifth_response_field_and_invalid_combination_fail_closed(self) -> None:
        reserved = {
            "status": "RESERVED",
            "reservation_ref": "SYN-RESERVATION-1",
            "resource_ref": "SYN-RESOURCE-1",
            "reason_code": None,
        }
        with self.assertRaises(WireContractError):
            validate_reservation_decision({**reserved, "idempotent_replay": False})
        with self.assertRaises(WireContractError):
            validate_reservation_decision({**reserved, "reason_code": "NOT-NULL"})

    def test_03_decoder_accepts_the_frozen_superseded_decision(self) -> None:
        payload = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": REQUEST_SUPERSEDED,
        }
        decision = QueueReservationDecision.from_payload(json_round_trip(payload))
        self.assertEqual(REQUEST_SUPERSEDED, decision.reason_code)

    def test_03_decoder_accepts_the_frozen_retired_decision(self) -> None:
        payload = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": REQUEST_RETIRED,
        }
        decision = QueueReservationDecision.from_payload(json_round_trip(payload))
        self.assertEqual(REQUEST_RETIRED, decision.reason_code)

    def test_03_terminates_stale_request_decisions_without_retry(self) -> None:
        class StaleDecisionRemote:
            def __init__(self, reason_code):
                self.reason_code = reason_code
                self.reserve_calls = 0

            def reserve_payload(self, request):
                self.reserve_calls += 1
                return {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": self.reason_code,
                }

            def release_payload(self, request):
                raise AssertionError("stale decisions must not release")

        for index, reason_code in enumerate(
            (REQUEST_SUPERSEDED, REQUEST_RETIRED), start=1
        ):
            order_ref = f"SYN-WIRE-STALE-{index}"
            self.queue.create_order(
                order_ref, "plus", f"SYN-CREATE-STALE-{index}"
            )
            remote = StaleDecisionRemote(reason_code)
            stale_bridge = JsonReservationGateway(remote)
            self.assertIsNone(
                self.queue.schedule_next(
                    stale_bridge, f"SYN-SCHEDULE-STALE-{index}"
                )
            )
            self.assertEqual("manual_required", self.queue.get_order(order_ref).status)
            self.assertEqual(1, remote.reserve_calls)
            self.assertIsNone(
                self.queue.schedule_next(
                    stale_bridge, f"SYN-SCHEDULE-STALE-RETRY-{index}"
                )
            )
            self.assertEqual(1, remote.reserve_calls)

    def test_released_request_is_atomically_superseded_and_old_replay_fails(self) -> None:
        self.register_plus_card()
        original = {
            "processing_order_ref": "SYN-WIRE-SUPERSEDE-1",
            "category": "plus",
            "dispatch_seq": 41,
            "request_id": "SYN-WIRE-REQUEST-OLD",
        }
        first = self.remote_gateway.reserve_payload(original)
        self.assertEqual("RESERVED", first["status"])
        self.remote_gateway.release_payload(
            {**original, "reservation_ref": first["reservation_ref"]}
        )

        replacement = {**original, "request_id": "SYN-WIRE-REQUEST-NEW"}
        second = self.remote_gateway.reserve_payload(replacement)
        self.assertEqual("RESERVED", second["status"])
        old_replay = self.remote_gateway.reserve_payload(original)
        self.assertEqual(
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": REQUEST_SUPERSEDED,
            },
            old_replay,
        )
        active = self.card_domain.connection.execute(
            """
            SELECT COUNT(*) FROM resource_request_bindings
            WHERE processing_order_ref = ? AND state IN ('active_waiting', 'reserved')
            """,
            (original["processing_order_ref"],),
        ).fetchone()[0]
        self.assertEqual(1, active)


if __name__ == "__main__":
    unittest.main()
