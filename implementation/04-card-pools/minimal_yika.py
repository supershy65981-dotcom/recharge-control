"""Minimal YIKA provider, forced egress transport, and operation coordinator."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping, Optional, Protocol, Sequence
from urllib.parse import quote

from minimal_card_pool import (
    ConflictError,
    MinimalCardPool,
    ValidationError,
    YikaOperationRecord,
    identifier_has_sensitive_shape,
)
from minimal_integrations import (
    CardProvider,
    DirectCardMaterial,
    IntegrationValidationError,
    ProviderAccountBalance,
    ProviderBalanceResult,
    ProviderCardLimits,
    ProviderCardSummary,
    ProviderFeeQuote,
    ProviderLedgerEntry,
    ProviderOperationResult,
    ProviderPingResult,
)


YIKA_API_HOST = "api.yikahk.com"
YIKA_API_PORT = 443
YIKA_PROXY_HOST = os.environ.get("YIKA_CONNECT_PROXY_HOST", "proxy.invalid").strip() or "proxy.invalid"
YIKA_PROXY_PORT = 10443
YIKA_POLL_INTERVAL_SECONDS = 20
MAX_RESPONSE_BYTES = 1_048_576
READ_REQUEST_TIMEOUT_SECONDS = 1.0
WRITE_REQUEST_TIMEOUT_SECONDS = 30.0
LOCAL_IDEMPOTENCY_KEY_PATTERN = re.compile(r"^yik_[0-9a-f]{48}$")
_RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CARD_STATUSES = ("PENDING", "ACTIVE", "FROZEN", "CANCELED", "FAILED")
_PROVIDER_NUMERIC_CARD_ID_PATTERN = re.compile(r"^[0-9]{12,19}$")
_PROVIDER_CARD_STATUS_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_PROVIDER_TIMESTAMP_PATTERN = re.compile(
    r"^(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T"
    r"(?P<clock>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?P<fraction>[.][0-9]{1,64})?"
    r"(?P<zone>Z|[+-][0-9]{2}:[0-9]{2})?$"
)
_PROVIDER_OPERATION_STATUSES = (
    "PENDING",
    "PROCESSING",
    "SUCCEEDED",
    "FAILED",
    "MANUAL_REVIEW",
)


class YikaError(RuntimeError):
    """Base error with no secret or raw-response value."""


class YikaProviderDisabled(YikaError):
    """The real provider is intentionally closed."""


class YikaProtocolError(YikaError):
    """A response did not match the confirmed public contract."""


class YikaContractIncomplete(YikaProtocolError):
    """The exported contract lacks fields needed for safe execution."""


class YikaRejected(YikaError):
    """YIKA explicitly rejected a request before a successful result."""


class YikaAuthenticationRejected(YikaRejected):
    """YIKA rejected the credential identity without response detail."""


class YikaPermissionRejected(YikaRejected):
    """YIKA rejected the credential scope without response detail."""


class YikaUncertain(YikaError):
    """The caller cannot determine whether a write was accepted."""


@dataclass(frozen=True, slots=True, repr=False)
class YikaTransportRequest:
    method: str
    path: str
    query: str
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)
    timeout_seconds: float = READ_REQUEST_TIMEOUT_SECONDS
    max_response_bytes: int = MAX_RESPONSE_BYTES

    def __post_init__(self) -> None:
        if self.method not in ("GET", "POST"):
            raise YikaProtocolError("transport method is invalid")
        if (
            type(self.path) is not str
            or not self.path.startswith("/partner-api/v1/")
            or "?" in self.path
            or "#" in self.path
        ):
            raise YikaProtocolError("transport path is invalid")
        if type(self.query) is not str or self.query.startswith("?"):
            raise YikaProtocolError("transport query is invalid")
        if type(self.body) is not bytes:
            raise YikaProtocolError("transport body is invalid")
        if type(self.timeout_seconds) not in (int, float) or not (
            0 < self.timeout_seconds <= 30
        ):
            raise YikaProtocolError("transport timeout is invalid")
        if type(self.max_response_bytes) is not int or not (
            1 <= self.max_response_bytes <= MAX_RESPONSE_BYTES
        ):
            raise YikaProtocolError("response limit is invalid")
        names = [name.lower() for name, _value in self.headers]
        if len(names) != len(set(names)):
            raise YikaProtocolError("duplicate transport header")


@dataclass(frozen=True, slots=True, repr=False)
class YikaTransportResponse:
    status_code: int
    headers: tuple[tuple[str, str], ...]
    body: bytes = field(repr=False)
    redirected: bool = False

    def __post_init__(self) -> None:
        if type(self.status_code) is not int or not 100 <= self.status_code <= 599:
            raise YikaProtocolError("transport status is invalid")
        if type(self.body) is not bytes or len(self.body) > MAX_RESPONSE_BYTES:
            raise YikaProtocolError("transport response is invalid")
        if type(self.redirected) is not bool:
            raise YikaProtocolError("transport redirect flag is invalid")


class YikaTransport(Protocol):
    @property
    def forced_yika_connect_proxy(self) -> bool: ...

    @property
    def proxy_host(self) -> str: ...

    @property
    def proxy_port(self) -> int: ...

    def send(self, request: YikaTransportRequest) -> YikaTransportResponse: ...


class ForcedYikaConnectTransport:
    """HTTPS over one fixed CONNECT proxy, with no direct-route fallback."""

    __slots__ = ("_proxy_port", "_ssl_context")

    def __init__(
        self,
        proxy_port: int = YIKA_PROXY_PORT,
        *,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if proxy_port != YIKA_PROXY_PORT:
            raise YikaProtocolError("YIKA proxy port must be the approved listener")
        self._proxy_port = proxy_port
        self._ssl_context = ssl_context or ssl.create_default_context()

    @property
    def forced_yika_connect_proxy(self) -> bool:
        return True

    @property
    def proxy_host(self) -> str:
        return YIKA_PROXY_HOST

    @property
    def proxy_port(self) -> int:
        return YIKA_PROXY_PORT

    def send(self, request: YikaTransportRequest) -> YikaTransportResponse:
        if not isinstance(request, YikaTransportRequest):
            raise YikaProtocolError("transport request type is invalid")
        connection = http.client.HTTPSConnection(
            YIKA_PROXY_HOST,
            self._proxy_port,
            timeout=request.timeout_seconds,
            context=self._ssl_context,
        )
        connection.set_tunnel(YIKA_API_HOST, YIKA_API_PORT)
        target = request.path + (("?" + request.query) if request.query else "")
        try:
            connection.request(
                request.method,
                target,
                body=request.body or None,
                headers=dict(request.headers),
            )
            response = connection.getresponse()
            length = response.getheader("Content-Length")
            if length is not None:
                try:
                    if int(length) > request.max_response_bytes:
                        raise YikaProtocolError("response exceeds size limit")
                except ValueError as exc:
                    raise YikaProtocolError("response length is invalid") from exc
            body = response.read(request.max_response_bytes + 1)
            if len(body) > request.max_response_bytes:
                raise YikaProtocolError("response exceeds size limit")
            return YikaTransportResponse(
                response.status,
                tuple((name, value) for name, value in response.getheaders()),
                body,
                redirected=300 <= response.status < 400,
            )
        except YikaProtocolError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException):
            raise YikaUncertain("YIKA CONNECT transport failed") from None
        finally:
            connection.close()


class FakeYikaTransport:
    """Scripted forced-proxy transport for offline request-contract tests."""

    def __init__(
        self,
        script: Sequence[YikaTransportResponse | Exception] = (),
    ) -> None:
        self._script = list(script)
        self._requests: list[YikaTransportRequest] = []

    @property
    def forced_yika_connect_proxy(self) -> bool:
        return True

    @property
    def proxy_host(self) -> str:
        return YIKA_PROXY_HOST

    @property
    def proxy_port(self) -> int:
        return YIKA_PROXY_PORT

    @property
    def requests(self) -> tuple[YikaTransportRequest, ...]:
        return tuple(self._requests)

    def send(self, request: YikaTransportRequest) -> YikaTransportResponse:
        self._requests.append(request)
        if not self._script:
            raise YikaUncertain("fake transport has no response")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class YikaHttpProvider:
    """HMAC-signed Partner API V1 client, disabled unless explicitly enabled."""

    __slots__ = (
        "_enabled",
        "_contract_verified",
        "_host_write_gate",
        "_key_id",
        "_secret",
        "_transport",
        "_epoch_seconds",
        "_nonce",
    )

    def __init__(
        self,
        key_id: str,
        secret: str,
        transport: YikaTransport,
        *,
        enabled: bool = False,
        contract_verified: bool = False,
        host_write_gate: Callable[[], bool] | None = None,
        epoch_seconds: Callable[[], int] | None = None,
        nonce: Callable[[], str] | None = None,
    ) -> None:
        if type(enabled) is not bool:
            raise YikaProtocolError("provider enabled flag is invalid")
        if type(contract_verified) is not bool:
            raise YikaProtocolError("provider contract flag is invalid")
        if host_write_gate is not None and not callable(host_write_gate):
            raise YikaProtocolError("host write gate is invalid")
        if type(key_id) is not str or not key_id.strip():
            raise YikaProtocolError("YIKA key id is invalid")
        if type(secret) is not str or not secret:
            raise YikaProtocolError("YIKA secret is invalid")
        if (
            getattr(transport, "forced_yika_connect_proxy", False) is not True
            or getattr(transport, "proxy_host", None) != YIKA_PROXY_HOST
            or getattr(transport, "proxy_port", None) != YIKA_PROXY_PORT
            or not callable(getattr(transport, "send", None))
        ):
            raise YikaProtocolError("YIKA transport must force the approved CONNECT proxy")
        self._enabled = enabled
        self._contract_verified = contract_verified
        self._host_write_gate = host_write_gate
        self._key_id = key_id
        self._secret = secret
        self._transport = transport
        self._epoch_seconds = epoch_seconds or (lambda: int(time.time()))
        self._nonce = nonce or (lambda: secrets.token_hex(16))

    def __repr__(self) -> str:
        return (
            "YikaHttpProvider("
            f"enabled={self._enabled!r}, "
            f"contract_verified={self._contract_verified!r}, "
            "transport=forced-connect)"
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def contract_verified(self) -> bool:
        return self._contract_verified

    @property
    def host_write_enabled(self) -> bool:
        if self._host_write_gate is None:
            return False
        try:
            return self._host_write_gate() is True
        except Exception:
            return False

    def ping(self) -> ProviderPingResult:
        data, _request_id = self._request("GET", "/partner-api/v1/ping")
        mapping = _mapping(data, "ping data")
        return ProviderPingResult(
            _provider_ping_timestamp(_text(mapping, "serverTime")),
            _text(mapping, "environment"),
        )

    def read_account_balance(self) -> ProviderAccountBalance:
        data, _request_id = self._request(
            "GET", "/partner-api/v1/account/balance"
        )
        mapping = _mapping(data, "account balance data")
        try:
            return ProviderAccountBalance(
                _minor(mapping, "balance"),
                _minor(mapping, "frozenBalance"),
                _minor(mapping, "availableBalance"),
                _text(mapping, "currency"),
                _text(mapping, "updatedAt"),
            )
        except IntegrationValidationError:
            raise YikaProtocolError(
                "account balance response is invalid"
            ) from None

    def read_account_ledger(self) -> Sequence[ProviderLedgerEntry]:
        data, _request_id = self._request(
            "GET", "/partner-api/v1/account/ledger"
        )
        if type(data) is not list or len(data) > 1000:
            raise YikaProtocolError("account ledger data is invalid")
        try:
            return tuple(
                ProviderLedgerEntry(
                    _minor(mapping, "balance"),
                    _minor(mapping, "frozenBalance"),
                    _minor(mapping, "availableBalance"),
                    _text(mapping, "currency"),
                    _text(mapping, "updatedAt"),
                )
                for mapping in (
                    _mapping(item, "account ledger item") for item in data
                )
            )
        except IntegrationValidationError:
            raise YikaProtocolError(
                "account ledger response is invalid"
            ) from None

    def list_cards(self) -> Sequence[ProviderCardSummary]:
        data, _request_id = self._request("GET", "/partner-api/v1/cards")
        if type(data) is not list or len(data) > 500:
            raise YikaProtocolError("card list data is invalid")
        cards: list[ProviderCardSummary] = []
        for item in data:
            mapping = _mapping(item, "card list item")
            try:
                cards.append(
                    ProviderCardSummary(
                        _provider_card_id(mapping, "cardId"),
                        _card_status(mapping, "status"),
                        _text(mapping, "currency"),
                    )
                )
            except IntegrationValidationError:
                raise YikaProtocolError("card list response is invalid") from None
        return tuple(cards)

    def read_card_status(self, card_id: str) -> ProviderCardSummary:
        material = self._required_material(card_id)
        data, _request_id = self._request(
            "POST",
            "/partner-api/v1/cards/detail-inquiries",
            payload={"cardNumber": material.card_number},
        )
        mapping = _mapping(data, "card detail data")
        actual_id = _provider_card_id(mapping, "cardId")
        if actual_id != card_id:
            raise YikaProtocolError("card detail returned another card_id")
        try:
            return ProviderCardSummary(
                actual_id,
                _card_status(mapping, "status"),
                _text(mapping, "currency"),
            )
        except IntegrationValidationError:
            raise YikaProtocolError("card detail response is invalid") from None

    def read_balance(self, card_id: str) -> ProviderBalanceResult:
        card_id = _provider_card_identifier(card_id)
        try:
            material = self._required_material(card_id)
            data, _request_id = self._request(
                "POST",
                "/partner-api/v1/cards/balance-inquiries",
                payload={"cardNumber": material.card_number},
            )
            mapping = _mapping(data, "card balance data")
            actual_id = _provider_card_id(mapping, "cardId")
            if actual_id != card_id:
                raise YikaProtocolError("card balance returned another card_id")
            return ProviderBalanceResult(
                "OK",
                card_id,
                _minor(mapping, "balance"),
                _minor(mapping, "frozenBalance"),
                _minor(mapping, "availableBalance"),
                _text(mapping, "currency"),
                _text(mapping, "ledgerUpdatedAt"),
                None,
            )
        except YikaProviderDisabled:
            return ProviderBalanceResult("DISABLED", card_id)
        except (YikaError, IntegrationValidationError):
            return ProviderBalanceResult("ERROR", card_id)

    def read_card_material(self, card_id: str) -> Optional[DirectCardMaterial]:
        card_id = _provider_card_identifier(card_id)
        if not self._enabled:
            return None
        data, _request_id = self._request(
            "POST",
            "/partner-api/v1/cards/sensitive-data-inquiries",
            payload={"cardId": card_id},
        )
        mapping = _mapping(data, "sensitive card data")
        if _provider_card_id(mapping, "cardId") != card_id:
            raise YikaProtocolError("sensitive response returned another card_id")
        expiration = _text(mapping, "expirationDate")
        match = re.fullmatch(r"(0[1-9]|1[0-2])/([0-9]{2})", expiration)
        if match is None:
            raise YikaProtocolError("expiration date is invalid")
        try:
            return DirectCardMaterial(
                _text(mapping, "pan"),
                int(match.group(1)),
                2000 + int(match.group(2)),
                _text(mapping, "cvv"),
            )
        except IntegrationValidationError:
            raise YikaProtocolError(
                "sensitive card response is invalid"
            ) from None

    def read_limits(self, card_id: str) -> ProviderCardLimits:
        _provider_card_identifier(card_id)
        raise YikaContractIncomplete(
            "card limit values are absent from the confirmed response schema"
        )

    def quote_fee(
        self, operation_type: str, card_bin_code: str, amount_minor: int
    ) -> ProviderFeeQuote:
        if operation_type not in ("OPEN_CARD", "RECHARGE", "REFUND"):
            raise IntegrationValidationError("fee operation is invalid")
        card_bin_code = _safe_card_bin_code(card_bin_code)
        amount_minor = _nonnegative_minor(amount_minor, "amount")
        data, _request_id = self._request(
            "POST",
            "/partner-api/v1/fee-quotes",
            payload={
                "operation": operation_type,
                "cardBinCode": card_bin_code,
                "amount": _major_number(amount_minor),
            },
        )
        mapping = _mapping(data, "fee quote data")
        try:
            result = ProviderFeeQuote(
                _text(mapping, "operation"),
                _text(mapping, "cardBinCode"),
                _minor(mapping, "amount"),
                _minor(mapping, "totalFeeAmount"),
                _minor(mapping, "accountFeeAmount"),
                _minor(mapping, "cardFeeAmount"),
                _text(mapping, "currency"),
                _text(mapping, "quotedAt"),
            )
        except IntegrationValidationError:
            raise YikaProtocolError("fee quote response is invalid") from None
        if (
            result.operation_type != operation_type
            or result.card_bin_code != card_bin_code
            or result.amount_minor != amount_minor
        ):
            raise YikaProtocolError("fee quote does not match the request")
        return result

    def open_card(
        self,
        idempotency_key: str,
        card_bin_code: str,
        amount_minor: Optional[int],
        card_alias: str,
        cardholder_first_name: str,
        cardholder_last_name: str,
    ) -> ProviderOperationResult:
        self._require_write_ready()
        payload: dict[str, object] = {
            "cardBinCode": _safe_card_bin_code(card_bin_code),
        }
        if amount_minor is not None:
            payload["rechargeAmount"] = _major_number(
                _nonnegative_minor(amount_minor, "amount")
            )
        for field_name, value, label in (
            ("cardAlias", card_alias, "card alias"),
            ("cardholderFirstName", cardholder_first_name, "cardholder first name"),
            ("cardholderLastName", cardholder_last_name, "cardholder last name"),
        ):
            optional = _optional_short_text(value, label, 128)
            if optional is not None:
                payload[field_name] = optional
        return self._submit_operation(
            "/partner-api/v1/cards", idempotency_key, payload
        )

    def read_open_status(self, provider_order_id: str) -> ProviderOperationResult:
        result = self._read_status(
            "/partner-api/v1/card-open-orders/"
            + quote(_resource_identifier(provider_order_id), safe="")
        )
        if result.status == "SUCCEEDED":
            raise YikaContractIncomplete(
                "open-card terminal response has no confirmed cardId field"
            )
        return result

    def recharge_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        return self._card_write(
            card_id,
            idempotency_key,
            "/partner-api/v1/cards/recharges",
            {"amount": _major_number(amount_minor)},
        )

    def refund_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        return self._card_write(
            card_id,
            idempotency_key,
            "/partner-api/v1/cards/refunds",
            {"amount": _major_number(amount_minor)},
        )

    def freeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        return self._card_write(
            card_id,
            idempotency_key,
            "/partner-api/v1/cards/freezes",
            {"reason": "Operator request"},
        )

    def unfreeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        return self._card_write(
            card_id,
            idempotency_key,
            "/partner-api/v1/cards/unfreezes",
            {"reason": "Operator request"},
        )

    def update_limits(
        self,
        card_id: str,
        per_transaction_limit_minor: int,
        daily_limit_minor: int,
        monthly_limit_minor: int,
        idempotency_key: str,
    ) -> ProviderOperationResult:
        return self._card_write(
            card_id,
            idempotency_key,
            "/partner-api/v1/cards/limit-adjustments",
            {
                "perTransactionLimit": _major_number(per_transaction_limit_minor),
                "dailyLimit": _major_number(daily_limit_minor),
                "monthlyLimit": _major_number(monthly_limit_minor),
            },
        )

    def read_operation_status(
        self, provider_order_id: str
    ) -> ProviderOperationResult:
        return self._read_status(
            "/partner-api/v1/card-operation-orders/"
            + quote(_resource_identifier(provider_order_id), safe="")
        )

    def _required_material(self, card_id: str) -> DirectCardMaterial:
        material = self.read_card_material(card_id)
        if not isinstance(material, DirectCardMaterial):
            raise YikaProtocolError("card material is unavailable")
        return material

    def _card_write(
        self,
        card_id: str,
        idempotency_key: str,
        path: str,
        extra_payload: Mapping[str, object],
    ) -> ProviderOperationResult:
        self._require_write_ready()
        material = self._required_material(_provider_card_identifier(card_id))
        payload = {"cardNumber": material.card_number, **extra_payload}
        return self._submit_operation(path, idempotency_key, payload)

    def _submit_operation(
        self,
        path: str,
        idempotency_key: str,
        payload: Mapping[str, object],
    ) -> ProviderOperationResult:
        self._require_write_ready()
        _local_idempotency_key(idempotency_key)
        data, request_id = self._request(
            "POST",
            path,
            payload=payload,
            idempotency_key=idempotency_key,
            expected_status=202,
            write=True,
        )
        try:
            return self._operation_result(data, request_id)
        except (YikaProtocolError, IntegrationValidationError):
            raise YikaUncertain(
                "YIKA write response cannot be verified"
            ) from None

    def _read_status(self, path: str) -> ProviderOperationResult:
        data, request_id = self._request("GET", path)
        return self._operation_result(data, request_id)

    @staticmethod
    def _operation_result(data: object, request_id: str) -> ProviderOperationResult:
        mapping = _mapping(data, "operation data")
        status = _text(mapping, "status")
        if status not in _PROVIDER_OPERATION_STATUSES:
            raise YikaProtocolError("operation status is unknown")
        local_status = "PENDING" if status == "PROCESSING" else status
        try:
            return ProviderOperationResult(
                local_status,
                _resource_id(mapping, "orderId"),
                request_id,
                _text(mapping, "acceptedAt"),
                None,
            )
        except IntegrationValidationError:
            raise YikaProtocolError("operation response is invalid") from None

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None = None,
        idempotency_key: str | None = None,
        expected_status: int = 200,
        write: bool = False,
    ) -> tuple[object, str]:
        if write:
            self._require_write_ready()
        elif not self._enabled:
            raise YikaProviderDisabled("YIKA provider is disabled")
        body = (
            b""
            if payload is None
            else json.dumps(
                payload,
                ensure_ascii=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        )
        timestamp = str(self._epoch_seconds())
        nonce = self._nonce()
        if re.fullmatch(r"[0-9]+", timestamp) is None:
            raise YikaProtocolError("request timestamp is invalid")
        if re.fullmatch(r"[0-9a-f]{32}", nonce) is None:
            raise YikaProtocolError("request nonce is invalid")
        body_hash = hashlib.sha256(body).hexdigest()
        canonical = "\n".join((method, path, "", body_hash, timestamp, nonce))
        signature = hmac.new(
            self._secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        headers = [
            ("Accept", "application/json"),
            ("Host", YIKA_API_HOST),
            ("X-Api-Key", self._key_id),
            ("X-Timestamp", timestamp),
            ("X-Nonce", nonce),
            ("X-Content-SHA256", body_hash),
            ("X-Signature-Version", "1"),
            ("X-Signature", signature),
        ]
        if payload is not None:
            headers.append(("Content-Type", "application/json"))
        if idempotency_key is not None:
            headers.append(("Idempotency-Key", _local_idempotency_key(idempotency_key)))
        request = YikaTransportRequest(
            method,
            path,
            "",
            tuple(headers),
            body,
            timeout_seconds=(
                WRITE_REQUEST_TIMEOUT_SECONDS
                if write
                else READ_REQUEST_TIMEOUT_SECONDS
            ),
        )
        try:
            response = self._transport.send(request)
        except YikaUncertain:
            raise
        except Exception:
            if write:
                raise YikaUncertain("YIKA write transport result is unknown") from None
            raise YikaProtocolError("YIKA read transport failed") from None
        if not isinstance(response, YikaTransportResponse) or response.redirected:
            if write:
                raise YikaUncertain("YIKA write response is not trustworthy")
            raise YikaProtocolError("YIKA read response is not trustworthy")
        if response.status_code != expected_status:
            code = _safe_error_code(response.body)
            if write and (
                response.status_code >= 500
                or response.status_code == 429
                or 200 <= response.status_code < 300
            ):
                raise YikaUncertain("YIKA write result is unknown")
            if response.status_code == 401:
                raise YikaAuthenticationRejected(
                    "YIKA authentication was rejected"
                )
            if response.status_code == 403:
                raise YikaPermissionRejected("YIKA permission was rejected")
            raise YikaRejected("YIKA rejected request: " + code)
        try:
            envelope = json.loads(response.body.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if write:
                raise YikaUncertain("YIKA write response cannot be verified") from None
            raise YikaProtocolError("YIKA response is not valid JSON") from None
        mapping = _mapping(envelope, "response envelope")
        if _text(mapping, "code") != "OK":
            raise YikaRejected("YIKA business result is not OK")
        request_id = _resource_id(mapping, "requestId")
        if "message" not in mapping or type(mapping["message"]) is not str:
            raise YikaProtocolError("response message is invalid")
        if "data" not in mapping:
            raise YikaProtocolError("response data is missing")
        return mapping["data"], request_id

    def _require_write_ready(self) -> None:
        if not self._enabled:
            raise YikaProviderDisabled("YIKA provider is disabled")
        if not self._contract_verified:
            raise YikaContractIncomplete("YIKA write contract is not verified")
        if not self.host_write_enabled:
            raise YikaProviderDisabled("host has not enabled YIKA writes")


@dataclass(frozen=True, slots=True, repr=False)
class YikaOperationRequest:
    operation_type: str
    idempotency_key: str = field(repr=False)
    card_id: Optional[str] = None
    amount_minor: Optional[int] = None
    card_bin_code: Optional[str] = None
    per_transaction_limit_minor: Optional[int] = None
    daily_limit_minor: Optional[int] = None
    monthly_limit_minor: Optional[int] = None
    card_alias: str = field(default="Managed card", repr=False)
    cardholder_first_name: str = field(default="", repr=False)
    cardholder_last_name: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        _local_idempotency_key(self.idempotency_key)
        if self.operation_type not in (
            "OPEN_CARD",
            "RECHARGE",
            "REFUND",
            "FREEZE",
            "UNFREEZE",
            "LIMIT_UPDATE",
        ):
            raise ValidationError("YIKA operation type is invalid")


class MinimalYikaCoordinator:
    """One in-process entry used by the existing execution and polling loops."""

    def __init__(self, domain: MinimalCardPool, provider: CardProvider) -> None:
        self._domain = domain
        self._provider = provider

    @staticmethod
    def new_idempotency_key() -> str:
        return "yik_" + secrets.token_hex(24)

    def sync_cards(self) -> tuple[str, ...]:
        self._require_enabled()
        synced: list[str] = []
        for card in self._provider.list_cards():
            if not isinstance(card, ProviderCardSummary):
                raise YikaProtocolError("provider card list is invalid")
            self._domain.sync_yika_card(
                card.card_id,
                yika_status=card.yika_status,
                currency=card.currency,
            )
            synced.append(card.card_id)
        return tuple(synced)

    def refresh_balance(self, card_id: str) -> ProviderBalanceResult:
        self._require_enabled()
        result = self._refresh_balance_result(card_id)
        if result.status != "OK":
            raise YikaProtocolError("card balance refresh failed")
        return result

    def refresh_active_balances(
        self, card_ids: Sequence[str] | None = None
    ) -> tuple[ProviderBalanceResult, ...]:
        self._require_enabled()
        if card_ids is None:
            cards = [
                card
                for card in self._domain.list_all_cards()
                if card.yika_status == "ACTIVE"
            ]
        else:
            if isinstance(card_ids, (str, bytes)):
                raise ValidationError("card refresh batch is invalid")
            cards = [self._domain.get_card(card_id) for card_id in card_ids]
            if len({card.card_id for card in cards}) != len(cards):
                raise ValidationError("card refresh batch contains duplicates")

        results: list[ProviderBalanceResult] = []
        for card in cards:
            if card.yika_status != "ACTIVE":
                self._mark_balance_stale_best_effort(card.card_id)
                results.append(ProviderBalanceResult("DISABLED", card.card_id))
                continue
            results.append(self._refresh_balance_result(card.card_id))
        return tuple(results)

    def refresh_all_active_balances(self) -> tuple[ProviderBalanceResult, ...]:
        """Run one global, pool-independent ACTIVE balance sweep.

        YIKA exposes only a per-card balance inquiry.  This method therefore
        gives the host's single non-overlapping coordinator one explicit
        whole-sweep port while preserving per-card failure isolation in
        :meth:`refresh_active_balances`.
        """

        return self.refresh_active_balances()

    def _refresh_balance_result(self, card_id: str) -> ProviderBalanceResult:
        try:
            result = self._provider.read_balance(card_id)
            if not isinstance(result, ProviderBalanceResult) or result.card_id != card_id:
                self._mark_balance_stale_best_effort(card_id)
                return ProviderBalanceResult("ERROR", card_id)
            if result.status != "OK":
                self._mark_balance_stale_best_effort(card_id)
                return result
            assert result.balance_minor is not None
            assert result.available_balance_minor is not None
            assert result.frozen_balance_minor is not None
            assert result.currency is not None
            assert result.ledger_updated_at is not None
            self._domain.apply_yika_balance(
                card_id,
                balance_minor=result.balance_minor,
                available_balance_minor=result.available_balance_minor,
                frozen_balance_minor=result.frozen_balance_minor,
                currency=result.currency,
                ledger_updated_at=result.ledger_updated_at,
                yika_status=result.yika_status,
            )
            return result
        except Exception:
            self._mark_balance_stale_best_effort(card_id)
            return ProviderBalanceResult("ERROR", card_id)

    def _mark_balance_stale_best_effort(self, card_id: str) -> None:
        try:
            self._domain.mark_balance_stale(card_id)
        except Exception:
            return

    def refresh_card_detail(
        self, card_id: str
    ) -> tuple[ProviderCardSummary, ProviderBalanceResult]:
        self._require_enabled()
        status = self._provider.read_card_status(card_id)
        self._domain.sync_yika_card(
            status.card_id,
            yika_status=status.yika_status,
            currency=status.currency,
        )
        if status.yika_status != "ACTIVE":
            self._domain.mark_balance_stale(card_id)
            return status, ProviderBalanceResult("DISABLED", card_id)
        return status, self.refresh_balance(card_id)

    def account_balance(self) -> ProviderAccountBalance:
        self._require_enabled()
        return self._provider.read_account_balance()

    def account_ledger(self) -> Sequence[ProviderLedgerEntry]:
        self._require_enabled()
        return self._provider.read_account_ledger()

    def card_limits(self, card_id: str) -> ProviderCardLimits:
        self._require_enabled()
        limits = self._provider.read_limits(card_id)
        if not isinstance(limits, ProviderCardLimits) or limits.card_id != card_id:
            raise YikaProtocolError("card limits response is invalid")
        return limits

    def card_material(self, card_id: str) -> DirectCardMaterial:
        """Read one ACTIVE card's sensitive material without persisting it."""

        self._require_enabled()
        card = self._domain.get_card(card_id)
        if card.yika_status != "ACTIVE":
            raise ValidationError("only ACTIVE card material may be read")
        material = self._provider.read_card_material(card.card_id)
        if not isinstance(material, DirectCardMaterial):
            raise YikaProtocolError("card material is unavailable")
        return material

    def quote_fee(
        self, operation_type: str, card_bin_code: str, amount_minor: int
    ) -> ProviderFeeQuote:
        self._require_enabled()
        return self._provider.quote_fee(operation_type, card_bin_code, amount_minor)

    def quote_card_fee(
        self, operation_type: str, card_id: str, amount_minor: int
    ) -> ProviderFeeQuote:
        self._require_enabled()
        card = self._domain.get_card(card_id)
        material = self._provider.read_card_material(card.card_id)
        if not isinstance(material, DirectCardMaterial):
            raise YikaProtocolError("card material is unavailable")
        return self._provider.quote_fee(
            operation_type, material.card_number[:6], amount_minor
        )

    def submit(self, request: YikaOperationRequest) -> YikaOperationRecord:
        if not isinstance(request, YikaOperationRequest):
            raise ValidationError("YIKA operation request is invalid")
        self._require_write_enabled()
        open_fields = (
            {
                "card_alias": request.card_alias,
                "cardholder_first_name": request.cardholder_first_name,
                "cardholder_last_name": request.cardholder_last_name,
            }
            if request.operation_type == "OPEN_CARD"
            else {}
        )
        creation = self._domain.create_yika_operation(
            request.operation_type,
            request.idempotency_key,
            card_id=request.card_id,
            amount_minor=request.amount_minor,
            card_bin_code=request.card_bin_code,
            per_transaction_limit_minor=request.per_transaction_limit_minor,
            daily_limit_minor=request.daily_limit_minor,
            monthly_limit_minor=request.monthly_limit_minor,
            **open_fields,
        )
        operation = creation.operation
        if creation.created:
            return self._send_reserved_attempt(
                operation,
                request,
                retry_on_uncertain=True,
            )
        if operation.status == "UNCERTAIN" and operation.attempt_count == 1:
            try:
                operation = self._domain.prepare_yika_retry(
                    operation.operation_id
                )
            except ConflictError:
                return self._domain.get_yika_operation(operation.operation_id)
            return self._send_reserved_attempt(
                operation,
                request,
                retry_on_uncertain=False,
            )
        if operation.status == "UNCERTAIN" and operation.attempt_count == 2:
            return self._domain.mark_yika_operation_manual_review(
                operation.operation_id
            )
        return operation

    def queue_open_batch(
        self, requests: Sequence[YikaOperationRequest]
    ) -> tuple[YikaOperationRecord, ...]:
        self._require_write_enabled()
        if isinstance(requests, (str, bytes)) or not 1 <= len(requests) <= 100:
            raise ValidationError("open-card batch size is invalid")
        normalized: list[YikaOperationRequest] = []
        seen_keys: set[str] = set()
        for request in requests:
            if (
                not isinstance(request, YikaOperationRequest)
                or request.operation_type != "OPEN_CARD"
            ):
                raise ValidationError("open-card batch item is invalid")
            if request.idempotency_key in seen_keys:
                raise ValidationError("open-card batch keys must be unique")
            seen_keys.add(request.idempotency_key)
            normalized.append(request)
        return self._domain.create_yika_open_operations_batch(
            tuple(
                (
                    request.idempotency_key,
                    request.amount_minor,
                    request.card_bin_code,
                    request.card_alias,
                    request.cardholder_first_name,
                    request.cardholder_last_name,
                )
                for request in normalized
            )
        )

    def execute_queued_once(self) -> Optional[YikaOperationRecord]:
        self._require_write_enabled()
        operation = self._domain.prepare_next_queued_yika_retry()
        if operation is not None:
            return self._send_reserved_attempt(
                operation,
                self._request_from_operation(operation),
                retry_on_uncertain=False,
            )
        operation = self._domain.claim_next_queued_yika_operation()
        if operation is None:
            return None
        request = self._request_from_operation(operation)
        return self._send_reserved_attempt(
            operation,
            request,
            retry_on_uncertain=True,
        )

    def _send_reserved_attempt(
        self,
        operation: YikaOperationRecord,
        request: YikaOperationRequest,
        *,
        retry_on_uncertain: bool,
    ) -> YikaOperationRecord:
        try:
            return self._apply_result(operation, self._send(request))
        except YikaRejected:
            return self._domain.apply_yika_operation_result(
                operation.operation_id,
                "FAILED",
                provider_order_id=None,
                provider_request_id=None,
                accepted_at=None,
            )
        except YikaContractIncomplete:
            return self._domain.mark_yika_operation_manual_review(
                operation.operation_id
            )
        except YikaUncertain:
            if not retry_on_uncertain:
                return self._domain.mark_yika_operation_manual_review(
                    operation.operation_id
                )
            try:
                operation = self._domain.prepare_yika_retry(
                    operation.operation_id
                )
            except ConflictError:
                return self._domain.get_yika_operation(operation.operation_id)
            return self._send_reserved_attempt(
                operation,
                request,
                retry_on_uncertain=False,
            )

    def query_latest(self, operation_id: str) -> YikaOperationRecord:
        self._require_enabled()
        operation = self._domain.get_yika_operation(operation_id)
        if operation.status == "QUEUED":
            return operation
        if operation.status in ("SUCCEEDED", "FAILED"):
            return operation
        if operation.provider_order_id is None:
            return self._domain.mark_yika_operation_manual_review(operation_id)
        try:
            if operation.operation_type == "OPEN_CARD":
                result = self._provider.read_open_status(operation.provider_order_id)
            else:
                result = self._provider.read_operation_status(
                    operation.provider_order_id
                )
        except YikaContractIncomplete:
            return self._domain.mark_yika_operation_manual_review(operation_id)
        except YikaUncertain:
            return operation
        return self._apply_result(operation, result)

    def poll_pending_once(self) -> tuple[YikaOperationRecord, ...]:
        results: list[YikaOperationRecord] = []
        for operation in self._domain.list_yika_operations("PENDING"):
            try:
                results.append(self.query_latest(operation.operation_id))
            except YikaError:
                results.append(operation)
        return tuple(results)

    def _send(self, request: YikaOperationRequest) -> ProviderOperationResult:
        if request.operation_type == "OPEN_CARD":
            assert request.card_bin_code is not None
            return self._provider.open_card(
                request.idempotency_key,
                request.card_bin_code,
                request.amount_minor,
                request.card_alias,
                request.cardholder_first_name,
                request.cardholder_last_name,
            )
        assert request.card_id is not None
        if request.operation_type == "RECHARGE":
            assert request.amount_minor is not None
            return self._provider.recharge_card(
                request.card_id, request.amount_minor, request.idempotency_key
            )
        if request.operation_type == "REFUND":
            assert request.amount_minor is not None
            return self._provider.refund_card(
                request.card_id, request.amount_minor, request.idempotency_key
            )
        if request.operation_type == "FREEZE":
            return self._provider.freeze_card(
                request.card_id, request.idempotency_key
            )
        if request.operation_type == "UNFREEZE":
            return self._provider.unfreeze_card(
                request.card_id, request.idempotency_key
            )
        assert request.per_transaction_limit_minor is not None
        assert request.daily_limit_minor is not None
        assert request.monthly_limit_minor is not None
        return self._provider.update_limits(
            request.card_id,
            request.per_transaction_limit_minor,
            request.daily_limit_minor,
            request.monthly_limit_minor,
            request.idempotency_key,
        )

    @staticmethod
    def _request_from_operation(
        operation: YikaOperationRecord,
    ) -> YikaOperationRequest:
        if operation.operation_type != "OPEN_CARD":
            raise YikaProtocolError("queued operation type is invalid")
        if (
            operation.card_bin_code is None
            or operation.card_alias is None
            or operation.cardholder_first_name is None
            or operation.cardholder_last_name is None
        ):
            raise YikaProtocolError("queued open-card request is incomplete")
        return YikaOperationRequest(
            "OPEN_CARD",
            operation.idempotency_key,
            amount_minor=operation.amount_minor,
            card_bin_code=operation.card_bin_code,
            card_alias=operation.card_alias,
            cardholder_first_name=operation.cardholder_first_name,
            cardholder_last_name=operation.cardholder_last_name,
        )

    def _apply_result(
        self,
        operation: YikaOperationRecord,
        result: ProviderOperationResult,
    ) -> YikaOperationRecord:
        if not isinstance(result, ProviderOperationResult):
            raise YikaProtocolError("provider operation result is invalid")
        if operation.operation_type == "OPEN_CARD" and result.status == "SUCCEEDED":
            if result.opened_card_id is None:
                raise YikaContractIncomplete("open success has no card_id")
            self._domain.sync_yika_card(
                result.opened_card_id,
                yika_status="ACTIVE",
                currency="USD",
            )
        updated = self._domain.apply_yika_operation_result(
            operation.operation_id,
            result.status,
            provider_order_id=result.provider_order_id,
            provider_request_id=result.provider_request_id,
            accepted_at=result.accepted_at,
            opened_card_id=result.opened_card_id,
        )
        if updated.status == "SUCCEEDED" and updated.card_id is not None:
            if updated.operation_type == "FREEZE":
                self._domain.set_yika_status(updated.card_id, "FROZEN")
            elif updated.operation_type == "UNFREEZE":
                self._domain.set_yika_status(updated.card_id, "ACTIVE")
        return updated

    def _require_enabled(self) -> None:
        self._domain.assert_usable()
        if self._provider.enabled is not True:
            raise YikaProviderDisabled("YIKA provider is disabled")

    def _require_write_enabled(self) -> None:
        self._require_enabled()
        if getattr(self._provider, "contract_verified", False) is not True:
            raise YikaContractIncomplete("YIKA write contract is not verified")
        if getattr(self._provider, "host_write_enabled", False) is not True:
            raise YikaProviderDisabled("host has not enabled YIKA writes")


