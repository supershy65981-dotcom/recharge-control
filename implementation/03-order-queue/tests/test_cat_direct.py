from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from typing import Mapping
from unittest import mock

from cat_direct import (
    CAT_BASE_URL,
    CAT_USER_AGENT,
    CatDirectBusy,
    CatHttpProvider,
    CatProviderDisabled,
    CatProviderProtocolError,
    CatStatusManualRequired,
    CatProviderUnavailable,
    ContractShape,
    DirectCard,
    DirectCreateInput,
    DirectExecutionLoop,
    DirectOrderControl,
    DirectPollingLoop,
    FakeCatProvider,
    HttpReply,
    ProviderCreation,
    ProviderOrderState,
    UrlLibTransport,
)
from minimal_order_queue import InvalidTransition, MinimalOrderQueue


BASE_TIME_MS = 1_800_000_000_000


def envelope(data: object, *, code: int = 0) -> bytes:
    return json.dumps(
        {"code": code, "message": "synthetic", "data": data},
        separators=(",", ":"),
    ).encode("utf-8")


def synthetic_session(email: str = "customer@example.test") -> str:
    return json.dumps(
        {
            "user": {"email": email},
            "account": {"id": "synthetic-account"},
            "accessToken": "synthetic.payload.signature",
            "sessionToken": "",
            "extra": {"must": "survive"},
        },
        separators=(",", ":"),
    )


class ScriptedTransport:
    def __init__(self, *items: HttpReply | Exception) -> None:
        self.items = list(items)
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
        if not self.items:
            raise AssertionError("unexpected HTTP request")
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeCardPort:
    def __init__(self, card: DirectCard | None = None) -> None:
        self.card = card
        self.obtain_calls: list[tuple[str, str, str | None]] = []
        self.outcomes: dict[str, tuple[str, bool, str | None]] = {}
        self.outcome_calls: list[tuple[str, str, bool, str | None]] = []
        self.obtain_error: Exception | None = None
        self.outcome_error: Exception | None = None
        self.card_failure_count = 0

    def obtain_card(
        self,
        processing_order_ref: str,
        category: str,
        current_lock_ref: str | None,
    ) -> DirectCard | None:
        self.obtain_calls.append(
            (processing_order_ref, category, current_lock_ref)
        )
        if self.obtain_error is not None:
            raise self.obtain_error
        if (
            self.card is not None
            and current_lock_ref is not None
            and self.card.lock_ref != current_lock_ref
        ):
            raise AssertionError("locked card identity changed")
        return self.card

    def record_outcome(
        self,
        processing_order_ref: str,
        card_lock_ref: str,
        succeeded: bool,
        failure_category: str | None,
    ) -> None:
        self.outcome_calls.append(
            (processing_order_ref, card_lock_ref, succeeded, failure_category)
        )
        if self.outcome_error is not None:
            raise self.outcome_error
        existing = self.outcomes.get(processing_order_ref)
        value = (card_lock_ref, succeeded, failure_category)
        if existing is not None:
            self.assert_same(existing, value)
            return
        self.outcomes[processing_order_ref] = value
        if not succeeded and failure_category == "card":
            self.card_failure_count += 1

    @staticmethod
    def assert_same(
        existing: tuple[str, bool, str | None],
        value: tuple[str, bool, str | None],
    ) -> None:
        if existing != value:
            raise AssertionError("outcome identity changed")


class BlockingCreateProvider(FakeCatProvider):
    def __init__(self) -> None:
        super().__init__()
        self.create_entered = threading.Event()
        self.release_create = threading.Event()

    def create_direct(self, request: DirectCreateInput) -> ProviderCreation:
        creation = super().create_direct(request)
        self.create_entered.set()
        if not self.release_create.wait(timeout=3):
            raise CatProviderUnavailable("synthetic blocked create timed out")
        return creation


class BlockingQueryProvider(FakeCatProvider):
    def __init__(self, *states: ProviderOrderState | Exception) -> None:
        super().__init__(states=states)
        self.query_entered = threading.Event()
        self.release_query = threading.Event()

    def query_status(self, card_key: str) -> ProviderOrderState:
        self.query_entered.set()
        if not self.release_query.wait(timeout=3):
            raise CatProviderUnavailable("synthetic blocked query timed out")
        return super().query_status(card_key)


class FakeExceptionNotifier:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self.error = error

    def publish(
        self,
        event_code: str,
        processing_order_ref: str,
        category: str,
        occurred_at: str,
    ) -> None:
        self.calls.append(
            (event_code, processing_order_ref, category, occurred_at)
        )
        if self.error is not None:
            raise self.error


