from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from acceptance.constants import ROOT
from acceptance.guards import (
    BoundaryViolation,
    normalize_relative,
    path_findings,
    scan_declared_files,
)


class GuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / ".work")
        self.root = Path(self.temporary.name)
        self.policy = {
            "forbidden": {
                "path_fragments": ["payment", ".env", "profile"],
                "extensions": [".db", ".key"],
                "sensitive_patterns": [
                    r"(?i)\b(cookie|token|secret|credential|private[_-]?key|access[_-]?(?:key|token))\b\s*[:=]\s*(['\"])[^'\"\r\n]{8,}\2"
                ],
                "payment_patterns": [r"(?i)super-store"],
            },
            "chrome1_archive": {
                "allowed_top_level_directories": [
                    "scripts",
                    "dependencies",
                    "config",
                    "integrity",
                ],
                "forbidden_path_fragments": ["edge", "chrome2"],
                "forbidden_file_types": [".sqlite"],
            },
            "execution_system": {
                "forbidden_code_patterns": [r"(?i)(legacy|old)[_-]?worker"]
            },
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_path_normalization_rejects_escape_and_absolute_paths(self) -> None:
        self.assertEqual("a/b.py", normalize_relative("a\\b.py"))
        for value in ("../x", "a/../x", "C:/x", "/x"):
            with self.subTest(value=value), self.assertRaises(BoundaryViolation):
                normalize_relative(value)

    def test_sensitive_scan_returns_location_but_not_matched_value(self) -> None:
        path = self.root / "fixture.py"
        path.write_text("access_token = 'SYNTHETIC-NOT-REAL'\n", encoding="utf-8")
        findings = scan_declared_files(
            self.root, [("fixture.py", "synthetic_test")], self.policy
        )
        self.assertEqual(1, len(findings))
        self.assertEqual("CONTENT-SENSITIVE-MARKER", findings[0].rule_id)
        self.assertEqual(1, findings[0].line)
        self.assertNotIn("SYNTHETIC", findings[0].detail)

    def test_sensitive_boundary_words_without_values_do_not_block(self) -> None:
        path = self.root / "BOUNDARY.md"
        path.write_text(
            "Do not read Cookie, Token, Profile, or real secrets.\n",
            encoding="utf-8",
        )
        findings = scan_declared_files(
            self.root, [("BOUNDARY.md", "contract")], self.policy
        )
        self.assertEqual([], findings)

    def test_dynamic_opaque_token_generation_is_not_a_literal_secret(self) -> None:
        path = self.root / "domain.py"
        path.write_text("token = secrets.token_urlsafe(24)\n", encoding="utf-8")
        findings = scan_declared_files(
            self.root, [("domain.py", "source")], self.policy
        )
        self.assertEqual([], findings)

    def test_forbidden_path_is_not_opened(self) -> None:
        directory = self.root / "payment"
        directory.mkdir()
        path = directory / "module.py"
        path.write_text("raise RuntimeError('must not be scanned')\n", encoding="utf-8")
        findings = scan_declared_files(
            self.root, [("payment/module.py", "source")], self.policy
        )
        self.assertEqual(["PATH-FORBIDDEN-FRAGMENT"], [item.rule_id for item in findings])

    def test_segment_payment_rule_does_not_match_nonpayment_filename(self) -> None:
        path = self.root / "test_nonpayment_integration.py"
        path.write_text("PASS = True\n", encoding="utf-8")
        self.assertEqual(
            [],
            path_findings(
                path,
                self.root,
                forbidden_fragments=["/payment/"],
                forbidden_extensions=[],
            ),
        )
        payment = self.root / "payment" / "module.py"
        payment.parent.mkdir()
        payment.write_text("raise RuntimeError\n", encoding="utf-8")
        self.assertEqual(
            ["PATH-FORBIDDEN-FRAGMENT"],
            [
                finding.rule_id
                for finding in path_findings(
                    payment,
                    self.root,
                    forbidden_fragments=["/payment/"],
                    forbidden_extensions=[],
                )
            ],
        )

    def test_legacy_worker_reference_fails_execution_boundary(self) -> None:
        path = self.root / "service.py"
        path.write_text("client = legacy_worker\n", encoding="utf-8")
        findings = scan_declared_files(
            self.root, [("service.py", "source")], self.policy
        )
        self.assertEqual(
            ["CONTENT-EXECUTION-BOUNDARY"],
            [item.rule_id for item in findings],
        )


if __name__ == "__main__":
    unittest.main()
