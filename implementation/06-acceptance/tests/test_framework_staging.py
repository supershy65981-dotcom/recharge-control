from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from acceptance.constants import ROOT
from acceptance.discovery import GroupInventory
from acceptance.runner import _stage_delivery_roots, _stage_owner_delivery


class StagingTests(unittest.TestCase):
    def test_manifest_artifacts_execute_only_from_06_local_copies(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as value:
            fixture_root = Path(value)
            owners_root = fixture_root / "owners"
            owners_root.mkdir()
            items: list[GroupInventory] = []
            for group in ("01", "03", "04"):
                owner_root = owners_root / group
                owner_root.mkdir()
                source = owner_root / "domain.py"
                original = f"GROUP = {group!r}\n".encode("utf-8")
                source.write_bytes(original)
                digest = hashlib.sha256(original).hexdigest().upper()
                manifest = {
                    "schema_version": "1.0",
                    "group": group,
                    "delivery_mode": "release_candidate",
                    "artifacts": [
                        {"path": "domain.py", "sha256": digest, "role": "source"}
                    ],
                    "attestations": {"synthetic_only": True},
                }
                (owner_root / "delivery-manifest.json").write_text(
                    json.dumps(manifest), encoding="utf-8"
                )
                items.append(
                    GroupInventory(
                        group=group,
                        owner=f"fixture-{group}",
                        root=str(owner_root),
                        delivery_mode="release_candidate",
                        release_objects=[],
                    )
                )

            stage_root = fixture_root / "stage"
            stage_root.mkdir()
            staged = _stage_delivery_roots(items, stage_root)
            (staged["01"] / "domain.py").write_text(
                "STAGED_WRITE = True\n", encoding="utf-8"
            )

            self.assertEqual(b"GROUP = '01'\n", (owners_root / "01" / "domain.py").read_bytes())
            self.assertEqual({"01", "03", "04"}, set(staged))

    def test_single_owner_staging_does_not_require_other_groups(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as value:
            fixture_root = Path(value)
            owner_root = fixture_root / "owner"
            owner_root.mkdir()
            source = owner_root / "domain.py"
            original = b"GROUP = '03'\n"
            source.write_bytes(original)
            digest = hashlib.sha256(original).hexdigest().upper()
            (owner_root / "delivery-manifest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "group": "03",
                        "delivery_mode": "release_candidate",
                        "artifacts": [
                            {"path": "domain.py", "sha256": digest, "role": "source"}
                        ],
                        "attestations": {"synthetic_only": True},
                    }
                ),
                encoding="utf-8",
            )
            stage_root = fixture_root / "stage"
            stage_root.mkdir()
            staged = _stage_owner_delivery(
                GroupInventory(
                    group="03",
                    owner="fixture-03",
                    root=str(owner_root),
                    delivery_mode="release_candidate",
                    release_objects=["recharge-app"],
                ),
                stage_root,
            )

            self.assertEqual(original, (staged / "domain.py").read_bytes())
            self.assertFalse((stage_root / "01").exists())
            self.assertFalse((stage_root / "04").exists())


if __name__ == "__main__":
    unittest.main()
