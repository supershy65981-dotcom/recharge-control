from __future__ import annotations

import ast
import inspect
import json
import unittest
from pathlib import Path

from minimal_card_pool import MinimalCardPool
from minimal_credentials import WeComCredentials
from minimal_integrations import (
    NOTICE_CODES,
    WECOM_API_HOST,
    DirectCardMaterial,
    DisabledWeComExceptionNotifier,
    DisabledYikaCardProvider,
    FakeCardProvider,
    FakeWeComExceptionNotifier,
    IntegrationValidationError,
    NotificationDeliveryError,
    ProviderBalanceResult,
    ProviderCardLimits,
    ProviderCardSummary,
    ProviderFeeQuote,
    ProviderOperationResult,
    RedactedExceptionEvent,
    WeComAppSendPort,
    WeComExceptionNotifier,
    WeComTransportRequest,
    WeComTransportResponse,
    apply_provider_balance,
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


class MinimalProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = MinimalCardPool.open(now=lambda: "2026-08-08T00:00:00Z")
        self.domain.register_card(
            "card_provider-001", pool_name="plus", balance_minor=None
        )

    def tearDown(self) -> None:
        self.domain.close()

    def test_disabled_yika_provider_is_permanently_closed(self) -> None:
        provider = DisabledYikaCardProvider()
        self.assertFalse(provider.enabled)
        self.assertFalse(hasattr(provider, "__dict__"))
        result = apply_provider_balance(
            self.domain, provider, "card_provider-001"
        )
        self.assertEqual("DISABLED", result.status)
        self.assertIsNone(result.balance_minor)
        self.assertIsNone(self.domain.get_card("card_provider-001").balance_minor)
        self.assertIsNone(provider.read_card_material("card_provider-001"))

    def test_fake_provider_applies_only_successful_synthetic_reading(self) -> None:
        material = DirectCardMaterial(
            card_number="4242424242424242",
            exp_month=12,
            exp_year=2030,
            cvv="123",
        )
        provider = FakeCardProvider(
            {"card_provider-001": (750, "USD")},
            card_materials={"card_provider-001": material},
            error_card_ids=("card_provider-error",),
        )
        result = apply_provider_balance(
            self.domain, provider, "card_provider-001"
        )
        self.assertEqual("OK", result.status)
        card = self.domain.get_card("card_provider-001")
        self.assertEqual((750, "USD", 0, 0, 0), (
            card.balance_minor,
            card.currency,
            card.success_count,
            card.failure_count,
            card.total_use_count,
        ))
        self.assertIs(material, provider.read_card_material("card_provider-001"))
        self.assertNotIn("4242424242424242", repr(material))
        self.assertNotIn("123", repr(material))

        missing = apply_provider_balance(
            self.domain, provider, "card_provider-missing"
        )
        self.assertEqual("ERROR", missing.status)

    def test_provider_rejects_non_usd_readings(self) -> None:
        with self.assertRaises(IntegrationValidationError):
            FakeCardProvider({"card_provider-eur": (750, "EUR")})

    def test_provider_identifiers_reject_sensitive_shapes_and_redact_repr(self) -> None:
        sensitive_values = (
            "4242-4242-4242-4242",
            "123",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
            "session:secret",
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
            constructors = (
                lambda: ProviderBalanceResult("DISABLED", value),
                lambda: ProviderCardSummary(value, "ACTIVE", "USD"),
                lambda: ProviderCardLimits(value, 1, 2, 3),
                lambda: ProviderOperationResult(
                    "PENDING",
                    value,
                    "provider_request_safe",
                    "2026-08-09T00:00:00Z",
                ),
                lambda: ProviderFeeQuote(
                    "OPEN_CARD",
                    value,
                    100,
                    0,
                    0,
                    0,
                    "USD",
                    "2026-08-09T00:00:00Z",
                ),
                lambda: FakeCardProvider({value: (100, "USD")}),
            )
            for constructor in constructors:
                with self.subTest(value=value, constructor=constructor):
                    with self.assertRaises(IntegrationValidationError) as raised:
                        constructor()
                    self.assertNotIn(value, repr(raised.exception))

        valid_id = "832500000000001"
        records = (
            ProviderBalanceResult("DISABLED", valid_id),
            ProviderCardSummary(valid_id, "ACTIVE", "USD"),
            ProviderCardLimits(valid_id, 1, 2, 3),
            ProviderOperationResult(
                "PENDING",
                valid_id,
                "provider_request_safe",
                "2026-08-09T00:00:00Z",
            ),
            ProviderFeeQuote(
                "OPEN_CARD",
                "991004",
                100,
                0,
                0,
                0,
                "USD",
                "2026-08-09T00:00:00Z",
            ),
        )
        FakeCardProvider({valid_id: (100, "USD")})
        for record in records:
            self.assertNotIn(valid_id, repr(record))

    def test_provider_card_id_accepts_official_numeric_shape_only_in_card_fields(self) -> None:
        provider_card_id = "4111" + "1" * 12
        records = (
            ProviderBalanceResult("DISABLED", provider_card_id),
            ProviderCardSummary(provider_card_id, "UNKNOWN", "USD"),
            ProviderCardLimits(provider_card_id, 1, 2, 3),
            ProviderOperationResult(
                "PENDING",
                "provider_order_safe",
                "provider_request_safe",
                "2026-08-09T00:00:00Z",
                opened_card_id=provider_card_id,
            ),
        )
        self.assertEqual(provider_card_id, records[0].card_id)
        self.assertEqual("UNKNOWN", records[1].yika_status)
        with self.assertRaises(IntegrationValidationError):
            ProviderOperationResult(
                "PENDING",
                provider_card_id,
                "provider_request_safe",
                "2026-08-09T00:00:00Z",
            )
        with self.assertRaises(IntegrationValidationError):
            FakeCardProvider({provider_card_id: (100, "USD")})


class MinimalNotificationTests(unittest.TestCase):
    @staticmethod
    def credentials(*, enabled: bool) -> WeComCredentials:
        return WeComCredentials(
            "wwSyntheticCorp",
            "1000002",
            "synthetic-wecom-secret",
            "operator.synthetic",
            enabled=enabled,
        )

    class ScriptedTransport:
        end_to_end_tls = True
        endpoint_host = WECOM_API_HOST

        def __init__(self, responses):
            self.responses = list(responses)
            self.requests: list[WeComTransportRequest] = []

        def send(self, request: WeComTransportRequest) -> WeComTransportResponse:
            self.requests.append(request)
            if not self.responses:
                raise AssertionError("unexpected WeCom transport call")
            return self.responses.pop(0)

    @staticmethod
    def response(payload, *, status: int = 200, redirected: bool = False):
        return WeComTransportResponse(
            status,
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            redirected,
        )

    def test_notification_contract_is_exactly_four_fields_and_five_codes(self) -> None:
        self.assertEqual(
            (
                "CREATE_UNCERTAIN",
                "MANUAL_TIMEOUT",
                "PROVIDER_ACCOUNT_ERROR",
                "PROVIDER_API_ERROR",
                "CONFIG_TEST",
            ),
            NOTICE_CODES,
        )
        self.assertEqual(
            (
                "self",
                "event_code",
                "processing_order_ref",
                "category",
                "occurred_at",
            ),
            tuple(inspect.signature(WeComExceptionNotifier.publish).parameters),
        )
        self.assertEqual(
            (
                "event_code",
                "processing_order_ref",
                "category",
                "occurred_at",
            ),
            tuple(RedactedExceptionEvent.__dataclass_fields__),
        )

    def test_disabled_notifier_is_a_no_op(self) -> None:
        disabled = DisabledWeComExceptionNotifier()
        self.assertFalse(hasattr(disabled, "__dict__"))
        self.assertIsNone(
            disabled.publish(
                "CREATE_UNCERTAIN",
                "order_notice-001",
                "plus",
                "2026-08-08T00:00:00Z",
            )
        )

        class DisabledFailingSender:
            enabled = False

            def send(self, _event: RedactedExceptionEvent) -> None:
                raise AssertionError("disabled sender must not be called")

        notifier = WeComExceptionNotifier(DisabledFailingSender())
        self.assertIsNone(
            notifier.publish(
                "MANUAL_TIMEOUT",
                "order_notice-002",
                "pro_20x",
                "2026-08-08T00:00:00Z",
            )
        )

    def test_fake_notifier_captures_all_exact_redacted_events(self) -> None:
        notifier = FakeWeComExceptionNotifier()
        for index, event_code in enumerate(NOTICE_CODES):
            self.assertIsNone(
                notifier.publish(
                    event_code,
                    f"order_notice-{index}",
                    "plus",
                    "2026-08-08T00:00:00Z",
                )
            )
        self.assertEqual(
            tuple(
                RedactedExceptionEvent(
                    event_code,
                    f"order_notice-{index}",
                    "plus",
                    "2026-08-08T00:00:00Z",
                )
                for index, event_code in enumerate(NOTICE_CODES)
            ),
            notifier.events,
        )

    def test_app_sender_defaults_disabled_then_sends_redacted_event(self) -> None:
        disabled_transport = self.ScriptedTransport(())
        disabled_sender = WeComAppSendPort(
            self.credentials(enabled=False), disabled_transport
        )
        self.assertFalse(disabled_sender.enabled)
        self.assertNotIn("synthetic-wecom-secret", repr(disabled_sender))
        WeComExceptionNotifier(disabled_sender).publish(
            "PROVIDER_ACCOUNT_ERROR",
            "order_notice-disabled",
            "plus",
            "2026-08-08T00:00:00Z",
        )
        self.assertEqual([], disabled_transport.requests)

        transport = self.ScriptedTransport(
            (
                self.response(
                    {
                        "errcode": 0,
                        "access_token": "synthetic-access-token",
                        "expires_in": 7200,
                    }
                ),
                self.response({"errcode": 0, "errmsg": "ok"}),
            )
        )
        sender = WeComAppSendPort(self.credentials(enabled=True), transport)
        WeComExceptionNotifier(sender).publish(
            "PROVIDER_API_ERROR",
            "order_notice-send",
            "pro_20x",
            "2026-08-08T00:00:00Z",
        )
        self.assertEqual(2, len(transport.requests))
        token_request, send_request = transport.requests
        self.assertEqual("/cgi-bin/gettoken", token_request.path)
        self.assertEqual("/cgi-bin/message/send", send_request.path)
        self.assertFalse(send_request.allow_redirects)
        rendered = repr(token_request) + repr(send_request)
        self.assertNotIn("synthetic-wecom-secret", rendered)
        self.assertNotIn("synthetic-access-token", rendered)
        self.assertNotIn("order_notice-send", rendered)
        payload = json.loads(send_request.body.decode("utf-8"))
        content = payload["text"]["content"]
        self.assertIn("event_code=PROVIDER_API_ERROR", content)
        self.assertIn("processing_order_ref=order_notice-send", content)
        self.assertNotIn("session", content.lower())
        self.assertNotIn("cvv", content.lower())

    def test_token_cache_and_expiry_error_retry_exactly_once(self) -> None:
        transport = self.ScriptedTransport(
            (
                self.response(
                    {
                        "errcode": 0,
                        "access_token": "synthetic-token-one",
                        "expires_in": 7200,
                    }
                ),
                self.response({"errcode": 40014, "errmsg": "synthetic hidden"}),
                self.response(
                    {
                        "errcode": 0,
                        "access_token": "synthetic-token-two",
                        "expires_in": 7200,
                    }
                ),
                self.response({"errcode": 0, "errmsg": "ok"}),
            )
        )
        sender = WeComAppSendPort(self.credentials(enabled=True), transport)
        sender.send(
            RedactedExceptionEvent(
                "CREATE_UNCERTAIN",
                "order_token_retry",
                "plus",
                "2026-08-08T00:00:00Z",
            )
        )
        self.assertEqual(
            ["GET", "POST", "GET", "POST"],
            [request.method for request in transport.requests],
        )

    def test_injected_sender_rejects_redirect_and_sanitizes_status(self) -> None:
        transport = self.ScriptedTransport(
            (self.response({}, status=302, redirected=True),)
        )
        sender = WeComAppSendPort(self.credentials(enabled=True), transport)
        with self.assertRaises(NotificationDeliveryError) as raised:
            WeComExceptionNotifier(sender).publish(
                "CREATE_UNCERTAIN",
                "order_redirect",
                "plus",
                "2026-08-08T00:00:00Z",
            )
        self.assertEqual("notification delivery failed", str(raised.exception))
        self.assertFalse(transport.requests[0].allow_redirects)
        self.assertEqual(
            ("status_code", "body", "redirected"),
            tuple(WeComTransportResponse.__dataclass_fields__),
        )

    def test_notification_rejects_invalid_values_and_extra_sensitive_fields(self) -> None:
        notifier = FakeWeComExceptionNotifier()
        invalid_calls = (
            ("PROVIDER_FAILURE", "order_notice", "plus", "2026-08-08T00:00:00Z"),
            ("CREATE_UNCERTAIN", "order_notice", "public", "2026-08-08T00:00:00Z"),
            ("CREATE_UNCERTAIN", " order_notice", "plus", "2026-08-08T00:00:00Z"),
            ("CREATE_UNCERTAIN", "order_notice", "plus", "not-a-time"),
        )
        for values in invalid_calls:
            with self.subTest(values=values):
                with self.assertRaises(IntegrationValidationError):
                    notifier.publish(*values)

        accepted = {
            "event_code": "CREATE_UNCERTAIN",
            "processing_order_ref": "order_notice",
            "category": "plus",
            "occurred_at": "2026-08-08T00:00:00Z",
        }
        for field in (
            "session",
            "api_key",
            "card_number",
            "pan",
            "cvv",
            "message",
            "provider_payload",
        ):
            with self.subTest(field=field):
                with self.assertRaises(TypeError):
                    notifier.publish(**accepted, **{field: "synthetic-forbidden"})
        self.assertEqual((), notifier.events)

    def test_sender_failure_is_sanitized_and_not_captured(self) -> None:
        secret = "synthetic-provider-secret"
        notifier = FakeWeComExceptionNotifier(failure=RuntimeError(secret))
        with self.assertRaises(NotificationDeliveryError) as raised:
            notifier.publish(
                "MANUAL_TIMEOUT",
                "order_notice-failed",
                "pro_5x",
                "2026-08-08T00:00:00Z",
            )
        self.assertEqual("notification delivery failed", str(raised.exception))
        self.assertNotIn(secret, repr(raised.exception))
        self.assertEqual((), notifier.events)

    def test_sensitive_notification_refs_never_reach_sender(self) -> None:
        class CountingSender:
            enabled = True

            def __init__(self) -> None:
                self.calls = 0

            def send(self, _event: RedactedExceptionEvent) -> None:
                self.calls += 1

        sender = CountingSender()
        notifier = WeComExceptionNotifier(sender)
        sensitive_values = (
            "4111111111111111",
            "123",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
            "authorization:secret",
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
                with self.assertRaises(IntegrationValidationError):
                    notifier.publish(
                        "PROVIDER_API_ERROR",
                        value,
                        "plus",
                        "2026-08-09T00:00:00Z",
                    )
        self.assertEqual(0, sender.calls)

        transport = self.ScriptedTransport(())
        sender = WeComAppSendPort(self.credentials(enabled=True), transport)
        event = RedactedExceptionEvent(
            "PROVIDER_API_ERROR",
            "order_safe",
            "plus",
            "2026-08-09T00:00:00Z",
        )
        object.__setattr__(event, "processing_order_ref", "token:secret")
        with self.assertRaises(IntegrationValidationError):
            sender.send(event)
        self.assertEqual([], transport.requests)

    def test_integration_module_has_no_network_or_process_imports(self) -> None:
        source_path = Path(__file__).resolve().parents[1] / "minimal_integrations.py"
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported_roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        self.assertTrue(
            imported_roots.isdisjoint(
                {"socket", "http", "requests", "subprocess", "os"}
            )
        )
        self.assertNotIn("http://", source.lower())
        self.assertEqual(1, source.lower().count("qyapi.weixin.qq.com"))


if __name__ == "__main__":
    unittest.main()
