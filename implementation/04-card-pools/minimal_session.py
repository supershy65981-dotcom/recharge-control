"""Public Session preview with a ten-minute, single-use in-memory proof."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import json
import secrets
import ssl
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Mapping, Protocol


SESSION_PROOF_TTL_SECONDS = 600
SESSION_PROFILE_HOST = "gptserve.freespaces.app"
SESSION_PROFILE_PORT = 443
SESSION_PROFILE_PATH = "/api/subscription/info"
SESSION_PROFILE_TIMEOUT_SECONDS = 8
SESSION_PROFILE_MAX_RESPONSE_BYTES = 1_048_576
_EXPLICIT_INVALID_CODES = frozenset((400, 401, 403, 404, 422))
_CATEGORIES = frozenset(("plus", "pro_5x", "pro_20x"))
_FREE_ACCOUNT_TYPES = frozenset(
    ("free", "default", "chatgpt free", "chatgpt default")
)
_KNOWN_PAID_ACCOUNT_TYPES = frozenset(
    (
        "go",
        "chatgpt go",
        "plus",
        "chatgpt plus",
        "pro",
        "chatgpt pro",
        "prolite",
        "pro lite",
        "chatgpt prolite",
        "chatgpt pro lite",
        "team",
        "chatgpt team",
        "business",
        "chatgpt business",
        "enterprise",
        "chatgpt enterprise",
    )
)


class SessionFlowError(RuntimeError):
    """A value-free customer Session workflow failure."""


class SessionProfileError(SessionFlowError):
    """The fixed subscription-profile lookup failed closed."""


class SessionInputInvalid(SessionFlowError):
    """Local Session validation or the upstream explicitly rejected the Session."""


@dataclass(frozen=True, slots=True, repr=False)
class SessionProfile:
    account_name: str
    email: str
    account_plan: str
    canonical_free: bool

    def __post_init__(self) -> None:
        for value, maximum in (
            (self.account_name, 200),
            (self.email, 320),
            (self.account_plan, 120),
        ):
            if (
                type(value) is not str
                or not value
                or value != value.strip()
                or len(value) > maximum
                or any(ord(character) < 32 for character in value)
            ):
                raise ValueError("Session profile is invalid")
        if type(self.canonical_free) is not bool:
            raise ValueError("Session profile plan state is invalid")


@dataclass(frozen=True, slots=True, repr=False)
class SessionPreview:
    cdk: str
    category: str
    profile: SessionProfile
    proof: str | None

    @property
    def can_submit(self) -> bool:
        return self.proof is not None and self.profile.canonical_free


@dataclass(frozen=True, slots=True)
class SessionSubmission:
    processing_order_ref: str
    category: str

    def __post_init__(self) -> None:
        if not _opaque(self.processing_order_ref) or self.category not in _CATEGORIES:
            raise ValueError("Session submission result is invalid")


class CustomerSubmissionPort(Protocol):
    def precheck(self, cdk: str) -> str: ...

    def submit(
        self,
        cdk: str,
        session_json: str,
        profile: SessionProfile,
    ) -> SessionSubmission: ...


class DisabledCustomerSubmissionPort:
    def precheck(self, cdk: str) -> str:
        _cdk(cdk)
        raise SessionFlowError("Session submission is unavailable")

    def submit(
        self,
        cdk: str,
        session_json: str,
        profile: SessionProfile,
    ) -> SessionSubmission:
        raise SessionFlowError("Session submission is unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class SessionProfileTransportRequest:
    path: str
    body: bytes = field(repr=False)
    timeout_seconds: float = float(SESSION_PROFILE_TIMEOUT_SECONDS)
    allow_redirects: bool = False

    def __post_init__(self) -> None:
        if self.path != SESSION_PROFILE_PATH:
            raise ValueError("Session profile path is invalid")
        if type(self.body) is not bytes or not self.body or len(self.body) > 65_536:
            raise ValueError("Session profile request is invalid")
        if (
            type(self.timeout_seconds) not in (int, float)
            or not 1 <= self.timeout_seconds <= 10
        ):
            raise ValueError("Session profile timeout is invalid")
        if self.allow_redirects is not False:
            raise ValueError("Session profile redirects are forbidden")


@dataclass(frozen=True, slots=True, repr=False)
class SessionProfileTransportResponse:
    status_code: int
    body: bytes = field(repr=False)
    redirected: bool = False

    def __post_init__(self) -> None:
        if type(self.status_code) is not int or not 100 <= self.status_code <= 599:
            raise ValueError("Session profile response status is invalid")
        if type(self.body) is not bytes or len(self.body) > 1_048_576:
            raise ValueError("Session profile response body is invalid")
        if type(self.redirected) is not bool:
            raise ValueError("Session profile redirect state is invalid")


class SessionProfileTransport(Protocol):
    @property
    def end_to_end_tls(self) -> bool: ...

    @property
    def endpoint_host(self) -> str: ...

    def send(
        self, request: SessionProfileTransportRequest
    ) -> SessionProfileTransportResponse: ...


class _SessionHttpsConnection(Protocol):
    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None: ...

    def getresponse(self): ...

    def close(self) -> None: ...


def _session_https_connection(
    host: str,
    port: int,
    timeout: float,
    context: ssl.SSLContext,
) -> _SessionHttpsConnection:
    return http.client.HTTPSConnection(
        host,
        port,
        timeout=timeout,
        context=context,
    )


class FixedSessionProfileTransport:
    """One direct TLS POST to the fixed Hong Kong profile API boundary."""

    __slots__ = ("_context", "_connection_factory")

    def __init__(
        self,
        *,
        ssl_context: ssl.SSLContext | None = None,
        connection_factory: Callable[
            [str, int, float, ssl.SSLContext], _SessionHttpsConnection
        ] = _session_https_connection,
    ) -> None:
        if not callable(connection_factory):
            raise TypeError("Session profile connection factory is invalid")
        self._context = ssl_context or ssl.create_default_context()
        self._connection_factory = connection_factory

    def __repr__(self) -> str:
        return "FixedSessionProfileTransport(endpoint=fixed-direct-tls)"

    @property
    def end_to_end_tls(self) -> bool:
        return True

    @property
    def endpoint_host(self) -> str:
        return SESSION_PROFILE_HOST

    def send(
        self, request: SessionProfileTransportRequest
    ) -> SessionProfileTransportResponse:
        if not isinstance(request, SessionProfileTransportRequest):
            raise SessionProfileError("Session profile is unavailable")
        connection: _SessionHttpsConnection | None = None
        try:
            connection = self._connection_factory(
                SESSION_PROFILE_HOST,
                SESSION_PROFILE_PORT,
                float(request.timeout_seconds),
                self._context,
            )
            connection.request(
                "POST",
                SESSION_PROFILE_PATH,
                body=request.body,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": "recharge-control-session-profile/1",
                },
            )
            response = connection.getresponse()
            status = int(response.status)
            length = response.getheader("Content-Length")
            if length is not None:
                try:
                    parsed_length = int(length)
                    if (
                        parsed_length < 0
                        or parsed_length > SESSION_PROFILE_MAX_RESPONSE_BYTES
                    ):
                        raise SessionProfileError("Session profile is unavailable")
                except ValueError:
                    raise SessionProfileError(
                        "Session profile is unavailable"
                    ) from None
            body = response.read(SESSION_PROFILE_MAX_RESPONSE_BYTES + 1)
            if type(body) is not bytes or len(body) > SESSION_PROFILE_MAX_RESPONSE_BYTES:
                raise SessionProfileError("Session profile is unavailable")
            return SessionProfileTransportResponse(
                status,
                body,
                redirected=300 <= status < 400,
            )
        except SessionProfileError:
            raise
        except Exception:
            raise SessionProfileError("Session profile is unavailable") from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


class SubscriptionProfileClient:
    """One fixed read-only adapter; missing plans never default to Free."""

    def __init__(
        self,
        transport: SessionProfileTransport,
        *,
        timeout_seconds: float = float(SESSION_PROFILE_TIMEOUT_SECONDS),
    ) -> None:
        if (
            getattr(transport, "end_to_end_tls", False) is not True
            or getattr(transport, "endpoint_host", None) != SESSION_PROFILE_HOST
            or not callable(getattr(transport, "send", None))
        ):
            raise ValueError("Session profile transport must use the fixed TLS host")
        if type(timeout_seconds) not in (int, float) or not 1 <= timeout_seconds <= 10:
            raise ValueError("Session profile timeout is invalid")
        self._transport = transport
        self._timeout_seconds = float(timeout_seconds)

    def lookup(self, session_payload: Mapping[str, object]) -> SessionProfile:
        name, email = _profile_identity(session_payload)
        body = json.dumps(
            {"token": session_payload},
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        request = SessionProfileTransportRequest(
            SESSION_PROFILE_PATH,
            body,
            timeout_seconds=self._timeout_seconds,
        )
        try:
            response = self._transport.send(request)
        except SessionInputInvalid:
            raise
        except Exception:
            raise SessionProfileError("Session profile is unavailable") from None
        if not isinstance(response, SessionProfileTransportResponse):
            raise SessionProfileError("Session profile is unavailable")
        if response.redirected:
            raise SessionProfileError("Session profile is unavailable")
        if response.status_code in _EXPLICIT_INVALID_CODES:
            raise SessionInputInvalid("Session JSON is invalid")
        if response.status_code != 200:
            raise SessionProfileError("Session profile is unavailable")
        try:
            envelope = json.loads(response.body.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SessionProfileError("Session profile is unavailable") from None
        if type(envelope) is not dict:
            raise SessionProfileError("Session profile is unavailable")
        code = envelope.get("code")
        if code in _EXPLICIT_INVALID_CODES:
            raise SessionInputInvalid("Session JSON is invalid")
        if code != 200:
            raise SessionProfileError("Session profile is unavailable")
        data = envelope.get("data")
        if type(data) is not dict:
            raise SessionProfileError("Session profile is unavailable")
        label, canonical_free = _current_account_plan(data)
        return SessionProfile(name, email, label, canonical_free)


class Owner03SubscriptionProfileAdapter:
    """Return owner 03's exact read-only SubscriptionProfile projection."""

    __slots__ = ("_client",)

    def __init__(self, client: SubscriptionProfileClient) -> None:
        if not isinstance(client, SubscriptionProfileClient):
            raise TypeError("Session profile client is required")
        self._client = client

    def preview(self, session_json: str):
        session = _parse_session(session_json)
        profile = self._client.lookup(session)
        try:
            from customer_submission import SubscriptionProfile as Owner03Profile
        except (ImportError, AttributeError):
            raise SessionProfileError("Session profile is unavailable") from None
        return Owner03Profile(
            account_name=profile.account_name,
            email=profile.email,
            plan="free" if profile.canonical_free else profile.account_plan,
        )


