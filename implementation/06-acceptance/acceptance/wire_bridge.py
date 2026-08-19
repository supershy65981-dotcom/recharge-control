from __future__ import annotations

import json
from typing import Any, Mapping, Protocol

from .constants import CATEGORIES


REQUEST_FIELDS = (
    "processing_order_ref",
    "category",
    "dispatch_seq",
    "request_id",
)
DECISION_FIELDS = (
    "status",
    "reservation_ref",
    "resource_ref",
    "reason_code",
)
RELEASE_FIELDS = (*REQUEST_FIELDS, "reservation_ref")
RETIRE_FIELDS = (*REQUEST_FIELDS, "reason_code")
RESERVED = "RESERVED"
WAITING_RESOURCE = "WAITING_RESOURCE"
NO_ELIGIBLE_RESOURCE = "NO_ELIGIBLE_RESOURCE"
REQUEST_SUPERSEDED = "REQUEST_SUPERSEDED"
REQUEST_RETIRED = "REQUEST_RETIRED"
MANUAL_REQUEUE = "MANUAL_REQUEUE"


class WireContractError(ValueError):
    pass


class RemoteWireGateway(Protocol):
    def reserve_payload(self, request: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def release_payload(self, request: Mapping[str, Any]) -> None: ...

    def retire_payload(self, request: Mapping[str, Any]) -> Mapping[str, Any]: ...


def _exact_keys(value: Mapping[str, Any], expected: tuple[str, ...], name: str) -> None:
    if set(value) != set(expected) or len(value) != len(expected):
        raise WireContractError(f"{name} fields differ from the frozen JSON schema")


def _nonempty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WireContractError(f"{field} must be a non-empty string")
    return value


def validate_reserve_request(value: Mapping[str, Any]) -> dict[str, Any]:
    _exact_keys(value, REQUEST_FIELDS, "reserve request")
    processing_order_ref = _nonempty_text(
        value["processing_order_ref"], "processing_order_ref"
    )
    category = value["category"]
    if category not in CATEGORIES:
        raise WireContractError("category differs from the frozen vocabulary")
    dispatch_seq = value["dispatch_seq"]
    if isinstance(dispatch_seq, bool) or not isinstance(dispatch_seq, int) or dispatch_seq < 0:
        raise WireContractError("dispatch_seq must be a non-negative integer")
    request_id = _nonempty_text(value["request_id"], "request_id")
    return {
        "processing_order_ref": processing_order_ref,
        "category": category,
        "dispatch_seq": dispatch_seq,
        "request_id": request_id,
    }


def validate_reservation_decision(value: Mapping[str, Any]) -> dict[str, Any]:
    _exact_keys(value, DECISION_FIELDS, "reservation decision")
    status = value["status"]
    reservation_ref = value["reservation_ref"]
    resource_ref = value["resource_ref"]
    reason_code = value["reason_code"]
    if status == RESERVED:
        _nonempty_text(reservation_ref, "reservation_ref")
        _nonempty_text(resource_ref, "resource_ref")
        if reason_code is not None:
            raise WireContractError("RESERVED reason_code must be null")
    elif status == WAITING_RESOURCE:
        if reservation_ref is not None or resource_ref is not None:
            raise WireContractError("WAITING_RESOURCE references must be null")
        if reason_code not in {
            NO_ELIGIBLE_RESOURCE,
            REQUEST_SUPERSEDED,
            REQUEST_RETIRED,
        }:
            raise WireContractError(
                "WAITING_RESOURCE reason_code is outside the frozen vocabulary"
            )
    else:
        raise WireContractError("reservation decision status is invalid")
    return {
        "status": status,
        "reservation_ref": reservation_ref,
        "resource_ref": resource_ref,
        "reason_code": reason_code,
    }


def validate_release_request(value: Mapping[str, Any]) -> dict[str, Any]:
    _exact_keys(value, RELEASE_FIELDS, "release request")
    request = validate_reserve_request(
        {field: value[field] for field in REQUEST_FIELDS}
    )
    request["reservation_ref"] = _nonempty_text(
        value["reservation_ref"], "reservation_ref"
    )
    return request


def validate_retire_request(value: Mapping[str, Any]) -> dict[str, Any]:
    _exact_keys(value, RETIRE_FIELDS, "retire request")
    request = validate_reserve_request(
        {field: value[field] for field in REQUEST_FIELDS}
    )
    if value["reason_code"] != MANUAL_REQUEUE:
        raise WireContractError("retire reason_code must be MANUAL_REQUEUE")
    request["reason_code"] = MANUAL_REQUEUE
    return request


def validate_retirement_decision(value: Mapping[str, Any]) -> dict[str, Any]:
    decision = validate_reservation_decision(value)
    expected = {
        "status": WAITING_RESOURCE,
        "reservation_ref": None,
        "resource_ref": None,
        "reason_code": REQUEST_RETIRED,
    }
    if decision != expected:
        raise WireContractError(
            "retire success must be the frozen REQUEST_RETIRED decision"
        )
    return decision


def json_round_trip(value: Mapping[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    decoded = json.loads(encoded.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise WireContractError("wire payload must decode to an object")
    return decoded


class JsonReservationGateway:
    """06-only cross-process simulator; it never shares Python domain types."""

    def __init__(
        self,
        remote_gateway: RemoteWireGateway,
    ) -> None:
        self.remote_gateway = remote_gateway
        self.last_request_payload: dict[str, Any] | None = None
        self.last_decision_payload: dict[str, Any] | None = None
        self.last_release_payload: dict[str, Any] | None = None
        self.last_retire_payload: dict[str, Any] | None = None
        self.last_retire_decision_payload: dict[str, Any] | None = None

    def reserve(self, request: Mapping[str, Any]) -> dict[str, Any]:
        request_payload = validate_reserve_request(
            json_round_trip(request)
        )
        self.last_request_payload = request_payload
        remote_decision = self.remote_gateway.reserve_payload(
            json_round_trip(request_payload)
        )
        decision_payload = validate_reservation_decision(
            json_round_trip(remote_decision)
        )
        self.last_decision_payload = decision_payload
        return json_round_trip(decision_payload)

    def release(self, request: Mapping[str, Any]) -> None:
        release_payload = validate_release_request(json_round_trip(request))
        self.last_release_payload = release_payload
        result = self.remote_gateway.release_payload(json_round_trip(release_payload))
        if result is not None:
            raise WireContractError(
                "release must return exactly null/None on explicit success"
            )

    def retire(self, request: Mapping[str, Any]) -> dict[str, Any]:
        retire_payload = validate_retire_request(json_round_trip(request))
        self.last_retire_payload = retire_payload
        remote_decision = self.remote_gateway.retire_payload(
            json_round_trip(retire_payload)
        )
        decision_payload = validate_retirement_decision(
            json_round_trip(remote_decision)
        )
        self.last_retire_decision_payload = decision_payload
        return json_round_trip(decision_payload)
