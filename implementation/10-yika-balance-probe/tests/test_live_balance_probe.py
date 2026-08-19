import hashlib
import hmac
import getpass
import json
from pathlib import Path
import socket
import unittest
from unittest import mock
from urllib import error, request

from live_balance_probe import (
    ENDPOINT,
    METHOD,
    NoRedirectHandler,
    PATH,
    PING_ENDPOINT,
    PING_PATH,
    _build_opener,
    _force_ipv4_resolution,
    _ipv4_getaddrinfo,
    _read_hidden_inputs,
    _signed_ping_request,
    _signed_request,
    execute_ping_once,
    execute_once,
    sanitize_ping_response,
    sanitize_response,
)


class FakeResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self.payload = payload
        self.status = status

    def read(self, _size: int = -1) -> bytes:
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None


class FakeOpener:
    def __init__(self, response=None, failure=None) -> None:
        self.response = response
        self.failure = failure
        self.calls = []

    def open(self, req, timeout):
        self.calls.append((req, timeout))
        if self.failure is not None:
            raise self.failure
        return self.response


class LiveBalanceProbeTests(unittest.TestCase):
    def test_ping_signature_uses_empty_body_and_documented_path(self) -> None:
        req = _signed_ping_request(
            key_id="synthetic-key",
            secret="synthetic-secret",
            timestamp="1700000000",
            nonce="0123456789abcdef0123456789abcdef",
        )

        empty_hash = hashlib.sha256(b"").hexdigest()
        canonical = "\n".join(
            [
                "GET",
                PING_PATH,
                "",
                empty_hash,
                "1700000000",
                "0123456789abcdef0123456789abcdef",
            ]
        )
        expected = hmac.new(
            b"synthetic-secret", canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        self.assertEqual("GET", req.method)
        self.assertEqual(PING_ENDPOINT, req.full_url)
        self.assertIsNone(req.data)
        self.assertEqual(empty_hash, req.get_header("X-content-sha256"))
        self.assertEqual(
            "6875768ad6ba63e042e919d5dcf1a4e5b95af449b80e9b67ef21d643da3837a8",
            expected,
        )
        self.assertEqual(expected, req.get_header("X-signature"))

    def test_ping_success_is_sanitized(self) -> None:
        result = sanitize_ping_response(
            200,
            {
                "requestId": "req_01JHTCEXAMPLE",
                "code": "OK",
                "message": "Success",
                "data": {
                    "serverTime": "2026-08-09T00:00:00Z",
                    "environment": "production",
                },
            },
        )

        self.assertEqual("ping_ok", result["result"])
        self.assertTrue(result["required_data_present"])
        self.assertNotIn("production", json.dumps(result))

    def test_ping_sends_exactly_one_request(self) -> None:
        raw = json.dumps(
            {
                "requestId": "req_01JHTCEXAMPLE",
                "code": "OK",
                "data": {
                    "serverTime": "2026-08-09T00:00:00Z",
                    "environment": "production",
                },
            }
        ).encode("utf-8")
        opener = FakeOpener(FakeResponse(raw))

        with mock.patch("live_balance_probe._build_opener", return_value=opener):
            result = execute_ping_once(
                key_id="synthetic-key",
                secret="synthetic-secret",
            )

        self.assertEqual("ping_ok", result["result"])
        self.assertEqual(1, len(opener.calls))

    def test_balance_api_error_is_not_reported_as_missing_balance(self) -> None:
        result = sanitize_response(
            403,
            {
                "requestId": "req_01JHTCEXAMPLE",
                "code": "SCOPE_DENIED",
                "data": {"availableBalance": "25.50"},
            },
        )

        self.assertEqual("api_failed", result["result"])
        self.assertEqual("SCOPE_DENIED", result["business_code"])
        self.assertNotIn("25.50", json.dumps(result))

    def test_signature_matches_documented_six_line_canonical_request(self) -> None:
        req = _signed_request(
            key_id="synthetic-key",
            secret="synthetic-secret",
            card_number="0000000000000000",
            timestamp="1700000000",
            nonce="0123456789abcdef0123456789abcdef",
        )

        self.assertEqual(METHOD, req.method)
        self.assertEqual(ENDPOINT, req.full_url)
        body_hash = hashlib.sha256(req.data).hexdigest()
        canonical = "\n".join(
            [
                METHOD,
                PATH,
                "",
                body_hash,
                "1700000000",
                "0123456789abcdef0123456789abcdef",
            ]
        )
        expected = hmac.new(
            b"synthetic-secret", canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        # Frozen vector derived independently with .NET HMACSHA256 from the
        # official export identified in README.md. It is not recomputed from
        # production credentials or card data.
        self.assertEqual(
            "13fee800d2eb8724952e8c4e286072cf9b2e76fc24b2411065da4066a9453b7a",
            body_hash,
        )
        self.assertEqual(
            "9dcda8c04f43645217b63e1e2729a6555da433fd1dc3711a53b49c04c3a2ac05",
            expected,
        )
        self.assertEqual(body_hash, req.get_header("X-content-sha256"))
        self.assertEqual(expected, req.get_header("X-signature"))
        self.assertEqual("1", req.get_header("X-signature-version"))

    def test_one_request_reports_explicit_balance_and_no_sensitive_values(self) -> None:
        raw = json.dumps(
            {
                "requestId": "req_01JHTCEXAMPLE",
                "code": "OK",
                "message": "Success",
                "data": {
                    "cardId": "sensitive-card-id",
                    "maskedCardNumber": "000000******0000",
                    "status": "ACTIVE",
                    "currency": "USD",
                    "availableBalance": "25.50",
                    "token": "sensitive-token",
                },
            }
        ).encode("utf-8")
        opener = FakeOpener(FakeResponse(raw))

        with mock.patch("live_balance_probe._build_opener", return_value=opener):
            result = execute_once(
                key_id="synthetic-key",
                secret="synthetic-secret",
                card_number="0000000000000000",
            )
        encoded = json.dumps(result)

        self.assertEqual(1, len(opener.calls))
        self.assertEqual("balance_candidates_found", result["result"])
        self.assertEqual(
            [{"path": "$.data.availableBalance", "decimal_value": "25.50"}],
            result["balance_candidates"],
        )
        for sensitive in (
            "synthetic-key",
            "synthetic-secret",
            "0000000000000000",
            "sensitive-card-id",
            "000000******0000",
            "sensitive-token",
        ):
            self.assertNotIn(sensitive, encoded)

    def test_documented_response_shape_reports_no_balance(self) -> None:
        result = sanitize_response(
            200,
            {
                "requestId": "req_01JHTCEXAMPLE",
                "code": "OK",
                "data": {
                    "cardId": "synthetic-card-id",
                    "maskedCardNumber": "000000******0000",
                    "status": "ACTIVE",
                    "currency": "USD",
                },
            },
        )

        self.assertEqual("no_explicit_balance_value", result["result"])
        self.assertEqual([], result["balance_candidates"])

    def test_unclassified_numeric_field_exposes_type_but_not_value(self) -> None:
        result = sanitize_response(
            200,
            {"code": "OK", "data": {"mysteryAmount": "98765.43"}},
        )

        encoded = json.dumps(result)
        self.assertIn("$.data.mysteryAmount", encoded)
        self.assertNotIn("98765.43", encoded)

    def test_network_failure_is_not_retried_or_echoed(self) -> None:
        opener = FakeOpener(failure=error.URLError("synthetic-sensitive-error"))

        with mock.patch("live_balance_probe._build_opener", return_value=opener):
            result = execute_once(
                key_id="synthetic-key",
                secret="synthetic-secret",
                card_number="0000000000000000",
            )

        self.assertEqual({"result": "network_error"}, result)
        self.assertEqual(1, len(opener.calls))
        self.assertNotIn("synthetic-sensitive-error", json.dumps(result))

    def test_redirect_handler_refuses_all_redirects(self) -> None:
        handler = NoRedirectHandler()

        redirected = handler.redirect_request(None, None, 302, "Found", {}, "https://example.test")

        self.assertIsNone(redirected)

    def test_default_opener_disables_proxy_and_installs_no_redirect(self) -> None:
        opener = _build_opener()

        redirect_handlers = [
            handler for handler in opener.handlers if isinstance(handler, NoRedirectHandler)
        ]
        proxy_handlers = [
            handler for handler in opener.handlers if isinstance(handler, request.ProxyHandler)
        ]
        self.assertEqual(1, len(redirect_handlers))
        # Passing ProxyHandler({}) suppresses the environment-derived default.
        # urllib omits the empty handler itself because it has no proxy methods.
        self.assertEqual([], proxy_handlers)

    def test_live_probe_forces_ipv4_only_and_restores_resolver(self) -> None:
        original_getaddrinfo = socket.getaddrinfo

        with _force_ipv4_resolution():
            self.assertIs(socket.getaddrinfo, _ipv4_getaddrinfo)

        self.assertIs(socket.getaddrinfo, original_getaddrinfo)

    def test_ipv4_resolver_requests_af_inet(self) -> None:
        with mock.patch(
            "live_balance_probe._SYSTEM_GETADDRINFO",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))],
        ) as system_resolver:
            result = _ipv4_getaddrinfo(
                "api.yikahk.com", 443, socket.AF_UNSPEC, socket.SOCK_STREAM
            )

        system_resolver.assert_called_once_with(
            "api.yikahk.com", 443, socket.AF_INET, socket.SOCK_STREAM, 0, 0
        )
        self.assertEqual(socket.AF_INET, result[0][0])

    def test_invalid_json_does_not_echo_response(self) -> None:
        opener = FakeOpener(FakeResponse(b"secret-invalid-json"))

        with mock.patch("live_balance_probe._build_opener", return_value=opener):
            result = execute_once(
                key_id="synthetic-key",
                secret="synthetic-secret",
                card_number="0000000000000000",
            )

        self.assertEqual({"result": "invalid_json", "http_status": 200}, result)
        self.assertNotIn("secret-invalid-json", json.dumps(result))

    def test_module_has_no_file_write_or_logging_calls(self) -> None:
        source = Path(__file__).resolve().parents[1].joinpath("live_balance_probe.py").read_text(
            encoding="utf-8"
        )

        self.assertNotIn("logging.", source)
        self.assertNotIn("open(", source.replace("actual_opener.open(", ""))
        self.assertNotIn("write(", source)

    def test_hidden_input_refuses_non_tty_before_prompting(self) -> None:
        with (
            mock.patch("live_balance_probe.sys.stdin.isatty", return_value=False),
            mock.patch("live_balance_probe.sys.stdout.isatty", return_value=True),
            mock.patch("live_balance_probe.getpass.getpass") as hidden_prompt,
        ):
            result = _read_hidden_inputs()

        self.assertIsNone(result)
        hidden_prompt.assert_not_called()

    def test_getpass_warning_aborts_hidden_input(self) -> None:
        with (
            mock.patch("live_balance_probe.sys.stdin.isatty", return_value=True),
            mock.patch("live_balance_probe.sys.stdout.isatty", return_value=True),
            mock.patch(
                "live_balance_probe.getpass.getpass",
                side_effect=getpass.GetPassWarning("no controlled input"),
            ),
        ):
            result = _read_hidden_inputs()

        self.assertIsNone(result)

    def test_request_id_is_strongly_masked(self) -> None:
        result = sanitize_response(
            200,
            {"requestId": "12345678901", "code": "OK", "data": {}},
        )

        self.assertEqual("123...901", result["request_id"])


if __name__ == "__main__":
    unittest.main()