def _mapping(value: object, field_name: str) -> Mapping[str, object]:
    if type(value) is not dict:
        raise YikaProtocolError(f"{field_name} is invalid")
    return value


def _text(mapping: Mapping[str, object], field_name: str) -> str:
    value = mapping.get(field_name)
    if type(value) is not str or not value:
        raise YikaProtocolError(f"{field_name} is invalid")
    return value


def _provider_ping_timestamp(value: str) -> str:
    if len(value) > 128 or len(value) < 19:
        raise YikaProtocolError("serverTime is invalid")
    match = _PROVIDER_TIMESTAMP_PATTERN.fullmatch(value)
    if match is None:
        raise YikaProtocolError("serverTime is invalid")
    date_text = match.group("date")
    clock_text = match.group("clock")
    fraction_text = match.group("fraction")
    zone_text = match.group("zone")
    fraction_digits = "" if fraction_text is None else fraction_text[1:]
    microseconds = int((fraction_digits + "000000")[:6]) if fraction_digits else 0
    try:
        year, month, day = (int(part) for part in date_text.split("-"))
        hour, minute, second = (int(part) for part in clock_text.split(":"))
        if zone_text in (None, "Z"):
            zone = timezone.utc
        else:
            offset_hours = int(zone_text[1:3])
            offset_minutes = int(zone_text[4:6])
            if offset_hours > 23 or offset_minutes > 59:
                raise ValueError
            direction = 1 if zone_text[0] == "+" else -1
            zone = timezone(
                direction * timedelta(hours=offset_hours, minutes=offset_minutes)
            )
        parsed = datetime(
            year, month, day, hour, minute, second, microseconds, tzinfo=zone
        )
    except (TypeError, ValueError):
        raise YikaProtocolError("serverTime is invalid") from None
    timespec = "microseconds" if fraction_digits else "seconds"
    normalized = parsed.isoformat(timespec=timespec)
    return normalized[:-6] + "Z" if normalized.endswith("+00:00") else normalized


