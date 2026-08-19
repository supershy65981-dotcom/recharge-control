from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cat_direct import (
    CatProviderProtocolError,
    CatProviderRejected,
    CatProviderUnavailable,
)
from minimal_admin import (
    AdminIntegrationError,
    CatCredentialTestError,
    IntegrationAdminService,
    ManualCatRequest,
    ManualCatResult,
    ManualCatUncertain,
    YikaCredentialTestError,
)
from minimal_credentials import (
    CatCredentials,
    CredentialStorageError,
    CredentialStorageUncertain,
    CredentialStore,
    WeComCredentials,
    YikaCredentials,
)
from minimal_yika import (
    YikaAuthenticationRejected,
    YikaPermissionRejected,
    YikaProtocolError,
    YikaRejected,
    YikaUncertain,
)


def synthetic_session(marker: str = "one") -> str:
    return json.dumps(
        {
            "user": {"email": f"{marker}@example.test"},
            "account": {"id": "acct-synthetic"},
            "accessToken": "synthetic.session.token",
            "sessionToken": "",
        },
        separators=(",", ":"),
    )


class MinimalAdminServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = CredentialStore(Path(self.temp.name) / "credentials")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_test_success_precedes_save_and_new_credentials_stay_disabled(self) -> None:
        observed = []
        service = IntegrationAdminService(
            self.store,
            test_yika=lambda document: observed.append(document),
        )
        status = service.test_and_save_yika(
            "synthetic-yika-key", "synthetic-yika-secret"
        )
        self.assertEqual(1, len(observed))
        self.assertFalse(status.enabled)
        self.assertEqual(
            self.store.load("yika"),
            YikaCredentials("synthetic-yika-key", "synthetic-yika-secret"),
        )

    def test_yika_network_and_authentication_failures_do_not_replace_credentials(self) -> None:
        original = YikaCredentials(
            "synthetic-old-key", "synthetic-old-secret", enabled=True
        )
        self.store.save("yika", original)
        failures = (
            (YikaUncertain("network synthetic-new-secret"), "network"),
            (
                YikaAuthenticationRejected("401 synthetic-new-secret"),
                "authentication",
            ),
            (
                YikaPermissionRejected("403 synthetic-new-secret"),
                "permission",
            ),
            (YikaProtocolError("protocol synthetic-new-secret"), "protocol"),
            (YikaRejected("provider synthetic-new-secret"), "provider"),
        )
        for failure, reason in failures:
            with self.subTest(reason=reason):
                def fail(_document, failure=failure):
                    raise failure

                service = IntegrationAdminService(
                    self.store,
                    test_yika=fail,
                )
                with self.assertRaises(YikaCredentialTestError) as raised:
                    service.test_and_save_yika(
                        "synthetic-new-key", "synthetic-new-secret"
                    )
                self.assertEqual(reason, raised.exception.reason)
                self.assertNotIn("synthetic-new-key", repr(raised.exception))
                self.assertNotIn("synthetic-new-secret", repr(raised.exception))
                self.assertEqual(original, self.store.load("yika"))

    def test_yika_storage_failures_follow_successful_test_and_expose_fixed_reason(self) -> None:
        tested: list[YikaCredentials] = []
        service = IntegrationAdminService(
            self.store,
            test_yika=tested.append,
        )
        failures = (
            (CredentialStorageError("storage-marker"), "storage_failed"),
            (
                CredentialStorageUncertain("storage-marker"),
                "storage_uncertain",
            ),
        )
        for failure, reason in failures:
            with self.subTest(reason=reason), patch.object(
                self.store,
                "save",
                side_effect=failure,
            ):
                with self.assertRaises(YikaCredentialTestError) as raised:
                    service.test_and_save_yika(
                        "synthetic-storage-key", "synthetic-storage-secret"
                    )
                self.assertEqual(reason, raised.exception.reason)
                visible = str(raised.exception) + repr(raised.exception)
                self.assertNotIn("storage-marker", visible)
                self.assertNotIn("synthetic-storage-secret", visible)
        self.assertEqual(2, len(tested))

    def test_failed_replacement_keeps_old_secret_and_sanitizes_error(self) -> None:
        original = CatCredentials("synthetic-old-cat-key", enabled=True)
        self.store.save("cat", original)

        def failed(document):
            raise RuntimeError(document.api_key)

        service = IntegrationAdminService(self.store, test_cat=failed)
        with self.assertRaises(CatCredentialTestError) as raised:
            service.test_and_save_cat("synthetic-new-cat-key")
        self.assertEqual("unavailable", raised.exception.reason)
        self.assertNotIn("synthetic-new-cat-key", repr(raised.exception))
        self.assertEqual(self.store.load("cat"), original)

    def test_cat_failures_are_typed_redacted_and_do_not_replace_credentials(self) -> None:
        original = CatCredentials("synthetic-old-cat-key", enabled=True)
        self.store.save("cat", original)
        failures = (
            (CatProviderRejected(401, 401), "authentication"),
            (CatProviderRejected(403, None), "authentication"),
            (CatProviderRejected(429, 1001), "rejected"),
            (CatProviderUnavailable("network synthetic-new-cat-key"), "network"),
            (CatProviderProtocolError("protocol synthetic-new-cat-key"), "protocol"),
            (RuntimeError("unknown synthetic-new-cat-key"), "unavailable"),
        )
        for failure, reason in failures:
            with self.subTest(reason=reason):
                def fail(_document, failure=failure):
                    raise failure

                service = IntegrationAdminService(self.store, test_cat=fail)
                with self.assertRaises(CatCredentialTestError) as raised:
                    service.test_and_save_cat("synthetic-new-cat-key")
                self.assertEqual(reason, raised.exception.reason)
                visible = str(raised.exception) + repr(raised.exception)
                self.assertNotIn("synthetic-new-cat-key", visible)
                self.assertEqual(original, self.store.load("cat"))

    def test_cat_storage_failures_follow_test_and_expose_fixed_reason(self) -> None:
        tested: list[CatCredentials] = []

        def test_cat(document: CatCredentials) -> int:
            tested.append(document)
            return 15100

        service = IntegrationAdminService(self.store, test_cat=test_cat)
        failures = (
            (CredentialStorageError("storage-marker"), "storage_failed"),
            (
                CredentialStorageUncertain("storage-marker"),
                "storage_uncertain",
            ),
        )
        for failure, reason in failures:
            with self.subTest(reason=reason), patch.object(
                self.store,
                "save",
                side_effect=failure,
            ):
                with self.assertRaises(CatCredentialTestError) as raised:
                    service.test_and_save_cat("synthetic-storage-cat-key")
                self.assertEqual(reason, raised.exception.reason)
                visible = str(raised.exception) + repr(raised.exception)
                self.assertNotIn("storage-marker", visible)
                self.assertNotIn("synthetic-storage-cat-key", visible)
        self.assertEqual(2, len(tested))

    def test_cat_points_failure_retains_last_good_value_and_marks_stale(self) -> None:
        calls = [120, RuntimeError("synthetic upstream body")]

        def tester(_document):
            result = calls.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        service = IntegrationAdminService(
            self.store,
            test_cat=tester,
            now=lambda: "2026-08-10T00:00:00Z",
        )
        service.test_and_save_cat("synthetic-cat-key")
        fresh = service.cat_points()
        self.assertEqual(120, fresh.points)
        self.assertFalse(fresh.stale)
        stale = service.refresh_cat_points()
        self.assertEqual(120, stale.points)
        self.assertTrue(stale.stale)
        self.assertEqual("2026-08-10T00:00:00Z", stale.checked_at)

    def test_wecom_test_send_does_not_auto_enable_new_configuration(self) -> None:
        observed: list[WeComCredentials] = []
        service = IntegrationAdminService(
            self.store,
            test_wecom=lambda document: observed.append(document),
        )
        status = service.test_and_save_wecom(
            "wwSyntheticCorp",
            "1000002",
            "synthetic-wecom-secret",
            "operator.synthetic",
        )
        self.assertTrue(observed[0].enabled)
        self.assertFalse(status.enabled)
        self.assertFalse(self.store.status("wecom").enabled)

    def test_enable_is_separate_from_test_and_save(self) -> None:
        service = IntegrationAdminService(
            self.store,
            test_yika=lambda _document: None,
        )
        service.test_and_save_yika("synthetic-key", "synthetic-secret")
        self.assertTrue(service.set_enabled("yika", True).enabled)
        self.assertEqual(
            self.store.load("yika"),
            YikaCredentials("synthetic-key", "synthetic-secret", enabled=True),
        )

    def test_manual_cat_requires_explicit_host_gate_before_port_call(self) -> None:
        class Port:
            def __init__(self):
                self.calls = 0

            def submit_once(self, _request):
                self.calls += 1
                return ManualCatResult("submitted", "provider-order-1")

        port = Port()
        service = IntegrationAdminService(self.store, manual_cat=port)
        request = ManualCatRequest(
            synthetic_session(), "4242424242424242", 12, 2030, "123", "plus"
        )
        with self.assertRaises(AdminIntegrationError):
            service.submit_manual_cat(request)
        self.assertEqual(0, port.calls)

    def test_manual_cat_submits_once_and_sensitive_values_are_not_repr_visible(self) -> None:
        class Port:
            def __init__(self):
                self.calls = []

            def submit_once(self, request):
                self.calls.append(request)
                return ManualCatResult("submitted", "provider-order-1")

        port = Port()
        service = IntegrationAdminService(
            self.store,
            manual_cat=port,
            cat_write_enabled=True,
        )
        request = ManualCatRequest(
            synthetic_session("manual"),
            "4242424242424242",
            12,
            2030,
            "123",
            "pro_5x",
        )
        result = service.submit_manual_cat(request)
        self.assertEqual("submitted", result.status)
        self.assertEqual("provider-order-1", result.provider_order_id)
        self.assertEqual(1, len(port.calls))
        self.assertFalse(ManualCatRequest.__dataclass_params__.repr)
        self.assertFalse(ManualCatResult.__dataclass_params__.repr)
        self.assertIs(object.__repr__, ManualCatRequest.__repr__)
        self.assertIs(object.__repr__, ManualCatResult.__repr__)

    def test_uncertain_manual_cat_is_never_retried(self) -> None:
        class Port:
            def __init__(self):
                self.calls = 0

            def submit_once(self, _request):
                self.calls += 1
                raise ManualCatUncertain("synthetic raw provider error")

        port = Port()
        service = IntegrationAdminService(
            self.store,
            manual_cat=port,
            cat_write_enabled=True,
        )
        result = service.submit_manual_cat(
            ManualCatRequest(
                synthetic_session(), "4242424242424242", 12, 2030, "123", "plus"
            )
        )
        self.assertEqual("uncertain", result.status)
        self.assertEqual(1, port.calls)

    def test_manual_cat_validation_rejects_malformed_sensitive_inputs(self) -> None:
        invalid = (
            ("{}", "4242424242424242", 12, 2030, "123", "plus"),
            (synthetic_session(), "not-pan", 12, 2030, "123", "plus"),
            (synthetic_session(), "4242424242424242", 13, 2030, "123", "plus"),
            (synthetic_session(), "4242424242424242", 12, 2030, "x", "plus"),
            (synthetic_session(), "4242424242424242", 12, 2030, "123", "other"),
        )
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    ManualCatRequest(*values)


if __name__ == "__main__":
    unittest.main()
