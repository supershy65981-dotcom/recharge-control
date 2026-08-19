from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

from .constants import CATEGORIES, ROOT


class ContractError(ValueError):
    pass


class CdkPort(Protocol):
    def submit(
        self,
        raw_cdk: str,
        processing_order_ref: str,
        idempotency_key: str,
        now: object | None = None,
    ) -> object: ...


class QueuePort(Protocol):
    def create_order(
        self,
        processing_order_ref: str,
        category: str,
        request_id: str,
    ) -> object: ...

    def restore_category(self, category: str, request_id: str) -> int: ...


@dataclass(frozen=True, slots=True)
class ReservationDecisionDeclaration:
    """Metadata for the newly frozen 03/04 contract, not an old-shape adapter."""

    contract_name: str
    contract_version: str
    owner_03_attested: bool
    owner_04_attested: bool


def validate_reservation_decision_declaration(
    value: Mapping[str, Any],
) -> ReservationDecisionDeclaration:
    """Require owner declarations before any 03/04 integration code can run.

    Field-level authority remains the JSON schema and wire bridge. This check
    only verifies that the gate points at that frozen boundary.
    """

    if value.get("contract_name") != "ReservationDecision":
        raise ContractError("new ReservationDecision contract is not declared")
    if value.get("wire_boundary") != "json":
        raise ContractError("ReservationDecision authority must be the JSON wire schema")
    if value.get("local_type_identity_required") is not False:
        raise ContractError("cross-process contract cannot require Python type identity")
    version = value.get("contract_version")
    if not isinstance(version, str) or not version.strip():
        raise ContractError("ReservationDecision contract_version is missing")
    owner_03 = value.get("owner_03_attested") is True
    owner_04 = value.get("owner_04_attested") is True
    if not owner_03 or not owner_04:
        raise ContractError("both 03 and 04 must attest ReservationDecision")
    return ReservationDecisionDeclaration(
        contract_name="ReservationDecision",
        contract_version=version,
        owner_03_attested=owner_03,
        owner_04_attested=owner_04,
    )


@dataclass(frozen=True, slots=True)
class FinalStateFact:
    event_ref: str
    order_ref: str
    final_state: str
    expected_issue_binding_count: int


