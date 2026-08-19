from __future__ import annotations

import io
import unittest
from urllib.parse import urlencode

from application import (
    SYSTEM_MAINTENANCE_PUBLIC_MESSAGE,
    CustomerSessionController,
    CustomerSessionPreview,
    SecuritySettings,
    create_application,
)


class MutableChannel:
    def __init__(self, enabled: object) -> None:
        self.enabled = enabled
        self.calls = 0

    def is_enabled(self):
        self.calls += 1
        return self.enabled


class CountingSessionService:
    def __init__(self) -> None:
        self.calls = 0

    def preview(self, _cdk: str, _session_json: str) -> CustomerSessionPreview:
        self.calls += 1
        return CustomerSessionPreview(
            "Synthetic User",
            "synthetic@example.test",
            "Free",
            "p" * 32,
            "2026-08-12T00:10:00Z",
            True,
        )


class CountingSubmission:
    def __init__(self) -> None:
        self.calls = 0

    def submit(self, _proof: str) -> None:
        self.calls += 1


class SubmissionChannelApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CountingSessionService()
        self.submission = CountingSubmission()
        self.channel = MutableChannel(False)
        self.controller = CustomerSessionController(
            self.service,
            self.submission,
            self.channel,
        )

    @staticmethod
    def _preview_body(marker: str = "synthetic-session-marker") -> bytes:
        return urlencode(
            {
                "action": "preview",
                "cdk": "Synthetic-CDK",
                "session_json": marker,
            }
        ).encode("utf-8")

    @staticmethod
    def _final_body() -> bytes:
        return urlencode({"action": "final", "proof": "p" * 32}).encode(
            "utf-8"
        )

    def _assert_maintenance(self, response, marker: str = "") -> None:
        text = response.body.decode("utf-8")
        self.assertEqual(503, response.status)
        self.assertIn(SYSTEM_MAINTENANCE_PUBLIC_MESSAGE, text)
        self.assertNotIn('name="cdk"', text)
        self.assertNotIn('name="session_json"', text)
        self.assertNotIn('name="proof"', text)
        if marker:
            self.assertNotIn(marker, text)

    def test_closed_get_preview_and_final_show_one_full_maintenance_page(self) -> None:
        marker = "synthetic-session-value-must-not-echo"
        responses = (
            self.controller.handle("GET", "", b""),
            self.controller.handle("POST", "", self._preview_body(marker)),
            self.controller.handle("POST", "", self._final_body()),
        )
        for response in responses:
            self._assert_maintenance(response, marker)
            text = response.body.decode("utf-8")
            self.assertIn("<!doctype html>", text)
            self.assertIn("客户 Session", text)
        self.assertEqual(0, self.service.calls)
        self.assertEqual(0, self.submission.calls)

    def test_channel_error_or_non_boolean_state_fails_closed(self) -> None:
        class RaisingChannel:
            def is_enabled(self):
                raise RuntimeError("synthetic channel failure")

        for channel in (MutableChannel(1), MutableChannel(None), RaisingChannel()):
            with self.subTest(channel=type(channel).__name__):
                response = CustomerSessionController(
                    self.service, self.submission, channel
                ).handle("POST", "", self._final_body())
                self._assert_maintenance(response)
        self.assertEqual(0, self.service.calls)
        self.assertEqual(0, self.submission.calls)

    def test_open_channel_preserves_preview_and_final_flow(self) -> None:
        self.channel.enabled = True
        preview = self.controller.handle("POST", "", self._preview_body())
        final = self.controller.handle("POST", "", self._final_body())
        self.assertEqual(200, preview.status)
        self.assertEqual(200, final.status)
        self.assertEqual(1, self.service.calls)
        self.assertEqual(1, self.submission.calls)

    def test_missing_injection_preserves_pre_gate_open_default(self) -> None:
        controller = CustomerSessionController(self.service, self.submission)
        response = controller.handle("POST", "", self._preview_body())
        self.assertEqual(200, response.status)
        self.assertEqual(1, self.service.calls)

    def test_customer_order_lookup_remains_available_while_submission_is_closed(self) -> None:
        class CustomerOrder:
            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, _environ, start_response):
                self.calls += 1
                body = "订单查询可用".encode("utf-8")
                start_response(
                    "200 OK",
                    [
                        ("Content-Type", "text/plain; charset=utf-8"),
                        ("Content-Length", str(len(body))),
                    ],
                )
                return [body]

        customer_order = CustomerOrder()
        application = create_application(
            session_service=self.service,
            submission_port=self.submission,
            submission_channel=self.channel,
            customer_order=customer_order,
            security_settings=SecuritySettings(),
        )
        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/customer/order",
            "QUERY_STRING": "",
            "CONTENT_LENGTH": "0",
            "wsgi.input": io.BytesIO(),
        }
        captured: dict[str, object] = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = tuple(headers)

        body = b"".join(application(environ, start_response)).decode("utf-8")
        self.assertEqual("200 OK", captured["status"])
        self.assertEqual("订单查询可用", body)
        self.assertEqual(1, customer_order.calls)
        self.assertEqual(0, self.service.calls)
        self.assertEqual(0, self.submission.calls)

    def test_closed_wsgi_gate_precedes_origin_and_body_read(self) -> None:
        class MustNotRead:
            def read(self, _length):
                raise AssertionError("closed submission route must not read the body")

        application = create_application(
            session_service=self.service,
            submission_port=self.submission,
            submission_channel=self.channel,
            security_settings=SecuritySettings(
                trusted_origin="https://store.example.test"
            ),
        )
        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": "/customer/session",
            "QUERY_STRING": "unexpected=query",
            "CONTENT_LENGTH": "999999",
            "wsgi.input": MustNotRead(),
        }
        captured: dict[str, object] = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = tuple(headers)

        body = b"".join(application(environ, start_response)).decode("utf-8")
        self.assertEqual("503 Service Unavailable", captured["status"])
        self.assertIn(SYSTEM_MAINTENANCE_PUBLIC_MESSAGE, body)
        self.assertNotIn('name="session_json"', body)
        self.assertEqual(0, self.service.calls)
        self.assertEqual(0, self.submission.calls)


if __name__ == "__main__":
    unittest.main()
