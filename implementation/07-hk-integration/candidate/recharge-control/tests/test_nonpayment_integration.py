from __future__ import annotations

import io
import json
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from balance_provider import BalanceObservation, FakeBalanceProvider
from business_v2_control import (
    BusinessV2Control,
    BusinessV2ControlError,
    dispatch_get,
    dispatch_post,
)
from card_pool_domain import ResourceContractError


class FakeHandler:
    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.wfile = io.BytesIO()

    def send_response(self, status: int) -> None:
        self.status = status

    def send_header(self, key: str, value: str) -> None:
        self.headers[key] = value

    def end_headers(self) -> None:
        return None

    def payload(self) -> dict[str, object]:
        return json.loads(self.wfile.getvalue().decode("utf-8"))


class NonpaymentIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.legacy_path = root / "synthetic-metadata.sqlite3"
        self.pool_path = root / "synthetic-card-pools.sqlite3"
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
            connection.executemany(
                """
                INSERT INTO cards (
                    id, enabled, use_count, success_count, fail_count,
                    max_use, failure_limit
                ) VALUES (?, 1, 0, 0, 0, 10, 3)
                """,
                ((1,), (2,), (3,), (4,)),
            )
            connection.commit()
        finally:
            connection.close()
        self.control = BusinessV2Control(self.legacy_path, self.pool_path)
        self.control.sync_legacy_cards()
        self.card_ids = self._binding_values("pool_card_id")
        self.resource_keys = self._binding_values("resource_ref")
        for legacy_id, pool in ((2, "plus"), (3, "pro_5x"), (4, "pro_20x")):
            self.control.move_card(
                self.card_ids[legacy_id],
                pool,
                actor="synthetic-admin",
                reason="synthetic pool setup",
            )

    def _binding_values(self, field: str) -> dict[int, object]:
        if field not in {"pool_card_id", "resource_ref"}:
            raise AssertionError("invalid synthetic field")
        connection = sqlite3.connect(self.pool_path)
        try:
            rows = connection.execute(
                f"""
                SELECT binding.legacy_card_id, binding.pool_card_id,
                       card.resource_ref
                FROM legacy_card_bindings AS binding
                JOIN cards AS card ON card.id = binding.pool_card_id
                ORDER BY binding.legacy_card_id
                """
            ).fetchall()
        finally:
            connection.close()
        index = 1 if field == "pool_card_id" else 2
        return {int(row[0]): row[index] for row in rows}

    def _provider(self, legacy_id: int, category: str, amount: int):
        observation = BalanceObservation(
            resource_key=str(self.resource_keys[legacy_id]),
            category=category,
            status="ok",
            balance_minor=amount,
        )
        return FakeBalanceProvider({category: [observation]})

    def test_four_pool_pages_and_worker_order_route_are_isolated(self) -> None:
        control_source = (
            Path(__file__).resolve().parents[1] / "business_v2_control.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("require_remote_worker", control_source)
        expected = {
            "public": 1,
            "plus": 2,
            "pro_5x": 3,
            "pro_20x": 4,
        }
        for view in expected:
            with self.subTest(view=view):
                handler = FakeHandler()
                self.assertTrue(
                    dispatch_get(
                        handler,
                        f"/api/business-v2/cards/{view}",
                        legacy_db_path=self.legacy_path,
                        pool_db_path=self.pool_path,
                    )
                )
                self.assertEqual(handler.status, 200)
                payload = handler.payload()
                self.assertEqual(payload["contract_version"], "card-pool-metadata.v1")
                self.assertEqual(payload["view"], view)
                self.assertEqual(len(payload["cards"]), 1)
                self.assertEqual(payload["cards"][0]["legacy_card_id"], expected[view])

        console = FakeHandler()
        self.assertTrue(
            dispatch_get(
                console,
                "/business-v2/public",
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        )
        html = console.wfile.getvalue().decode("utf-8")
        self.assertEqual(html.count("data-view="), 4)
        self.assertNotIn('data-view="all"', html)
        self.assertFalse(
            dispatch_get(
                FakeHandler(),
                "/business-v2/all",
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        )

        calls: list[object] = []

        def forbidden_reader(payload):
            calls.append(payload)
            raise AssertionError("old order reader must remain offline")

        offline = FakeHandler()
        self.assertTrue(
            dispatch_get(
                offline,
                "/api/business-v2/orders",
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
                order_reader=forbidden_reader,
            )
        )
        self.assertEqual(calls, [])
        self.assertEqual(offline.status, 503)
        self.assertEqual(
            offline.payload(),
            {
                "ok": False,
                "error": "ORDER_SOURCE_OFFLINE",
                "status": "OUT_OF_SCOPE_THIS_PHASE",
            },
        )

    def test_balance_provider_disabled_fake_and_error_are_fail_closed(self) -> None:
        self.control.set_minimum_balance(
            "plus", 100, actor="synthetic-admin", reason="synthetic floor"
        )
        fake = self._provider(2, "plus", 100)
        with mock.patch.object(socket, "create_connection") as connect, mock.patch.object(
            subprocess, "run"
        ) as run:
            synced = self.control.sync_category_balances("plus", fake)
        connect.assert_not_called()
        run.assert_not_called()
        self.assertEqual(fake.calls, ["plus"])
        self.assertEqual(synced["provider_state"], "ready")
        self.assertTrue(self.control.list_cards("plus")["cards"][0]["eligible"])

        disabled = self.control.sync_category_balances("plus")
        self.assertEqual(disabled["provider_state"], "disabled")
        card = self.control.list_cards("plus")["cards"][0]
        self.assertEqual(card["balance_status"], "missing")
        self.assertFalse(card["eligible"])

        failing = FakeBalanceProvider(failing_categories=["plus"])
        failed = self.control.sync_category_balances("plus", failing)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["provider_state"], "error")
        self.assertEqual(
            self.control.list_cards("plus")["cards"][0]["balance_status"],
            "error",
        )

    def test_reserve_release_outbox_and_strict_http(self) -> None:
        self.control.set_minimum_balance(
            "plus", 100, actor="synthetic-admin", reason="synthetic floor"
        )
        self.control.sync_category_balances("plus", self._provider(2, "plus", 100))
        request = {
            "processing_order_ref": "synthetic-order",
            "category": "plus",
            "dispatch_seq": 1,
            "request_id": "synthetic-request",
        }
        decision = self.control.reserve_payload(request)
        self.assertEqual(decision["status"], "RESERVED")
        self.control.release_payload(
            {**request, "reservation_ref": decision["reservation_ref"]}
        )
        with self.assertRaises(ResourceContractError):
            self.control.reserve_payload({**request, "extra": True})

        waiting = self.control.reserve_payload(
            {
                "processing_order_ref": "synthetic-waiting-order",
                "category": "pro_20x",
                "dispatch_seq": 2,
                "request_id": "synthetic-waiting-request",
            }
        )
        self.assertEqual(waiting["status"], "WAITING_RESOURCE")
        mocked = self.control.consume_notification_outbox("mock", limit=100)
        self.assertGreaterEqual(mocked["consumed"], 1)
        self.assertEqual(mocked["notification_state"], "mocked")
        self.assertTrue(
            all(
                event["notification_state"] == "mocked"
                for event in self.control.list_events()["events"]
            )
        )
        with self.assertRaises(BusinessV2ControlError):
            self.control.consume_notification_outbox("wecom", limit=1)

        strict = FakeHandler()
        self.assertTrue(
            dispatch_post(
                strict,
                "/api/business-v2/sync-legacy",
                read_json=lambda: {"extra": True},
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        )
        self.assertEqual(strict.status, 400)
        self.assertEqual(strict.payload()["error"], "INVALID_REQUEST")

    def test_explicit_retire_requires_five_fields_and_returns_decision(
        self,
    ) -> None:
        request = {
            "processing_order_ref": "synthetic-retire-order",
            "category": "plus",
            "dispatch_seq": 3,
            "request_id": "synthetic-retire-request",
            "reason_code": "MANUAL_REQUEUE",
        }

        invalid_payloads = (
            {**request, "extra": True},
            {key: value for key, value in request.items() if key != "reason_code"},
        )
        for invalid in invalid_payloads:
            rejected = FakeHandler()
            with mock.patch.object(BusinessV2Control, "retire_payload") as retire:
                dispatch_post(
                    rejected,
                    "/api/business-v2/resource/retire",
                    read_json=lambda invalid=invalid: invalid,
                    legacy_db_path=self.legacy_path,
                    pool_db_path=self.pool_path,
                )
            self.assertEqual(rejected.status, 400)
            self.assertEqual(rejected.payload()["error"], "INVALID_REQUEST")
            retire.assert_not_called()

        illegal_reason = FakeHandler()
        with mock.patch.object(
            BusinessV2Control,
            "retire_payload",
            side_effect=ResourceContractError("INVALID_REQUEST"),
        ) as retire:
            dispatch_post(
                illegal_reason,
                "/api/business-v2/resource/retire",
                read_json=lambda: {**request, "reason_code": "AUTOMATIC_REQUEUE"},
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        self.assertEqual(illegal_reason.status, 400)
        self.assertEqual(illegal_reason.payload()["error"], "INVALID_REQUEST")
        retire.assert_called_once()

        accepted = FakeHandler()
        decision = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "REQUEST_RETIRED",
        }
        with mock.patch.object(
            BusinessV2Control, "retire_payload", return_value=decision
        ) as retire:
            dispatch_post(
                accepted,
                "/api/business-v2/resource/retire",
                read_json=lambda: request,
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        self.assertEqual(accepted.status, 200)
        self.assertEqual(accepted.payload(), decision)
        retire.assert_called_once_with(request)

    def test_domain_error_is_not_reported_as_waiting_or_conflict(self) -> None:
        handler = FakeHandler()
        with mock.patch.object(
            BusinessV2Control,
            "reserve_payload",
            side_effect=ResourceContractError("DOMAIN_ERROR"),
        ):
            dispatch_post(
                handler,
                "/api/business-v2/resource/reserve",
                read_json=lambda: {
                    "processing_order_ref": "synthetic-domain-order",
                    "category": "plus",
                    "dispatch_seq": 4,
                    "request_id": "synthetic-domain-request",
                },
                legacy_db_path=self.legacy_path,
                pool_db_path=self.pool_path,
            )
        self.assertEqual(handler.status, 500)
        self.assertEqual(handler.payload(), {"ok": False, "error": "DOMAIN_ERROR"})


if __name__ == "__main__":
    unittest.main()
