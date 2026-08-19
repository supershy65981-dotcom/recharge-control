from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping
from unittest import mock


IMPLEMENTATION_ROOT = Path(__file__).resolve().parents[2]
ORDER_QUEUE_ROOT = IMPLEMENTATION_ROOT / "03-order-queue"
RECHARGE_CONTROL_ROOT = (
    IMPLEMENTATION_ROOT / "07-hk-integration" / "candidate" / "recharge-control"
)


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load candidate module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_candidates() -> tuple[ModuleType, ModuleType, ModuleType]:
    order_queue = _load_module(
        "cross_normative_order_queue",
        ORDER_QUEUE_ROOT / "order_queue.py",
    )

    control_root = str(RECHARGE_CONTROL_ROOT)
    sys.path.insert(0, control_root)
    try:
        control = _load_module(
            "cross_candidate_business_v2_control",
            RECHARGE_CONTROL_ROOT / "business_v2_control.py",
        )
    finally:
        sys.path.remove(control_root)
    balance_provider = sys.modules.get("balance_provider")
    if not isinstance(balance_provider, ModuleType):
        raise RuntimeError("candidate balance-provider interface was not loaded")
    return order_queue, control, balance_provider


ORDER_QUEUE, RECHARGE_CONTROL, BALANCE_PROVIDER = _load_candidates()


