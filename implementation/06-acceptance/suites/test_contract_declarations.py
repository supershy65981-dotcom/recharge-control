from __future__ import annotations

import unittest

from acceptance.constants import CATEGORIES, ROOT
from acceptance.contracts_runtime import (
    require_exact_categories,
    validate_final_state_fixture,
    validate_reservation_decision_declaration,
    validate_synthetic_fixture,
)
from acceptance.discovery import load_json


class FrozenContractDeclarationTests(unittest.TestCase):
    def test_fixture_vocabulary(self) -> None:
        fixture = validate_synthetic_fixture()
        require_exact_categories(fixture["categories"])
        self.assertEqual(CATEGORIES, tuple(fixture["categories"]))
        validate_final_state_fixture()

    def test_corrected_reservation_decision_is_jointly_attested(self) -> None:
        freeze = load_json(ROOT / "config" / "interface-freeze.json")
        validate_reservation_decision_declaration(freeze["reservation_decision"])


if __name__ == "__main__":
    unittest.main()
