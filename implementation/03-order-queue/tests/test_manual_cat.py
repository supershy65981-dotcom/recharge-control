from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Mapping

from cat_direct import (
    CAT_BASE_URL,
    CatDirectBusy,
    CatHttpProvider,
    DirectExecutionLoop,
    DirectPollingLoop,
    FakeCatProvider,
    HttpReply,
    UnlinkedDirectCreateInput,
    _operation_lock_for,
)
from manual_cat import (
    ManualCatAttemptConsumed,
    ManualCatInput,
    ManualCatService,
    PageAttemptGuard,
)
from minimal_order_queue import MinimalOrderQueue


def synthetic_session() -> str:
    return json.dumps(
        {
            "user": {"email": "manual.customer@example.test"},
            "account": {"id": "manual-synthetic-account"},
            "accessToken": "synthetic.manual.signature",
        },
        separators=(",", ":"),
    )


def manual_input() -> ManualCatInput:
    return ManualCatInput(
        session_json=synthetic_session(),
        card_number="4242424242424242",
        exp_month=12,
        exp_year=2032,
        cvv="123",
        category="pro_5x",
    )


class FakeCardPort:
    def obtain_card(self, *args):
        return None

    def record_outcome(self, *args):
        return None


class ScriptedTransport:
    def __init__(self, reply: HttpReply) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpReply:
        self.calls.append((method, url, dict(headers), body))
        return self.reply


class ManualCatTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "orders.sqlite3"
        self.queue = MinimalOrderQueue(self.database_path)
        self.queue.migrate()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def database_snapshot(self) -> tuple[str, ...]:
        connection = sqlite3.connect(self.database_path)
        try:
            return tuple(connection.iterdump())
        finally:
            connection.close()

    def test_manual_submit_is_unlinked_nonpersistent_and_exactly_once(self) -> None:
        provider = FakeCatProvider()
        service = ManualCatService(self.queue, provider)
        guard = PageAttemptGuard()
        before = self.database_snapshot()
        result = service.submit_once(guard, manual_input())
        after = self.database_snapshot()

        self.assertEqual(result.status, "submitted")
        self.assertEqual(result.provider_order_no, "fake-order-1")
        self.assertEqual(result.card_key, "DIRECT-fake-card-key")
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(provider.observed_plan_types, ["pro5"])
        self.assertTrue(guard.consumed)
        self.assertEqual(before, after)
        with self.assertRaises(ManualCatAttemptConsumed):
            service.submit_once(guard, manual_input())
        self.assertEqual(provider.create_calls, 1)

    def test_unknown_create_result_consumes_guard_and_is_never_resent(self) -> None:
        provider = FakeCatProvider(create_error=TimeoutError("synthetic timeout"))
        service = ManualCatService(self.queue, provider)
        guard = PageAttemptGuard()
        result = service.submit_once(guard, manual_input())
        self.assertEqual(result.status, "uncertain")
        self.assertIsNone(result.provider_order_no)
        self.assertIsNone(result.card_key)
        with self.assertRaises(ManualCatAttemptConsumed):
            service.submit_once(guard, manual_input())
        self.assertEqual(provider.create_calls, 1)

    def test_manual_and_automatic_paths_share_nonblocking_operation_lock(self) -> None:
        provider = FakeCatProvider()
        card_port = FakeCardPort()
        service = ManualCatService(self.queue, provider)
        execution = DirectExecutionLoop(self.queue, provider, card_port)
        polling = DirectPollingLoop(self.queue, provider, card_port)
        shared = _operation_lock_for(self.queue)
        self.assertIs(service._operation_lock, shared)
        self.assertIs(execution._run_lock, shared)
        self.assertIs(polling._run_lock, shared)

        guard = PageAttemptGuard()
        shared.acquire()
        try:
            with self.assertRaises(CatDirectBusy):
                service.submit_once(guard, manual_input())
        finally:
            shared.release()
        self.assertFalse(guard.consumed)
        self.assertEqual(provider.create_calls, 0)
        self.assertEqual(service.submit_once(guard, manual_input()).status, "submitted")

    def test_default_http_provider_fails_closed_without_transport_call(self) -> None:
        transport = ScriptedTransport(HttpReply(500, b"{}"))
        provider = CatHttpProvider(transport=transport)
        service = ManualCatService(self.queue, provider)
        result = service.submit_once(PageAttemptGuard(), manual_input())
        self.assertEqual(result.status, "uncertain")
        self.assertEqual(transport.calls, [])

    def test_invalid_session_is_rejected_before_guard_or_provider_call(self) -> None:
        provider = FakeCatProvider()
        service = ManualCatService(self.queue, provider)
        guard = PageAttemptGuard()
        request = ManualCatInput(
            session_json=json.dumps({"user": {"email": "x@example.test"}}),
            card_number="4242424242424242",
            exp_month=12,
            exp_year=2032,
            cvv="123",
            category="plus",
        )
        with self.assertRaises(ValueError):
            service.submit_once(guard, request)
        self.assertFalse(guard.consumed)
        self.assertEqual(provider.create_calls, 0)

    def test_unlinked_http_create_uses_no_order_ref_and_keeps_no_audit_state(self) -> None:
        body = json.dumps(
            {
                "code": 0,
                "message": "synthetic",
                "data": {
                    "status": "processing",
                    "order_type": "direct",
                    "plan_type": "pro5",
                    "email": "manual.customer@example.test",
                    "order_no": "manual-provider-order",
                    "card_key": "DIRECT-manual-key",
                },
            },
            separators=(",", ":"),
        ).encode("utf-8")
        transport = ScriptedTransport(HttpReply(201, body))
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            base_url=CAT_BASE_URL,
            transport=transport,
            sensitive_status_audit_hook=lambda matched: None,
        )
        created = provider.create_unlinked_direct(
            UnlinkedDirectCreateInput(
                category="pro_5x",
                email="manual.customer@example.test",
                session_json=synthetic_session(),
                card_number="4242424242424242",
                exp_month=12,
                exp_year=2032,
                cvv="123",
            )
        )
        self.assertEqual(created.order_no, "manual-provider-order")
        self.assertEqual(created.card_key, "DIRECT-manual-key")
        self.assertIsNone(provider._sensitive_status_expectation)
        self.assertEqual(len(transport.calls), 1)
        payload = json.loads(transport.calls[0][3].decode("utf-8"))
        self.assertNotIn("processing_order_ref", payload)
        self.assertNotIn("cdk", payload)

    def test_sensitive_input_and_provider_identity_are_absent_from_repr_and_logs(self) -> None:
        request = manual_input()
        service = ManualCatService(self.queue, FakeCatProvider())
        guard = PageAttemptGuard()
        result = service.submit_once(guard, request)
        rendered = " ".join((repr(request), repr(guard), repr(result), repr(service)))
        for forbidden in (
            "4242424242424242",
            "123",
            "accessToken",
            "synthetic.manual.signature",
            "fake-order-1",
            "DIRECT-fake-card-key",
        ):
            self.assertNotIn(forbidden, rendered)

        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Capture()
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            with self.assertRaises(ManualCatAttemptConsumed):
                service.submit_once(guard, request)
        finally:
            root.removeHandler(handler)
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