def _resource_id(mapping: Mapping[str, object], field_name: str) -> str:
    return _resource_identifier(_text(mapping, field_name))


def _provider_card_id(mapping: Mapping[str, object], field_name: str) -> str:
    value = _provider_card_identifier(_text(mapping, field_name))
    for sensitive_field in ("cardNumber", "maskedCardNumber", "pan"):
        sensitive_value = mapping.get(sensitive_field)
        if (
            type(sensitive_value) is str
            and sensitive_value
            and hmac.compare_digest(value, sensitive_value)
        ):
            raise YikaProtocolError("provider card identifier is invalid")
    return value


def _resource_identifier(value: object) -> str:
    if (
        type(value) is not str
        or _RESOURCE_ID_PATTERN.fullmatch(value) is None
        or identifier_has_sensitive_shape(value)
    ):
        raise YikaProtocolError("provider resource identifier is invalid")
    return value


def _provider_card_identifier(value: object) -> str:
    if type(value) is not str or _RESOURCE_ID_PATTERN.fullmatch(value) is None:
        raise YikaProtocolError("provider card identifier is invalid")
    if (
        identifier_has_sensitive_shape(value)
        and _PROVIDER_NUMERIC_CARD_ID_PATTERN.fullmatch(value) is None
    ):
        raise YikaProtocolError("provider card identifier is invalid")
    return value


