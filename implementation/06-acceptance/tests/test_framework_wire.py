from __future__ import annotations

import json
import unittest

from acceptance.constants import ROOT
from acceptance.wire_bridge import (
    DECISION_FIELDS,
    MANUAL_REQUEUE,
    RELEASE_FIELDS,
    RETIRE_FIELDS,
    REQUEST_RETIRED,
    REQUEST_SUPERSEDED,
    REQUEST_FIELDS,
    JsonReservationGateway,
    WireContractError,
    json_round_trip,
    validate_release_request,
    validate_retire_request,
    validate_retirement_decision,
    validate_reservation_decision,
    validate_reserve_request,
)


class WireSchemaTests(unittest.TestCase):
    def test_json_schema_declares_exact_release_object_without_allof_trap(self) -> None:
        path = ROOT / "schemas" / "reservation-decision-wire.schema.json"
        with path.open("r", encoding="utf-8") as handle:
            schema = json.load(handle)
        release = schema["$defs"]["releaseRequest"]
        self.assertEqual("object", release["type"])
        self.assertFalse(release["additionalProperties"])
        self.assertNotIn("allOf", release)
        self.assertEqual(set(RELEASE_FIELDS), set(release["required"]))
        self.assertEqual(set(RELEASE_FIELDS), set(release["properties"]))
        self.assertEqual("\\S", release["properties"]["reservation_ref"]["pattern"])

        retire = schema["$defs"]["retireRequest"]
        self.assertEqual("object", retire["type"])
        self.assertFalse(retire["additionalProperties"])
        self.assertNotIn("allOf", retire)
        self.assertEqual(set(RETIRE_FIELDS), set(retire["required"]))
        self.assertEqual(set(RETIRE_FIELDS), set(retire["properties"]))
        self.assertNotIn("reservation_ref", retire["properties"])
        self.assertEqual(
            MANUAL_REQUEUE, retire["properties"]["reason_code"]["const"]
        )

    def test_reserve_request_is_exact_and_bool_is_not_an_integer(self) -> None:
        request = {
            "processing_order_ref": "SYN-PROCESS-1",
            "category": "plus",
            "dispatch_seq": 1,
            "request_id": "SYN-REQUEST-1",
        }
        self.assertEqual(set(REQUEST_FIELDS), set(validate_reserve_request(request)))
        with self.assertRaises(WireContractError):
            validate_reserve_request({**request, "extra": "forbidden"})
        with self.assertRaises(WireContractError):
            validate_reserve_request({**request, "dispatch_seq": True})
        with self.assertRaises(WireContractError):
            validate_reserve_request({**request, "request_id": "   "})

    def test_decision_combinations_and_fifth_field_are_rejected(self) -> None:
        reserved = {
            "status": "RESERVED",
            "reservation_ref": "SYN-RESERVATION-1",
            "resource_ref": "SYN-RESOURCE-1",
            "reason_code": None,
        }
        waiting = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": "NO_ELIGIBLE_RESOURCE",
        }
        superseded = {**waiting, "reason_code": REQUEST_SUPERSEDED}
        retired = {**waiting, "reason_code": REQUEST_RETIRED}
        self.assertEqual(set(DECISION_FIELDS), set(validate_reservation_decision(reserved)))
        self.assertEqual(set(DECISION_FIELDS), set(validate_reservation_decision(waiting)))
        self.assertEqual(
            REQUEST_SUPERSEDED,
            validate_reservation_decision(superseded)["reason_code"],
        )
        self.assertEqual(
            REQUEST_RETIRED,
            validate_reservation_decision(retired)["reason_code"],
        )
        with self.assertRaises(WireContractError):
            validate_reservation_decision({**reserved, "idempotent_replay": True})
        with self.assertRaises(WireContractError):
            validate_reservation_decision({**waiting, "resource_ref": "SYN-BAD"})
        with self.assertRaises(WireContractError):
            validate_reservation_decision({**waiting, "reason_code": "SYN-UNKNOWN"})

    def test_release_has_exact_five_fields_and_json_round_trip(self) -> None:
        release = {
            "processing_order_ref": "SYN-PROCESS-1",
            "category": "pro_5x",
            "dispatch_seq": 7,
            "request_id": "SYN-REQUEST-1",
            "reservation_ref": "SYN-RESERVATION-1",
        }
        decoded = validate_release_request(json_round_trip(release))
        self.assertEqual(set(RELEASE_FIELDS), set(decoded))
        with self.assertRaises(WireContractError):
            validate_release_request({**release, "resource_ref": "SYN-FORBIDDEN"})

    def test_non_null_release_result_is_not_explicit_success(self) -> None:
        class UncertainRemote:
            def reserve_payload(self, request):
                raise AssertionError("reserve is not part of this test")

            def release_payload(self, request):
                return {"status": "SYN-UNCERTAIN"}

        release = {
            "processing_order_ref": "SYN-PROCESS-1",
            "category": "plus",
            "dispatch_seq": 1,
            "request_id": "SYN-REQUEST-1",
            "reservation_ref": "SYN-RESERVATION-1",
        }
        with self.assertRaises(WireContractError):
            JsonReservationGateway(UncertainRemote()).release(release)

    def test_retire_has_exact_five_fields_and_one_success_combination(self) -> None:
        retire = {
            "processing_order_ref": "SYN-PROCESS-1",
            "category": "pro_20x",
            "dispatch_seq": 9,
            "request_id": "SYN-REQUEST-OLD",
            "reason_code": MANUAL_REQUEUE,
        }
        self.assertEqual(set(RETIRE_FIELDS), set(validate_retire_request(retire)))
        with self.assertRaises(WireContractError):
            validate_retire_request(
                {**retire, "reservation_ref": "SYN-FORBIDDEN"}
            )
        with self.assertRaises(WireContractError):
            validate_retire_request({**retire, "reason_code": "SYN-OTHER"})

        success = {
            "status": "WAITING_RESOURCE",
            "reservation_ref": None,
            "resource_ref": None,
            "reason_code": REQUEST_RETIRED,
        }
        self.assertEqual(success, validate_retirement_decision(success))
        with self.assertRaises(WireContractError):
            validate_retirement_decision(
                {**success, "reason_code": REQUEST_SUPERSEDED}
            )


if __name__ == "__main__":
    unittest.main()