@dataclass(frozen=True, slots=True, repr=False)
class _PreviewRecord:
    preview_id: str
    cdk: str
    category: str
    session_json: str
    profile: SessionProfile
    expires_at: int


class SessionPreviewVault:
    """Bounded raw Session memory; proofs are signed and consumed once."""

    def __init__(
        self,
        signing_secret: bytes,
        *,
        capacity: int = 256,
        clock=time.time,
    ) -> None:
        if type(signing_secret) is not bytes or len(signing_secret) < 32:
            raise ValueError("Session proof secret is invalid")
        if type(capacity) is not int or not 1 <= capacity <= 4096:
            raise ValueError("Session preview capacity is invalid")
        if not callable(clock):
            raise ValueError("Session preview clock is invalid")
        self._secret = signing_secret
        self._capacity = capacity
        self._clock = clock
        self._records: OrderedDict[str, _PreviewRecord] = OrderedDict()
        self._lock = threading.Lock()

    def issue(
        self,
        cdk: str,
        category: str,
        session_json: str,
        profile: SessionProfile,
    ) -> str:
        normalized_cdk = _cdk(cdk)
        if category not in _CATEGORIES or not isinstance(profile, SessionProfile):
            raise ValueError("Session preview values are invalid")
        _parse_session(session_json)
        now = int(self._clock())
        preview_id = secrets.token_urlsafe(24)
        expires_at = now + SESSION_PROOF_TTL_SECONDS
        record = _PreviewRecord(
            preview_id,
            normalized_cdk,
            category,
            session_json,
            profile,
            expires_at,
        )
        payload = {
            "v": 1,
            "id": preview_id,
            "iat": now,
            "exp": expires_at,
            "cdk_sha256": _digest(normalized_cdk),
            "session_sha256": _digest(session_json),
        }
        encoded = _urlsafe(
            json.dumps(
                payload,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        signature = _urlsafe(
            hmac.new(self._secret, encoded.encode("ascii"), hashlib.sha256).digest()
        )
        with self._lock:
            self._purge(now)
            while len(self._records) >= self._capacity:
                self._records.popitem(last=False)
            self._records[preview_id] = record
        return encoded + "." + signature

    def consume(self, proof: str) -> _PreviewRecord:
        payload = self._verify(proof)
        now = int(self._clock())
        preview_id = payload["id"]
        with self._lock:
            self._purge(now)
            record = self._records.pop(preview_id, None)
        if record is None or now >= record.expires_at:
            raise SessionFlowError("Session preview expired")
        if (
            payload["exp"] != record.expires_at
            or payload["cdk_sha256"] != _digest(record.cdk)
            or payload["session_sha256"] != _digest(record.session_json)
        ):
            raise SessionFlowError("Session preview is invalid")
        return record

    def _verify(self, proof: object) -> dict[str, object]:
        if type(proof) is not str or len(proof) > 4096:
            raise SessionFlowError("Session preview is invalid")
        try:
            encoded, supplied = proof.split(".", 1)
            signature = _unurlsafe(supplied)
            expected = hmac.new(
                self._secret, encoded.encode("ascii"), hashlib.sha256
            ).digest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError
            payload = json.loads(_unurlsafe(encoded).decode("utf-8"))
            if type(payload) is not dict or set(payload) != {
                "v",
                "id",
                "iat",
                "exp",
                "cdk_sha256",
                "session_sha256",
            }:
                raise ValueError
            if (
                payload["v"] != 1
                or type(payload["id"]) is not str
                or type(payload["iat"]) is not int
                or type(payload["exp"]) is not int
                or payload["exp"] - payload["iat"] != SESSION_PROOF_TTL_SECONDS
                or type(payload["cdk_sha256"]) is not str
                or type(payload["session_sha256"]) is not str
            ):
                raise ValueError
            return payload
        except (
            ValueError,
            UnicodeError,
            binascii.Error,
            json.JSONDecodeError,
        ):
            raise SessionFlowError("Session preview is invalid") from None

    def _purge(self, now: int) -> None:
        expired = [
            preview_id
            for preview_id, record in self._records.items()
            if now >= record.expires_at
        ]
        for preview_id in expired:
            self._records.pop(preview_id, None)


class CustomerSessionService:
    def __init__(
        self,
        submissions: CustomerSubmissionPort,
        profiles: SubscriptionProfileClient,
        vault: SessionPreviewVault,
    ) -> None:
        self._submissions = submissions
        self._profiles = profiles
        self._vault = vault

    def preview(self, cdk: str, session_json: str) -> SessionPreview:
        normalized_cdk = _cdk(cdk)
        try:
            category = self._submissions.precheck(normalized_cdk)
        except Exception:
            raise SessionFlowError("CDK is unavailable") from None
        if category not in _CATEGORIES:
            raise SessionFlowError("CDK is unavailable")
        session = _parse_session(session_json)
        profile = self._profiles.lookup(session)
        proof = None
        if profile.canonical_free:
            proof = self._vault.issue(
                normalized_cdk, category, session_json, profile
            )
        return SessionPreview(normalized_cdk, category, profile, proof)

    def submit(self, proof: str) -> SessionSubmission:
        record = self._vault.consume(proof)
        try:
            result = self._submissions.submit(
                record.cdk,
                record.session_json,
                record.profile,
            )
        except Exception:
            raise SessionFlowError("Session submission failed") from None
        if not isinstance(result, SessionSubmission) or result.category != record.category:
            raise SessionFlowError("Session submission failed")
        return result


class Owner03CustomerSessionDomain(Protocol):
    """Frozen owner-03 preview/finalize surface used by the SSR bridge."""

    def preview_session(self, cdk: str, session_json: str) -> object: ...

    def finalize(
        self,
        cdk: str,
        category: str,
        session_json: str,
        proof: str,
    ) -> object: ...


@dataclass(frozen=True, slots=True, repr=False)
class _Owner03Attempt:
    cdk: str = field(repr=False)
    category: str
    session_json: str = field(repr=False)
    owner_proof: str = field(repr=False)
    expires_at_ms: int


class Owner03SessionBridge:
    """Keep raw customer input server-side while delegating all domain rules."""

    def __init__(
        self,
        owner: Owner03CustomerSessionDomain,
        *,
        capacity: int = 256,
        clock_ms=None,
    ) -> None:
        if not callable(getattr(owner, "preview_session", None)) or not callable(
            getattr(owner, "finalize", None)
        ):
            raise TypeError("owner 03 customer Session domain is required")
        if type(capacity) is not int or not 1 <= capacity <= 4096:
            raise ValueError("Session bridge capacity is invalid")
        if clock_ms is not None and not callable(clock_ms):
            raise TypeError("Session bridge clock is invalid")
        self._owner = owner
        self._capacity = capacity
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._attempts: OrderedDict[str, _Owner03Attempt] = OrderedDict()
        self._lock = threading.Lock()

    def preview(self, cdk: str, session_json: str):
        from application import CustomerSessionInvalid, CustomerSessionPreview

        try:
            projection = self._owner.preview_session(cdk, session_json)
            account_name = _bridge_text(projection, "account_name", 512)
            email = _bridge_text(projection, "email", 512)
            account_plan = _bridge_text(projection, "account_plan", 128)
            category = _bridge_text(projection, "category", 32)
            owner_proof = _bridge_text(projection, "proof", 16_384)
            can_submit = getattr(projection, "can_submit", None)
            issued_at_ms = getattr(projection, "issued_at_ms", None)
            expires_at_ms = getattr(projection, "expires_at_ms", None)
            if (
                category not in _CATEGORIES
                or type(can_submit) is not bool
                or type(issued_at_ms) is not int
                or type(expires_at_ms) is not int
                or expires_at_ms - issued_at_ms
                != SESSION_PROOF_TTL_SECONDS * 1000
            ):
                raise ValueError
            now_ms = self._now_ms()
            if now_ms < issued_at_ms or now_ms >= expires_at_ms:
                raise ValueError
        except Exception as error:
            if _is_invalid_owner_preview_error(error):
                raise CustomerSessionInvalid("customer Session is invalid") from None
            raise SessionFlowError("Session preview failed") from None

        token = secrets.token_urlsafe(24)
        if can_submit:
            record = _Owner03Attempt(
                cdk,
                category,
                session_json,
                owner_proof,
                expires_at_ms,
            )
            with self._lock:
                self._purge_attempts(now_ms)
                while len(self._attempts) >= self._capacity:
                    self._attempts.popitem(last=False)
                while token in self._attempts:
                    token = secrets.token_urlsafe(24)
                self._attempts[token] = record
        label = "Free" if can_submit and account_plan == "free" else account_plan
        expires_at = datetime.fromtimestamp(
            expires_at_ms / 1000, tz=timezone.utc
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        return CustomerSessionPreview(
            account_name,
            email,
            label,
            token,
            expires_at,
            can_submit and account_plan == "free",
        )

    def submit(self, proof: str) -> None:
        if type(proof) is not str or len(proof) != 32:
            raise SessionFlowError("Session submission reference is invalid")
        now_ms = self._now_ms()
        with self._lock:
            self._purge_attempts(now_ms)
            record = self._attempts.pop(proof, None)
        if record is None or now_ms >= record.expires_at_ms:
            raise SessionFlowError("Session submission reference expired")
        try:
            self._owner.finalize(
                record.cdk,
                record.category,
                record.session_json,
                record.owner_proof,
            )
        except Exception:
            raise SessionFlowError("Session submission failed") from None

    def _now_ms(self) -> int:
        value = self._clock_ms()
        if type(value) is not int or value < 0:
            raise SessionFlowError("Session bridge clock is invalid")
        return value

    def _purge_attempts(self, now_ms: int) -> None:
        expired = [
            token
            for token, record in self._attempts.items()
            if now_ms >= record.expires_at_ms
        ]
        for token in expired:
            self._attempts.pop(token, None)


def _is_invalid_owner_preview_error(error: Exception) -> bool:
    if isinstance(error, SessionInputInvalid):
        return True
    try:
        from customer_submission import InvalidCustomerInput
    except (ImportError, AttributeError):
        return False
    return isinstance(error, InvalidCustomerInput)


def _bridge_text(projection: object, name: str, maximum: int) -> str:
    value = getattr(projection, name, None)
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 for character in value)
    ):
        raise ValueError("owner projection is invalid")
    return value


def _parse_session(value: object) -> Mapping[str, object]:
    if type(value) is not str or not 1 <= len(value) <= 32_768:
        raise SessionInputInvalid("Session JSON is invalid")
    try:
        session = json.loads(value)
    except json.JSONDecodeError:
        raise SessionInputInvalid("Session JSON is invalid") from None
    if type(session) is not dict:
        raise SessionInputInvalid("Session JSON is invalid")
    _profile_identity(session)
    account = session.get("account")
    if type(account) is not dict or not _text(account.get("id"), 256):
        raise SessionInputInvalid("Session JSON is invalid")
    if not _text(session.get("accessToken"), 16_384):
        raise SessionInputInvalid("Session JSON is invalid")
    return session


def _profile_identity(session: Mapping[str, object]) -> tuple[str, str]:
    if not isinstance(session, Mapping):
        raise SessionInputInvalid("Session JSON is invalid")
    user = session.get("user")
    account = session.get("account")
    user = user if type(user) is dict else {}
    account = account if type(account) is dict else {}
    email = _text(user.get("email"), 320) or _text(account.get("email"), 320)
    name = (
        _text(user.get("name"), 200)
        or _text(account.get("name"), 200)
        or email
    )
    if not email or not name:
        raise SessionInputInvalid("Session JSON is invalid")
    return name, email


def _text(value: object, maximum: int) -> str:
    if type(value) is not str:
        return ""
    text = value.strip()
    if not text or text != value or len(text) > maximum:
        return ""
    if any(ord(character) < 32 for character in text):
        return ""
    return text


def _current_account_plan(data: Mapping[str, object]) -> tuple[str, bool]:
    start_time = _js_or(data.get("start_time"), data.get("active_start"))
    expire_time = _js_or(data.get("expire_time"), data.get("active_until"))
    if not _has_subscription_time(start_time) and not _has_subscription_time(expire_time):
        # Match gpttool's displayed "current plan": no current subscription
        # dates means ChatGPT Default (Free), independently of historical plan.
        return "Free", True
    remote_plan = _js_or(
        data.get("account_type"), data.get("plan_type"), data.get("planType")
    )
    normalized = _normalized_account_type(remote_plan)
    if normalized in _FREE_ACCOUNT_TYPES:
        return "Free", True
    if type(remote_plan) is str and remote_plan.strip():
        return remote_plan.strip()[:120], False
    return "未识别", False


def _normalized_account_type(value: object) -> str:
    if type(value) is not str:
        return ""
    return " ".join(
        value.strip().casefold().replace("_", " ").replace("-", " ").split()
    )


def _js_or(*values: object) -> object:
    """Return JavaScript's `a || b` result for JSON-compatible values."""
    for value in values:
        if _js_truthy(value):
            return value
    return values[-1] if values else None


def _js_truthy(value: object) -> bool:
    if value is None or value is False:
        return False
    if type(value) in (int, float):
        return value != 0 and value == value
    if type(value) is str:
        return value != ""
    return True


def _has_subscription_time(value: object) -> bool:
    # JavaScript source uses: value != null && value !== "".
    return value is not None and value != ""


def _cdk(value: object) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 256
        or value != value.strip()
        or any(ord(character) < 33 or ord(character) == 127 for character in value)
    ):
        raise SessionFlowError("CDK is invalid")
    return value


