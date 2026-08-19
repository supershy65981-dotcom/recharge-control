from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from acceptance.constants import ROOT
from acceptance.migrations import rehearse_sqlite_pair


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / ".work")
        self.root = Path(self.temporary.name)
        self.up = self.root / "001-up.sql"
        self.down = self.root / "001-down.sql"
        self.up.write_text(
            "CREATE TABLE IF NOT EXISTS fixture (id INTEGER PRIMARY KEY);\n",
            encoding="utf-8",
        )
        self.down.write_text("DROP TABLE IF EXISTS fixture;\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_isolated_pair_rehearsal(self) -> None:
        result = rehearse_sqlite_pair(
            "fixture",
            self.up,
            self.down,
            approved_roots=(self.root,),
            work_root=self.root,
        )
        self.assertEqual("PASS", result.status)
        self.assertEqual(result.first_schema_sha256, result.reapplied_schema_sha256)
        self.assertEqual(result.first_schema_sha256, result.recovered_schema_sha256)

    def test_missing_recovery_remains_pending_without_creating_database(self) -> None:
        result = rehearse_sqlite_pair(
            "fixture",
            self.up,
            None,
            approved_roots=(self.root,),
            work_root=self.root,
        )
        self.assertEqual("PENDING", result.status)
        self.assertEqual([], list(self.root.glob("*.sqlite3")))


if __name__ == "__main__":
    unittest.main()