def _card_status(mapping: Mapping[str, object], field_name: str) -> str:
    value = _text(mapping, field_name)
    if _PROVIDER_CARD_STATUS_PATTERN.fullmatch(value) is None:
        raise YikaProtocolError("YIKA card status is invalid")
    if value == "ACTIVATED":
        return "ACTIVE"
    return value if value in _CARD_STATUSES else "UNKNOWN"


def _minor(mapping: Mapping[str, object], field_name: str) -> int:
    value = mapping.get(field_name)
    if type(value) not in (int, float, str) or type(value) is bool:
        raise YikaProtocolError(f"{field_name} is invalid")
    try:
        decimal_value = Decimal(str(value))
        minor = decimal_value * 100
    except (InvalidOperation, ValueError):
        raise YikaProtocolError(f"{field_name} is invalid") from None
    if not decimal_value.is_finite() or decimal_value < 0 or minor != minor.to_integral():
        raise YikaProtocolError(f"{field_name} is invalid")
    return int(minor)


def _major_number(minor: int) -> int | float:
    minor = _nonnegative_minor(minor, "amount")
    if minor % 100 == 0:
        return minor // 100
    return float(Decimal(minor) / Decimal(100))


def _nonnegative_minor(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise IntegrationValidationError(f"{field_name} is invalid")
    return value


def _short_text(value: object, field_name: str, limit: int) -> str:
    if (
        type(value) is not str
        or not value.strip()
        or value != value.strip()
        or len(value) > limit
        or any(ord(character) < 32 for character in value)
    ):
        raise IntegrationValidationError(f"{field_name} is invalid")
    return value


def _safe_card_bin_code(value: object) -> str:
    normalized = _short_text(value, "card bin code", 32)
    if (
        re.fullmatch(r"[0-9]{6}", normalized) is None
        or identifier_has_sensitive_shape(normalized)
    ):
        raise IntegrationValidationError("card bin code is invalid")
    return normalized


def _optional_short_text(
    value: object, field_name: str, limit: int
) -> Optional[str]:
    if value == "":
        return None
    return _short_text(value, field_name, limit)


def _local_idempotency_key(value: object) -> str:
    if type(value) is not str or LOCAL_IDEMPOTENCY_KEY_PATTERN.fullmatch(value) is None:
        raise ValidationError("local idempotency key is invalid")
    return value


def _safe_error_code(body: bytes) -> str:
    try:
        parsed = json.loads(body.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "HTTP_ERROR"
    if type(parsed) is dict:
        code = parsed.get("code")
        if type(code) is str and re.fullmatch(r"[A-Z0-9_]{1,64}", code):
            return code
    return "HTTP_ERROR"


__all__ = [
    "FakeYikaTransport",
    "ForcedYikaConnectTransport",
    "LOCAL_IDEMPOTENCY_KEY_PATTERN",
    "MAX_RESPONSE_BYTES",
    "MinimalYikaCoordinator",
    "READ_REQUEST_TIMEOUT_SECONDS",
    "WRITE_REQUEST_TIMEOUT_SECONDS",
    "YIKA_API_HOST",
    "YIKA_POLL_INTERVAL_SECONDS",
    "YIKA_PROXY_HOST",
    "YIKA_PROXY_PORT",
    "YikaContractIncomplete",
    "YikaAuthenticationRejected",
    "YikaError",
    "YikaHttpProvider",
    "YikaOperationRequest",
    "YikaPermissionRejected",
    "YikaProtocolError",
    "YikaProviderDisabled",
    "YikaRejected",
    "YikaTransportRequest",
    "YikaTransportResponse",
    "YikaUncertain",
]