def load_json_object(path: Path) -> Mapping[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ContractError(f"{path.name} must contain an object")
    return value


def validate_synthetic_fixture(
    path: Path | None = None,
) -> Mapping[str, Any]:
    data = load_json_object(path or ROOT / "fixtures" / "synthetic.json")
    if data.get("classification") != "SYNTHETIC_ONLY_NOT_REAL":
        raise ContractError("synthetic fixture classification is missing")
    categories = data.get("categories")
    if tuple(categories or ()) != CATEGORIES:
        raise ContractError("fixture categories differ from the frozen order")
    if data.get("sentinel") != "DO_NOT_ROUTE_OR_NOTIFY":
        raise ContractError("synthetic routing sentinel is missing")

    for collection in ("cdks", "store_orders", "processing_orders", "cards"):
        values = data.get(collection)
        if not isinstance(values, list) or not values:
            raise ContractError(f"fixture collection {collection} is empty")
    return data


def validate_final_state_fixture(
    path: Path | None = None,
) -> tuple[FinalStateFact, ...]:
    data = load_json_object(path or ROOT / "fixtures" / "payment-final-states.json")
    if data.get("classification") != "FROZEN_SYNTHETIC_FINAL_STATE_CONTRACT":
        raise ContractError("final-state fixture classification is missing")
    if data.get("scope") != "consumer_contract_only":
        raise ContractError("final-state fixture exceeds the consumer boundary")
    excluded = set(data.get("excluded_cases", []))
    expected_exclusions = {
        "payment_implementation",
        "payment_duplicate_delivery",
        "payment_out_of_order_delivery",
        "real_payment_e2e",
    }
    if excluded != expected_exclusions:
        raise ContractError("payment exclusions differ from the frozen boundary")

    events = data.get("events")
    if not isinstance(events, list) or not events:
        raise ContractError("final-state fixture has no events")
    facts: list[FinalStateFact] = []
    seen_events: set[str] = set()
    seen_orders: set[str] = set()
    for index, value in enumerate(events):
        if not isinstance(value, dict):
            raise ContractError(f"events[{index}] must be an object")
        fact = FinalStateFact(
            event_ref=str(value.get("event_ref", "")),
            order_ref=str(value.get("order_ref", "")),
            final_state=str(value.get("final_state", "")),
            expected_issue_binding_count=value.get("expected_issue_binding_count"),
        )
        if not fact.event_ref.startswith("SYN-") or not fact.order_ref.startswith("SYN-"):
            raise ContractError("final-state identifiers must be visibly synthetic")
        if fact.event_ref in seen_events or fact.order_ref in seen_orders:
            raise ContractError("duplicate/out-of-order cases are outside this fixture")
        if fact.final_state not in {"final_success", "final_unpaid_timeout"}:
            raise ContractError("unsupported synthetic final state")
        if fact.expected_issue_binding_count not in {0, 1}:
            raise ContractError("issue binding expectation must be zero or one")
        if (
            fact.final_state == "final_success"
            and fact.expected_issue_binding_count != 1
        ) or (
            fact.final_state == "final_unpaid_timeout"
            and fact.expected_issue_binding_count != 0
        ):
            raise ContractError("final-state issue expectation is inconsistent")
        seen_events.add(fact.event_ref)
        seen_orders.add(fact.order_ref)
        facts.append(fact)
    return tuple(facts)


def assert_at_most_one_issue_binding(
    bindings: Iterable[Mapping[str, Any]],
) -> None:
    """Validate the only payment-adjacent assertion owned by group 06."""

    counts: dict[str, int] = {}
    for index, binding in enumerate(bindings):
        order_ref = binding.get("order_ref")
        issue_ref = binding.get("issue_ref")
        if not isinstance(order_ref, str) or not order_ref.startswith("SYN-"):
            raise ContractError(f"binding[{index}] order_ref is not synthetic")
        if not isinstance(issue_ref, str) or not issue_ref.startswith("SYN-"):
            raise ContractError(f"binding[{index}] issue_ref is not synthetic")
        counts[order_ref] = counts.get(order_ref, 0) + 1
        if counts[order_ref] > 1:
            raise ContractError("one store order formed more than one issue binding")


def blocked_contracts(path: Path | None = None) -> list[dict[str, str]]:
    data = load_json_object(path or ROOT / "specs" / "contracts.json")
    contracts = data.get("contracts")
    if not isinstance(contracts, list):
        raise ContractError("contracts specification has no contract list")
    result: list[dict[str, str]] = []
    for item in contracts:
        if not isinstance(item, dict):
            raise ContractError("contract entries must be objects")
        identifier = item.get("id")
        status = item.get("status")
        if not isinstance(identifier, str) or not isinstance(status, str):
            raise ContractError("contract id/status is invalid")
        if status.startswith("blocked_"):
            result.append({"id": identifier, "status": status})
    return result


def p0_scenario_blockers(path: Path | None = None) -> list[dict[str, str]]:
    data = load_json_object(path or ROOT / "specs" / "scenarios.json")
    scenarios = data.get("scenarios")
    if not isinstance(scenarios, list):
        raise ContractError("scenario specification has no scenario list")
    result: list[dict[str, str]] = []
    for item in scenarios:
        if not isinstance(item, dict):
            raise ContractError("scenario entries must be objects")
        if item.get("priority") != "P0":
            continue
        identifier = item.get("id")
        status = item.get("status")
        if not isinstance(identifier, str) or not isinstance(status, str):
            raise ContractError("scenario id/status is invalid")
        if status.startswith("blocked_"):
            result.append({"id": identifier, "status": status})
    return result


def require_exact_categories(values: Sequence[str]) -> None:
    if tuple(values) != CATEGORIES:
        raise ContractError("category vocabulary/order differs from frozen contract")
