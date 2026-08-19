from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from minimal_credentials import (
    CatCredentials,
    CredentialStorageError,
    CredentialStorageUncertain,
    CredentialStore,
    CredentialValidationError,
    WeComCredentials,
    YIKA_CONNECT_PROXY_HOST,
    YikaCredentials,
)


class MinimalCredentialStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / "credentials"
        self.store = CredentialStore(self.directory)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_all_three_documents_round_trip_without_repr_disclosure(self) -> None:
        documents = {
            "yika": YikaCredentials("synthetic-key-id", "synthetic-yika-secret"),
            "cat": CatCredentials("synthetic-cat-api-key"),
            "wecom": WeComCredentials(
                "wwSyntheticCorp",
                "1000002",
                "synthetic-wecom-secret",
                "operator.synthetic",
                "127.0.0.1",
                3128,
            ),
        }
        for kind, document in documents.items():
            status = self.store.save(kind, document)
            self.assertTrue(status.configured)
            self.assertFalse(status.enabled)
            self.assertEqual(self.store.load(kind), document)
            rendered = repr(document) + repr(status)
            for secret in (
                "synthetic-key-id",
                "synthetic-yika-secret",
                "synthetic-cat-api-key",
                "synthetic-wecom-secret",
            ):
                self.assertNotIn(secret, rendered)

    def test_new_documents_are_disabled_and_enable_preserves_secret(self) -> None:
        original = CatCredentials("synthetic-cat-replace")
        self.store.save("cat", original)
        enabled = self.store.set_enabled("cat", True)
        self.assertTrue(enabled.enabled)
        loaded = self.store.load("cat")
        self.assertEqual(loaded, CatCredentials("synthetic-cat-replace", True))

    def test_failed_atomic_replace_retains_previous_document(self) -> None:
        original = YikaCredentials("synthetic-old-key", "synthetic-old-secret")
        replacement = YikaCredentials("synthetic-new-key", "synthetic-new-secret")
        self.store.save("yika", original)
        with patch("minimal_credentials.os.replace", side_effect=OSError):
            with self.assertRaises(CredentialStorageError) as raised:
                self.store.save("yika", replacement)
        self.assertNotIsInstance(raised.exception, CredentialStorageUncertain)
        self.assertEqual(self.store.load("yika"), original)
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    def test_post_replace_directory_fsync_failure_reports_uncertain_result(self) -> None:
        original = YikaCredentials("synthetic-old-key", "synthetic-old-secret")
        replacement = YikaCredentials("synthetic-new-key", "synthetic-new-secret")
        self.store.save("yika", original)
        with patch.object(
            self.store,
            "_fsync_directory",
            side_effect=OSError("upstream-storage-marker"),
        ):
            with self.assertRaises(CredentialStorageUncertain) as raised:
                self.store.save("yika", replacement)
        visible = str(raised.exception) + repr(raised.exception)
        self.assertNotIn("upstream-storage-marker", visible)
        self.assertNotIn("synthetic-new-secret", visible)
        self.assertEqual(replacement, self.store.load("yika"))

    def test_save_chmods_temporary_file_only_before_atomic_replace(self) -> None:
        document = CatCredentials("synthetic-cat-permission")
        with patch("minimal_credentials.os.chmod", wraps=os.chmod) as chmod:
            self.store.save("cat", document)
        self.assertEqual(1, chmod.call_count)
        chmod_path, chmod_mode = chmod.call_args.args
        self.assertNotEqual(self.directory / "cat.json", chmod_path)
        self.assertEqual(0o600, chmod_mode)

    def test_relative_directory_and_wrong_document_type_are_rejected(self) -> None:
        with self.assertRaises(CredentialStorageError):
            CredentialStore("relative-credentials")
        with self.assertRaises(CredentialValidationError):
            self.store.save("cat", YikaCredentials("synthetic-key", "synthetic-secret"))

    def test_wecom_rejects_yika_us_proxy_and_tls_terminating_url_shape(self) -> None:
        with self.assertRaises(CredentialValidationError):
            WeComCredentials(
                "wwSyntheticCorp",
                "1000002",
                "synthetic-secret",
                "@all",
                YIKA_CONNECT_PROXY_HOST,
                3128,
            )
        with self.assertRaises(CredentialValidationError):
            WeComCredentials(
                "wwSyntheticCorp",
                "1000002",
                "synthetic-secret",
                "@all",
                "https://proxy.invalid/serverchan",
                443,
            )

    def test_unknown_or_oversized_documents_fail_closed(self) -> None:
        self.directory.mkdir(mode=0o700)
        path = self.directory / "cat.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "kind": "cat",
                    "api_key": "synthetic-key",
                    "enabled": False,
                    "unexpected": True,
                }
            ),
            encoding="utf-8",
        )
        if os.name == "posix":
            path.chmod(0o600)
        with self.assertRaises(CredentialStorageError):
            self.store.load("cat")
        path.write_bytes(b"x" * 16_385)
        if os.name == "posix":
            path.chmod(0o600)
        with self.assertRaises(CredentialStorageError):
            self.store.load("cat")

    @unittest.skipUnless(os.name == "posix", "Linux permission gate")
    def test_linux_directory_and_files_are_private(self) -> None:
        self.store.save("cat", CatCredentials("synthetic-private-key"))
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(
            stat.S_IMODE((self.directory / "cat.json").stat().st_mode),
            0o600,
        )

    def test_status_for_missing_document_contains_no_secret_state(self) -> None:
        status = self.store.status("wecom")
        self.assertFalse(status.configured)
        self.assertFalse(status.enabled)
        self.assertEqual(status.kind, "wecom")


if __name__ == "__main__":
    unittest.main()
