from __future__ import annotations

import importlib
import json
import os
import socket
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from application import (
    INVALID_SESSION_PUBLIC_MESSAGE,
    SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE,
    CustomerSessionController,
    CustomerSessionInvalid,
)
from minimal_session import (
    SESSION_PROFILE_HOST,
    SESSION_PROFILE_MAX_RESPONSE_BYTES,
    SESSION_PROFILE_PATH,
    SESSION_PROFILE_PORT,
    FixedSessionProfileTransport,
    Owner03SubscriptionProfileAdapter,
    SessionInputInvalid,
    SessionProfileError,
    SessionProfileTransportRequest,
    SubscriptionProfileClient,
)
from production_host_adapter import (
    HostConfigurationError,
    HostSettings,
    build_host_runtime,
    build_session_profile_preview_port,
)


def session_document(marker: str = "profile") -> dict[str, object]:
    return {
        "user": {
            "name": "Synthetic User",
            "email": f"{marker}@example.test",
        },
        "account": {"id": "acct-synthetic"},
        "accessToken": "synthetic.session.token",
        "sessionToken": "",
    }


def session_json(marker: str = "profile") -> str:
    return json.dumps(session_document(marker), separators=(",", ":"))


class FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes,
        *,
        content_length: str | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._content_length = content_length
        self.read_limits: list[int] = []

    def getheader(self, name: str):
        if name == "Content-Length":
            return self._content_length
        return None

    def read(self, limit: int) -> bytes:
        self.read_limits.append(limit)
        return self._body[:limit]


class FakeConnection:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.requests: list[tuple[object, ...]] = []
        self.closed = False

    def request(self, method, url, body=None, headers=None) -> None:
        self.requests.append((method, url, body, dict(headers or {})))

    def getresponse(self):
        return self.response

    def close(self) -> None:
        self.closed = True


def success_response(plan: object = "free", *, profile_data=None) -> FakeResponse:
    data = (
        dict(profile_data)
        if profile_data is not None
        else ({} if plan is None else {"account_type": plan})
    )
    body = json.dumps(
        {"code": 200, "message": "ok", "data": data},
        separators=(",", ":"),
    ).encode("utf-8")
    return FakeResponse(200, body, content_length=str(len(body)))