class CatHttpProviderTestCase(unittest.TestCase):
    def card(self) -> DirectCard:
        return DirectCard(
            lock_ref="synthetic-lock",
            card_number="4242424242424242",
            exp_month=3,
            exp_year=2029,
            cvv="123",
        )

    def create_input(self, category: str = "pro_5x") -> DirectCreateInput:
        return DirectCreateInput(
            processing_order_ref="synthetic-order",
            category=category,
            email="customer@example.test",
            session_json=synthetic_session(),
            card=self.card(),
        )

    def test_real_http_adapter_is_disabled_by_default(self) -> None:
        transport = ScriptedTransport()
        provider = CatHttpProvider(
            api_key="synthetic-api-key",
            transport=transport,
        )
        with self.assertRaises(CatProviderDisabled):
            provider.check_account()
        with self.assertRaises(CatProviderDisabled):
            provider.create_direct(self.create_input())
        with self.assertRaises(CatProviderDisabled):
            provider.query_status("DIRECT-synthetic-key")
        self.assertEqual(transport.calls, [])

        with self.assertRaises(TypeError):
            CatHttpProvider(enabled="false", transport=transport)  # type: ignore[arg-type]

    def test_real_http_adapter_accepts_only_the_canonical_base_url(self) -> None:
        for value in (
            CAT_BASE_URL + "/",
            CAT_BASE_URL + "?",
            CAT_BASE_URL + "#",
            CAT_BASE_URL.replace("https://", "http://"),
            CAT_BASE_URL.replace("gptpayserve.catfree.me", "example.test"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    CatHttpProvider(base_url=value)

    def test_real_http_adapter_ignores_ambient_proxy_configuration(self) -> None:
        with mock.patch.dict(
            "os.environ",
            {
                "HTTP_PROXY": "http://ambient-proxy.invalid:8080",
                "HTTPS_PROXY": "http://ambient-proxy.invalid:8443",
            },
            clear=False,
        ), mock.patch(
            "urllib.request.getproxies",
            side_effect=AssertionError("ambient proxies must not be consulted"),
        ):
            transport = UrlLibTransport()
        proxy_handlers = [
            handler
            for handler in transport._opener.handlers
            if isinstance(handler, urllib.request.ProxyHandler)
        ]
        self.assertEqual([], proxy_handlers)

    def test_account_check_uses_exact_endpoint_and_in_memory_shape_hook(self) -> None:
        reply = HttpReply(
            status=200,
            body=envelope(
                {
                    "id": "synthetic-user",
                    "username": "synthetic",
                    "email": "provider@example.test",
                    "points": 120,
                    "role": "normal",
                    "status": "active",
                    "is_active": True,
                    "synthetic-secret-as-key": "ignored",
                }
            ),
        )
        transport = ScriptedTransport(reply, reply)
        shapes: list[ContractShape] = []
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
            contract_hook=shapes.append,
        )
        self.assertEqual(provider.check_account().points, 120)
        self.assertEqual(provider.check_account().points, 120)
        method, url, headers, body = transport.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(url, CAT_BASE_URL + "/third-party/user")
        self.assertEqual(headers["X-API-Key"], "synthetic-api-key")
        self.assertEqual(CAT_USER_AGENT, headers["User-Agent"])
        self.assertNotIn("synthetic-api-key", headers["User-Agent"])
        self.assertIsNone(body)
        self.assertEqual(len(shapes), 1)
        self.assertEqual(shapes[0].operation, "account")
        self.assertIn("points", shapes[0].data_keys)
        self.assertEqual(shapes[0].unknown_data_key_count, 1)
        self.assertNotIn("synthetic-secret-as-key", repr(shapes[0]))
        self.assertNotIn("synthetic-api-key", repr(shapes[0]))

    def test_create_direct_uses_exact_payload_and_category_mapping(self) -> None:
        transport = ScriptedTransport(
            HttpReply(
                status=201,
                body=envelope(
                    {
                        "order_no": "synthetic-provider-order",
                        "status": "processing",
                        "email": "customer@example.test",
                        "pay_link": None,
                        "payment_amount": None,
                        "payment_currency": None,
                        "message": "synthetic",
                        "card_key": "DIRECT-synthetic-key",
                        "order_type": "direct",
                        "plan_type": "pro5",
                    }
                ),
            )
        )
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
        )
        result = provider.create_direct(self.create_input())
        self.assertEqual(result.order_no, "synthetic-provider-order")
        self.assertEqual(result.card_key, "DIRECT-synthetic-key")
        self.assertNotIn("synthetic-provider-order", repr(result))
        self.assertNotIn("DIRECT-synthetic-key", repr(result))
        method, url, headers, raw_body = transport.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, CAT_BASE_URL + "/third-party/orders/direct")
        self.assertEqual(CAT_USER_AGENT, headers["User-Agent"])
        self.assertNotIn("synthetic-api-key", headers["User-Agent"])
        self.assertNotIn("synthetic", headers["User-Agent"])
        payload = json.loads(raw_body.decode("utf-8"))  # type: ignore[union-attr]
        self.assertEqual(
            set(payload),
            {
                "orderType",
                "cardNumber",
                "expMonth",
                "expYear",
                "cvv",
                "token",
                "planType",
            },
        )
        self.assertEqual(payload["orderType"], "direct")
        self.assertEqual(payload["planType"], "pro5")
        self.assertEqual(payload["expMonth"], 3)
        self.assertEqual(payload["expYear"], 2029)
        self.assertEqual(payload["token"]["extra"], {"must": "survive"})

    def test_create_transport_failure_is_not_retried(self) -> None:
        transport = ScriptedTransport(CatProviderUnavailable("synthetic outage"))
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
        )
        with self.assertRaises(CatProviderUnavailable):
            provider.create_direct(self.create_input("plus"))
        self.assertEqual(len(transport.calls), 1)

    def test_invalid_session_error_does_not_chain_original_session(self) -> None:
        request = DirectCreateInput(
            processing_order_ref="synthetic-order",
            category="plus",
            email="customer@example.test",
            session_json="{synthetic-sensitive-session",
            card=self.card(),
        )
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=ScriptedTransport(),
        )
        with self.assertRaises(ValueError) as raised:
            provider.create_direct(request)
        self.assertIsNone(raised.exception.__cause__)

    def test_status_projection_drops_raw_sensitive_response_fields(self) -> None:
        transport = ScriptedTransport(
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "latest-order",
                        "order_type": "direct",
                        "plan_type": "plus",
                        "card_key": "DIRECT-synthetic-key",
                        "bank_card_no": "4242424242424242",
                        "token": {"accessToken": "synthetic.payload.signature"},
                        "retry_attempt": 2,
                        "status": "failed",
                        "failure_reason": "synthetic failure",
                        "payment_result": {
                            "failure_category": "card",
                            "failure_detail": "not retained",
                        },
                        "created_at": "2026-8-9 00:00:00",
                        "updated_at": "2026-8-9 00:00:03",
                    }
                ),
            )
        )
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
        )
        state = provider.query_status("DIRECT-synthetic-key")
        self.assertEqual(
            state,
            ProviderOrderState(
                order_no="latest-order",
                status="failed",
                retry_attempt=2,
                failure_category="card",
            ),
        )
        self.assertNotIn("4242424242424242", repr(state))
        self.assertNotIn("accessToken", repr(state))
        self.assertNotIn("latest-order", repr(state))

    def test_status_rejects_a_different_returned_card_key(self) -> None:
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=ScriptedTransport(
                HttpReply(
                    status=200,
                    body=envelope(
                        {
                            "order_no": "latest-order",
                            "card_key": "DIRECT-other-key",
                            "retry_attempt": 1,
                            "status": "processing",
                        }
                    ),
                )
            ),
        )
        with self.assertRaises(CatProviderProtocolError):
            provider.query_status("DIRECT-synthetic-key")

    def test_sensitive_status_audit_matches_once_then_ignores_echo_values(self) -> None:
        token = json.loads(synthetic_session())
        transport = ScriptedTransport(
            HttpReply(
                status=201,
                body=envelope(
                    {
                        "order_no": "initial-order",
                        "status": "processing",
                        "email": "customer@example.test",
                        "card_key": "DIRECT-audit-key",
                        "order_type": "direct",
                        "plan_type": "pro5",
                    }
                ),
            ),
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "attempt-1",
                        "card_key": "DIRECT-audit-key",
                        "bank_card_no": "4242424242424242",
                        "token": token,
                        "retry_attempt": 1,
                        "status": "processing",
                    }
                ),
            ),
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "attempt-2",
                        "card_key": "DIRECT-audit-key",
                        "bank_card_no": "4000000000000002",
                        "token": {"synthetic": "ignored-after-first-audit"},
                        "retry_attempt": 2,
                        "status": "processing",
                    }
                ),
            ),
        )
        audit_results: list[bool] = []
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
            sensitive_status_audit_hook=audit_results.append,
        )
        provider.create_direct(self.create_input())
        first = provider.query_status("DIRECT-audit-key")
        second = provider.query_status("DIRECT-audit-key")
        self.assertEqual((first.retry_attempt, second.retry_attempt), (1, 2))
        self.assertEqual(audit_results, [True])
        self.assertIsNone(provider._sensitive_status_expectation)
        provider_state = repr(provider.__dict__)
        self.assertNotIn("4242424242424242", provider_state)
        self.assertNotIn("synthetic.payload.signature", provider_state)

    def test_sensitive_status_audit_mismatch_is_safe_and_not_repeated(self) -> None:
        transport = ScriptedTransport(
            HttpReply(
                status=201,
                body=envelope(
                    {
                        "order_no": "initial-order",
                        "status": "processing",
                        "email": "customer@example.test",
                        "card_key": "DIRECT-audit-key",
                        "order_type": "direct",
                        "plan_type": "plus",
                    }
                ),
            ),
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "attempt-1",
                        "card_key": "DIRECT-audit-key",
                        "bank_card_no": "4000000000000002",
                        "token": {"synthetic": "mismatch"},
                        "retry_attempt": 1,
                        "status": "processing",
                    }
                ),
            ),
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "attempt-2",
                        "card_key": "DIRECT-audit-key",
                        "bank_card_no": "4000000000000002",
                        "token": {"synthetic": "still-ignored"},
                        "retry_attempt": 2,
                        "status": "processing",
                    }
                ),
            ),
        )
        audit_results: list[bool] = []
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
            sensitive_status_audit_hook=audit_results.append,
        )
        provider.create_direct(self.create_input("plus"))
        with self.assertRaises(CatStatusManualRequired) as raised:
            provider.query_status("DIRECT-audit-key")
        self.assertEqual(audit_results, [False])
        self.assertNotIn("4000000000000002", str(raised.exception))
        self.assertNotIn("mismatch", str(raised.exception))
        self.assertEqual(
            provider.query_status("DIRECT-audit-key").retry_attempt,
            2,
        )
        self.assertEqual(audit_results, [False])

    def test_retry_attempt_outside_one_to_three_is_terminal_protocol_error(
        self,
    ) -> None:
        audit_results: list[bool] = []
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=ScriptedTransport(
                HttpReply(
                    status=201,
                    body=envelope(
                        {
                            "order_no": "initial-order",
                            "status": "processing",
                            "email": "customer@example.test",
                            "card_key": "DIRECT-synthetic-key",
                            "order_type": "direct",
                            "plan_type": "plus",
                        }
                    ),
                ),
                HttpReply(
                    status=200,
                    body=envelope(
                        {
                            "order_no": "attempt-4",
                            "card_key": "DIRECT-synthetic-key",
                            "retry_attempt": 4,
                            "status": "processing",
                        }
                    ),
                )
            ),
            sensitive_status_audit_hook=audit_results.append,
        )
        provider.create_direct(self.create_input("plus"))
        with self.assertRaises(CatStatusManualRequired):
            provider.query_status("DIRECT-synthetic-key")
        self.assertEqual(audit_results, [])
        self.assertIsNone(provider._sensitive_status_expectation)
        with self.assertRaises(ValueError):
            ProviderOrderState("attempt-4", "processing", 4)


class DirectLoopsTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_directory.name) / "orders.sqlite3"
        self.queue = MinimalOrderQueue(self.database_path)
        self.queue.migrate()
        self.card_port = FakeCardPort(
            DirectCard(
                lock_ref="synthetic-lock-1",
                card_number="4242424242424242",
                exp_month=12,
                exp_year=2032,
                cvv="123",
            )
        )

    def tearDown(self) -> None:
        self.temp_directory.cleanup()

    def create_order(
        self,
        reference: str = "order-1",
        cdk: str = "Synthetic-CDK-1",
        category: str = "plus",
    ) -> None:
        self.queue.create_order(
            reference,
            cdk,
            category,
            synthetic_session(f"{reference}@example.test"),
            now_ms=BASE_TIME_MS - 1_000,
        )

    def submit(
        self,
        states: tuple[ProviderOrderState | Exception, ...] = (),
    ) -> FakeCatProvider:
        self.create_order()
        provider = FakeCatProvider(states=states)
        result = DirectExecutionLoop(
            self.queue, provider, self.card_port
        ).run_once(now_ms=BASE_TIME_MS)
        self.assertEqual(result.action, "submitted")
        return provider

    def raw_snapshot(self, reference: str) -> tuple[object, ...]:
        connection = sqlite3.connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT * FROM processing_orders WHERE processing_order_ref = ?",
                (reference,),
            ).fetchone()
            assert row is not None
            return tuple(row)
        finally:
            connection.close()

    def test_no_points_no_card_and_account_error_each_keep_head_first(self) -> None:
        cases = (
            (FakeCatProvider(points=9), self.card_port, "insufficient_points"),
            (FakeCatProvider(), FakeCardPort(None), "waiting_card"),
            (
                FakeCatProvider(
                    account_error=CatProviderUnavailable("synthetic outage")
                ),
                self.card_port,
                "provider_unavailable",
            ),
        )
        for index, (provider, port, expected) in enumerate(cases):
            with self.subTest(expected=expected):
                path = Path(self.temp_directory.name) / f"case-{index}.sqlite3"
                queue = MinimalOrderQueue(path)
                queue.migrate()
                queue.create_order(
                    "head",
                    f"Synthetic-Head-{index}",
                    "plus",
                    synthetic_session(),
                    now_ms=BASE_TIME_MS,
                )
                queue.create_order(
                    "later",
                    f"Synthetic-Later-{index}",
                    "pro_5x",
                    synthetic_session("later@example.test"),
                    now_ms=BASE_TIME_MS + 1,
                )
                result = DirectExecutionLoop(queue, provider, port).run_once(
                    now_ms=BASE_TIME_MS + 2
                )
                self.assertEqual(result.action, expected)
                self.assertEqual(queue.execution_head().processing_order_ref, "head")  # type: ignore[union-attr]
                self.assertEqual(provider.create_calls, 0)

    def test_create_is_called_once_and_provider_identity_is_persisted(self) -> None:
        self.create_order(category="pro_20x")
        provider = FakeCatProvider(
            creation=ProviderCreation("provider-order-1", "DIRECT-key-1")
        )
        loop = DirectExecutionLoop(self.queue, provider, self.card_port)
        first = loop.run_once(now_ms=BASE_TIME_MS)
        second = loop.run_once(now_ms=BASE_TIME_MS + 1)
        self.assertEqual(first.action, "submitted")
        self.assertEqual(second.action, "blocked")
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(provider.observed_plan_types, ["pro20"])
        self.assertEqual(provider.observed_idempotency_keys, ["order-1"])
        self.assertEqual(self.queue.get_order("order-1").status, "provider_processing")
        row = self.raw_snapshot("order-1")
        self.assertIn("provider-order-1", row)
        self.assertIn("DIRECT-key-1", row)

    def test_overlapping_execution_calls_are_nonblocking_and_do_not_mark_manual(
        self,
    ) -> None:
        self.create_order()
        provider = BlockingCreateProvider()
        first_loop = DirectExecutionLoop(self.queue, provider, self.card_port)
        second_loop = DirectExecutionLoop(
            MinimalOrderQueue(self.database_path),
            provider,
            self.card_port,
        )
        first_results = []
        first_errors: list[BaseException] = []

        def run_first() -> None:
            try:
                first_results.append(first_loop.run_once(now_ms=BASE_TIME_MS))
            except BaseException as exc:
                first_errors.append(exc)

        worker = threading.Thread(target=run_first)
        worker.start()
        try:
            self.assertTrue(provider.create_entered.wait(timeout=2))
            overlapping = second_loop.run_once(now_ms=BASE_TIME_MS + 1)
            self.assertEqual(overlapping.action, "busy")
            self.assertEqual(self.queue.get_order("order-1").status, "submitting")
            with self.assertRaises(CatDirectBusy):
                DirectOrderControl(
                    self.queue,
                    provider,
                    self.card_port,
                ).resolve(
                    "order-1",
                    "failed",
                    now_ms=BASE_TIME_MS + 1,
                )
            with self.assertRaises(InvalidTransition):
                self.queue.resolve_manually(
                    "order-1",
                    "failed",
                    now_ms=BASE_TIME_MS + 1,
                )
        finally:
            provider.release_create.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(first_errors, [])
        self.assertEqual([result.action for result in first_results], ["submitted"])
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(self.queue.get_order("order-1").status, "provider_processing")

    def test_overlapping_poll_calls_are_nonblocking_and_query_once(self) -> None:
        self.create_order()
        provider = BlockingQueryProvider(
            ProviderOrderState("attempt-1", "processing", 1)
        )
        self.assertEqual(
            DirectExecutionLoop(
                self.queue,
                provider,
                self.card_port,
            ).run_once(now_ms=BASE_TIME_MS).action,
            "submitted",
        )
        first_loop = DirectPollingLoop(self.queue, provider, self.card_port)
        second_loop = DirectPollingLoop(
            MinimalOrderQueue(self.database_path),
            provider,
            self.card_port,
        )
        first_results = []
        first_errors: list[BaseException] = []

        def run_first() -> None:
            try:
                first_results.append(
                    first_loop.run_once(now_ms=BASE_TIME_MS + 3_000)
                )
            except BaseException as exc:
                first_errors.append(exc)

        worker = threading.Thread(target=run_first)
        worker.start()
        try:
            self.assertTrue(provider.query_entered.wait(timeout=2))
            self.assertEqual(
                second_loop.run_once(now_ms=BASE_TIME_MS + 3_001).action,
                "busy",
            )
        finally:
            provider.release_query.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(first_errors, [])
        self.assertEqual(
            [result.action for result in first_results],
            ["provider_processing"],
        )
        self.assertEqual(provider.query_calls, 1)
        self.assertEqual(self.queue.get_order("order-1").status, "provider_processing")

    def test_poll_clock_starts_when_create_response_returns(self) -> None:
        self.create_order()
        provider = FakeCatProvider()
        with mock.patch(
            "cat_direct._now_ms",
            side_effect=(
                BASE_TIME_MS,
                BASE_TIME_MS + 12_000,
                BASE_TIME_MS + 15_000,
            ),
        ):
            result = DirectExecutionLoop(
                self.queue,
                provider,
                self.card_port,
            ).run_once()
        self.assertEqual(result.action, "submitted")
        polling = self.queue.polling_data()
        assert polling is not None
        self.assertEqual(polling.card_key_received_at_ms, BASE_TIME_MS + 15_000)
        self.assertEqual(polling.next_poll_at_ms, BASE_TIME_MS + 18_000)
        self.assertEqual(polling.poll_deadline_at_ms, BASE_TIME_MS + 315_000)

    def test_unknown_create_response_goes_manual_and_is_never_resubmitted(self) -> None:
        self.create_order()
        provider = FakeCatProvider(
            create_error=CatProviderUnavailable("synthetic timeout")
        )
        notifier = FakeExceptionNotifier()
        loop = DirectExecutionLoop(
            self.queue,
            provider,
            self.card_port,
            notifier=notifier,
        )
        self.assertEqual(
            loop.run_once(now_ms=BASE_TIME_MS).action,
            "submission_uncertain",
        )
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")
        self.assertEqual(loop.run_once(now_ms=BASE_TIME_MS + 10).action, "blocked")
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(self.card_port.outcomes, {})
        self.assertEqual(len(notifier.calls), 1)
        event_code, order_ref, category, occurred_at = notifier.calls[0]
        self.assertEqual(
            (event_code, order_ref, category),
            ("CREATE_UNCERTAIN", "order-1", "plus"),
        )
        self.assertTrue(occurred_at.endswith("Z"))
        self.assertNotIn("synthetic.payload.signature", repr(notifier.calls))
        self.assertNotIn("4242424242424242", repr(notifier.calls))

    def test_create_success_with_local_persistence_failure_goes_manual(self) -> None:
        self.create_order()
        provider = FakeCatProvider()
        with mock.patch.object(
            self.queue,
            "accept_provider_creation",
            side_effect=sqlite3.OperationalError("synthetic persistence failure"),
        ):
            result = DirectExecutionLoop(
                self.queue, provider, self.card_port
            ).run_once(now_ms=BASE_TIME_MS)
        self.assertEqual(result.action, "submission_persistence_error")
        self.assertEqual(provider.create_calls, 1)
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")

    def test_restart_with_submitting_state_fails_closed_without_create(self) -> None:
        self.create_order()
        self.queue.mark_ready_to_submit(
            "order-1", "synthetic-lock-1", now_ms=BASE_TIME_MS
        )
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS)
        provider = FakeCatProvider()
        result = DirectExecutionLoop(
            self.queue, provider, self.card_port
        ).run_once(now_ms=BASE_TIME_MS + 1)
        self.assertEqual(result.action, "submission_uncertain")
        self.assertEqual(provider.create_calls, 0)
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")

    def test_poll_uses_three_seconds_then_ten_seconds(self) -> None:
        provider = self.submit(
            (
                ProviderOrderState("p-1", "processing", 1),
                ProviderOrderState("p-1", "processing", 1),
            )
        )
        loop = DirectPollingLoop(self.queue, provider, self.card_port)
        self.assertEqual(loop.run_once(now_ms=BASE_TIME_MS + 2_999).action, "not_due")
        self.assertEqual(
            loop.run_once(now_ms=BASE_TIME_MS + 3_000).action,
            "provider_processing",
        )
        self.assertEqual(self.queue.polling_data().next_poll_at_ms, BASE_TIME_MS + 6_000)  # type: ignore[union-attr]
        self.assertEqual(
            loop.run_once(now_ms=BASE_TIME_MS + 30_000).action,
            "provider_processing",
        )
        self.assertEqual(self.queue.polling_data().next_poll_at_ms, BASE_TIME_MS + 40_000)  # type: ignore[union-attr]

    def test_failed_is_rechecked_after_three_seconds_before_card_failure(self) -> None:
        provider = self.submit(
            (
                ProviderOrderState("p-1", "failed", 1, "card"),
                ProviderOrderState("p-1", "failed", 1, "card"),
            )
        )
        loop = DirectPollingLoop(self.queue, provider, self.card_port)
        first = loop.run_once(now_ms=BASE_TIME_MS + 3_000)
        self.assertEqual(first.action, "failed_recheck_scheduled")
        self.assertEqual(self.card_port.card_failure_count, 0)
        self.assertEqual(loop.run_once(now_ms=BASE_TIME_MS + 5_999).action, "not_due")
        final = loop.run_once(now_ms=BASE_TIME_MS + 6_000)
        self.assertEqual(final.action, "failed")
        self.assertEqual(self.queue.get_order("order-1").status, "failed")
        self.assertEqual(self.card_port.card_failure_count, 1)
        self.assertEqual(len(self.card_port.outcomes), 1)

    def test_provider_internal_retry_clears_first_failed_and_continues(self) -> None:
        provider = self.submit(
            (
                ProviderOrderState("p-1", "failed", 1, "provider"),
                ProviderOrderState("p-2", "processing", 2),
                ProviderOrderState("p-3", "success", 3),
            )
        )
        loop = DirectPollingLoop(self.queue, provider, self.card_port)
        loop.run_once(now_ms=BASE_TIME_MS + 3_000)
        continued = loop.run_once(now_ms=BASE_TIME_MS + 6_000)
        self.assertEqual(continued.action, "provider_processing")
        row = self.raw_snapshot("order-1")
        self.assertNotIn(BASE_TIME_MS + 3_000, row)
        success = loop.run_once(now_ms=BASE_TIME_MS + 9_000)
        self.assertEqual(success.action, "succeeded")
        self.assertEqual(self.queue.get_order("order-1").status, "succeeded")
        connection = sqlite3.connect(self.database_path)
        try:
            identity = connection.execute(
                """
                SELECT provider_order_no, provider_retry_attempt
                FROM processing_orders
                WHERE processing_order_ref = 'order-1'
                """
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(identity, ("fake-order-1", 3))

    def test_customer_projection_full_email_and_session_immutability(self) -> None:
        self.create_order()
        cdk = "Synthetic-CDK-1"
        self.assertEqual(self.queue.lookup_customer_by_cdk(cdk).status, "processing")
        self.assertEqual(
            self.queue.lookup_customer_by_cdk(cdk).email,
            "order-1@example.test",
        )
        self.queue.mark_ready_to_submit(
            "order-1",
            "synthetic-lock-1",
            now_ms=BASE_TIME_MS,
        )
        self.assertEqual(self.queue.lookup_customer_by_cdk(cdk).status, "processing")
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS)
        self.assertEqual(self.queue.lookup_customer_by_cdk(cdk).status, "processing")
        self.queue.accept_provider_creation(
            "order-1",
            "initial-order",
            "DIRECT-customer-projection",
            now_ms=BASE_TIME_MS,
        )
        self.assertEqual(self.queue.lookup_customer_by_cdk(cdk).status, "processing")
        self.queue.mark_poll_timeout_manual(
            "order-1",
            now_ms=BASE_TIME_MS + 300_000,
        )
        self.assertEqual(
            self.queue.lookup_customer_by_cdk(cdk).status,
            "manual_review",
        )
        self.queue.resolve_manually(
            "order-1",
            "succeeded",
            now_ms=BASE_TIME_MS + 300_001,
        )
        self.assertEqual(self.queue.lookup_customer_by_cdk(cdk).status, "success")

        connection = sqlite3.connect(self.database_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    UPDATE processing_orders SET session_json = '{}'
                    WHERE processing_order_ref = 'order-1'
                    """
                )
            connection.rollback()
        finally:
            connection.close()

        self.queue.create_order(
            "order-2",
            "Synthetic-CDK-2",
            "pro_5x",
            synthetic_session("failed.full@example.test"),
            now_ms=BASE_TIME_MS + 300_002,
        )
        self.queue.resolve_manually(
            "order-2",
            "failed",
            now_ms=BASE_TIME_MS + 300_003,
        )
        failed = self.queue.lookup_customer_by_cdk("Synthetic-CDK-2")
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.email, "failed.full@example.test")

    def test_query_error_keeps_head_until_five_minute_manual_cutoff(self) -> None:
        provider = self.submit((CatProviderUnavailable("synthetic query outage"),))
        notifier = FakeExceptionNotifier(
            error=RuntimeError("synthetic notification outage")
        )
        loop = DirectPollingLoop(
            self.queue,
            provider,
            self.card_port,
            notifier=notifier,
        )
        self.assertEqual(loop.run_once(now_ms=BASE_TIME_MS + 3_000).action, "query_error")
        self.assertEqual(self.queue.get_order("order-1").status, "provider_processing")
        calls_before_deadline = provider.query_calls
        timeout = loop.run_once(now_ms=BASE_TIME_MS + 300_000)
        self.assertEqual(timeout.action, "poll_timeout")
        self.assertEqual(provider.query_calls, calls_before_deadline)
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")
        self.assertEqual(self.card_port.outcomes, {})
        self.assertEqual(
            [call[:3] for call in notifier.calls],
            [("MANUAL_TIMEOUT", "order-1", "plus")],
        )
        self.assertEqual(
            loop.run_once(now_ms=BASE_TIME_MS + 300_001).action,
            "idle",
        )
        self.assertEqual(len(notifier.calls), 1)

    def test_sensitive_audit_mismatch_enters_manual_without_echo_persistence(
        self,
    ) -> None:
        self.create_order()
        self.queue.mark_ready_to_submit(
            "order-1",
            "synthetic-lock-1",
            now_ms=BASE_TIME_MS,
        )
        self.queue.begin_submission("order-1", now_ms=BASE_TIME_MS)
        self.queue.accept_provider_creation(
            "order-1",
            "initial-order",
            "DIRECT-audit-key",
            now_ms=BASE_TIME_MS,
        )
        expected_session = synthetic_session("order-1@example.test")
        transport = ScriptedTransport(
            HttpReply(
                status=201,
                body=envelope(
                    {
                        "order_no": "initial-order",
                        "status": "processing",
                        "email": "order-1@example.test",
                        "card_key": "DIRECT-audit-key",
                        "order_type": "direct",
                        "plan_type": "plus",
                    }
                ),
            ),
            HttpReply(
                status=200,
                body=envelope(
                    {
                        "order_no": "attempt-1",
                        "card_key": "DIRECT-audit-key",
                        "bank_card_no": "4000000000000002",
                        "token": {"synthetic": "mismatch-echo"},
                        "retry_attempt": 1,
                        "status": "processing",
                    }
                ),
            ),
        )
        audits: list[bool] = []
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=transport,
            sensitive_status_audit_hook=audits.append,
        )
        assert self.card_port.card is not None
        provider.create_direct(
            DirectCreateInput(
                processing_order_ref="order-1",
                category="plus",
                email="order-1@example.test",
                session_json=expected_session,
                card=self.card_port.card,
            )
        )
        result = DirectPollingLoop(
            self.queue,
            provider,
            self.card_port,
        ).run_once(now_ms=BASE_TIME_MS + 3_000)
        self.assertEqual(result.action, "provider_protocol_manual")
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")
        self.assertEqual(audits, [False])
        persisted = repr(self.raw_snapshot("order-1"))
        self.assertNotIn("4000000000000002", persisted)
        self.assertNotIn("mismatch-echo", persisted)

    def test_retry_attempt_four_enters_manual_review(self) -> None:
        self.submit()
        provider = CatHttpProvider(
            enabled=True,
            api_key="synthetic-api-key",
            transport=ScriptedTransport(
                HttpReply(
                    status=200,
                    body=envelope(
                        {
                            "order_no": "attempt-4",
                            "card_key": "DIRECT-fake-card-key",
                            "retry_attempt": 4,
                            "status": "processing",
                        }
                    ),
                )
            ),
        )
        result = DirectPollingLoop(
            self.queue,
            provider,
            self.card_port,
        ).run_once(now_ms=BASE_TIME_MS + 3_000)
        self.assertEqual(result.action, "provider_protocol_manual")
        self.assertEqual(self.queue.get_order("order-1").status, "manual_review")

    def test_manual_query_returns_provider_result_without_database_write(self) -> None:
        provider = self.submit(
            (ProviderOrderState("p-1", "success", 1),)
        )
        before = self.raw_snapshot("order-1")
        result = DirectOrderControl(
            self.queue, provider, self.card_port
        ).query_provider_once("order-1")
        after = self.raw_snapshot("order-1")
        self.assertEqual(result.status, "success")
        self.assertEqual(after, before)
        self.assertEqual(self.card_port.outcomes, {})

    def test_timeout_and_admin_resolution_clear_pending_sensitive_audit(self) -> None:
        self.submit()
        provider = CatHttpProvider(
            sensitive_status_audit_hook=lambda matched: None,
        )
        provider._stage_sensitive_status_audit(
            "4242424242424242",
            json.loads(synthetic_session("order-1@example.test")),
        )
        self.assertIsNotNone(provider._sensitive_status_expectation)
        timed_out = DirectPollingLoop(
            self.queue,
            provider,
            self.card_port,
        ).run_once(now_ms=BASE_TIME_MS + 300_000)
        self.assertEqual(timed_out.action, "poll_timeout")
        self.assertIsNone(provider._sensitive_status_expectation)

        provider._stage_sensitive_status_audit(
            "4242424242424242",
            json.loads(synthetic_session("order-1@example.test")),
        )
        self.assertIsNotNone(provider._sensitive_status_expectation)
        DirectOrderControl(
            self.queue,
            provider,
            self.card_port,
        ).resolve("order-1", "succeeded", now_ms=BASE_TIME_MS + 300_001)
        self.assertIsNone(provider._sensitive_status_expectation)

    def test_unrelated_admin_resolution_keeps_active_order_sensitive_audit(
        self,
    ) -> None:
        self.submit()
        self.create_order(
            "order-2",
            "Synthetic-CDK-2",
            "pro_5x",
        )
        provider = CatHttpProvider(
            sensitive_status_audit_hook=lambda matched: None,
        )
        provider._stage_sensitive_status_audit(
            "4242424242424242",
            json.loads(synthetic_session("order-1@example.test")),
        )

        DirectOrderControl(
            self.queue,
            provider,
            self.card_port,
        ).resolve("order-2", "succeeded", now_ms=BASE_TIME_MS + 1)

        self.assertEqual(self.queue.get_order("order-1").status, "provider_processing")
        self.assertEqual(self.queue.get_order("order-2").status, "succeeded")
        self.assertIsNotNone(provider._sensitive_status_expectation)

    def test_manual_query_cannot_consume_pending_sensitive_audit(self) -> None:
        self.submit()
        provider = CatHttpProvider(
            sensitive_status_audit_hook=lambda matched: None,
        )
        provider._stage_sensitive_status_audit(
            "4242424242424242",
            json.loads(synthetic_session("order-1@example.test")),
        )
        before = self.raw_snapshot("order-1")
        with self.assertRaises(CatStatusManualRequired):
            DirectOrderControl(
                self.queue,
                provider,
                self.card_port,
            ).query_provider_once("order-1")
        after = self.raw_snapshot("order-1")
        self.assertEqual(after, before)
        self.assertIsNotNone(provider._sensitive_status_expectation)

    def test_admin_failure_unknown_does_not_increment_card_failure(self) -> None:
        self.create_order()
        provider = FakeCatProvider(
            create_error=CatProviderUnavailable("synthetic timeout")
        )
        DirectExecutionLoop(self.queue, provider, self.card_port).run_once(
            now_ms=BASE_TIME_MS
        )
        resolution = DirectOrderControl(
            self.queue, provider, self.card_port
        ).resolve("order-1", "failed", now_ms=BASE_TIME_MS + 1)
        self.assertEqual(resolution.order.failure_category, "unknown")
        self.assertTrue(resolution.card_outcome_reported)
        self.assertEqual(self.card_port.card_failure_count, 0)
        self.assertEqual(
            self.card_port.outcomes["order-1"],
            ("synthetic-lock-1", False, "unknown"),
        )

    def test_card_outcome_error_is_isolated_and_retried_before_next_order(self) -> None:
        provider = self.submit((ProviderOrderState("p-1", "success", 1),))
        self.card_port.outcome_error = RuntimeError("synthetic 04 outage")
        polling = DirectPollingLoop(self.queue, provider, self.card_port)
        self.assertEqual(
            polling.run_once(now_ms=BASE_TIME_MS + 3_000).action,
            "succeeded_card_outcome_pending",
        )
        self.queue.create_order(
            "order-2",
            "Synthetic-CDK-2",
            "plus",
            synthetic_session("second@example.test"),
            now_ms=BASE_TIME_MS + 4_000,
        )
        execution = DirectExecutionLoop(self.queue, provider, self.card_port)
        self.assertEqual(
            execution.run_once(now_ms=BASE_TIME_MS + 4_001).action,
            "card_outcome_error",
        )
        self.card_port.outcome_error = None
        self.card_port.card = DirectCard(
            lock_ref="synthetic-lock-2",
            card_number="4000000000000002",
            exp_month=11,
            exp_year=2033,
            cvv="321",
        )
        provider.creation = ProviderCreation(
            "fake-order-2", "DIRECT-fake-card-key-2"
        )
        execution.run_once(now_ms=BASE_TIME_MS + 4_002)
        self.assertIn("order-1", self.card_port.outcomes)

    def test_local_outcome_mark_failure_retries_the_same_idempotent_04_outcome(
        self,
    ) -> None:
        provider = self.submit((ProviderOrderState("fake-order-1", "success", 1),))
        polling = DirectPollingLoop(self.queue, provider, self.card_port)
        with mock.patch.object(
            self.queue,
            "mark_card_outcome_reported",
            side_effect=sqlite3.OperationalError("synthetic local mark failure"),
        ):
            first = polling.run_once(now_ms=BASE_TIME_MS + 3_000)
        self.assertEqual(first.action, "succeeded_card_outcome_pending")
        self.assertIsNotNone(self.queue.card_outcome_for("order-1"))
        self.assertEqual(len(self.card_port.outcome_calls), 1)

        retried = DirectExecutionLoop(
            self.queue,
            provider,
            self.card_port,
        ).run_once(now_ms=BASE_TIME_MS + 3_001)
        self.assertEqual(retried.action, "idle")
        self.assertIsNone(self.queue.card_outcome_for("order-1"))
        self.assertEqual(len(self.card_port.outcome_calls), 2)
        self.assertEqual(
            self.card_port.outcome_calls[0],
            self.card_port.outcome_calls[1],
        )


if __name__ == "__main__":
    unittest.main()
