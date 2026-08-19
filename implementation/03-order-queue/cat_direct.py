from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from minimal_order_queue import (
    FAILURE_CATEGORIES,
    MinimalOrderQueue,
    ProcessingOrder,
)


CAT_BASE_URL = "https://gptpayserve.catfree.me/api/v1"
CAT_USER_AGENT = "recharge-control-cat/1.0"
CAT_MINIMUM_POINTS = 10
_PLAN_BY_CATEGORY = {
    "plus": "plus",
    "pro_5x": "pro5",
    "pro_20x": "pro20",
}
_PROVIDER_STATES = frozenset(("pending", "processing", "success", "failed"))
_FAILURE_CATEGORY_SET = frozenset(FAILURE_CATEGORIES)
_EXCEPTION_EVENT_CODES = frozenset(("CREATE_UNCERTAIN", "MANUAL_TIMEOUT"))
_CONTRACT_ENVELOPE_KEYS = frozenset(("code", "message", "data"))
_CONTRACT_DATA_KEYS = {
    "account": frozenset(
        ("id", "username", "email", "points", "role", "status", "is_active")
    ),
    "create": frozenset(
        (
            "order_no",
            "status",
            "email",
            "pay_link",
            "payment_amount",
            "payment_currency",
            "message",
            "card_key",
            "order_type",
            "plan_type",
        )
    ),
    "status": frozenset(
        (
            "order_no",
            "order_type",
            "plan_type",
            "card_key",
            "bank_card_no",
            "token",
            "retry_batch_no",
            "retry_attempt",
            "status",
            "failure_reason",
            "payment_result",
            "finished_at",
            "created_at",
            "updated_at",
        )
    ),
}


class CatDirectError(RuntimeError):
    pass


class CatProviderDisabled(CatDirectError):
    pass


class CatProviderUnavailable(CatDirectError):
    pass


class CatProviderRejected(CatDirectError):
    def __init__(self, http_status: int, business_code: int | None) -> None:
        super().__init__(
            f"provider rejected request: http={http_status}, code={business_code}"
        )
        self.http_status = http_status
        self.business_code = business_code


class CatProviderProtocolError(CatDirectError):
    pass


class CatStatusManualRequired(CatProviderProtocolError):
    pass


class CatDirectBusy(CatDirectError):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class DirectCard:
    lock_ref: str
    card_number: str = field(repr=False)
    exp_month: int = field(repr=False)
    exp_year: int = field(repr=False)
    cvv: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.lock_ref, str) or not self.lock_ref.strip():
            raise ValueError("lock_ref must be a non-empty string")
        if not re.fullmatch(r"[0-9]{12,19}", self.card_number):
            raise ValueError("card_number must contain 12-19 digits")
        if (
            not isinstance(self.exp_month, int)
            or isinstance(self.exp_month, bool)
            or not 1 <= self.exp_month <= 12
        ):
            raise ValueError("exp_month must be an integer from 1 to 12")
        if (
            not isinstance(self.exp_year, int)
            or isinstance(self.exp_year, bool)
            or not 2000 <= self.exp_year <= 9999
        ):
            raise ValueError("exp_year must be an integer from 2000 to 9999")
        if not re.fullmatch(r"[0-9]{3,4}", self.cvv):
            raise ValueError("cvv must contain 3-4 digits")


class DirectCardPort(Protocol):
    def obtain_card(
        self,
        processing_order_ref: str,
        category: str,
        current_lock_ref: str | None,
    ) -> DirectCard | None: ...

    def record_outcome(
        self,
        processing_order_ref: str,
        card_lock_ref: str,
        succeeded: bool,
        failure_category: str | None,
    ) -> None: ...


class ExceptionNotifier(Protocol):
    def publish(
        self,
        event_code: str,
        processing_order_ref: str,
        category: str,
        occurred_at: str,
    ) -> None: ...


class NoopExceptionNotifier:
    def publish(
        self,
        event_code: str,
        processing_order_ref: str,
        category: str,
        occurred_at: str,
    ) -> None:
        return None


@dataclass(frozen=True, slots=True)
class ProviderAccount:
    points: int

    def __post_init__(self) -> None:
        if not isinstance(self.points, int) or isinstance(self.points, bool):
            raise ValueError("points must be an integer")


@dataclass(frozen=True, slots=True, repr=False)
class ProviderCreation:
    order_no: str
    card_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.order_no, str) or not self.order_no.strip():
            raise ValueError("order_no must be a non-empty string")
        if (
            not isinstance(self.card_key, str)
            or not self.card_key.strip()
            or len(self.card_key) > 128
        ):
            raise ValueError("card_key must contain 1-128 characters")


