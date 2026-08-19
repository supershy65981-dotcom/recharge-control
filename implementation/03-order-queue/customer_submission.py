from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Protocol

from minimal_order_queue import CATEGORIES, ProcessingOrder


PROOF_TTL_MS = 600_000
_PROOF_VERSION = 1
_CLAIM_KEYS = frozenset(
    (
        "v",
        "cdk_code",
        "category",
        "session_digest",
        "account_name",
        "email",
        "account_plan",
        "issued_at_ms",
        "expires_at_ms",
    )
)


class CustomerSubmissionError(RuntimeError):
    pass


class InvalidCustomerInput(CustomerSubmissionError):
    pass


class InvalidSubmissionProof(CustomerSubmissionError):
    pass


class SubmissionProofExpired(InvalidSubmissionProof):
    pass


class AccountNotEligible(CustomerSubmissionError):
    pass


@dataclass(frozen=True, slots=True)
class CdkPrecheck:
    category: str

    def __post_init__(self) -> None:
        _validate_category(self.category)


class ReadOnlyCdkPrecheckPort(Protocol):
    """01-owned read-only availability and immutable-category lookup."""

    def precheck(self, cdk_code: str) -> CdkPrecheck: ...


@dataclass(frozen=True, slots=True, repr=False)
class SubscriptionProfile:
    account_name: str
    email: str
    plan: str | None


class SubscriptionProfilePreviewPort(Protocol):
    """Existing read-only subscription-profile API adapter."""

    def preview(self, session_json: str) -> SubscriptionProfile: ...


@dataclass(frozen=True, slots=True, repr=False)
class SessionPreview:
    account_name: str
    email: str
    account_plan: str
    category: str
    proof: str = field(repr=False)
    issued_at_ms: int
    expires_at_ms: int
    can_submit: bool


@dataclass(frozen=True, slots=True, repr=False)
class AtomicOrderRequest:
    """Input to the shared 01+03 transaction owned by the host adapter."""

    cdk_code: str = field(repr=False)
    expected_category: str
    session_json: str = field(repr=False)
    session_digest: str = field(repr=False)
    account_name: str
    email: str
    account_plan: str
    submitted_at_ms: int


class AtomicCdkOrderPort(Protocol):
    """Consume the 01 CDK and insert the 03 order in one transaction."""

    def consume_and_create(self, request: AtomicOrderRequest) -> ProcessingOrder: ...


