import unittest

from balance_probe import inspect_contract, inspect_response


class BalanceProbeTests(unittest.TestCase):
    def test_published_contract_shape_has_no_balance_value(self) -> None:
        contract = {
            "responses": [
                {
                    "schema": {
                        "properties": {
                            "data": {
                                "properties": {
                                    "cardId": {"type": "string"},
                                    "maskedCardNumber": {"type": "string"},
                                    "status": {"type": "string"},
                                    "currency": {"type": "string"},
                                }
                            }
                        }
                    },
                    "example": {
                        "data": {
                            "cardId": "synthetic-card-id",
                            "maskedCardNumber": "000000******0000",
                            "status": "ACTIVE",
                            "currency": "USD",
                        }
                    },
                }
            ]
        }

        result = inspect_contract(contract)

        self.assertEqual("balance_field_not_declared", result["result"])
        self.assertEqual([], result["balance_fields"])
        self.assertFalse(result["can_determine_real_balance"])

    def test_available_balance_string_is_reported_exactly(self) -> None:
        response = {
            "code": "OK",
            "data": {
                "status": "ACTIVE",
                "currency": "USD",
                "availableBalance": "25.50",
            },
        }

        result = inspect_response(response)

        self.assertEqual("numeric_balance_present", result["result"])
        self.assertEqual(
            [{"path": "$.data.availableBalance", "decimal_value": "25.50"}],
            result["balance_values"],
        )

    def test_nested_amount_object_is_supported(self) -> None:
        response = {
            "data": {
                "availableBalance": {"amount": "10.05", "currency": "USD"},
            }
        }

        result = inspect_response(response)

        self.assertEqual(
            [{"path": "$.data.availableBalance", "decimal_value": "10.05"}],
            result["balance_values"],
        )

    def test_status_currency_and_balance_error_code_are_not_values(self) -> None:
        response = {
            "code": "CARD_BALANCE_INSUFFICIENT",
            "data": {"status": "ACTIVE", "currency": "USD"},
        }

        result = inspect_response(response)

        self.assertEqual("numeric_balance_not_present", result["result"])
        self.assertEqual([], result["balance_values"])

    def test_card_identifiers_are_not_echoed(self) -> None:
        response = {
            "data": {
                "cardId": "sensitive-card-id",
                "maskedCardNumber": "000000******0000",
                "balance": "8.00",
            }
        }

        result_text = str(inspect_response(response))

        self.assertNotIn("sensitive-card-id", result_text)
        self.assertNotIn("000000******0000", result_text)


if __name__ == "__main__":
    unittest.main()
