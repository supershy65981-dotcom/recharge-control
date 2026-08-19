from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from submission_channel import (
    PersistentSubmissionChannel,
    SubmissionChannelStorageError,
    SubmissionChannelStore,
)


class SubmissionChannelStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / "credentials"
        self.store = SubmissionChannelStore(self.directory)

    def test_missing_document_defaults_open_without_creating_state(self) -> None:
        self.assertTrue(self.store.load())
        self.assertFalse(self.directory.exists())
        self.assertFalse(self.store.path.exists())

    def test_false_and_true_round_trip_as_one_exact_private_document(self) -> None:
        self.assertFalse(self.store.save(False))
        self.assertFalse(self.store.load())
        self.assertEqual(
            {"version": 1, "kind": "customer_submission", "enabled": False},
            json.loads(self.store.path.read_text(encoding="utf-8")),
        )
        self.assertTrue(self.store.save(True))
        self.assertTrue(self.store.load())
        self.assertEqual((), tuple(self.directory.glob(".*.tmp")))
        if os.name == "posix":
            self.assertEqual(0o700, stat.S_IMODE(self.directory.stat().st_mode))
            self.assertEqual(0o600, stat.S_IMODE(self.store.path.stat().st_mode))

    def test_corrupt_or_noncanonical_document_fails_closed(self) -> None:
        self.directory.mkdir(mode=0o700)
        cases = (
            b"not-json",
            b"{}",
            b'{"enabled":true,"kind":"customer_submission","version":2}',
            b'{"enabled":true,"kind":"customer_submission","version":true}',
            b'{"enabled":1,"kind":"customer_submission","version":1}',
            b'{"enabled":true,"extra":0,"kind":"customer_submission","version":1}',
            b"x" * 257,
        )
        for payload in cases:
            with self.subTest(payload=payload[:32]):
                self.store.path.write_bytes(payload)
                if os.name == "posix":
                    self.store.path.chmod(0o600)
                self.assertFalse(self.store.load())

    def test_unsafe_directory_or_file_permissions_fail_closed(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX permission semantics")
        self.assertFalse(self.store.save(False))
        self.store.path.chmod(0o644)
        self.assertFalse(self.store.load())
        with self.assertRaises(SubmissionChannelStorageError):
            self.store.save(True)
        self.store.path.chmod(0o600)
        self.directory.chmod(0o755)
        self.assertFalse(self.store.load())
        with self.assertRaises(SubmissionChannelStorageError):
            self.store.save(True)

    def test_symlink_document_fails_closed_and_cannot_be_replaced(self) -> None:
        self.directory.mkdir(mode=0o700)
        target = self.root / "outside.json"
        target.write_text(
            '{"enabled":true,"kind":"customer_submission","version":1}',
            encoding="utf-8",
        )
        try:
            self.store.path.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links unavailable")
        self.assertFalse(self.store.load())
        with self.assertRaises(SubmissionChannelStorageError):
            self.store.save(True)
        self.assertEqual(
            {"version": 1, "kind": "customer_submission", "enabled": True},
            json.loads(target.read_text(encoding="utf-8")),
        )

    def test_uncertain_store_result_forces_the_process_state_closed(self) -> None:
        channel = PersistentSubmissionChannel(self.store)
        self.assertTrue(channel.is_enabled())
        with patch.object(
            self.store,
            "save",
            side_effect=SubmissionChannelStorageError("synthetic failure"),
        ):
            with self.assertRaises(SubmissionChannelStorageError):
                channel.set_enabled(False)
        self.assertFalse(channel.is_enabled())
        self.assertFalse(channel.set_enabled(False))
        self.assertFalse(channel.is_enabled())
        self.assertFalse(SubmissionChannelStore(self.directory).load())

    def test_unexpected_store_exception_also_forces_closed(self) -> None:
        channel = PersistentSubmissionChannel(self.store)
        self.assertTrue(channel.is_enabled())
        with patch.object(self.store, "save", side_effect=RuntimeError("synthetic")):
            with self.assertRaises(RuntimeError):
                channel.set_enabled(True)
        self.assertFalse(channel.is_enabled())

    def test_unconfirmed_store_result_also_forces_closed(self) -> None:
        channel = PersistentSubmissionChannel(self.store)
        self.assertTrue(channel.is_enabled())
        with patch.object(self.store, "save", return_value=True):
            with self.assertRaises(SubmissionChannelStorageError):
                channel.set_enabled(False)
        self.assertFalse(channel.is_enabled())

    def test_boolean_types_are_strict_and_repr_contains_no_path(self) -> None:
        channel = PersistentSubmissionChannel(self.store)
        for value in (0, 1, "true", None):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    channel.set_enabled(value)  # type: ignore[arg-type]
        representation = repr(channel)
        self.assertIn("enabled=True", representation)
        self.assertNotIn(str(self.root), representation)


if __name__ == "__main__":
    unittest.main()
