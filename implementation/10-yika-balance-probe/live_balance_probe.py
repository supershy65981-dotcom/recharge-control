"""One-shot probe for documented YIKA Ping and card-balance operations.

The probe is intentionally narrow: one of two fixed HTTPS endpoints, one
request, no redirects, and no retries. Credentials and the full card number
are accepted only through hidden interactive prompts and are never written or
echoed.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import getpass
import hashlib
import hmac
import json
import math
import re
import socket
import ssl
import sys
import time
from typing import Any
from urllib import error, request
import uuid
import warnings


sys.dont_write_bytecode = True


BASE_URL = "https://api.yikahk.com"
PING_PATH = "/partner-api/v1/ping"
PING_ENDPOINT = BASE_URL + PING_PATH
PATH = "/partner-api/v1/cards/balance-inquiries"
ENDPOINT = BASE_URL + PATH
METHOD = "POST"
MAX_RESPONSE_BYTES = 64 * 1024
MAX_TREE_DEPTH = 8
MAX_TREE_NODES = 256

BALANCE_KEYS = {
    "availablebalance",
    "balance",
    "cardbalance",
    "currentbalance",
    "frozenbalance",
    "ledgerbalance",
    "remainingbalance",
}
SENSITIVE_KEY_FRAGMENTS = {
    "cardnumber",
    "cookie",
    "credential",
    "cvv",
    "pan",
    "profile",
    "secret",
    "signature",
    "token",
}
SAFE_CODE = re.compile(r"^[A-Z0-9_-]{1,80}$")
SAFE_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


class NoRedirectHandler(request.HTTPRedirectHandler):
    """Reject redirects so the signed request cannot be sent to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_SYSTEM_GETADDRINFO = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve only IPv4 for the probe's fixed, allowlisted endpoint."""
    return _SYSTEM_GETADDRINFO(host, port, socket.AF_INET, type, proto, flags)


@contextmanager
def _force_ipv4_resolution():
    original_getaddrinfo = socket.getaddrinfo
    socket.getaddrinfo = _ipv4_getaddrinfo
    try:
        yield
    finally:
        socket.getaddrinfo = original_getaddrinfo


