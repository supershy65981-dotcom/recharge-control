from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode


OWNER04 = Path(__file__).resolve().parents[1]
OWNER03 = OWNER04.parent / "03-order-queue"
sys.path[:0] = [str(OWNER04), str(OWNER03)]

import dynamic_integrations as dynamic_module  # noqa: E402
from cat_direct import CatProviderRejected  # noqa: E402
from dynamic_integrations import (  # noqa: E402
    DynamicIntegrationFactories,
    DynamicIntegrationUnavailable,
    DynamicIntegrations,
)
from minimal_admin import (  # noqa: E402
    CatCredentialTestError,
    IntegrationAdminService,
    YikaCredentialTestError,
)
from minimal_credentials import (  # noqa: E402
    CatCredentials,
    CredentialStore,
    YikaCredentials,
)
from minimal_yika import (  # noqa: E402
    FakeYikaTransport,
    YikaAuthenticationRejected,
    YikaHttpProvider,
    YikaPermissionRejected,
    YikaProtocolError,
    YikaTransportResponse,
    YikaUncertain,
)
from unified_console import (  # noqa: E402
    CAT_TEST_FAILURE_MESSAGES,
    YIKA_TEST_FAILURE_MESSAGES,
    UnifiedConsoleController,
)


if Path(dynamic_module.__file__).resolve() != OWNER04 / "dynamic_integrations.py":
    raise RuntimeError("dynamic integrations must load from owner 04")


UPSTREAM_MARKER = "upstream-marker-must-not-appear"
OLD_KEY = "synthetic-old-key"
OLD_SECRET = "synthetic-old-secret"
NEW_KEY = "synthetic-new-key-must-not-appear"
NEW_SECRET = "synthetic-new-secret-must-not-appear"
SERVER_TIME = "2026-08-11T00:00:00Z"


