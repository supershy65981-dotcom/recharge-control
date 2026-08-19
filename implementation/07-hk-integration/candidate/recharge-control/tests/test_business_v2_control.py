from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from business_v2_control import BusinessV2Control, LEGACY_CARD_COLUMNS


class BusinessV2MetadataBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.legacy_path = root / "synthetic-legacy.sqlite3"
        self.pool_path = root / "synthetic-pools.sqlite3"
        connection = sqlite3.connect(self.legacy_path)
        try:
            connection.execute(
                """
                CREATE TABLE cards (
                    id INTEGER PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    use_count INTEGER NOT NULL,
                    success_count INTEGER NOT NULL,
                    fail_count INTEGER NOT NULL,
                    max_use INTEGER NOT NULL,
                    failure_limit INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                INSERT INTO cards (
                    id, enabled, use_count, success_count, fail_count,
                    max_use, failure_limit
                ) VALUES (1, 1, 2, 2, 0, 10, 3)
                """
            )
            connection.commit()
        finally:
            connection.close()
        self.control = BusinessV2Control(self.legacy_path, self.pool_path)

    def test_bridge_reads_only_allowlisted_metadata_and_provider_is_disabled(self) -> None:
        self.assertEqual(
            LEGACY_CARD_COLUMNS,
            (
                "id",
                "enabled",
                "use_count",
                "success_count",
                "fail_count",
                "max_use",
                "failure_limit",
            ),
        )
        synced = self.control.sync_legacy_cards()
        self.assertEqual(synced["scanned"], 1)
        card = self.control.list_cards("public")["cards"][0]
        self.assertEqual(card["use_count"], card["success_count"])

        self.control.move_card(
            card["id"],
            "plus",
            actor="synthetic-admin",
            reason="synthetic provider test",
        )
        result = self.control.sync_category_balances("plus")
        self.assertEqual(result["provider_state"], "disabled")
        updated = self.control.list_cards("plus")["cards"][0]
        self.assertEqual(updated["balance_status"], "missing")
        self.assertFalse(updated["eligible"])

    def test_bridge_source_uses_successful_use_semantics(self) -> None:
        source = (
            Path(__file__).resolve().parents[1] / "business_v2_control.py"
        ).read_text(encoding="utf-8")
        self.assertIn("use_count = success_count", source)
        self.assertNotIn("use_count = success_count + failure_count", source)
        self.assertNotIn("sync_yika", source.lower())


if __name__ == "__main__":
    unittest.main()
