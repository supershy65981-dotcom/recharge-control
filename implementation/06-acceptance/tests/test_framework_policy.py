from __future__ import annotations

import json
import unittest

from acceptance.constants import ROOT, SUPER_STORE_SHA256
from acceptance.discovery import load_json, load_targets
from acceptance.runner import _contract_blockers


class PolicyTests(unittest.TestCase):
    def test_all_framework_json_files_are_parseable(self) -> None:
        paths = [
            path
            for path in ROOT.rglob("*.json")
            if ".work" not in path.relative_to(ROOT).parts
        ]
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                with path.open("r", encoding="utf-8") as handle:
                    self.assertIsNotNone(json.load(handle))

    def test_release_policy_is_default_deny(self) -> None:
        policy = load_json(ROOT / "config" / "policy.json")
        self.assertEqual("deny", policy["default_decision"])
        self.assertEqual([], policy["current_release_authorization"])
        self.assertEqual(SUPER_STORE_SHA256, policy["super_store"]["expected_sha256"])
        self.assertEqual([], policy["super_store"]["allowed_actions"])
        self.assertNotIn("super-store", policy["production"]["allowed_objects"])
        self.assertEqual(
            ["recharge-app", "recharge-control"],
            policy["production"]["allowed_objects"],
        )
        self.assertFalse(policy["legacy_chrome1"]["release_object"])
        self.assertEqual([], policy["legacy_chrome1"]["allowed_actions"])
        self.assertTrue(policy["external_provider"]["current_provider_must_remain_disabled"])
        self.assertFalse(policy["execution_system"]["legacy_worker_calls_allowed"])

        targets = load_targets()
        self.assertNotIn("05", targets["groups"])
        self.assertEqual(
            "out_of_scope_current_round",
            targets["excluded_deliveries"]["05"]["status"],
        )

    def test_group_02_is_handoff_only_and_never_executed(self) -> None:
        targets = load_targets()
        group = targets["groups"]["02"]
        self.assertEqual("handoff_only", group["delivery_mode"])
        self.assertEqual([], group["release_objects"])
        self.assertEqual("never_build_or_test_by_06", group["execution"])

    def test_reservation_decision_freeze_rejects_a_fifth_field(self) -> None:
        freeze = load_json(ROOT / "config" / "interface-freeze.json")
        declaration = freeze["reservation_decision"]
        self.assertEqual(
            ["status", "reservation_ref", "resource_ref", "reason_code"],
            declaration["observed_fields"],
        )
        self.assertNotIn("idempotent_replay", declaration["observed_fields"])
        self.assertTrue(declaration["four_field_success_regression_detected"])
        self.assertEqual(
            "04-card-pools/tests/test_resource_adapter.py",
            declaration["owner_regression_path"],
        )

        group_04 = load_targets()["groups"]["04"]
        self.assertIn("tests/test_resource_adapter.py", group_04["required_paths"])

    def test_reservation_wire_and_future_recovery_have_separate_gate_states(self) -> None:
        blockers = {item["id"]: item["status"] for item in _contract_blockers()}
        self.assertNotIn("C02-03-TO-04-RESERVATION", blockers)
        self.assertNotIn("INT-03-04-001", blockers)
        self.assertEqual(
            "awaiting_frozen_category_recovery_event_contract",
            blockers["C03-04-TO-03-RECOVERY"],
        )
        self.assertEqual(
            "awaiting_frozen_category_recovery_event_contract",
            blockers["ORDER-RESTORE-001"],
        )


if __name__ == "__main__":
    unittest.main()
