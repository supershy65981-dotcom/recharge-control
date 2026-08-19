from __future__ import annotations

import json
import unittest

from acceptance.constants import ROOT
from acceptance.contracts_runtime import (
    ContractError,
    assert_at_most_one_issue_binding,
    require_exact_categories,
    validate_final_state_fixture,
    validate_reservation_decision_declaration,
    validate_synthetic_fixture,
)


class ContractRuntimeTests(unittest.TestCase):
    def test_fixed_fixtures_are_synthetic_and_narrow(self) -> None:
        fixture = validate_synthetic_fixture()
        facts = validate_final_state_fixture()
        self.assertEqual(3, len(fixture["categories"]))
        self.assertEqual(2, len(facts))
        self.assertEqual({0, 1}, {fact.expected_issue_binding_count for fact in facts})

    def test_one_order_cannot_have_two_issue_bindings(self) -> None:
        assert_at_most_one_issue_binding(
            [{"order_ref": "SYN-ORDER-1", "issue_ref": "SYN-ISSUE-1"}]
        )
        with self.assertRaises(ContractError):
            assert_at_most_one_issue_binding(
                [
                    {"order_ref": "SYN-ORDER-1", "issue_ref": "SYN-ISSUE-1"},
                    {"order_ref": "SYN-ORDER-1", "issue_ref": "SYN-ISSUE-2"},
                ]
            )

    def test_old_reservation_shapes_cannot_unlock_integration(self) -> None:
        with self.assertRaises(ContractError):
            validate_reservation_decision_declaration(
                {
                    "contract_name": "Reservation",
                    "contract_version": "legacy",
                    "wire_boundary": "python_object",
                    "local_type_identity_required": True,
                    "owner_03_attested": True,
                    "owner_04_attested": True,
                }
            )
        declaration = validate_reservation_decision_declaration(
            {
                "contract_name": "ReservationDecision",
                "contract_version": "synthetic-v1",
                "wire_boundary": "json",
                "local_type_identity_required": False,
                "owner_03_attested": True,
                "owner_04_attested": True,
            }
        )
        self.assertEqual("ReservationDecision", declaration.contract_name)

    def test_category_order_is_exact(self) -> None:
        require_exact_categories(("plus", "pro_5x", "pro_20x"))
        with self.assertRaises(ContractError):
            require_exact_categories(("plus", "pro_20x", "pro_5x"))

    def test_supersede_and_retire_p0_matrix_is_pending_owner_delivery(self) -> None:
        with (ROOT / "specs" / "scenarios.json").open(
            "r", encoding="utf-8"
        ) as handle:
            scenarios = {item["id"]: item for item in json.load(handle)["scenarios"]}
        required = {
            "ORDER-SUPERSEDE-001",
            "ORDER-SUPERSEDED-REPLAY-001",
            "ORDER-SUPERSEDE-MANUAL-001",
            "ORDER-SUPERSEDE-RACE-001",
            "ORDER-REQUEUE-001",
            "ORDER-RETIRED-REPLAY-001",
            "ORDER-REQUEUE-REJECT-001",
            "ORDER-REQUEUE-RACE-001",
        }
        self.assertTrue(required.issubset(scenarios))
        for identifier in required:
            item = scenarios[identifier]
            self.assertEqual("P0", item["priority"])
            self.assertEqual(["03", "04"], item["owners"])
            self.assertEqual("planned_pending_stable_manifests", item["status"])


if __name__ == "__main__":
    unittest.main()
