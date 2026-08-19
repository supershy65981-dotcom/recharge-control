"""Offline probe for inspecting YIKA balance contracts and response samples.

This module deliberately has no HTTP, authentication, or persistence support.
It only inspects JSON already supplied by the caller and reports balance-like
fields without echoing card identifiers or card numbers.
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from typing import Any, Iterable


BALANCE_FIELD_NAMES = {
    "availablebalance",
    "balance",
    "currentbalance",
    "frozenbalance",
    "ledgerbalance",
    "remainingbalance",
}


def _normalized_key(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def _walk(value: Any, path: str = "$") -> Iterable[tuple[str, str, Any]]:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            yield child_path, key, child
            yield from _walk(child, child_path)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, f"{path}[{index}]")


def _is_balance_key(key: str) -> bool:
    return _normalized_key(key) in BALANCE_FIELD_NAMES


def _decimal_text(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, str)):
        try:
            parsed = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return None
        if not parsed.is_finite():
            return None
        return format(parsed, "f")
    if isinstance(value, dict):
        for key in ("value", "amount"):
            if key in value:
                return _decimal_text(value[key])
    return None


def inspect_contract(contract: dict[str, Any]) -> dict[str, Any]:
    declared_fields: list[dict[str, str]] = []
    for path, key, value in _walk(contract):
        if not _is_balance_key(key):
            continue
        field_type = value.get("type") if isinstance(value, dict) else None
        declared_fields.append(
            {
                "path": path,
                "declared_type": field_type if isinstance(field_type, str) else "unknown",
            }
        )

    return {
        "kind": "contract",
        "result": "balance_field_declared" if declared_fields else "balance_field_not_declared",
        "balance_fields": declared_fields,
        "can_determine_real_balance": False,
    }


def inspect_response(response: dict[str, Any]) -> dict[str, Any]:
    candidates: list[dict[str, str]] = []
    for path, key, value in _walk(response):
        if not _is_balance_key(key):
            continue
        amount = _decimal_text(value)
        if amount is not None:
            candidates.append({"path": path, "decimal_value": amount})

    return {
        "kind": "response",
        "result": "numeric_balance_present" if candidates else "numeric_balance_not_present",
        "balance_values": candidates,
        "note": "Values are reported from the supplied JSON only; no API call was made.",
    }


def _load_object(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as source:
        value = json.load(source, parse_float=Decimal)
    if not isinstance(value, dict):
        raise ValueError("JSON root must be an object")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect a YIKA contract or response offline")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--contract", type=Path, help="structured contract JSON file")
    mode.add_argument("--response", type=Path, help="response JSON file")
    args = parser.parse_args()

    try:
        if args.contract is not None:
            result = inspect_contract(_load_object(args.contract))
        else:
            result = inspect_response(_load_object(args.response))
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(json.dumps({"result": "invalid_input", "error": str(error)}, ensure_ascii=False))
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
