from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from acceptance.constants import ROOT
from acceptance.runner import (
    _hash_http_core_artifacts,
    _select_http_core_artifacts,
    _stage_http_core_artifacts,
)


class HttpCoreStagingTests(unittest.TestCase):
    def test_whitelist_excludes_forbidden_files_and_stages_hash_stable_copies(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT / ".work") as value:
            fixture = Path(value)
            candidate = fixture / "candidate"
            app = candidate / "recharge-app" / "business_v2"
            control = candidate / "recharge-control"
            (app / "tests").mkdir(parents=True)
            (app / "__pycache__").mkdir()
            (control / "tests").mkdir(parents=True)
            (control / "migrations").mkdir()

            app_files = {
                "__init__.py": "VALUE = 'synthetic'\n",
                "tests/test_http_contract.py": "PASS = True\n",
                "tests/test_service_queue.py": "PASS = True\n",
                "session_profile_adapter.py": "raise AssertionError\n",
                "old_worker_connector.py": "raise AssertionError\n",
                "__pycache__/ignored.pyc": "not-bytecode",
            }
            for relative, content in app_files.items():
                path = app / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

            for name in (
                "balance_provider.py",
                "business_v2_console.html",
                "business_v2_control.py",
                "card_pool_domain.py",
            ):
                (control / name).write_text("synthetic\n", encoding="utf-8")
            (control / "tests" / "test_business_v2_control.py").write_text(
                "PASS = True\n", encoding="utf-8"
            )
            (control / "tests" / "test_nonpayment_integration.py").write_text(
                "PASS = True\n", encoding="utf-8"
            )
            (control / "tests" / "test_old_yika.py").write_text(
                "raise AssertionError\n", encoding="utf-8"
            )
            (control / "migrations" / "001.sql").write_text(
                "SELECT 1;\n", encoding="utf-8"
            )
            (control / "app.py").write_text(
                "raise AssertionError\n", encoding="utf-8"
            )

            with mock.patch(
                "acceptance.runner.HTTP_CORE_CANDIDATE_ROOT", candidate
            ):
                artifacts, excluded = _select_http_core_artifacts()
                hashes = _hash_http_core_artifacts(artifacts)
                stage = fixture / "stage"
                stage.mkdir()
                staged = _stage_http_core_artifacts(artifacts, hashes, stage)

            selected = {
                (artifact.release_object, artifact.relative_path)
                for artifact in artifacts
            }
            self.assertNotIn(
                ("recharge-app", "business_v2/session_profile_adapter.py"),
                selected,
            )
            self.assertNotIn(
                ("recharge-app", "business_v2/old_worker_connector.py"),
                selected,
            )
            self.assertFalse((staged["recharge-control"] / "app.py").exists())
            self.assertTrue(
                (staged["recharge-app"] / "business_v2" / "__init__.py").is_file()
            )
            self.assertTrue(any("session_profile_adapter.py" in item for item in excluded))
            self.assertTrue(any("test_old_yika.py" in item for item in excluded))


if __name__ == "__main__":
    unittest.main()