@dataclass(frozen=True, slots=True, repr=False)
class ProviderOrderState:
    order_no: str
    status: str
    retry_attempt: int
    failure_category: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.order_no, str) or not self.order_no.strip():
            raise ValueError("order_no must be a non-empty string")
        if self.status not in _PROVIDER_STATES:
            raise ValueError("invalid provider status")
        if (
            not isinstance(self.retry_attempt, int)
            or isinstance(self.retry_attempt, bool)
            or not 1 <= self.retry_attempt <= 3
        ):
            raise ValueError("retry_attempt must be an integer from 1 to 3")
        if (
            self.failure_category is not None
            and self.failure_category not in _FAILURE_CATEGORY_SET
        ):
            raise ValueError("invalid failure category")


@dataclass(frozen=True, slots=True, repr=False)
class DirectCreateInput:
    processing_order_ref: str
    category: str
    email: str
    session_json: str = field(repr=False)
    card: DirectCard = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class UnlinkedDirectCreateInput:
    """One-shot manual CAT input with no local order or card-pool identity."""

    category: str
    email: str
    session_json: str = field(repr=False)
    card_number: str = field(repr=False)
    exp_month: int = field(repr=False)
    exp_year: int = field(repr=False)
    cvv: str = field(repr=False)

    def __post_init__(self) -> None:
        if self.category not in _PLAN_BY_CATEGORY:
            raise ValueError("unsupported category")
        if (
            not isinstance(self.email, str)
            or not self.email
            or self.email != self.email.strip()
        ):
            raise ValueError("email must be a non-empty trimmed string")
        if not isinstance(self.session_json, str) or not self.session_json:
            raise ValueError("Session JSON must be a non-empty string")
        _validate_unlinked_card(
            self.card_number,
            self.exp_month,
            self.exp_year,
            self.cvv,
        )


@dataclass(frozen=True, slots=True, repr=False)
class _SensitiveStatusExpectation:
    audit_key: bytes = field(repr=False)
    bank_card_digest: bytes = field(repr=False)
    token_digest: bytes = field(repr=False)


class CatProvider(Protocol):
    def check_account(self) -> ProviderAccount: ...

    def create_direct(self, request: DirectCreateInput) -> ProviderCreation: ...

    def create_unlinked_direct(
        self, request: UnlinkedDirectCreateInput
    ) -> ProviderCreation: ...

    def query_status(self, card_key: str) -> ProviderOrderState: ...

    def has_pending_sensitive_status_audit(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class ContractShape:
    operation: str
    envelope_keys: tuple[str, ...]
    data_keys: tuple[str, ...]
    unknown_envelope_key_count: int = 0
    unknown_data_key_count: int = 0


@dataclass(frozen=True, slots=True, repr=False)
class HttpReply:
    status: int
    body: bytes = field(repr=False)


class HttpTransport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpReply: ...


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


class UrlLibTransport:
    """Standard-library HTTPS transport with redirects disabled."""

    def __init__(self, *, max_response_bytes: int = 1_048_576) -> None:
        if max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        self._max_response_bytes = max_response_bytes
        context = ssl.create_default_context()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=context),
            _RejectRedirects(),
        )

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpReply:
        request = urllib.request.Request(
            url=url,
            data=body,
            headers=dict(headers),
            method=method,
        )
        try:
            with self._opener.open(request, timeout=timeout_seconds) as response:
                payload = response.read(self._max_response_bytes + 1)
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            payload = exc.read(self._max_response_bytes + 1)
            status = int(exc.code)
        except (OSError, TimeoutError, urllib.error.URLError) as exc:
            raise CatProviderUnavailable("provider transport failed") from None
        if len(payload) > self._max_response_bytes:
            raise CatProviderUnavailable("provider response exceeded size limit")
        return HttpReply(status=status, body=payload)