def _json_round_trip(payload: Mapping[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(
        dict(payload),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):
        raise AssertionError("JSON wire payload must remain an object")
    return decoded


class JsonOrderResourceBridge:
    """Synthetic transport: JSON values only, with no shared Python wire class."""

    def __init__(
        self,
        control: Any,
        *,
        corrupt_reserved_response: bool = False,
        corrupt_retire_response: bool = False,
    ) -> None:
        self.control = control
        self.corrupt_reserved_response = corrupt_reserved_response
        self.corrupt_retire_response = corrupt_retire_response
        self.reserve_requests: list[dict[str, Any]] = []
        self.reserve_responses: list[dict[str, Any]] = []
        self.release_requests: list[dict[str, Any]] = []
        self.retire_requests: list[dict[str, Any]] = []
        self.retire_responses: list[dict[str, Any]] = []

    def reserve(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        request = _json_round_trip(payload)
        self._assert_reserve_request(request)
        self.reserve_requests.append(request)

        response = _json_round_trip(self.control.reserve_payload(request))
        if self.corrupt_reserved_response and response.get("status") == "RESERVED":
            response["unexpected_internal_field"] = "synthetic-contract-fault"
        self.reserve_responses.append(response)
        return response

    def release(self, payload: Mapping[str, Any]) -> None:
        request = _json_round_trip(payload)
        self._assert_release_request(request)
        self.release_requests.append(request)
        self.control.release_payload(request)

    def retire(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        request = _json_round_trip(payload)
        self._assert_retire_request(request)
        self.retire_requests.append(request)

        response = _json_round_trip(self.control.retire_payload(request))
        if self.corrupt_retire_response:
            response["unexpected_internal_field"] = "synthetic-contract-fault"
        self.retire_responses.append(response)
        return response

    @staticmethod
    def _assert_reserve_request(payload: Mapping[str, Any]) -> None:
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
        }
        if set(payload) != expected:
            raise AssertionError("reserve request does not have the strict four fields")
        if (
            not isinstance(payload["processing_order_ref"], str)
            or not payload["processing_order_ref"].strip()
            or payload["category"] not in {"plus", "pro_5x", "pro_20x"}
            or not isinstance(payload["dispatch_seq"], int)
            or isinstance(payload["dispatch_seq"], bool)
            or payload["dispatch_seq"] <= 0
            or not isinstance(payload["request_id"], str)
            or not payload["request_id"].strip()
        ):
            raise AssertionError("reserve request contains an invalid JSON value")

    @classmethod
    def _assert_release_request(cls, payload: Mapping[str, Any]) -> None:
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
            "reservation_ref",
        }
        if set(payload) != expected:
            raise AssertionError("release request does not have the strict five fields")
        cls._assert_reserve_request(
            {key: value for key, value in payload.items() if key != "reservation_ref"}
        )
        if (
            not isinstance(payload["reservation_ref"], str)
            or not payload["reservation_ref"].strip()
        ):
            raise AssertionError("release request has an invalid reservation_ref")

    @classmethod
    def _assert_retire_request(cls, payload: Mapping[str, Any]) -> None:
        expected = {
            "processing_order_ref",
            "category",
            "dispatch_seq",
            "request_id",
            "reason_code",
        }
        if set(payload) != expected:
            raise AssertionError("retire request does not have the strict five fields")
        cls._assert_reserve_request(
            {key: value for key, value in payload.items() if key != "reason_code"}
        )
        if payload["reason_code"] != "MANUAL_REQUEUE":
            raise AssertionError("retire request reason_code must be MANUAL_REQUEUE")


class SyntheticWireControlError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SupersedeAwareControl:
    """In-memory model of frozen supersede and manual-retire contracts."""

    def __init__(
        self,
        *,
        fail_release: bool = False,
        resource_available: bool = True,
    ) -> None:
        self.fail_release = fail_release
        self.resource_available = resource_available
        self._lock = threading.Lock()
        self._counter = 0
        self._bindings: dict[str, dict[str, Any]] = {}
        self._latest_by_order: dict[str, str] = {}
        self._active_request_id: str | None = None

    def reserve_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        request = _json_round_trip(payload)
        JsonOrderResourceBridge._assert_reserve_request(request)
        request_id = request["request_id"]
        order_ref = request["processing_order_ref"]
        with self._lock:
            existing = self._bindings.get(request_id)
            if existing is not None:
                if existing["request"] != request:
                    raise SyntheticWireControlError("IDEMPOTENCY_CONFLICT")
                if existing["state"] == "retired":
                    return {
                        "status": "WAITING_RESOURCE",
                        "reservation_ref": None,
                        "resource_ref": None,
                        "reason_code": "REQUEST_RETIRED",
                    }
                if existing["state"] in {"released", "superseded"}:
                    return {
                        "status": "WAITING_RESOURCE",
                        "reservation_ref": None,
                        "resource_ref": None,
                        "reason_code": "REQUEST_SUPERSEDED",
                    }
                return dict(existing["decision"])

            previous_id = self._latest_by_order.get(order_ref)
            if previous_id is not None:
                previous = self._bindings[previous_id]
                if previous["state"] in {"reserved", "active_waiting"}:
                    raise SyntheticWireControlError("RESERVATION_MISMATCH")
                if previous["state"] == "released":
                    previous["state"] = "superseded"

            if self.resource_available and self._active_request_id is None:
                self._counter += 1
                decision = {
                    "status": "RESERVED",
                    "reservation_ref": f"synthetic-reservation-{self._counter}",
                    "resource_ref": "synthetic-resource-plus-1",
                    "reason_code": None,
                }
                state = "reserved"
                self._active_request_id = request_id
            else:
                decision = {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": "NO_ELIGIBLE_RESOURCE",
                }
                state = "active_waiting"

            self._bindings[request_id] = {
                "request": request,
                "decision": decision,
                "state": state,
                "ever_reserved": state == "reserved",
                "has_lease": False,
                "occupied": False,
                "pending_result": False,
                "uncertain": False,
            }
            self._latest_by_order[order_ref] = request_id
            return dict(decision)

    def release_payload(self, payload: Mapping[str, Any]) -> None:
        request = _json_round_trip(payload)
        JsonOrderResourceBridge._assert_release_request(request)
        if self.fail_release:
            raise SyntheticWireControlError("DOMAIN_ERROR")

        request_id = request["request_id"]
        reservation_ref = request["reservation_ref"]
        reserve_request = {
            key: value for key, value in request.items() if key != "reservation_ref"
        }
        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is None or binding["request"] != reserve_request:
                raise SyntheticWireControlError("RESERVATION_MISMATCH")
            if binding["decision"]["reservation_ref"] != reservation_ref:
                raise SyntheticWireControlError("RESERVATION_MISMATCH")
            if binding["state"] in {"released", "superseded"}:
                return
            if binding["state"] != "reserved":
                raise SyntheticWireControlError("INVALID_RESERVATION_STATE")
            binding["state"] = "released"
            if self._active_request_id == request_id:
                self._active_request_id = None

    def retire_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        request = _json_round_trip(payload)
        JsonOrderResourceBridge._assert_retire_request(request)
        reserve_request = {
            key: value for key, value in request.items() if key != "reason_code"
        }
        request_id = request["request_id"]
        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is None or binding["request"] != reserve_request:
                raise SyntheticWireControlError("RESERVATION_MISMATCH")
            if binding["state"] == "retired":
                return {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": "REQUEST_RETIRED",
                }
            if (
                binding["state"] != "active_waiting"
                or binding["decision"]
                != {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": "NO_ELIGIBLE_RESOURCE",
                }
                or binding["ever_reserved"]
                or binding["has_lease"]
                or binding["occupied"]
                or binding["pending_result"]
                or binding["uncertain"]
            ):
                raise SyntheticWireControlError("INVALID_RESERVATION_STATE")
            binding["state"] = "retired"
            return {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "REQUEST_RETIRED",
            }

    def set_binding_hazard(self, request_id: str, hazard: str) -> None:
        if hazard not in {"has_lease", "occupied", "pending_result", "uncertain"}:
            raise ValueError(f"unknown synthetic binding hazard: {hazard}")
        with self._lock:
            binding = self._bindings[request_id]
            binding[hazard] = True

    def binding_state(self, request_id: str) -> str | None:
        with self._lock:
            binding = self._bindings.get(request_id)
            return None if binding is None else str(binding["state"])

    def active_request_ids(self) -> set[str]:
        with self._lock:
            return (
                set()
                if self._active_request_id is None
                else {self._active_request_id}
            )

    def current_request_ids(self, order_ref: str) -> set[str]:
        with self._lock:
            return {
                request_id
                for request_id, binding in self._bindings.items()
                if binding["request"]["processing_order_ref"] == order_ref
                and binding["state"] in {"active_waiting", "reserved"}
            }


class SupersededResponseControl:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def reserve_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        request = _json_round_trip(payload)
        JsonOrderResourceBridge._assert_reserve_request(request)
        self.requests.append(request)
        return {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "REQUEST_SUPERSEDED",
        }

    def release_payload(self, payload: Mapping[str, Any]) -> None:
        raise AssertionError("a superseded response has no reservation to release")


class OrderResourceBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.legacy_path = root / "synthetic_legacy_metadata.sqlite3"
        self.pool_path = root / "synthetic_resource_pool.sqlite3"
        self.queue_path = root / "synthetic_order_queue.sqlite3"
        self._create_synthetic_legacy_metadata()

        self.control = RECHARGE_CONTROL.BusinessV2Control(
            self.legacy_path,
            self.pool_path,
        )
        self._make_one_plus_resource_eligible()
        self.queue = ORDER_QUEUE.OrderQueue(self.queue_path)
        self.queue.migrate()

    def _create_synthetic_legacy_metadata(self) -> None:
        connection = sqlite3.connect(self.legacy_path)
        try:
            connection.execute(
                """
                CREATE TABLE cards (
                    id INTEGER PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    use_count INTEGER NOT NULL,
                    success_count INTEGER NOT NULL,
                    fail_count INTEGER NOT NULL,
                    max_use INTEGER NOT NULL,
                    failure_limit INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO cards(
                    id, enabled, use_count, success_count, fail_count,
                    max_use, failure_limit
                ) VALUES (1, 1, 0, 0, 0, 10, 3)
                """
            )
            connection.commit()
        finally:
            connection.close()

    def _make_one_plus_resource_eligible(self) -> None:
        self.control.sync_legacy_cards()
        cards = self.control.list_cards("all")["cards"]
        self.assertEqual(len(cards), 1)
        self.control.move_card(
            cards[0]["id"],
            "plus",
            actor="synthetic-cross-integration",
            reason="synthetic eligible resource setup",
        )
        resource_key = self.control._opaque_legacy_resource_ref(1)
        provider = BALANCE_PROVIDER.FakeBalanceProvider(
            {
                "plus": (
                    BALANCE_PROVIDER.BalanceObservation(
                        resource_key=resource_key,
                        category="plus",
                        status="ok",
                        balance_minor=1000,
                    ),
                )
            }
        )
        sync_result = self.control.sync_category_balances("plus", provider)
        self.assertTrue(sync_result["ok"])
        self.assertEqual(provider.calls, ["plus"])
        self.control.set_minimum_balance(
            "plus",
            100,
            actor="synthetic-cross-integration",
            reason="synthetic inclusive balance floor",
        )

    def _create_order(self, order_ref: str, category: str) -> Any:
        return self.queue.create_order(
            order_ref,
            category,
            f"create-{order_ref}",
        )

    def test_plain_json_bridge_reserves_without_shared_wire_class(self) -> None:
        self._create_order("synthetic-plus-order", "plus")
        bridge = JsonOrderResourceBridge(self.control)

        claimed = self.queue.schedule_next(bridge, "synthetic-dispatch-command")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.status, "processing")
        self.assertEqual(claimed.processing_order_ref, "synthetic-plus-order")
        self.assertIsInstance(claimed.reservation_ref, str)
        self.assertIsInstance(claimed.resource_ref, str)
        self.assertEqual(len(bridge.reserve_requests), 1)
        self.assertIs(type(bridge.reserve_requests[0]), dict)
        self.assertEqual(
            set(bridge.reserve_requests[0]),
            {"processing_order_ref", "category", "dispatch_seq", "request_id"},
        )
        self.assertNotEqual(
            bridge.reserve_requests[0]["request_id"],
            "synthetic-dispatch-command",
        )
        self.assertEqual(
            set(bridge.reserve_responses[0]),
            {"status", "reservation_ref", "resource_ref", "reason_code"},
        )

    def test_waiting_head_is_skipped_by_real_candidate_control_contract(self) -> None:
        self._create_order("synthetic-pro20-head", "pro_20x")
        self._create_order("synthetic-plus-tail", "plus")
        bridge = JsonOrderResourceBridge(self.control)

        claimed = self.queue.schedule_next(bridge, "synthetic-scan-command")

        self.assertEqual(claimed.processing_order_ref, "synthetic-plus-tail")
        waiting = self.queue.get_order("synthetic-pro20-head")
        self.assertEqual(waiting.status, "waiting_resource")
        self.assertEqual(
            [response["status"] for response in bridge.reserve_responses],
            ["WAITING_RESOURCE", "RESERVED"],
        )
        self.assertEqual(
            bridge.reserve_responses[0],
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "NO_ELIGIBLE_RESOURCE",
            },
        )
        self.assertNotEqual(
            bridge.reserve_requests[0]["request_id"],
            bridge.reserve_requests[1]["request_id"],
        )

    def test_malformed_reserved_response_triggers_strict_release_compensation(self) -> None:
        self._create_order("synthetic-malformed-response", "plus")
        bridge = JsonOrderResourceBridge(
            self.control,
            corrupt_reserved_response=True,
        )

        with self.assertRaises(ORDER_QUEUE.ReservationProtocolError):
            self.queue.schedule_next(bridge, "synthetic-malformed-command")

        order = self.queue.get_order("synthetic-malformed-response")
        self.assertEqual(order.status, "queued")
        self.assertIsNone(order.reservation_ref)
        self.assertEqual(len(bridge.release_requests), 1)
        self.assertEqual(
            set(bridge.release_requests[0]),
            {
                "processing_order_ref",
                "category",
                "dispatch_seq",
                "request_id",
                "reservation_ref",
            },
        )
        card = self.control.list_cards("plus")["cards"][0]
        self.assertTrue(card["eligible"])

    def test_database_failure_releases_resource_for_another_order(self) -> None:
        self._create_order("synthetic-rollback-order", "plus")
        bridge = JsonOrderResourceBridge(self.control)

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=sqlite3.OperationalError("synthetic audit failure"),
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic audit failure"):
                self.queue.schedule_next(bridge, "synthetic-rollback-command")

        self.assertEqual(
            self.queue.get_order("synthetic-rollback-order").status,
            "manual_required",
        )
        self.assertEqual(len(bridge.release_requests), 1)
        self.assertTrue(self.control.list_cards("plus")["cards"][0]["eligible"])
        reserve_calls = len(bridge.reserve_requests)
        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-fail-closed-retry-command")
        )
        self.assertEqual(len(bridge.reserve_requests), reserve_calls)

        self.queue.cancel_order(
            "synthetic-rollback-order",
            "cancel-synthetic-rollback-order",
        )
        self._create_order("synthetic-after-rollback", "plus")
        retry_bridge = JsonOrderResourceBridge(self.control)
        claimed = self.queue.schedule_next(
            retry_bridge,
            "synthetic-after-rollback-command",
        )
        self.assertEqual(claimed.processing_order_ref, "synthetic-after-rollback")
        self.assertEqual(claimed.status, "processing")

    def test_same_order_retry_after_compensation_keeps_resource_exclusive(self) -> None:
        self._create_order("synthetic-retry-order", "plus")
        control = SupersedeAwareControl()
        bridge = JsonOrderResourceBridge(control)
        original_append_audit = self.queue._append_audit
        audit_calls = 0

        def fail_first_audit(*args: Any, **kwargs: Any) -> None:
            nonlocal audit_calls
            audit_calls += 1
            if audit_calls == 1:
                raise sqlite3.OperationalError("synthetic retry fault")
            original_append_audit(*args, **kwargs)

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=fail_first_audit,
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "synthetic retry fault"):
                self.queue.schedule_next(bridge, "synthetic-first-attempt")

        retry_bridge = JsonOrderResourceBridge(control)
        retried = self.queue.schedule_next(
            retry_bridge,
            "synthetic-second-attempt",
        )
        self.assertEqual(retried.status, "processing")
        first_request_id = bridge.reserve_requests[0]["request_id"]
        retry_request_id = retry_bridge.reserve_requests[0]["request_id"]
        self.assertNotEqual(retry_request_id, first_request_id)
        self.assertEqual(control.binding_state(first_request_id), "superseded")
        self.assertEqual(control.binding_state(retry_request_id), "reserved")
        self.assertEqual(control.active_request_ids(), {retry_request_id})
        self.assertEqual(
            control.reserve_payload(bridge.reserve_requests[0]),
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "REQUEST_SUPERSEDED",
            },
        )

        self._create_order("synthetic-competing-order", "plus")
        competing = self.queue.schedule_next(
            JsonOrderResourceBridge(control),
            "synthetic-competing-attempt",
        )
        self.assertIsNone(competing)
        self.assertEqual(control.active_request_ids(), {retry_request_id})

    def test_supersede_is_atomic_against_old_request_replay(self) -> None:
        control = SupersedeAwareControl()
        old_request = {
            "processing_order_ref": "synthetic-concurrent-order",
            "category": "plus",
            "dispatch_seq": 41,
            "request_id": "synthetic-old-resource-request",
        }
        old_decision = control.reserve_payload(old_request)
        control.release_payload(
            {**old_request, "reservation_ref": old_decision["reservation_ref"]}
        )
        new_request = {**old_request, "request_id": "synthetic-new-resource-request"}
        barrier = threading.Barrier(2)

        def reserve(payload: Mapping[str, Any]) -> tuple[str, str | None]:
            barrier.wait()
            decision = control.reserve_payload(payload)
            return str(decision["status"]), decision["reason_code"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(reserve, (old_request, new_request)))

        self.assertCountEqual(
            outcomes,
            [
                ("WAITING_RESOURCE", "REQUEST_SUPERSEDED"),
                ("RESERVED", None),
            ],
        )
        self.assertEqual(
            control.binding_state("synthetic-old-resource-request"),
            "superseded",
        )
        self.assertEqual(
            control.binding_state("synthetic-new-resource-request"),
            "reserved",
        )
        self.assertEqual(
            control.active_request_ids(),
            {"synthetic-new-resource-request"},
        )

    def test_manual_requeue_retires_waiting_binding_and_rotates_identity(self) -> None:
        order_ref = "synthetic-manual-requeue"
        self._create_order(order_ref, "plus")
        control = SupersedeAwareControl(resource_available=False)
        bridge = JsonOrderResourceBridge(control)

        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-wait-before-requeue")
        )
        waiting = self.queue.get_order(order_ref)
        self.assertEqual(waiting.status, "waiting_resource")
        self.assertIsNotNone(waiting.resource_request_id)
        old_request_id = waiting.resource_request_id
        old_dispatch_seq = waiting.dispatch_seq
        old_request = dict(bridge.reserve_requests[0])

        requeued = self.queue.requeue_order(
            order_ref,
            "synthetic-manual-requeue-command",
            gateway=bridge,
        )

        self.assertEqual(requeued.status, "queued")
        self.assertEqual(requeued.original_global_seq, waiting.original_global_seq)
        self.assertGreater(requeued.dispatch_seq, old_dispatch_seq)
        self.assertIsNotNone(requeued.resource_request_id)
        self.assertNotEqual(requeued.resource_request_id, old_request_id)
        self.assertEqual(
            bridge.retire_requests,
            [{**old_request, "reason_code": "MANUAL_REQUEUE"}],
        )
        self.assertEqual(
            bridge.retire_responses,
            [
                {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": "REQUEST_RETIRED",
                }
            ],
        )
        self.assertEqual(control.binding_state(old_request_id), "retired")
        self.assertEqual(
            control.reserve_payload(old_request),
            {
                "status": "WAITING_RESOURCE",
                "reservation_ref": None,
                "resource_ref": None,
                "reason_code": "REQUEST_RETIRED",
            },
        )

        replayed = self.queue.requeue_order(
            order_ref,
            "synthetic-manual-requeue-command",
            gateway=bridge,
        )
        self.assertEqual(replayed, requeued)
        self.assertEqual(len(bridge.retire_requests), 1)

        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-wait-after-requeue")
        )
        waiting_again = self.queue.get_order(order_ref)
        self.assertEqual(waiting_again.status, "waiting_resource")
        self.assertEqual(
            bridge.reserve_requests[-1],
            {
                "processing_order_ref": order_ref,
                "category": "plus",
                "dispatch_seq": requeued.dispatch_seq,
                "request_id": requeued.resource_request_id,
            },
        )
        self.assertEqual(
            control.current_request_ids(order_ref),
            {requeued.resource_request_id},
        )

    def test_retired_old_and_new_requests_have_at_most_one_current_binding(self) -> None:
        order_ref = "synthetic-retire-race"
        control = SupersedeAwareControl(resource_available=False)
        old_request = {
            "processing_order_ref": order_ref,
            "category": "plus",
            "dispatch_seq": 51,
            "request_id": "synthetic-retired-request",
        }
        self.assertEqual(
            control.reserve_payload(old_request)["reason_code"],
            "NO_ELIGIBLE_RESOURCE",
        )
        retire_request = {**old_request, "reason_code": "MANUAL_REQUEUE"}
        retired_response = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "REQUEST_RETIRED",
        }
        self.assertEqual(control.retire_payload(retire_request), retired_response)
        self.assertEqual(control.retire_payload(retire_request), retired_response)
        new_request = {
            **old_request,
            "dispatch_seq": 89,
            "request_id": "synthetic-current-request",
        }
        barrier = threading.Barrier(2)

        def reserve(payload: Mapping[str, Any]) -> tuple[str, str | None]:
            barrier.wait()
            decision = control.reserve_payload(payload)
            return str(decision["status"]), decision["reason_code"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(reserve, (old_request, new_request)))

        self.assertCountEqual(
            outcomes,
            [
                ("WAITING_RESOURCE", "REQUEST_RETIRED"),
                ("WAITING_RESOURCE", "NO_ELIGIBLE_RESOURCE"),
            ],
        )
        self.assertEqual(control.binding_state(old_request["request_id"]), "retired")
        self.assertEqual(
            control.binding_state(new_request["request_id"]),
            "active_waiting",
        )
        self.assertEqual(
            control.current_request_ids(order_ref),
            {new_request["request_id"]},
        )

    def test_manual_requeue_rejects_reserved_and_hazardous_bindings(self) -> None:
        reserved_ref = "synthetic-ever-reserved"
        self._create_order(reserved_ref, "plus")
        reserved_control = SupersedeAwareControl()
        reserved_bridge = JsonOrderResourceBridge(reserved_control)
        claimed = self.queue.schedule_next(
            reserved_bridge,
            "synthetic-ever-reserved-claim",
        )
        self.assertEqual(claimed.status, "processing")
        with self.assertRaises(ORDER_QUEUE.InvalidTransition):
            self.queue.requeue_order(
                reserved_ref,
                "synthetic-ever-reserved-requeue",
                gateway=reserved_bridge,
            )
        with self.assertRaisesRegex(
            SyntheticWireControlError,
            "INVALID_RESERVATION_STATE",
        ):
            reserved_control.retire_payload(
                {
                    **reserved_bridge.reserve_requests[0],
                    "reason_code": "MANUAL_REQUEUE",
                }
            )
        self.assertEqual(reserved_bridge.retire_requests, [])

        for hazard in ("has_lease", "occupied", "pending_result", "uncertain"):
            with self.subTest(hazard=hazard):
                order_ref = f"synthetic-hazard-{hazard}"
                self._create_order(order_ref, "pro_5x")
                control = SupersedeAwareControl(resource_available=False)
                bridge = JsonOrderResourceBridge(control)
                self.assertIsNone(
                    self.queue.schedule_next(
                        bridge,
                        f"synthetic-wait-{hazard}",
                    )
                )
                waiting = self.queue.get_order(order_ref)
                request_id = waiting.resource_request_id
                self.assertIsNotNone(request_id)
                control.set_binding_hazard(request_id, hazard)

                with self.assertRaisesRegex(
                    SyntheticWireControlError,
                    "INVALID_RESERVATION_STATE",
                ):
                    self.queue.requeue_order(
                        order_ref,
                        f"synthetic-requeue-{hazard}",
                        gateway=bridge,
                    )

                unchanged = self.queue.get_order(order_ref)
                self.assertEqual(unchanged.status, "waiting_resource")
                self.assertEqual(unchanged.dispatch_seq, waiting.dispatch_seq)
                self.assertEqual(unchanged.resource_request_id, request_id)
                self.assertEqual(control.binding_state(request_id), "active_waiting")

    def test_retire_success_then_local_failure_fails_closed_with_old_identity(self) -> None:
        order_ref = "synthetic-retire-local-failure"
        self._create_order(order_ref, "plus")
        control = SupersedeAwareControl(resource_available=False)
        bridge = JsonOrderResourceBridge(control)
        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-wait-before-local-failure")
        )
        waiting = self.queue.get_order(order_ref)
        old_request_id = waiting.resource_request_id
        original_append_audit = self.queue._append_audit
        audit_calls = 0

        def fail_first_audit(*args: Any, **kwargs: Any) -> None:
            nonlocal audit_calls
            audit_calls += 1
            if audit_calls == 1:
                raise sqlite3.OperationalError("synthetic post-retire failure")
            original_append_audit(*args, **kwargs)

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=fail_first_audit,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError,
                "synthetic post-retire failure",
            ):
                self.queue.requeue_order(
                    order_ref,
                    "synthetic-post-retire-failure-command",
                    gateway=bridge,
                )

        failed_closed = self.queue.get_order(order_ref)
        self.assertEqual(failed_closed.status, "manual_required")
        self.assertEqual(failed_closed.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(failed_closed.resource_request_id, old_request_id)
        self.assertEqual(control.binding_state(old_request_id), "retired")
        self.assertEqual(len(bridge.retire_requests), 1)
        self.assertEqual(
            control.reserve_payload(bridge.reserve_requests[0])["reason_code"],
            "REQUEST_RETIRED",
        )
        with self.assertRaises(ORDER_QUEUE.InvalidTransition):
            self.queue.requeue_order(
                order_ref,
                "synthetic-requeue-after-retire-failure",
                gateway=bridge,
            )
        self.assertEqual(len(bridge.retire_requests), 1)

    def test_malformed_retire_response_keeps_old_waiting_binding(self) -> None:
        order_ref = "synthetic-malformed-retire-response"
        self._create_order(order_ref, "plus")
        control = SupersedeAwareControl(resource_available=False)
        bridge = JsonOrderResourceBridge(control, corrupt_retire_response=True)
        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-wait-before-bad-retire")
        )
        waiting = self.queue.get_order(order_ref)

        with self.assertRaises(ORDER_QUEUE.ReservationProtocolError):
            self.queue.requeue_order(
                order_ref,
                "synthetic-malformed-retire-command",
                gateway=bridge,
            )

        unchanged = self.queue.get_order(order_ref)
        self.assertEqual(unchanged.status, "waiting_resource")
        self.assertEqual(unchanged.dispatch_seq, waiting.dispatch_seq)
        self.assertEqual(
            unchanged.resource_request_id,
            waiting.resource_request_id,
        )
        self.assertEqual(
            control.binding_state(waiting.resource_request_id),
            "retired",
        )

        retry_bridge = JsonOrderResourceBridge(control)
        retried = self.queue.requeue_order(
            order_ref,
            "synthetic-malformed-retire-command",
            gateway=retry_bridge,
        )
        self.assertEqual(retried.status, "queued")
        self.assertGreater(retried.dispatch_seq, waiting.dispatch_seq)
        self.assertNotEqual(
            retried.resource_request_id,
            waiting.resource_request_id,
        )
        self.assertEqual(
            retry_bridge.retire_responses,
            [
                {
                    "status": "WAITING_RESOURCE",
                    "reservation_ref": None,
                    "resource_ref": None,
                    "reason_code": "REQUEST_RETIRED",
                }
            ],
        )

    def test_superseded_wire_response_fails_closed_without_retry(self) -> None:
        self._create_order("synthetic-superseded-order", "plus")
        control = SupersededResponseControl()
        bridge = JsonOrderResourceBridge(control)

        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-superseded-command")
        )
        order = self.queue.get_order("synthetic-superseded-order")
        self.assertEqual(order.status, "manual_required")
        self.assertEqual(len(control.requests), 1)

        self.assertIsNone(
            self.queue.schedule_next(bridge, "synthetic-superseded-retry-command")
        )
        self.assertEqual(len(control.requests), 1)

    def test_uncertain_release_moves_order_to_manual_required_without_rotation(self) -> None:
        self._create_order("synthetic-uncertain-release", "plus")
        control = SupersedeAwareControl(fail_release=True)
        bridge = JsonOrderResourceBridge(control)
        original_append_audit = self.queue._append_audit
        audit_calls = 0

        def fail_first_audit(*args: Any, **kwargs: Any) -> None:
            nonlocal audit_calls
            audit_calls += 1
            if audit_calls == 1:
                raise sqlite3.OperationalError("synthetic uncertain commit")
            original_append_audit(*args, **kwargs)

        with mock.patch.object(
            self.queue,
            "_append_audit",
            side_effect=fail_first_audit,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError,
                "synthetic uncertain commit",
            ):
                self.queue.schedule_next(bridge, "synthetic-uncertain-command")

        request_id = bridge.reserve_requests[0]["request_id"]
        order = self.queue.get_order("synthetic-uncertain-release")
        self.assertEqual(order.status, "manual_required")
        self.assertEqual(order.resource_request_id, request_id)
        self.assertEqual(control.active_request_ids(), {request_id})
        self.assertEqual(len(bridge.release_requests), 1)
        with self.assertRaises(ORDER_QUEUE.InvalidTransition):
            self.queue.requeue_order(
                "synthetic-uncertain-release",
                "synthetic-forbidden-manual-requeue",
            )
        unchanged = self.queue.get_order("synthetic-uncertain-release")
        self.assertEqual(unchanged.status, "manual_required")
        self.assertEqual(unchanged.resource_request_id, request_id)


if __name__ == "__main__":
    unittest.main()