def _normalized_key(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def _signed_request(
    *,
    key_id: str,
    secret: str,
    card_number: str,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> request.Request:
    if not key_id or not secret or not card_number:
        raise ValueError("key id, secret, and card number are required")

    body = json.dumps(
        {"cardNumber": card_number},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    body_hash = hashlib.sha256(body).hexdigest()
    actual_timestamp = timestamp or str(int(time.time()))
    actual_nonce = nonce or uuid.uuid4().hex
    canonical_request = "\n".join(
        [METHOD, PATH, "", body_hash, actual_timestamp, actual_nonce]
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        canonical_request.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return request.Request(
        ENDPOINT,
        data=body,
        method=METHOD,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "yika-card-balance-probe/1",
            "X-Api-Key": key_id,
            "X-Timestamp": actual_timestamp,
            "X-Nonce": actual_nonce,
            "X-Content-SHA256": body_hash,
            "X-Signature-Version": "1",
            "X-Signature": signature,
        },
    )


def _signed_ping_request(
    *,
    key_id: str,
    secret: str,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> request.Request:
    if not key_id or not secret:
        raise ValueError("key id and secret are required")

    body_hash = hashlib.sha256(b"").hexdigest()
    actual_timestamp = timestamp or str(int(time.time()))
    actual_nonce = nonce or uuid.uuid4().hex
    canonical_request = "\n".join(
        ["GET", PING_PATH, "", body_hash, actual_timestamp, actual_nonce]
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        canonical_request.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return request.Request(
        PING_ENDPOINT,
        method="GET",
        headers={
            "Accept": "application/json",
            "User-Agent": "yika-ping-probe/1",
            "X-Api-Key": key_id,
            "X-Timestamp": actual_timestamp,
            "X-Nonce": actual_nonce,
            "X-Content-SHA256": body_hash,
            "X-Signature-Version": "1",
            "X-Signature": signature,
        },
    )


def _build_opener() -> request.OpenerDirector:
    return request.build_opener(
        request.ProxyHandler({}),
        NoRedirectHandler(),
        request.HTTPSHandler(context=ssl.create_default_context()),
    )


def _read_limited(response: Any) -> bytes:
    payload = response.read(MAX_RESPONSE_BYTES + 1)
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("response_too_large")
    return payload


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float, Decimal)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def _decimal_text(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (int, float, Decimal, str)):
        try:
            parsed = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return None
        if not parsed.is_finite() or abs(parsed) > Decimal("1000000000000000000"):
            return None
        return format(parsed, "f")
    if isinstance(value, dict):
        for key in ("amount", "value"):
            if key in value:
                return _decimal_text(value[key])
    return None


def _masked_request_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if len(value) <= 8:
        return "***"
    return f"{value[:3]}...{value[-3:]}"


def _safe_business_code(value: Any) -> str | None:
    if isinstance(value, str) and SAFE_CODE.fullmatch(value):
        return value
    return None


def _inspect_data(data: Any) -> tuple[list[dict[str, str]], list[dict[str, str]], bool]:
    fields: list[dict[str, str]] = []
    balances: list[dict[str, str]] = []
    node_count = 0
    truncated = False

    def walk(value: Any, path: str, depth: int) -> None:
        nonlocal node_count, truncated
        if depth > MAX_TREE_DEPTH or node_count >= MAX_TREE_NODES:
            truncated = True
            return
        if isinstance(value, dict):
            for raw_key, child in value.items():
                if node_count >= MAX_TREE_NODES:
                    truncated = True
                    return
                node_count += 1
                if not isinstance(raw_key, str) or not SAFE_FIELD.fullmatch(raw_key):
                    continue
                normalized = _normalized_key(raw_key)
                if any(fragment in normalized for fragment in SENSITIVE_KEY_FRAGMENTS):
                    continue
                child_path = f"{path}.{raw_key}"
                fields.append({"path": child_path, "type": _json_type(child)})
                if normalized in BALANCE_KEYS:
                    decimal_value = _decimal_text(child)
                    if decimal_value is not None:
                        balances.append({"path": child_path, "decimal_value": decimal_value})
                walk(child, child_path, depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value[:32]):
                node_count += 1
                walk(child, f"{path}[{index}]", depth + 1)
            if len(value) > 32:
                truncated = True

    walk(data, "$.data", 0)
    return fields, balances, truncated


def sanitize_response(http_status: int, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"result": "invalid_response_shape", "http_status": http_status}

    business_code = _safe_business_code(payload.get("code"))
    if not 200 <= http_status < 300 or business_code != "OK":
        return {
            "result": "api_failed",
            "http_status": http_status,
            "business_code": business_code,
            "request_id": _masked_request_id(payload.get("requestId")),
        }

    fields, balances, truncated = _inspect_data(payload.get("data"))
    result = "balance_candidates_found" if balances else "no_explicit_balance_value"
    report: dict[str, Any] = {
        "result": result,
        "http_status": http_status,
        "business_code": business_code,
        "request_id": _masked_request_id(payload.get("requestId")),
        "data_fields": fields,
        "balance_candidates": balances,
    }
    if truncated:
        report["structure_truncated"] = True
    return report


def sanitize_ping_response(http_status: int, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"result": "invalid_response_shape", "http_status": http_status}

    data = payload.get("data")
    code = _safe_business_code(payload.get("code"))
    valid_data = (
        isinstance(data, dict)
        and isinstance(data.get("serverTime"), str)
        and bool(data.get("serverTime"))
        and isinstance(data.get("environment"), str)
        and bool(data.get("environment"))
    )
    return {
        "result": "ping_ok" if 200 <= http_status < 300 and code == "OK" and valid_data else "ping_failed",
        "http_status": http_status,
        "business_code": code,
        "request_id": _masked_request_id(payload.get("requestId")),
        "required_data_present": valid_data,
    }


def _parse_json(payload: bytes) -> Any:
    return json.loads(
        payload.decode("utf-8"),
        parse_float=Decimal,
        parse_int=Decimal,
    )


def execute_once(
    *,
    key_id: str,
    secret: str,
    card_number: str,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    signed_request = _signed_request(
        key_id=key_id,
        secret=secret,
        card_number=card_number,
    )
    actual_opener = _build_opener()
    try:
        with _force_ipv4_resolution():
            response = actual_opener.open(signed_request, timeout=timeout_seconds)
        with response:
            status = int(response.status)
            raw_payload = _read_limited(response)
    except error.HTTPError as http_error:
        status = int(http_error.code)
        try:
            raw_payload = _read_limited(http_error)
        except (OSError, ValueError):
            return {"result": "http_error", "http_status": status}
    except (error.URLError, TimeoutError, OSError):
        return {"result": "network_error"}
    except ValueError as read_error:
        if str(read_error) == "response_too_large":
            return {"result": "response_too_large"}
        return {"result": "invalid_response"}

    try:
        parsed = _parse_json(raw_payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {"result": "invalid_json", "http_status": status}
    return sanitize_response(status, parsed)


def execute_ping_once(
    *,
    key_id: str,
    secret: str,
    timeout_seconds: float = 15.0,
) -> dict[str, Any]:
    signed_request = _signed_ping_request(key_id=key_id, secret=secret)
    actual_opener = _build_opener()
    try:
        with _force_ipv4_resolution():
            response = actual_opener.open(signed_request, timeout=timeout_seconds)
        with response:
            status = int(response.status)
            raw_payload = _read_limited(response)
    except error.HTTPError as http_error:
        status = int(http_error.code)
        try:
            raw_payload = _read_limited(http_error)
        except (OSError, ValueError):
            return {"result": "http_error", "http_status": status}
    except (error.URLError, TimeoutError, OSError):
        return {"result": "network_error"}
    except ValueError as read_error:
        if str(read_error) == "response_too_large":
            return {"result": "response_too_large"}
        return {"result": "invalid_response"}

    try:
        parsed = _parse_json(raw_payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {"result": "invalid_json", "http_status": status}
    return sanitize_ping_response(status, parsed)


def _read_hidden_inputs() -> tuple[str, str, str] | None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key_id = getpass.getpass("YIKA test Key ID (hidden): ")
            secret = getpass.getpass("YIKA test Secret (hidden): ")
            card_number = getpass.getpass("Authorized test card number (hidden): ")
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        return None
    return key_id, secret, card_number


def _read_hidden_ping_inputs() -> tuple[str, str] | None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key_id = getpass.getpass("YIKA test Key ID (hidden): ")
            secret = getpass.getpass("YIKA test Secret (hidden): ")
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        return None
    return key_id, secret


def main() -> int:
    parser = argparse.ArgumentParser(description="Run one fixed YIKA test request")
    parser.add_argument(
        "--ping",
        action="store_true",
        help="test signing, authorization, and connectivity without a card number",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="permit exactly one live request after an interactive confirmation",
    )
    args = parser.parse_args()

    if not args.execute:
        selected_endpoint = PING_ENDPOINT if args.ping else ENDPOINT
        print(
            json.dumps(
                {
                    "result": "ready_no_request_sent",
                    "endpoint": selected_endpoint,
                    "requests_sent": 0,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(json.dumps({"result": "controlled_tty_required", "requests_sent": 0}))
        return 2

    confirmation_text = "ONE-YIKA-PING" if args.ping else "ONE-YIKA-TEST"
    try:
        confirmation = input(
            f"Type {confirmation_text} to authorize one live test request: "
        )
    except (EOFError, KeyboardInterrupt):
        confirmation = ""
    if confirmation != confirmation_text:
        print(json.dumps({"result": "cancelled", "requests_sent": 0}))
        return 2

    if args.ping:
        ping_inputs = _read_hidden_ping_inputs()
        if ping_inputs is None:
            print(json.dumps({"result": "hidden_input_unavailable", "requests_sent": 0}))
            return 2
        key_id, secret = ping_inputs
        try:
            result = execute_ping_once(key_id=key_id.strip(), secret=secret)
        except ValueError:
            result = {"result": "missing_required_input", "requests_sent": 0}
        finally:
            key_id = secret = ""

        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0 if result.get("result") == "ping_ok" else 1

    hidden_inputs = _read_hidden_inputs()
    if hidden_inputs is None:
        print(json.dumps({"result": "hidden_input_unavailable", "requests_sent": 0}))
        return 2
    key_id, secret, card_number = hidden_inputs

    try:
        result = execute_once(
            key_id=key_id.strip(),
            secret=secret,
            card_number=card_number.strip(),
        )
    except ValueError:
        result = {"result": "missing_required_input", "requests_sent": 0}
    finally:
        key_id = secret = card_number = ""

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("result") in {
        "balance_candidates_found",
        "no_explicit_balance_value",
    } else 1


if __name__ == "__main__":
    raise SystemExit(main())