def _opaque(value: object) -> bool:
    return (
        type(value) is str
        and 1 <= len(value) <= 128
        and value[0].isalnum()
        and all(character.isalnum() or character in "._:-" for character in value)
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _urlsafe(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unurlsafe(value: str) -> bytes:
    if type(value) is not str or not value or "=" in value:
        raise ValueError("base64url value is not canonical")
    decoded = base64.b64decode(
        value.encode("ascii") + b"=" * (-len(value) % 4),
        altchars=b"-_",
        validate=True,
    )
    if _urlsafe(decoded) != value:
        raise ValueError("base64url value is not canonical")
    return decoded


__all__ = [
    "CustomerSessionService",
    "CustomerSubmissionPort",
    "DisabledCustomerSubmissionPort",
    "FixedSessionProfileTransport",
    "Owner03CustomerSessionDomain",
    "Owner03SessionBridge",
    "Owner03SubscriptionProfileAdapter",
    "SESSION_PROFILE_HOST",
    "SESSION_PROFILE_MAX_RESPONSE_BYTES",
    "SESSION_PROFILE_PATH",
    "SESSION_PROFILE_PORT",
    "SESSION_PROFILE_TIMEOUT_SECONDS",
    "SESSION_PROOF_TTL_SECONDS",
    "SessionFlowError",
    "SessionInputInvalid",
    "SessionPreview",
    "SessionPreviewVault",
    "SessionProfile",
    "SessionProfileError",
    "SessionProfileTransport",
    "SessionProfileTransportRequest",
    "SessionProfileTransportResponse",
    "SessionSubmission",
    "SubscriptionProfileClient",
]