def response(status: int, data: object, *, code: str = "OK") -> YikaTransportResponse:
    body = json.dumps(
        {
            "requestId": "req_synthetic",
            "code": code,
            "message": UPSTREAM_MARKER,
            "data": data,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return YikaTransportResponse(
        status,
        (("Content-Type", "application/json"),),
        body,
    )


class UnknownClient:
    enabled = True
    contract_verified = True

    def ping(self):
        raise RuntimeError(UPSTREAM_MARKER)


class RejectedCatClient:
    def check_account(self):
        raise CatProviderRejected(401, 401)


class ScriptedYikaFactory:
    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.documents: list[YikaCredentials] = []
        self.transports: list[FakeYikaTransport] = []

    def __call__(self, document: YikaCredentials):
        self.documents.append(document)
        if self.outcome == "unknown":
            return UnknownClient()
        item: YikaTransportResponse | Exception
        if self.outcome == "authentication":
            item = response(401, {}, code="AUTHENTICATION_FAILED")
        elif self.outcome == "permission":
            item = response(403, {}, code="PERMISSION_DENIED")
        elif self.outcome == "network":
            item = YikaUncertain(UPSTREAM_MARKER)
        elif self.outcome == "protocol":
            item = YikaTransportResponse(
                200,
                (("Content-Type", "application/json"),),
                UPSTREAM_MARKER.encode("utf-8"),
            )
        elif self.outcome == "success":
            item = response(
                200,
                {"serverTime": SERVER_TIME, "environment": document.key_id},
            )
        else:
            raise AssertionError("unknown synthetic outcome")
        attempts = 2 if self.outcome == "success" else 1
        transport = FakeYikaTransport((item,) * attempts)
        self.transports.append(transport)
        return self._provider(document, transport)

    @staticmethod
    def _provider(document: YikaCredentials, transport: FakeYikaTransport):
        return YikaHttpProvider(
            document.key_id,
            document.secret,
            transport,
            enabled=document.enabled,
            contract_verified=True,
            host_write_gate=lambda: False,
            epoch_seconds=lambda: 1_786_313_600,
            nonce=lambda: "a" * 32,
        )


def build_dynamic(
    store: CredentialStore, factory: ScriptedYikaFactory
) -> DynamicIntegrations:
    return DynamicIntegrations(
        store,
        DynamicIntegrationFactories(
            yika=factory,
            cat=lambda _document: object(),
            wecom=lambda _document: object(),
        ),
        host_yika_writes_enabled=lambda: False,
        host_cat_writes_enabled=lambda: False,
    )


def build_console(admin: IntegrationAdminService) -> UnifiedConsoleController:
    return UnifiedConsoleController(
        object(),
        admin=admin,
        authorize=lambda _context: True,
        verify_csrf=lambda _context: True,
    )


class DynamicYikaCredentialFlowTests(unittest.TestCase):
    def test_cat_provider_error_survives_dynamic_and_renders_inline_without_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp).resolve() / "credentials")
            dynamic = DynamicIntegrations(
                store,
                DynamicIntegrationFactories(
                    yika=lambda _document: object(),
                    cat=lambda _document: RejectedCatClient(),
                    wecom=lambda _document: object(),
                ),
                host_yika_writes_enabled=lambda: False,
                host_cat_writes_enabled=lambda: False,
            )
            candidate = CatCredentials("synthetic-cat-key-must-not-appear")
            with self.assertRaises(CatProviderRejected):
                dynamic.test_cat(candidate)

            admin = IntegrationAdminService(store, test_cat=dynamic.test_cat)
            with self.assertRaises(CatCredentialTestError) as raised:
                admin.test_and_save_cat(candidate.api_key)
            self.assertEqual("authentication", raised.exception.reason)
            self.assertNotIn(candidate.api_key, repr(raised.exception))
            self.assertFalse((store.directory / "cat.json").exists())

            page = build_console(admin).handle(
                "POST",
                "/console/integrations/cat/save",
                urlencode({"api_key": candidate.api_key}),
                host_context={},
            )
            self.assertEqual(503, page.status)
            self.assertIn('action="/console/integrations/cat/save"', page.text)
            self.assertIn('role="alert"', page.text)
            self.assertIn(CAT_TEST_FAILURE_MESSAGES["authentication"], page.text)
            self.assertNotIn(candidate.api_key, page.text)
            self.assertFalse((store.directory / "cat.json").exists())

    def test_four_failures_cross_dynamic_admin_and_full_ssr_without_replacement(self) -> None:
        cases = (
            (
                "authentication",
                YikaAuthenticationRejected,
                "YIKA 拒绝了 Key ID 或 Secret",
            ),
            (
                "permission",
                YikaPermissionRejected,
                "YIKA 凭据没有所需的只读权限",
            ),
            (
                "network",
                YikaUncertain,
                "无法通过已批准的美国固定出口连接 YIKA",
            ),
            (
                "protocol",
                YikaProtocolError,
                "YIKA 返回了无法验证的响应",
            ),
        )
        for reason, provider_error, expected_message in cases:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as temp:
                store = CredentialStore(Path(temp).resolve() / "credentials")
                original = YikaCredentials(OLD_KEY, OLD_SECRET, enabled=True)
                store.save("yika", original)
                factory = ScriptedYikaFactory(reason)
                dynamic = build_dynamic(store, factory)
                candidate = YikaCredentials(NEW_KEY, NEW_SECRET)

                with self.assertRaises(provider_error) as provider_raised:
                    dynamic.test_yika(candidate)
                self.assertIs(type(provider_raised.exception), provider_error)

                admin = IntegrationAdminService(
                    store,
                    test_yika=dynamic.test_yika,
                )
                with self.assertRaises(YikaCredentialTestError) as admin_raised:
                    admin.test_and_save_yika(NEW_KEY, NEW_SECRET)
                self.assertEqual(reason, admin_raised.exception.reason)
                self._assert_redacted(admin_raised.exception)
                self.assertEqual(original, store.load("yika"))

                page = build_console(admin).handle(
                    "POST",
                    "/console/integrations/yika/save",
                    urlencode({"key_id": NEW_KEY, "secret": NEW_SECRET}),
                    host_context={},
                )
                self.assertEqual(503, page.status)
                self.assertIn("集成配置", page.text)
                self.assertIn('action="/console/integrations/yika/save"', page.text)
                self.assertIn('role="alert"', page.text)
                self.assertIn(expected_message, page.text)
                self._assert_redacted(page.text)
                self.assertEqual(original, store.load("yika"))
                self.assertTrue(all(item.enabled for item in factory.documents))

    def test_unknown_dynamic_failure_is_cleaned_before_admin_and_ssr(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp).resolve() / "credentials")
            original = YikaCredentials(OLD_KEY, OLD_SECRET, enabled=True)
            store.save("yika", original)
            factory = ScriptedYikaFactory("unknown")
            dynamic = build_dynamic(store, factory)
            candidate = YikaCredentials(NEW_KEY, NEW_SECRET)

            with self.assertRaises(DynamicIntegrationUnavailable) as dynamic_raised:
                dynamic.test_yika(candidate)
            self._assert_redacted(dynamic_raised.exception)

            admin = IntegrationAdminService(store, test_yika=dynamic.test_yika)
            with self.assertRaises(YikaCredentialTestError) as admin_raised:
                admin.test_and_save_yika(NEW_KEY, NEW_SECRET)
            self.assertEqual("unavailable", admin_raised.exception.reason)
            self._assert_redacted(admin_raised.exception)

            page = build_console(admin).handle(
                "POST",
                "/console/integrations/yika/save",
                urlencode({"key_id": NEW_KEY, "secret": NEW_SECRET}),
                host_context={},
            )
            self.assertEqual(503, page.status)
            self.assertIn("YIKA 凭据验证暂不可用", page.text)
            self._assert_redacted(page.text)
            self.assertEqual(original, store.load("yika"))

    def test_success_saves_atomically_and_next_same_process_call_uses_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp).resolve() / "credentials")
            store.save(
                "yika",
                YikaCredentials(OLD_KEY, OLD_SECRET, enabled=True),
            )
            factory = ScriptedYikaFactory("success")
            dynamic = build_dynamic(store, factory)
            admin = IntegrationAdminService(store, test_yika=dynamic.test_yika)
            console = build_console(admin)

            self.assertEqual(OLD_KEY, dynamic.yika.ping().environment)
            self.assertEqual([OLD_KEY], [item.key_id for item in factory.documents])

            saved = console.handle(
                "POST",
                "/console/integrations/yika/save",
                urlencode({"key_id": NEW_KEY, "secret": NEW_SECRET}),
                host_context={},
            )
            self.assertEqual(303, saved.status)
            self.assertNotIn(NEW_KEY, saved.text)
            self.assertNotIn(NEW_SECRET, saved.text)
            self.assertEqual(
                YikaCredentials(NEW_KEY, NEW_SECRET, enabled=True),
                store.load("yika"),
            )

            result = dynamic.yika.ping()
            self.assertEqual(NEW_KEY, result.environment)
            self.assertEqual(
                [OLD_KEY, NEW_KEY, NEW_KEY],
                [item.key_id for item in factory.documents],
            )
            self.assertEqual(NEW_SECRET, factory.documents[-1].secret)
            self.assertTrue(factory.documents[-1].enabled)
            self.assertFalse(dynamic.yika.host_write_enabled)

    def test_post_replace_failure_reports_storage_uncertain_on_full_ssr_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp).resolve() / "credentials")
            store.save(
                "yika",
                YikaCredentials(OLD_KEY, OLD_SECRET, enabled=True),
            )
            factory = ScriptedYikaFactory("success")
            dynamic = build_dynamic(store, factory)
            admin = IntegrationAdminService(store, test_yika=dynamic.test_yika)
            console = build_console(admin)

            with patch.object(
                store,
                "_fsync_directory",
                side_effect=OSError(UPSTREAM_MARKER),
            ):
                page = console.handle(
                    "POST",
                    "/console/integrations/yika/save",
                    urlencode({"key_id": NEW_KEY, "secret": NEW_SECRET}),
                    host_context={},
                )

            self.assertEqual(503, page.status)
            self.assertIn(
                "测试已通过，但保存结果无法确认，请重新打开页面检查配置状态",
                page.text,
            )
            self.assertNotIn("YIKA 凭据未保存", page.text)
            self._assert_redacted(page.text)
            self.assertEqual(
                YikaCredentials(NEW_KEY, NEW_SECRET, enabled=True),
                store.load("yika"),
            )

    def test_pre_replace_failure_reports_storage_failed_on_full_ssr_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(Path(temp).resolve() / "credentials")
            original = YikaCredentials(OLD_KEY, OLD_SECRET, enabled=True)
            store.save("yika", original)
            factory = ScriptedYikaFactory("success")
            dynamic = build_dynamic(store, factory)
            admin = IntegrationAdminService(store, test_yika=dynamic.test_yika)
            console = build_console(admin)

            self.assertEqual(OLD_KEY, dynamic.yika.ping().environment)

            with patch(
                "minimal_credentials.os.replace",
                side_effect=OSError(UPSTREAM_MARKER),
            ) as mocked_replace:
                page = console.handle(
                    "POST",
                    "/console/integrations/yika/save",
                    urlencode({"key_id": NEW_KEY, "secret": NEW_SECRET}),
                    host_context={},
                )

            self.assertEqual(503, page.status)
            headers = dict(page.headers)
            self.assertEqual("text/html; charset=utf-8", headers["Content-Type"])
            self.assertEqual("no-store", headers["Cache-Control"])
            self.assertIn("集成配置", page.text)
            self.assertIn('action="/console/integrations/yika/save"', page.text)
            self.assertIn('role="alert"', page.text)
            self.assertIn(YIKA_TEST_FAILURE_MESSAGES["storage_failed"], page.text)
            self.assertNotIn(
                YIKA_TEST_FAILURE_MESSAGES["storage_uncertain"], page.text
            )
            self._assert_redacted(page.text)
            self.assertEqual(original, store.load("yika"))
            self.assertEqual([], list(store.directory.glob("*.tmp")))
            mocked_replace.assert_called_once()
            self.assertEqual(OLD_KEY, dynamic.yika.ping().environment)
            self.assertEqual(
                [OLD_KEY, NEW_KEY],
                [item.key_id for item in factory.documents],
            )
            self.assertEqual(
                [OLD_SECRET, NEW_SECRET],
                [item.secret for item in factory.documents],
            )
            self.assertTrue(all(item.enabled for item in factory.documents))
            candidate_request = factory.transports[1].requests[0]
            self.assertEqual("GET", candidate_request.method)
            self.assertEqual("/partner-api/v1/ping", candidate_request.path)
            self.assertEqual("", candidate_request.query)
            self.assertEqual(b"", candidate_request.body)
            self.assertNotIn("Authorization", dict(candidate_request.headers))
            self.assertFalse(dynamic.yika.host_write_enabled)

    def _assert_redacted(self, value: object) -> None:
        visible = value if isinstance(value, str) else str(value) + repr(value)
        for secret in (UPSTREAM_MARKER, OLD_KEY, OLD_SECRET, NEW_KEY, NEW_SECRET):
            self.assertNotIn(secret, visible)


if __name__ == "__main__":
    unittest.main()