class CatHttpProvider:
    """Cat provider client. Network access is disabled unless explicitly enabled."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        api_key: str | None = None,
        base_url: str = CAT_BASE_URL,
        timeout_seconds: float = 15.0,
        transport: HttpTransport | None = None,
        contract_hook: Callable[[ContractShape], None] | None = None,
        sensitive_status_audit_hook: Callable[[bool], None] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not isinstance(enabled, bool):
            raise TypeError("enabled must be a boolean")
        self._enabled = enabled
        self._api_key = api_key
        self._base_url = _validate_base_url(base_url)
        self._timeout_seconds = float(timeout_seconds)
        self._transport = transport if transport is not None else UrlLibTransport()
        self._contract_hook = contract_hook
        self._observed_operations: set[str] = set()
        self._sensitive_status_audit_hook = sensitive_status_audit_hook
        self._sensitive_status_expectation: _SensitiveStatusExpectation | None = None
        self._sensitive_status_audit_completed = False

    def check_account(self) -> ProviderAccount:
        data = self._call(
            "account",
            "GET",
            "/third-party/user",
            None,
            expected_http=200,
        )
        points = data.get("points")
        if not isinstance(points, int) or isinstance(points, bool):
            raise CatProviderProtocolError("account points field is invalid")
        if data.get("status") != "active" or data.get("is_active") is not True:
            raise CatProviderProtocolError("provider account is not active")
        return ProviderAccount(points=points)

    def create_direct(self, request: DirectCreateInput) -> ProviderCreation:
        return self._create_direct(
            category=request.category,
            email=request.email,
            session_json=request.session_json,
            card_number=request.card.card_number,
            exp_month=request.card.exp_month,
            exp_year=request.card.exp_year,
            cvv=request.card.cvv,
            stage_sensitive_audit=True,
        )

    def create_unlinked_direct(
        self, request: UnlinkedDirectCreateInput
    ) -> ProviderCreation:
        return self._create_direct(
            category=request.category,
            email=request.email,
            session_json=request.session_json,
            card_number=request.card_number,
            exp_month=request.exp_month,
            exp_year=request.exp_year,
            cvv=request.cvv,
            stage_sensitive_audit=False,
        )

    def _create_direct(
        self,
        *,
        category: str,
        email: str,
        session_json: str,
        card_number: str,
        exp_month: int,
        exp_year: int,
        cvv: str,
        stage_sensitive_audit: bool,
    ) -> ProviderCreation:
        if (
            stage_sensitive_audit
            and self._sensitive_status_audit_hook is not None
            and not self._sensitive_status_audit_completed
            and self._sensitive_status_expectation is not None
        ):
            raise CatStatusManualRequired(
                "sensitive status audit already has a pending creation"
            )
        plan_type = _PLAN_BY_CATEGORY.get(category)
        if plan_type is None:
            raise ValueError("unsupported category")
        try:
            token = json.loads(session_json)
        except (TypeError, ValueError):
            raise ValueError("stored Session JSON is invalid") from None
        if not isinstance(token, dict):
            raise ValueError("stored Session JSON must be an object")
        payload = {
            "orderType": "direct",
            "cardNumber": card_number,
            "expMonth": exp_month,
            "expYear": exp_year,
            "cvv": cvv,
            "token": token,
            "planType": plan_type,
        }
        data = self._call(
            "create",
            "POST",
            "/third-party/orders/direct",
            payload,
            expected_http=201,
        )
        if data.get("status") != "processing":
            raise CatProviderProtocolError("create status is not processing")
        if data.get("order_type") != "direct":
            raise CatProviderProtocolError("create order_type is not direct")
        if data.get("plan_type") != plan_type:
            raise CatProviderProtocolError("create plan_type does not match category")
        if data.get("email") != email:
            raise CatProviderProtocolError("create email does not match Session")
        order_no = data.get("order_no")
        card_key = data.get("card_key")
        try:
            creation = ProviderCreation(order_no=order_no, card_key=card_key)
        except (TypeError, ValueError) as exc:
            raise CatProviderProtocolError("create identity fields are invalid") from exc
        if stage_sensitive_audit:
            self._stage_sensitive_status_audit(card_number, token)
        return creation

    def query_status(self, card_key: str) -> ProviderOrderState:
        if not isinstance(card_key, str) or not card_key or len(card_key) > 128:
            raise ValueError("card_key must contain 1-128 characters")
        data = self._call(
            "status",
            "POST",
            "/third-party/orders/status",
            {"cardKey": card_key},
            expected_http=200,
        )
        if "card_key" in data and data.get("card_key") != card_key:
            self.discard_sensitive_status_audit()
            raise CatStatusManualRequired("status card_key does not match request")
        status = data.get("status")
        order_no = data.get("order_no")
        retry_attempt = data.get("retry_attempt")
        if (
            not isinstance(retry_attempt, int)
            or isinstance(retry_attempt, bool)
            or not 1 <= retry_attempt <= 3
        ):
            self.discard_sensitive_status_audit()
            raise CatStatusManualRequired(
                "status retry_attempt must be an integer from 1 to 3"
            )
        raw_failure_category = None
        payment_result = data.get("payment_result")
        if isinstance(payment_result, Mapping):
            raw_failure_category = payment_result.get("failure_category")
        failure_category = (
            raw_failure_category
            if raw_failure_category in _FAILURE_CATEGORY_SET
            else "unknown"
        )
        if status != "failed":
            failure_category = None
        try:
            state = ProviderOrderState(
                order_no=order_no,
                status=status,
                retry_attempt=retry_attempt,
                failure_category=failure_category,
            )
        except (TypeError, ValueError) as exc:
            raise CatProviderProtocolError("status response fields are invalid") from exc
        self._audit_first_sensitive_status(data)
        return state

    def discard_sensitive_status_audit(self) -> None:
        self._sensitive_status_expectation = None

    def has_pending_sensitive_status_audit(self) -> bool:
        return self._sensitive_status_expectation is not None

    def _stage_sensitive_status_audit(
        self,
        bank_card_no: str,
        token: Mapping[str, Any],
    ) -> None:
        if (
            self._sensitive_status_audit_hook is None
            or self._sensitive_status_audit_completed
        ):
            return
        if self._sensitive_status_expectation is not None:
            raise CatStatusManualRequired(
                "sensitive status audit already has a pending creation"
            )
        audit_key = secrets.token_bytes(32)
        self._sensitive_status_expectation = _SensitiveStatusExpectation(
            audit_key=audit_key,
            bank_card_digest=hmac.digest(
                audit_key,
                bank_card_no.encode("utf-8"),
                "sha256",
            ),
            token_digest=hmac.digest(
                audit_key,
                _canonical_json_bytes(token),
                "sha256",
            ),
        )

    def _audit_first_sensitive_status(self, data: Mapping[str, Any]) -> None:
        hook = self._sensitive_status_audit_hook
        if hook is None or self._sensitive_status_audit_completed:
            return
        expectation = self._sensitive_status_expectation
        matched = False
        if expectation is not None:
            echoed_card = data.get("bank_card_no")
            echoed_token = data.get("token")
            if isinstance(echoed_card, str):
                try:
                    echoed_token_bytes = _canonical_json_bytes(echoed_token)
                except (TypeError, ValueError):
                    pass
                else:
                    matched = hmac.compare_digest(
                        hmac.digest(
                            expectation.audit_key,
                            echoed_card.encode("utf-8"),
                            "sha256",
                        ),
                        expectation.bank_card_digest,
                    ) and hmac.compare_digest(
                        hmac.digest(
                            expectation.audit_key,
                            echoed_token_bytes,
                            "sha256",
                        ),
                        expectation.token_digest,
                    )

        self._sensitive_status_expectation = None
        self._sensitive_status_audit_completed = True
        try:
            hook(matched)
        except Exception:
            raise CatStatusManualRequired(
                "sensitive status audit callback failed"
            ) from None
        if not matched:
            raise CatStatusManualRequired(
                "sensitive status echo did not match the submitted request"
            )

    def _call(
        self,
        operation: str,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None,
        *,
        expected_http: int,
    ) -> Mapping[str, Any]:
        self._ensure_enabled()
        body = None
        headers = {
            "Accept": "application/json",
            "User-Agent": CAT_USER_AGENT,
            "X-API-Key": self._api_key or "",
        }
        if payload is not None:
            body = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            reply = self._transport.request(
                method,
                self._base_url + path,
                headers,
                body,
                self._timeout_seconds,
            )
        except CatDirectError:
            raise
        except Exception:
            raise CatProviderUnavailable("provider transport failed") from None
        try:
            envelope = json.loads(reply.body.decode("utf-8"))
        except (UnicodeError, ValueError):
            raise CatProviderProtocolError("provider response is not UTF-8 JSON") from None
        if not isinstance(envelope, Mapping):
            raise CatProviderProtocolError("provider response envelope is not an object")
        self._observe_contract(operation, envelope)
        code = envelope.get("code")
        business_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        if reply.status != expected_http or business_code != 0:
            raise CatProviderRejected(reply.status, business_code)
        data = envelope.get("data")
        if not isinstance(data, Mapping):
            raise CatProviderProtocolError("provider response data is not an object")
        return data

    def _ensure_enabled(self) -> None:
        if not self._enabled:
            raise CatProviderDisabled("cat provider HTTP is disabled")
        if not isinstance(self._api_key, str) or not self._api_key:
            raise CatProviderDisabled("cat provider API key is not configured")

    def _observe_contract(
        self, operation: str, envelope: Mapping[str, Any]
    ) -> None:
        if self._contract_hook is None or operation in self._observed_operations:
            return
        data = envelope.get("data")
        allowed_data_keys = _CONTRACT_DATA_KEYS[operation]
        envelope_keys = tuple(
            sorted(
                key
                for key in envelope
                if isinstance(key, str) and key in _CONTRACT_ENVELOPE_KEYS
            )
        )
        data_keys = (
            tuple(
                sorted(
                    key
                    for key in data
                    if isinstance(key, str) and key in allowed_data_keys
                )
            )
            if isinstance(data, Mapping)
            else ()
        )
        shape = ContractShape(
            operation=operation,
            envelope_keys=envelope_keys,
            data_keys=data_keys,
            unknown_envelope_key_count=len(envelope) - len(envelope_keys),
            unknown_data_key_count=(
                len(data) - len(data_keys) if isinstance(data, Mapping) else 0
            ),
        )
        self._contract_hook(shape)
        self._observed_operations.add(operation)


class FakeCatProvider:
    """Offline scripted provider. It never stores sensitive request payloads."""

    def __init__(
        self,
        *,
        points: int = 100,
        creation: ProviderCreation | None = None,
        states: Sequence[ProviderOrderState | Exception] = (),
        account_error: Exception | None = None,
        create_error: Exception | None = None,
    ) -> None:
        self.points = points
        self.creation = creation or ProviderCreation(
            order_no="fake-order-1",
            card_key="DIRECT-fake-card-key",
        )
        self._states = list(states)
        self.account_error = account_error
        self.create_error = create_error
        self.account_calls = 0
        self.create_calls = 0
        self.query_calls = 0
        self.observed_plan_types: list[str] = []
        self.observed_idempotency_keys: list[str] = []

    def check_account(self) -> ProviderAccount:
        self.account_calls += 1
        if self.account_error is not None:
            raise self.account_error
        return ProviderAccount(points=self.points)

    def create_direct(self, request: DirectCreateInput) -> ProviderCreation:
        self.create_calls += 1
        self.observed_plan_types.append(_PLAN_BY_CATEGORY[request.category])
        self.observed_idempotency_keys.append(request.processing_order_ref)
        if self.create_error is not None:
            raise self.create_error
        return self.creation

    def create_unlinked_direct(
        self, request: UnlinkedDirectCreateInput
    ) -> ProviderCreation:
        self.create_calls += 1
        self.observed_plan_types.append(_PLAN_BY_CATEGORY[request.category])
        if self.create_error is not None:
            raise self.create_error
        return self.creation

    def query_status(self, card_key: str) -> ProviderOrderState:
        self.query_calls += 1
        if not self._states:
            raise CatProviderUnavailable("fake status script is exhausted")
        item = self._states.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def has_pending_sensitive_status_audit(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class LoopResult:
    action: str
    processing_order_ref: str | None = None


@dataclass(frozen=True, slots=True)
class ManualResolution:
    order: ProcessingOrder
    card_outcome_reported: bool


class DirectExecutionLoop:
    def __init__(
        self,
        queue: MinimalOrderQueue,
        provider: CatProvider,
        card_port: DirectCardPort,
        *,
        notifier: ExceptionNotifier | None = None,
    ) -> None:
        self._queue = queue
        self._provider = provider
        self._card_port = card_port
        self._notifier = (
            notifier if notifier is not None else NoopExceptionNotifier()
        )
        self._run_lock = _operation_lock_for(queue)

    def run_once(self, *, now_ms: int | None = None) -> LoopResult:
        if not self._run_lock.acquire(blocking=False):
            return LoopResult("busy")
        try:
            return self._run_once(now_ms=now_ms)
        finally:
            self._run_lock.release()

    def _run_once(self, *, now_ms: int | None = None) -> LoopResult:
        timestamp_ms = _now_ms(now_ms)
        pending = self._queue.next_card_outcome()
        if pending is not None:
            if not _report_card_outcome(self._queue, self._card_port, pending):
                return LoopResult("card_outcome_error", pending.processing_order_ref)

        head = self._queue.execution_head()
        if head is None:
            return LoopResult("idle")
        if head.status == "submitting":
            manual = self._queue.mark_submission_manual(
                head.processing_order_ref,
                now_ms=timestamp_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            _publish_exception(
                self._notifier,
                "CREATE_UNCERTAIN",
                manual,
            )
            return LoopResult("submission_uncertain", head.processing_order_ref)
        if head.status not in ("waiting_resource", "ready_to_submit"):
            return LoopResult("blocked", head.processing_order_ref)

        try:
            account = self._provider.check_account()
        except Exception:
            return LoopResult("provider_unavailable", head.processing_order_ref)
        if account.points < CAT_MINIMUM_POINTS:
            return LoopResult("insufficient_points", head.processing_order_ref)

        try:
            card = self._card_port.obtain_card(
                head.processing_order_ref,
                head.category,
                head.card_lock_ref,
            )
        except Exception:
            return LoopResult("card_port_error", head.processing_order_ref)
        if card is None:
            return LoopResult("waiting_card", head.processing_order_ref)
        submission_started_ms = _after_external_ms(now_ms, timestamp_ms)
        if head.card_lock_ref is not None and card.lock_ref != head.card_lock_ref:
            self._queue.mark_ready_manual(
                head.processing_order_ref,
                now_ms=submission_started_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            return LoopResult("card_lock_conflict", head.processing_order_ref)
        if head.status == "waiting_resource":
            self._queue.mark_ready_to_submit(
                head.processing_order_ref,
                card.lock_ref,
                now_ms=submission_started_ms,
            )

        submission = self._queue.begin_submission(
            head.processing_order_ref,
            now_ms=submission_started_ms,
        )
        request = DirectCreateInput(
            processing_order_ref=submission.processing_order_ref,
            category=submission.category,
            email=submission.email,
            session_json=submission.session_json,
            card=card,
        )
        try:
            created = self._provider.create_direct(request)
        except Exception:
            completed_ms = _after_external_ms(now_ms, submission_started_ms)
            manual = self._queue.mark_submission_manual(
                head.processing_order_ref,
                now_ms=completed_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            _publish_exception(
                self._notifier,
                "CREATE_UNCERTAIN",
                manual,
            )
            return LoopResult("submission_uncertain", head.processing_order_ref)
        completed_ms = _after_external_ms(now_ms, submission_started_ms)
        try:
            self._queue.accept_provider_creation(
                head.processing_order_ref,
                created.order_no,
                created.card_key,
                now_ms=completed_ms,
            )
        except Exception:
            try:
                manual = self._queue.mark_submission_manual(
                    head.processing_order_ref,
                    now_ms=completed_ms,
                )
            except Exception:
                pass
            else:
                _discard_sensitive_status_audit(self._provider)
                _publish_exception(
                    self._notifier,
                    "CREATE_UNCERTAIN",
                    manual,
                )
            return LoopResult(
                "submission_persistence_error",
                head.processing_order_ref,
            )
        return LoopResult("submitted", head.processing_order_ref)


class DirectPollingLoop:
    def __init__(
        self,
        queue: MinimalOrderQueue,
        provider: CatProvider,
        card_port: DirectCardPort,
        *,
        notifier: ExceptionNotifier | None = None,
    ) -> None:
        self._queue = queue
        self._provider = provider
        self._card_port = card_port
        self._notifier = (
            notifier if notifier is not None else NoopExceptionNotifier()
        )
        self._run_lock = _operation_lock_for(queue)

    def run_once(self, *, now_ms: int | None = None) -> LoopResult:
        if not self._run_lock.acquire(blocking=False):
            return LoopResult("busy")
        try:
            return self._run_once(now_ms=now_ms)
        finally:
            self._run_lock.release()

    def _run_once(self, *, now_ms: int | None = None) -> LoopResult:
        timestamp_ms = _now_ms(now_ms)
        polling = self._queue.polling_data()
        if polling is None:
            return LoopResult("idle")
        if timestamp_ms >= polling.poll_deadline_at_ms:
            manual = self._queue.mark_poll_timeout_manual(
                polling.processing_order_ref,
                now_ms=timestamp_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            _publish_exception(self._notifier, "MANUAL_TIMEOUT", manual)
            return LoopResult("poll_timeout", polling.processing_order_ref)
        if timestamp_ms < polling.next_poll_at_ms:
            return LoopResult("not_due", polling.processing_order_ref)

        try:
            state = self._provider.query_status(polling.card_key)
        except CatStatusManualRequired:
            completed_ms = _after_external_ms(now_ms, timestamp_ms)
            if completed_ms >= polling.poll_deadline_at_ms:
                manual = self._queue.mark_poll_timeout_manual(
                    polling.processing_order_ref,
                    now_ms=completed_ms,
                )
                _discard_sensitive_status_audit(self._provider)
                _publish_exception(self._notifier, "MANUAL_TIMEOUT", manual)
                return LoopResult("poll_timeout", polling.processing_order_ref)
            self._queue.mark_provider_processing_manual(
                polling.processing_order_ref,
                now_ms=completed_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            return LoopResult(
                "provider_protocol_manual",
                polling.processing_order_ref,
            )
        except Exception:
            completed_ms = _after_external_ms(now_ms, timestamp_ms)
            if completed_ms >= polling.poll_deadline_at_ms:
                manual = self._queue.mark_poll_timeout_manual(
                    polling.processing_order_ref,
                    now_ms=completed_ms,
                )
                _discard_sensitive_status_audit(self._provider)
                _publish_exception(self._notifier, "MANUAL_TIMEOUT", manual)
                return LoopResult("poll_timeout", polling.processing_order_ref)
            self._queue.defer_provider_query(
                polling.processing_order_ref,
                now_ms=completed_ms,
            )
            return LoopResult("query_error", polling.processing_order_ref)

        completed_ms = _after_external_ms(now_ms, timestamp_ms)
        if completed_ms >= polling.poll_deadline_at_ms:
            manual = self._queue.mark_poll_timeout_manual(
                polling.processing_order_ref,
                now_ms=completed_ms,
            )
            _discard_sensitive_status_audit(self._provider)
            _publish_exception(self._notifier, "MANUAL_TIMEOUT", manual)
            return LoopResult("poll_timeout", polling.processing_order_ref)
        if state.status in ("pending", "processing"):
            self._queue.record_provider_progress(
                polling.processing_order_ref,
                state.retry_attempt,
                now_ms=completed_ms,
            )
            return LoopResult("provider_processing", polling.processing_order_ref)
        if state.status == "success":
            self._queue.record_provider_success(
                polling.processing_order_ref,
                state.retry_attempt,
                now_ms=completed_ms,
            )
            outcome = self._queue.card_outcome_for(
                polling.processing_order_ref
            )
            reported = outcome is None or _report_card_outcome(
                self._queue,
                self._card_port,
                outcome,
            )
            return LoopResult(
                "succeeded" if reported else "succeeded_card_outcome_pending",
                polling.processing_order_ref,
            )

        _, confirmed = self._queue.record_provider_failed(
            polling.processing_order_ref,
            state.retry_attempt,
            state.failure_category,
            now_ms=completed_ms,
        )
        if not confirmed:
            return LoopResult("failed_recheck_scheduled", polling.processing_order_ref)
        outcome = self._queue.card_outcome_for(
            polling.processing_order_ref
        )
        reported = outcome is None or _report_card_outcome(
            self._queue,
            self._card_port,
            outcome,
        )
        return LoopResult(
            "failed" if reported else "failed_card_outcome_pending",
            polling.processing_order_ref,
        )


class DirectOrderControl:
    def __init__(
        self,
        queue: MinimalOrderQueue,
        provider: CatProvider,
        card_port: DirectCardPort,
    ) -> None:
        self._queue = queue
        self._provider = provider
        self._card_port = card_port
        self._operation_lock = _operation_lock_for(queue)

    def query_provider_once(self, processing_order_ref: str) -> ProviderOrderState:
        if not self._operation_lock.acquire(blocking=False):
            raise CatDirectBusy("direct order operation is already running")
        try:
            if _has_pending_sensitive_status_audit(self._provider):
                raise CatStatusManualRequired(
                    "manual query is unavailable during controlled status audit"
                )
            card_key = self._queue.provider_query_key(processing_order_ref)
            return self._provider.query_status(card_key)
        finally:
            self._operation_lock.release()

    def resolve(
        self,
        processing_order_ref: str,
        result: str,
        failure_category: str | None = None,
        *,
        now_ms: int | None = None,
    ) -> ManualResolution:
        if not self._operation_lock.acquire(blocking=False):
            raise CatDirectBusy("direct order operation is already running")
        try:
            audit_owner_ref: str | None = None
            if _has_pending_sensitive_status_audit(self._provider):
                polling = self._queue.polling_data()
                if polling is not None:
                    audit_owner_ref = polling.processing_order_ref
            order = self._queue.resolve_manually(
                processing_order_ref,
                result,
                failure_category,
                now_ms=now_ms,
            )
            if audit_owner_ref is None or audit_owner_ref == processing_order_ref:
                _discard_sensitive_status_audit(self._provider)
            outcome = self._queue.card_outcome_for(processing_order_ref)
            if outcome is None:
                return ManualResolution(order=order, card_outcome_reported=True)
            reported = _report_card_outcome(self._queue, self._card_port, outcome)
            return ManualResolution(order=order, card_outcome_reported=reported)
        finally:
            self._operation_lock.release()


def _report_card_outcome(
    queue: MinimalOrderQueue,
    card_port: DirectCardPort,
    outcome: Any,
) -> bool:
    try:
        card_port.record_outcome(
            outcome.processing_order_ref,
            outcome.card_lock_ref,
            outcome.succeeded,
            outcome.failure_category,
        )
    except Exception:
        return False
    try:
        queue.mark_card_outcome_reported(outcome.processing_order_ref)
    except Exception:
        return False
    return True


def _publish_exception(
    notifier: ExceptionNotifier,
    event_code: str,
    order: ProcessingOrder,
) -> None:
    if event_code not in _EXCEPTION_EVENT_CODES:
        raise ValueError("unsupported exception event code")
    try:
        notifier.publish(
            event_code,
            order.processing_order_ref,
            order.category,
            order.updated_at,
        )
    except Exception:
        return None


def _discard_sensitive_status_audit(provider: CatProvider) -> None:
    discard = getattr(provider, "discard_sensitive_status_audit", None)
    if not callable(discard):
        return
    try:
        discard()
    except Exception:
        return


def _has_pending_sensitive_status_audit(provider: CatProvider) -> bool:
    check = getattr(provider, "has_pending_sensitive_status_audit", None)
    if not callable(check):
        return False
    try:
        return check() is True
    except Exception:
        return True


_OPERATION_LOCKS_GUARD = threading.Lock()
_OPERATION_LOCKS: dict[str, threading.Lock] = {}


def _operation_lock_for(queue: MinimalOrderQueue) -> threading.Lock:
    identity = os.path.normcase(os.path.realpath(os.fspath(queue.database_path)))
    with _OPERATION_LOCKS_GUARD:
        lock = _OPERATION_LOCKS.get(identity)
        if lock is None:
            lock = threading.Lock()
            _OPERATION_LOCKS[identity] = lock
        return lock


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _after_external_ms(explicit_ms: int | None, fallback_ms: int) -> int:
    return fallback_ms if explicit_ms is not None else _now_ms(None)


def _validate_base_url(value: str) -> str:
    if value != CAT_BASE_URL:
        raise ValueError("cat provider base URL must match the approved HTTPS origin")
    return CAT_BASE_URL


def _now_ms(value: int | None) -> int:
    if value is None:
        return time.time_ns() // 1_000_000
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("now_ms must be a non-negative integer")
    return value


def _validate_unlinked_card(
    card_number: str,
    exp_month: int,
    exp_year: int,
    cvv: str,
) -> None:
    if not isinstance(card_number, str) or not re.fullmatch(
        r"[0-9]{12,19}", card_number
    ):
        raise ValueError("card_number must contain 12-19 digits")
    if (
        not isinstance(exp_month, int)
        or isinstance(exp_month, bool)
        or not 1 <= exp_month <= 12
    ):
        raise ValueError("exp_month must be an integer from 1 to 12")
    if (
        not isinstance(exp_year, int)
        or isinstance(exp_year, bool)
        or not 2000 <= exp_year <= 9999
    ):
        raise ValueError("exp_year must be an integer from 2000 to 9999")
    if not isinstance(cvv, str) or not re.fullmatch(r"[0-9]{3,4}", cvv):
        raise ValueError("cvv must contain 3-4 digits")


__all__ = [
    "CAT_BASE_URL",
    "CAT_MINIMUM_POINTS",
    "CAT_USER_AGENT",
    "CatDirectError",
    "CatDirectBusy",
    "CatHttpProvider",
    "CatProvider",
    "CatProviderDisabled",
    "CatProviderProtocolError",
    "CatProviderRejected",
    "CatStatusManualRequired",
    "CatProviderUnavailable",
    "ContractShape",
    "DirectCard",
    "DirectCardPort",
    "DirectCreateInput",
    "DirectExecutionLoop",
    "DirectOrderControl",
    "DirectPollingLoop",
    "FakeCatProvider",
    "ExceptionNotifier",
    "HttpReply",
    "HttpTransport",
    "LoopResult",
    "ManualResolution",
    "NoopExceptionNotifier",
    "ProviderAccount",
    "ProviderCreation",
    "ProviderOrderState",
    "UnlinkedDirectCreateInput",
    "UrlLibTransport",
]