class FixedSessionProfileTransportTests(unittest.TestCase):
    def test_construction_is_offline_and_request_is_one_exact_direct_tls_post(self) -> None:
        calls: list[tuple[object, ...]] = []
        connection = FakeConnection(success_response())

        def factory(host, port, timeout, context):
            calls.append((host, port, timeout, context))
            return connection

        transport = FixedSessionProfileTransport(connection_factory=factory)
        client = SubscriptionProfileClient(transport, timeout_seconds=7)
        self.assertEqual([], calls)

        payload = session_document()
        profile = client.lookup(payload)

        self.assertTrue(profile.canonical_free)
        self.assertEqual(1, len(calls))
        host, port, timeout, context = calls[0]
        self.assertEqual(SESSION_PROFILE_HOST, host)
        self.assertEqual(SESSION_PROFILE_PORT, port)
        self.assertEqual(7.0, timeout)
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(1, len(connection.requests))
        method, path, body, headers = connection.requests[0]
        self.assertEqual("POST", method)
        self.assertEqual(SESSION_PROFILE_PATH, path)
        self.assertEqual({"token": payload}, json.loads(body.decode("utf-8")))
        self.assertEqual(
            {"accept", "content-type", "user-agent"},
            {name.casefold() for name in headers},
        )
        self.assertNotIn("authorization", {name.casefold() for name in headers})
        self.assertNotIn("cookie", {name.casefold() for name in headers})
        self.assertEqual(
            [SESSION_PROFILE_MAX_RESPONSE_BYTES + 1],
            connection.response.read_limits,
        )
        self.assertTrue(connection.closed)

    def _client_for(self, response: FakeResponse):
        connection = FakeConnection(response)
        calls = []

        def factory(*arguments):
            calls.append(arguments)
            return connection

        client = SubscriptionProfileClient(
            FixedSessionProfileTransport(connection_factory=factory)
        )
        return client, connection, calls

    def test_redirect_is_not_followed(self) -> None:
        client, connection, calls = self._client_for(FakeResponse(302, b""))
        with self.assertRaises(SessionProfileError):
            client.lookup(session_document("redirect"))
        self.assertEqual(1, len(calls))
        self.assertEqual(1, len(connection.requests))
        self.assertTrue(connection.closed)

    def test_response_cap_and_invalid_content_lengths_fail_closed(self) -> None:
        cases = (
            FakeResponse(200, b"x" * (SESSION_PROFILE_MAX_RESPONSE_BYTES + 1)),
            FakeResponse(200, b"{}", content_length="-1"),
            FakeResponse(200, b"{}", content_length="invalid"),
            FakeResponse(
                200,
                b"{}",
                content_length=str(SESSION_PROFILE_MAX_RESPONSE_BYTES + 1),
            ),
        )
        for response in cases:
            with self.subTest(content_length=response._content_length):
                client, connection, _calls = self._client_for(response)
                with self.assertRaises(SessionProfileError):
                    client.lookup(session_document("oversize"))
                self.assertTrue(connection.closed)

    def test_network_factory_failure_is_sanitized(self) -> None:
        marker = "synthetic-sensitive-network-detail"

        def factory(*_arguments):
            raise TimeoutError(marker)

        transport = FixedSessionProfileTransport(connection_factory=factory)
        with self.assertRaises(SessionProfileError) as raised:
            transport.send(
                SessionProfileTransportRequest(SESSION_PROFILE_PATH, b"{}")
            )
        self.assertNotIn(marker, repr(raised.exception))

    def test_server_and_bad_payload_failures_are_unavailable(self) -> None:
        cases = (
            FakeResponse(500, b"{}"),
            FakeResponse(200, b"not-json"),
            FakeResponse(200, b"[]"),
            FakeResponse(200, b'{"code":200,"data":null}'),
        )
        for response in cases:
            with self.subTest(status=response.status, body=response._body[:16]):
                client, _connection, _calls = self._client_for(response)
                with self.assertRaises(SessionProfileError):
                    client.lookup(session_document("unavailable"))

    def test_only_explicit_invalid_results_are_input_errors(self) -> None:
        responses = (
            FakeResponse(400, b"{}"),
            FakeResponse(200, b'{"code":422,"data":{}}'),
        )
        for response in responses:
            with self.subTest(status=response.status):
                client, _connection, _calls = self._client_for(response)
                with self.assertRaises(SessionInputInvalid):
                    client.lookup(session_document("invalid"))

    def test_explicit_free_aliases_are_eligible(self) -> None:
        cases = (
            (" free ", True),
            ("FrEe", True),
            ("ChatGPT Free", True),
            ("default", True),
            ("ChatGPT Default", True),
            ("plus", False),
            (None, False),
        )
        for plan, expected in cases:
            with self.subTest(plan=plan):
                profile_data = None
                if not expected:
                    profile_data = {"active_until": "2026-09-01T00:00:00Z"}
                    if plan is not None:
                        profile_data["account_type"] = plan
                client, _connection, _calls = self._client_for(
                    success_response(plan, profile_data=profile_data)
                )
                self.assertIs(
                    expected,
                    client.lookup(session_document("plan")).canonical_free,
                )

    def test_missing_current_subscription_dates_uses_current_default_plan(self) -> None:
        for plan in (None, "unknown", "plus", "prolite", "pro lite", "ChatGPT Prolite", "ChatGPT Pro Lite"):
            with self.subTest(plan=plan):
                client, _connection, _calls = self._client_for(
                    success_response(
                        profile_data={
                            "account_type": plan,
                            "start_time": "",
                            "expire_time": "",
                        }
                    )
                )
                profile = client.lookup(session_document("expired"))
                self.assertTrue(profile.canonical_free)
                self.assertEqual("Free", profile.account_plan)

    def test_current_dates_and_unknown_plan_fail_closed(self) -> None:
        cases = (
            {"account_type": "prolite", "start_time": " ", "expire_time": ""},
            {"plan_type": "unknown", "active_start": "2026-08-01"},
            {"planType": "unknown", "active_until": "2026-09-01"},
            {"account_type": "plus", "start_time": [], "active_start": ""},
            {"account_type": "plus", "start_time": {}, "active_start": ""},
            {
                "account_type": [],
                "plan_type": "free",
                "active_until": "2026-09-01",
            },
            {
                "account_type": {},
                "plan_type": "default",
                "active_until": "2026-09-01",
            },
        )
        for profile_data in cases:
            with self.subTest(profile_data=profile_data):
                client, _connection, _calls = self._client_for(
                    success_response(profile_data=profile_data)
                )
                self.assertFalse(
                    client.lookup(session_document("closed")).canonical_free
                )

    def test_alternate_web_fields_drive_current_plan(self) -> None:
        client, _connection, _calls = self._client_for(
            success_response(
                profile_data={"planType": "plus", "active_until": "2026-09-01"}
            )
        )
        profile = client.lookup(session_document("alternate"))
        self.assertFalse(profile.canonical_free)
        self.assertEqual("plus", profile.account_plan)

    def test_owner03_adapter_returns_owner03_exact_projection(self) -> None:
        owner03_directory = (
            Path(__file__).resolve().parents[2] / "03-order-queue"
        )
        path_value = str(owner03_directory)
        inserted = path_value not in sys.path
        if inserted:
            sys.path.insert(0, path_value)
        try:
            owner03 = importlib.import_module("customer_submission")
            client, _connection, _calls = self._client_for(success_response())
            adapter = Owner03SubscriptionProfileAdapter(client)
            projection = adapter.preview(session_json("owner03"))
            self.assertIs(type(projection), owner03.SubscriptionProfile)
            self.assertEqual("free", projection.plan)
        finally:
            if inserted:
                sys.path.remove(path_value)