class CustomerSubmissionService:
    def __init__(
        self,
        cdk_precheck: ReadOnlyCdkPrecheckPort,
        profile_preview: SubscriptionProfilePreviewPort,
        atomic_orders: AtomicCdkOrderPort,
        *,
        proof_secret: bytes,
    ) -> None:
        if (
            not isinstance(proof_secret, bytes)
            or len(proof_secret) < 32
        ):
            raise ValueError("proof_secret must contain at least 32 bytes")
        self._cdk_precheck = cdk_precheck
        self._profile_preview = profile_preview
        self._atomic_orders = atomic_orders
        self._proof_secret = proof_secret

    def precheck_cdk(self, raw_cdk_code: str) -> CdkPrecheck:
        cdk_code = _normalize_cdk(raw_cdk_code)
        result = self._cdk_precheck.precheck(cdk_code)
        if not isinstance(result, CdkPrecheck):
            raise CustomerSubmissionError("CDK precheck returned an invalid projection")
        _validate_category(result.category)
        return result

    def preview_session(
        self,
        raw_cdk_code: str,
        session_json: str,
        *,
        now_ms: int | None = None,
    ) -> SessionPreview:
        cdk_code = _normalize_cdk(raw_cdk_code)
        _validate_session_payload(session_json)
        cdk = self.precheck_cdk(cdk_code)
        profile = self._profile_preview.preview(session_json)
        if not isinstance(profile, SubscriptionProfile):
            raise CustomerSubmissionError(
                "subscription preview returned an invalid projection"
            )
        account_name = _trimmed(profile.account_name, "account_name")
        email = _trimmed(profile.email, "email")
        account_plan = _canonical_plan(profile.plan)
        issued_at_ms = _now_ms(now_ms)
        expires_at_ms = issued_at_ms + PROOF_TTL_MS
        claims = {
            "v": _PROOF_VERSION,
            "cdk_code": cdk_code,
            "category": cdk.category,
            "session_digest": _session_digest(session_json),
            "account_name": account_name,
            "email": email,
            "account_plan": account_plan,
            "issued_at_ms": issued_at_ms,
            "expires_at_ms": expires_at_ms,
        }
        return SessionPreview(
            account_name=account_name,
            email=email,
            account_plan=account_plan,
            category=cdk.category,
            proof=self._encode_proof(claims),
            issued_at_ms=issued_at_ms,
            expires_at_ms=expires_at_ms,
            can_submit=account_plan == "free",
        )

    def finalize(
        self,
        raw_cdk_code: str,
        category: str,
        session_json: str,
        proof: str,
        *,
        now_ms: int | None = None,
    ) -> ProcessingOrder:
        cdk_code = _normalize_cdk(raw_cdk_code)
        _validate_category(category)
        _validate_session_payload(session_json)
        timestamp_ms = _now_ms(now_ms)
        claims = self._decode_proof(proof)
        self._validate_claims(
            claims,
            cdk_code=cdk_code,
            category=category,
            session_json=session_json,
            now_ms=timestamp_ms,
        )
        if claims["account_plan"] != "free":
            raise AccountNotEligible("only a canonical Free account may submit")
        request = AtomicOrderRequest(
            cdk_code=cdk_code,
            expected_category=category,
            session_json=session_json,
            session_digest=str(claims["session_digest"]),
            account_name=str(claims["account_name"]),
            email=str(claims["email"]),
            account_plan=str(claims["account_plan"]),
            submitted_at_ms=timestamp_ms,
        )
        return self._atomic_orders.consume_and_create(request)

    def _encode_proof(self, claims: dict[str, object]) -> str:
        payload = json.dumps(
            claims,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        signature = hmac.digest(self._proof_secret, payload, "sha256")
        return f"{_b64encode(payload)}.{_b64encode(signature)}"

    def _decode_proof(self, proof: str) -> dict[str, object]:
        if not isinstance(proof, str) or not proof or len(proof) > 16_384:
            raise InvalidSubmissionProof("submission proof is invalid")
        parts = proof.split(".")
        if len(parts) != 2:
            raise InvalidSubmissionProof("submission proof is invalid")
        try:
            payload = _b64decode(parts[0])
            signature = _b64decode(parts[1])
        except (ValueError, UnicodeError, binascii.Error):
            raise InvalidSubmissionProof("submission proof is invalid") from None
        expected = hmac.digest(self._proof_secret, payload, "sha256")
        if len(signature) != len(expected) or not hmac.compare_digest(
            signature, expected
        ):
            raise InvalidSubmissionProof("submission proof is invalid")
        try:
            claims = json.loads(payload.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise InvalidSubmissionProof("submission proof is invalid") from None
        if not isinstance(claims, dict) or frozenset(claims) != _CLAIM_KEYS:
            raise InvalidSubmissionProof("submission proof is invalid")
        return claims

    @staticmethod
    def _validate_claims(
        claims: dict[str, object],
        *,
        cdk_code: str,
        category: str,
        session_json: str,
        now_ms: int,
    ) -> None:
        issued_at_ms = claims.get("issued_at_ms")
        expires_at_ms = claims.get("expires_at_ms")
        if (
            not isinstance(claims.get("v"), int)
            or isinstance(claims.get("v"), bool)
            or claims.get("v") != _PROOF_VERSION
            or not isinstance(issued_at_ms, int)
            or isinstance(issued_at_ms, bool)
            or not isinstance(expires_at_ms, int)
            or isinstance(expires_at_ms, bool)
            or issued_at_ms < 0
            or expires_at_ms - issued_at_ms != PROOF_TTL_MS
        ):
            raise InvalidSubmissionProof("submission proof is invalid")
        if now_ms < issued_at_ms:
            raise InvalidSubmissionProof("submission proof is not valid yet")
        if now_ms >= expires_at_ms:
            raise SubmissionProofExpired("submission proof has expired")
        if (
            claims.get("cdk_code") != cdk_code
            or claims.get("category") != category
            or claims.get("session_digest") != _session_digest(session_json)
        ):
            raise InvalidSubmissionProof("submission proof does not match input")
        try:
            _trimmed(claims.get("account_name"), "account_name")
            _trimmed(claims.get("email"), "email")
        except InvalidCustomerInput:
            raise InvalidSubmissionProof("submission proof is invalid") from None
        if claims.get("account_plan") != _canonical_plan(
            claims.get("account_plan")
        ):
            raise InvalidSubmissionProof("submission proof is invalid")


def _normalize_cdk(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidCustomerInput("CDK must be a string")
    normalized = value.strip()
    if not normalized:
        raise InvalidCustomerInput("CDK must not be empty")
    return normalized


def _validate_category(value: str) -> None:
    if not isinstance(value, str) or value not in CATEGORIES:
        raise InvalidCustomerInput(f"category must be one of {CATEGORIES}")


def _validate_session_payload(session_json: str) -> None:
    if not isinstance(session_json, str) or not session_json:
        raise InvalidCustomerInput("Session JSON must be a non-empty string")
    try:
        payload = json.loads(session_json)
    except (TypeError, ValueError):
        raise InvalidCustomerInput("Session JSON is invalid") from None
    if not isinstance(payload, dict):
        raise InvalidCustomerInput("Session JSON must contain an object")


def _trimmed(value: object, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
    ):
        raise InvalidCustomerInput(
            f"{field_name} must be a non-empty trimmed string"
        )
    return value


def _canonical_plan(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    return value.strip().casefold()


def _session_digest(session_json: str) -> str:
    return hashlib.sha256(session_json.encode("utf-8")).hexdigest()


def _now_ms(value: int | None) -> int:
    if value is None:
        return time.time_ns() // 1_000_000
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidCustomerInput("now_ms must be a non-negative integer")
    return value


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    if not value or "=" in value:
        raise ValueError("invalid base64url")
    padding = "=" * ((4 - len(value) % 4) % 4)
    decoded = base64.b64decode(
        value + padding,
        altchars=b"-_",
        validate=True,
    )
    if _b64encode(decoded) != value:
        raise ValueError("non-canonical base64url")
    return decoded


__all__ = [
    "PROOF_TTL_MS",
    "AccountNotEligible",
    "AtomicCdkOrderPort",
    "AtomicOrderRequest",
    "CdkPrecheck",
    "CustomerSubmissionError",
    "CustomerSubmissionService",
    "InvalidCustomerInput",
    "InvalidSubmissionProof",
    "ReadOnlyCdkPrecheckPort",
    "SessionPreview",
    "SubmissionProofExpired",
    "SubscriptionProfile",
    "SubscriptionProfilePreviewPort",
]
