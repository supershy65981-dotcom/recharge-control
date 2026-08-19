from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from acceptance.constants import ROOT
from acceptance.discovery import inventory, inventory_summary


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / ".work")
        self.implementation = Path(self.temporary.name) / "implementation"
        self.group_root = self.implementation / "01"
        self.group_root.mkdir(parents=True)
        self.source = self.group_root / "domain.py"
        self.source.write_text("VALUE = 'SYNTHETIC_ONLY'\n", encoding="utf-8")
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest().upper()
        manifest = {
            "schema_version": "1.0",
            "group": "01",
            "delivery_mode": "release_candidate",
            "artifacts": [
                {"path": "domain.py", "sha256": digest, "role": "source"}
            ],
            "attestations": {"synthetic_only": True},
        }
        (self.group_root / "delivery-manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        self.targets = {
            "schema_version": "1.0",
            "manifest_name": "delivery-manifest.json",
            "groups": {
                "01": {
                    "owner": "fixture-owner",
                    "root": "01",
                    "delivery_mode": "release_candidate",
                    "release_objects": ["recharge-app"],
                    "observed_paths": ["domain.py"],
                    "required_paths": ["domain.py"],
                    "requires_manifest": True,
                    "required_manifest_roles": ["source"],
                    "required_attestations": ["synthetic_only"],
                }
            },
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_ready_manifest_and_missing_file_transition(self) -> None:
        first = inventory(self.targets, implementation_root=self.implementation)
        self.assertEqual("READY", inventory_summary(first)["status"])
        self.source.unlink()
        second = inventory(self.targets, implementation_root=self.implementation)
        self.assertEqual("PENDING", inventory_summary(second)["status"])
        self.assertFalse(second[0].observed_present)

    def test_manifest_path_escape_is_blocked(self) -> None:
        manifest_path = self.group_root / "delivery-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["artifacts"][0]["path"] = "../outside.py"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = inventory(self.targets, implementation_root=self.implementation)
        self.assertEqual("BLOCKED", result[0].status)

    def test_manifest_must_declare_required_files_and_reject_unknown_fields(self) -> None:
        manifest_path = self.group_root / "delivery-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["unexpected"] = True
        manifest["artifacts"] = []
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = inventory(self.targets, implementation_root=self.implementation)
        self.assertEqual("BLOCKED", result[0].status)
        self.assertTrue(
            any("unsupported top-level" in item for item in result[0].blocked)
        )

    def test_required_file_must_be_hash_declared(self) -> None:
        extra = self.group_root / "required.txt"
        extra.write_text("SYNTHETIC\n", encoding="utf-8")
        self.targets["groups"]["01"]["required_paths"].append("required.txt")
        result = inventory(self.targets, implementation_root=self.implementation)
        self.assertEqual("PENDING", result[0].status)
        self.assertIn(
            "required artifact is not declared in manifest: required.txt",
            result[0].pending,
        )


if __name__ == "__main__":
    unittest.main()