class CustomerSessionPublicErrorTests(unittest.TestCase):
    @staticmethod
    def _response(error: Exception, marker: str):
        class Service:
            def preview(self, _cdk, _session_json):
                raise error

        class Submission:
            def submit(self, _proof):
                raise AssertionError("preview must not submit")

        body = urlencode(
            {
                "action": "preview",
                "cdk": "Synthetic-CDK",
                "session_json": marker,
            }
        ).encode("utf-8")
        return CustomerSessionController(Service(), Submission()).handle(
            "POST", "", body
        )

    def test_explicit_invalid_uses_exact_400_message_without_echo(self) -> None:
        marker = "synthetic-sensitive-invalid-session"
        response = self._response(CustomerSessionInvalid(marker), marker)
        text = response.body.decode("utf-8")
        self.assertEqual(400, response.status)
        self.assertIn(INVALID_SESSION_PUBLIC_MESSAGE, text)
        self.assertNotIn(SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE, text)
        self.assertNotIn(marker, text)

    def test_upstream_failure_uses_exact_503_message_without_echo(self) -> None:
        marker = "synthetic-sensitive-upstream-detail"
        response = self._response(SessionProfileError(marker), marker)
        text = response.body.decode("utf-8")
        self.assertEqual(503, response.status)
        self.assertIn(SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE, text)
        self.assertNotIn(INVALID_SESSION_PUBLIC_MESSAGE, text)
        self.assertNotIn(marker, text)


class HostSessionProfileSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.environment = {
            "CONTROL_PROCESS_COUNT": "1",
            "CONTROL_CDK_DATABASE": str(root / "customer.sqlite3"),
            "CONTROL_ORDER_DATABASE": str(root / "customer.sqlite3"),
            "CONTROL_CARD_DATABASE": str(root / "cards.sqlite3"),
            "CONTROL_CREDENTIALS_DIRECTORY": str(root / "credentials"),
            "CONTROL_ADMIN_USERNAME": "synthetic-admin",
            "CONTROL_ADMIN_TOKEN": "a" * 32,
            "CONTROL_TRUSTED_ORIGIN": "https://control.example.test",
        }
        self.secret_path = root / "session-proof.secret"

    def _enabled_environment(self, secret: bytes = b"s" * 32):
        self.secret_path.write_bytes(secret)
        if os.name == "posix":
            self.secret_path.chmod(0o640)
        return {
            **self.environment,
            "CONTROL_SESSION_PROFILE_ENABLED": "1",
            "CONTROL_SESSION_PROOF_SECRET_FILE": str(self.secret_path),
        }

    def test_defaults_are_disabled_timeout_eight_and_ignore_secret_path(self) -> None:
        settings = HostSettings.from_environment(
            {
                **self.environment,
                "CONTROL_SESSION_PROOF_SECRET_FILE": "ignored-relative-path",
            }
        )
        self.assertFalse(settings.session_profile_enabled)
        self.assertFalse(settings.real_writes_enabled)
        self.assertFalse(settings.cat_writes_enabled)
        self.assertEqual(8, settings.session_profile_timeout_seconds)
        self.assertIsNone(settings.session_proof_secret)

    def test_cat_and_yika_write_gates_parse_independently(self) -> None:
        cat_only = HostSettings.from_environment(
            {**self.environment, "CONTROL_CAT_WRITES_ENABLED": "1"}
        )
        self.assertTrue(cat_only.cat_writes_enabled)
        self.assertFalse(cat_only.real_writes_enabled)

        yika_only = HostSettings.from_environment(
            {**self.environment, "CONTROL_REAL_WRITES_ENABLED": "1"}
        )
        self.assertFalse(yika_only.cat_writes_enabled)
        self.assertTrue(yika_only.real_writes_enabled)

        for name in (
            "CONTROL_CAT_WRITES_ENABLED",
            "CONTROL_REAL_WRITES_ENABLED",
        ):
            with self.subTest(name=name):
                with self.assertRaises(HostConfigurationError):
                    HostSettings.from_environment(
                        {**self.environment, name: "true"}
                    )

    def test_enabled_requires_absolute_regular_secret_of_valid_size(self) -> None:
        missing = {
            **self.environment,
            "CONTROL_SESSION_PROFILE_ENABLED": "1",
        }
        relative = {
            **missing,
            "CONTROL_SESSION_PROOF_SECRET_FILE": "relative.secret",
        }
        self.secret_path.write_bytes(b"short")
        short = {
            **missing,
            "CONTROL_SESSION_PROOF_SECRET_FILE": str(self.secret_path),
        }
        directory = {
            **missing,
            "CONTROL_SESSION_PROOF_SECRET_FILE": self.temporary.name,
        }
        for values in (missing, relative, short, directory):
            with self.subTest(values=tuple(sorted(values))):
                with self.assertRaises(HostConfigurationError):
                    HostSettings.from_environment(values)

    def test_valid_secret_and_timeout_load_without_secret_repr(self) -> None:
        secret = b"synthetic-secret-value-never-rendered-123"
        environment = {
            **self._enabled_environment(secret),
            "CONTROL_SESSION_PROFILE_TIMEOUT_SECONDS": "10",
        }
        settings = HostSettings.from_environment(environment)
        self.assertTrue(settings.session_profile_enabled)
        self.assertEqual(10, settings.session_profile_timeout_seconds)
        self.assertEqual(secret, settings.session_proof_secret)
        self.assertNotIn(secret.decode("ascii"), repr(settings))
        self.assertNotIn(str(self.secret_path), repr(settings))

    def test_timeout_bounds_and_constructor_state_are_strict(self) -> None:
        for value in ("0", "11", "1.5", "true"):
            with self.subTest(value=value):
                with self.assertRaises(HostConfigurationError):
                    HostSettings.from_environment(
                        {
                            **self.environment,
                            "CONTROL_SESSION_PROFILE_TIMEOUT_SECONDS": value,
                        }
                    )
        with self.assertRaises(HostConfigurationError):
            self._direct_settings(session_profile_enabled=True)
        with self.assertRaises(HostConfigurationError):
            self._direct_settings(session_proof_secret=b"x" * 32)

    @unittest.skipUnless(os.name == "posix", "POSIX permission semantics")
    def test_group_or_owner_only_permission_is_required(self) -> None:
        environment = self._enabled_environment()
        self.secret_path.chmod(0o644)
        with self.assertRaises(HostConfigurationError):
            HostSettings.from_environment(environment)

    def test_preview_port_construction_performs_zero_network(self) -> None:
        settings = HostSettings.from_environment(self._enabled_environment())
        with patch.object(
            socket, "create_connection", side_effect=AssertionError("network")
        ), patch.object(
            socket.socket, "connect", side_effect=AssertionError("network")
        ):
            port = build_session_profile_preview_port(settings)
        self.assertIsInstance(port, Owner03SubscriptionProfileAdapter)

    def test_runtime_requires_enabled_profile_and_owner03_domain_together(self) -> None:
        enabled = self._direct_settings(
            session_profile_enabled=True,
            session_proof_secret=b"x" * 32,
        )
        with self.assertRaises(HostConfigurationError):
            build_host_runtime(enabled)

        class Owner:
            def preview_session(self, _cdk, _session):
                raise AssertionError

            def finalize(self, *_values):
                raise AssertionError

        with self.assertRaises(HostConfigurationError):
            build_host_runtime(
                self._direct_settings(),
                owner03_customer_session_domain=Owner(),
            )

    def test_runtime_order_read_port_requires_list_and_session_reader(self) -> None:
        class MissingSessionReader:
            def list_public_queue(self):
                return ()

        with patch("production_host_adapter.SchemaGate.verify") as schema_gate:
            with self.assertRaisesRegex(
                TypeError, "owner 03 order read port is invalid"
            ):
                build_host_runtime(
                    self._direct_settings(),
                    order_queue=MissingSessionReader(),
                )
        schema_gate.assert_not_called()

        class CompleteOrderReadPort:
            def list_public_queue(self):
                return ()

            def get_order_session_json(self, processing_order_ref: str):
                raise AssertionError(processing_order_ref)

        gate_reached = RuntimeError("synthetic schema gate reached")
        with patch(
            "production_host_adapter.SchemaGate.verify",
            side_effect=gate_reached,
        ) as schema_gate:
            with self.assertRaisesRegex(
                RuntimeError, "synthetic schema gate reached"
            ):
                build_host_runtime(
                    self._direct_settings(),
                    order_queue=CompleteOrderReadPort(),
                )
        schema_gate.assert_called_once()

    def _direct_settings(self, **overrides):
        root = Path(self.temporary.name)
        values = {
            "cdk_database": root / "customer.sqlite3",
            "order_database": root / "customer.sqlite3",
            "card_database": root / "cards.sqlite3",
            "credentials_directory": root / "credentials",
            "admin_username": "synthetic-admin",
            "admin_token": "a" * 32,
            "trusted_origin": "https://control.example.test",
        }
        values.update(overrides)
        return HostSettings(**values)


if __name__ == "__main__":
    unittest.main()
