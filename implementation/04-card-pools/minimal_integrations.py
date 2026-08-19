"""Replaceable local-only integration boundaries for the minimal card pool."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Mapping, Optional, Protocol, Sequence
from urllib.parse import urlencode

from minimal_card_pool import (
    CATEGORY_POOLS,
    MinimalCardPool,
    NotFoundError,
    identifier_has_sensitive_shape,
)
from minimal_credentials import WeComCredentials


PROVIDER_STATUSES = ("OK", "DISABLED", "ERROR")
NOTICE_CODES = (
    "CREATE_UNCERTAIN",
    "MANUAL_TIMEOUT",
    "PROVIDER_ACCOUNT_ERROR",
    "PROVIDER_API_ERROR",
    "CONFIG_TEST",
)
WECOM_API_HOST = "qyapi.weixin.qq.com"
WECOM_API_PORT = 443
WECOM_TOKEN_PATH = "/cgi-bin/gettoken"
WECOM_SEND_PATH = "/cgi-bin/message/send"

_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PAN_SHAPE_RE = re.compile(r"^[0-9]{12,19}$")
_PROVIDER_NUMERIC_CARD_ID_RE = re.compile(r"^[0-9]{12,19}$")


class IntegrationValidationError(ValueError):
    """A local adapter value violates the redacted boundary."""


class NotificationDeliveryError(RuntimeError):
    """A replaceable sender failed without exposing its exception value."""


@dataclass(frozen=True, slots=True, repr=False)
class DirectCardMaterial:
    """Ephemeral card material; never persisted by the card-pool domain."""

    card_number: str
    exp_month: int
    exp_year: int
    cvv: str

    def __post_init__(self) -> None:
        if type(self.card_number) is not str or _PAN_SHAPE_RE.fullmatch(
            self.card_number
        ) is None:
            raise IntegrationValidationError("card number shape is invalid")
        if type(self.exp_month) is not int or not 1 <= self.exp_month <= 12:
            raise IntegrationValidationError("expiry month is invalid")
        if type(self.exp_year) is not int or not 2000 <= self.exp_year <= 9999:
            raise IntegrationValidationError("expiry year is invalid")
        if type(self.cvv) is not str or re.fullmatch(r"[0-9]{3,4}", self.cvv) is None:
            raise IntegrationValidationError("card verification shape is invalid")


@dataclass(frozen=True, slots=True, repr=False)
class ProviderBalanceResult:
    status: str
    card_id: str
    balance_minor: Optional[int] = None
    frozen_balance_minor: Optional[int] = None
    available_balance_minor: Optional[int] = None
    currency: Optional[str] = None
    ledger_updated_at: Optional[str] = None
    yika_status: Optional[str] = None

    def __post_init__(self) -> None:
        _provider_card_id(self.card_id)
        if self.status not in PROVIDER_STATUSES:
            raise IntegrationValidationError("provider status is invalid")
        if self.status == "OK":
            if type(self.balance_minor) is not int or self.balance_minor < 0:
                raise IntegrationValidationError("balance must be nonnegative")
            if (
                type(self.frozen_balance_minor) is not int
                or self.frozen_balance_minor < 0
                or type(self.available_balance_minor) is not int
                or self.available_balance_minor < 0
                or self.balance_minor
                != self.frozen_balance_minor + self.available_balance_minor
            ):
                raise IntegrationValidationError("provider balances do not reconcile")
            if self.currency != "USD":
                raise IntegrationValidationError("currency must be USD")
            _timestamp(self.ledger_updated_at)
            if self.yika_status is not None and self.yika_status not in (
                "UNKNOWN", "PENDING", "ACTIVE", "FROZEN", "CANCELED", "FAILED"
            ):
                raise IntegrationValidationError("card status is invalid")
        elif any(
            value is not None
            for value in (
                self.balance_minor,
                self.frozen_balance_minor,
                self.available_balance_minor,
                self.currency,
                self.ledger_updated_at,
                self.yika_status,
            )
        ):
            raise IntegrationValidationError(
                "disabled or error result cannot contain a balance"
            )


@dataclass(frozen=True, slots=True)
class ProviderPingResult:
    server_time: str
    environment: str

    def __post_init__(self) -> None:
        _timestamp(self.server_time)
        if type(self.environment) is not str or not self.environment.strip():
            raise IntegrationValidationError("provider environment is invalid")


@dataclass(frozen=True, slots=True)
class ProviderAccountBalance:
    balance_minor: int
    frozen_balance_minor: int
    available_balance_minor: int
    currency: str
    updated_at: str

    def __post_init__(self) -> None:
        if (
            type(self.balance_minor) is not int
            or type(self.frozen_balance_minor) is not int
            or type(self.available_balance_minor) is not int
            or min(
                self.balance_minor,
                self.frozen_balance_minor,
                self.available_balance_minor,
            ) < 0
            or self.balance_minor
            != self.frozen_balance_minor + self.available_balance_minor
        ):
            raise IntegrationValidationError("account balances do not reconcile")
        if self.currency != "USD":
            raise IntegrationValidationError("currency must be USD")
        _timestamp(self.updated_at)


@dataclass(frozen=True, slots=True)
class ProviderLedgerEntry:
    balance_minor: int
    frozen_balance_minor: int
    available_balance_minor: int
    currency: str
    updated_at: str

    def __post_init__(self) -> None:
        if (
            type(self.balance_minor) is not int
            or type(self.frozen_balance_minor) is not int
            or type(self.available_balance_minor) is not int
            or min(
                self.balance_minor,
                self.frozen_balance_minor,
                self.available_balance_minor,
            ) < 0
            or self.balance_minor
            != self.frozen_balance_minor + self.available_balance_minor
        ):
            raise IntegrationValidationError("ledger balances do not reconcile")
        if self.currency != "USD":
            raise IntegrationValidationError("currency must be USD")
        _timestamp(self.updated_at)


@dataclass(frozen=True, slots=True, repr=False)
class ProviderCardSummary:
    card_id: str
    yika_status: str
    currency: str

    def __post_init__(self) -> None:
        _provider_card_id(self.card_id)
        if self.yika_status not in (
            "UNKNOWN", "PENDING", "ACTIVE", "FROZEN", "CANCELED", "FAILED"
        ):
            raise IntegrationValidationError("card status is invalid")
        if self.currency != "USD":
            raise IntegrationValidationError("currency must be USD")


@dataclass(frozen=True, slots=True, repr=False)
class ProviderCardLimits:
    card_id: str
    per_transaction_limit_minor: int
    daily_limit_minor: int
    monthly_limit_minor: int
    currency: str = "USD"

    def __post_init__(self) -> None:
        _provider_card_id(self.card_id)
        if any(
            type(value) is not int or value < 0
            for value in (
                self.per_transaction_limit_minor,
                self.daily_limit_minor,
                self.monthly_limit_minor,
            )
        ):
            raise IntegrationValidationError("card limits are invalid")
        if self.currency != "USD":
            raise IntegrationValidationError("currency must be USD")


@dataclass(frozen=True, slots=True, repr=False)
class ProviderFeeQuote:
    operation_type: str
    card_bin_code: str
    amount_minor: int
    total_fee_minor: int
    account_fee_minor: int
    card_fee_minor: int
    currency: str
    quoted_at: str

    def __post_init__(self) -> None:
        if self.operation_type not in ("OPEN_CARD", "RECHARGE", "REFUND"):
            raise IntegrationValidationError("fee operation is invalid")
        if (
            type(self.card_bin_code) is not str
            or re.fullmatch(r"[0-9]{6}", self.card_bin_code) is None
            or identifier_has_sensitive_shape(self.card_bin_code)
        ):
            raise IntegrationValidationError("card bin code is invalid")
        if any(
            type(value) is not int or value < 0
            for value in (
                self.amount_minor,
                self.total_fee_minor,
                self.account_fee_minor,
                self.card_fee_minor,
            )
        ):
            raise IntegrationValidationError("fee amounts are invalid")
        if self.currency != "USD":
            raise IntegrationValidationError("currency must be USD")
        _timestamp(self.quoted_at)


@dataclass(frozen=True, slots=True, repr=False)
class ProviderOperationResult:
    status: str
    provider_order_id: str
    provider_request_id: str
    accepted_at: str
    opened_card_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.status not in ("PENDING", "SUCCEEDED", "FAILED", "MANUAL_REVIEW"):
            raise IntegrationValidationError("operation status is invalid")
        _provider_id(self.provider_order_id)
        _provider_id(self.provider_request_id)
        _timestamp(self.accepted_at)
        if self.opened_card_id is not None:
            _provider_card_id(self.opened_card_id)


class CardProvider(Protocol):
    @property
    def enabled(self) -> bool: ...

    @property
    def contract_verified(self) -> bool: ...

    @property
    def host_write_enabled(self) -> bool: ...

    def ping(self) -> ProviderPingResult: ...

    def read_account_balance(self) -> ProviderAccountBalance: ...

    def read_account_ledger(self) -> Sequence[ProviderLedgerEntry]: ...

    def list_cards(self) -> Sequence[ProviderCardSummary]: ...

    def read_card_status(self, card_id: str) -> ProviderCardSummary: ...

    def read_balance(self, card_id: str) -> ProviderBalanceResult: ...

    def read_card_material(self, card_id: str) -> Optional[DirectCardMaterial]: ...

    def read_limits(self, card_id: str) -> ProviderCardLimits: ...

    def quote_fee(
        self, operation_type: str, card_bin_code: str, amount_minor: int
    ) -> ProviderFeeQuote: ...

    def open_card(
        self,
        idempotency_key: str,
        card_bin_code: str,
        amount_minor: Optional[int],
        card_alias: str,
        cardholder_first_name: str,
        cardholder_last_name: str,
    ) -> ProviderOperationResult: ...

    def read_open_status(self, provider_order_id: str) -> ProviderOperationResult: ...

    def recharge_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult: ...

    def refund_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult: ...

    def freeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult: ...

    def unfreeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult: ...

    def update_limits(
        self,
        card_id: str,
        per_transaction_limit_minor: int,
        daily_limit_minor: int,
        monthly_limit_minor: int,
        idempotency_key: str,
    ) -> ProviderOperationResult: ...

    def read_operation_status(
        self, provider_order_id: str
    ) -> ProviderOperationResult: ...


class DisabledYikaCardProvider:
    """Permanent closed-state placeholder for the replaceable provider slot."""

    __slots__ = ()

    @property
    def enabled(self) -> bool:
        return False

    @property
    def contract_verified(self) -> bool:
        return False

    @property
    def host_write_enabled(self) -> bool:
        return False

    @staticmethod
    def _disabled() -> None:
        raise IntegrationValidationError("YIKA provider is disabled")

    def ping(self) -> ProviderPingResult:
        self._disabled()

    def read_account_balance(self) -> ProviderAccountBalance:
        self._disabled()

    def read_account_ledger(self) -> Sequence[ProviderLedgerEntry]:
        self._disabled()

    def list_cards(self) -> Sequence[ProviderCardSummary]:
        self._disabled()

    def read_card_status(self, card_id: str) -> ProviderCardSummary:
        _opaque_id(card_id)
        self._disabled()

    def read_balance(self, card_id: str) -> ProviderBalanceResult:
        return ProviderBalanceResult(status="DISABLED", card_id=_opaque_id(card_id))

    def read_card_material(self, card_id: str) -> Optional[DirectCardMaterial]:
        _opaque_id(card_id)
        return None

    def read_limits(self, card_id: str) -> ProviderCardLimits:
        _opaque_id(card_id)
        self._disabled()

    def quote_fee(
        self, operation_type: str, card_bin_code: str, amount_minor: int
    ) -> ProviderFeeQuote:
        self._disabled()

    def open_card(
        self,
        idempotency_key: str,
        card_bin_code: str,
        amount_minor: Optional[int],
        card_alias: str,
        cardholder_first_name: str,
        cardholder_last_name: str,
    ) -> ProviderOperationResult:
        self._disabled()

    def read_open_status(self, provider_order_id: str) -> ProviderOperationResult:
        self._disabled()

    def recharge_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        self._disabled()

    def refund_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        self._disabled()

    def freeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        self._disabled()

    def unfreeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        self._disabled()

    def update_limits(
        self,
        card_id: str,
        per_transaction_limit_minor: int,
        daily_limit_minor: int,
        monthly_limit_minor: int,
        idempotency_key: str,
    ) -> ProviderOperationResult:
        self._disabled()

    def read_operation_status(
        self, provider_order_id: str
    ) -> ProviderOperationResult:
        self._disabled()


class FakeCardProvider:
    """In-memory provider for synthetic offline tests."""

    def __init__(
        self,
        readings: Mapping[str, tuple[int, str]] | None = None,
        *,
        card_materials: Mapping[str, DirectCardMaterial] | None = None,
        error_card_ids: tuple[str, ...] = (),
        card_statuses: Mapping[str, str] | None = None,
        account_balance: ProviderAccountBalance | None = None,
        ledger: Sequence[ProviderLedgerEntry] = (),
        limits: Mapping[str, ProviderCardLimits] | None = None,
        operation_script: Sequence[ProviderOperationResult | Exception] = (),
        status_results: Mapping[str, ProviderOperationResult] | None = None,
        contract_verified: bool = True,
        host_write_enabled: bool = True,
    ) -> None:
        if type(contract_verified) is not bool or type(host_write_enabled) is not bool:
            raise IntegrationValidationError("fake write gates are invalid")
        normalized: dict[str, tuple[int, str]] = {}
        for card_id, reading in (readings or {}).items():
            card_id = _opaque_id(card_id)
            if type(reading) is not tuple or len(reading) != 2:
                raise IntegrationValidationError("fake reading is invalid")
            balance_minor, currency = reading
            validated = ProviderBalanceResult(
                status="OK",
                card_id=card_id,
                balance_minor=balance_minor,
                frozen_balance_minor=0,
                available_balance_minor=balance_minor,
                currency=currency,
                ledger_updated_at="2026-08-08T00:00:00Z",
                yika_status="ACTIVE",
            )
            normalized[card_id] = (
                int(validated.balance_minor),
                str(validated.currency),
            )
        self._readings = normalized
        self._materials: dict[str, DirectCardMaterial] = {}
        for card_id, material in (card_materials or {}).items():
            card_id = _opaque_id(card_id)
            if not isinstance(material, DirectCardMaterial):
                raise IntegrationValidationError("fake card material is invalid")
            self._materials[card_id] = material
        self._errors = {_opaque_id(card_id) for card_id in error_card_ids}
        self._statuses = {
            _opaque_id(card_id): status
            for card_id, status in (card_statuses or {}).items()
        }
        for card_id, status in self._statuses.items():
            ProviderCardSummary(card_id, status, "USD")
        self._account_balance = account_balance or ProviderAccountBalance(
            0, 0, 0, "USD", "2026-08-08T00:00:00Z"
        )
        if not all(isinstance(entry, ProviderLedgerEntry) for entry in ledger):
            raise IntegrationValidationError("fake ledger is invalid")
        self._ledger = tuple(ledger)
        self._limits = dict(limits or {})
        if not all(
            isinstance(value, ProviderCardLimits)
            and key == value.card_id
            for key, value in self._limits.items()
        ):
            raise IntegrationValidationError("fake limits are invalid")
        self._operation_script = list(operation_script)
        self._status_results = dict(status_results or {})
        self._operation_counter = 0
        self._calls: list[tuple[str, str]] = []
        self._contract_verified = contract_verified
        self._host_write_enabled = host_write_enabled

    @property
    def enabled(self) -> bool:
        return True

    @property
    def contract_verified(self) -> bool:
        return self._contract_verified

    @property
    def host_write_enabled(self) -> bool:
        return self._host_write_enabled

    @property
    def calls(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._calls)

    def ping(self) -> ProviderPingResult:
        self._calls.append(("ping", "account"))
        return ProviderPingResult("2026-08-08T00:00:00Z", "PRODUCTION")

    def read_account_balance(self) -> ProviderAccountBalance:
        self._calls.append(("account_balance", "account"))
        return self._account_balance

    def read_account_ledger(self) -> Sequence[ProviderLedgerEntry]:
        self._calls.append(("account_ledger", "account"))
        return self._ledger

    def list_cards(self) -> Sequence[ProviderCardSummary]:
        self._calls.append(("list_cards", "account"))
        card_ids = sorted(set(self._readings) | set(self._materials) | set(self._statuses))
        return tuple(
            ProviderCardSummary(
                card_id,
                self._statuses.get(card_id, "ACTIVE"),
                "USD",
            )
            for card_id in card_ids
        )

    def read_card_status(self, card_id: str) -> ProviderCardSummary:
        card_id = _opaque_id(card_id)
        self._calls.append(("card_status", card_id))
        if card_id in self._errors:
            raise IntegrationValidationError("fake provider status failed")
        return ProviderCardSummary(
            card_id,
            self._statuses.get(card_id, "ACTIVE"),
            "USD",
        )

    def read_balance(self, card_id: str) -> ProviderBalanceResult:
        card_id = _opaque_id(card_id)
        if card_id in self._errors or (
            card_id not in self._readings and card_id not in self._materials
        ):
            return ProviderBalanceResult(status="ERROR", card_id=card_id)
        balance_minor, currency = self._readings.get(card_id, (0, "USD"))
        self._calls.append(("card_balance", card_id))
        return ProviderBalanceResult(
            status="OK",
            card_id=card_id,
            balance_minor=balance_minor,
            frozen_balance_minor=0,
            available_balance_minor=balance_minor,
            currency=currency,
            ledger_updated_at="2026-08-08T00:00:00Z",
            yika_status=self._statuses.get(card_id, "ACTIVE"),
        )

    def read_card_material(self, card_id: str) -> Optional[DirectCardMaterial]:
        card_id = _opaque_id(card_id)
        if card_id in self._errors:
            return None
        self._calls.append(("card_material", card_id))
        return self._materials.get(card_id)

    def read_limits(self, card_id: str) -> ProviderCardLimits:
        card_id = _opaque_id(card_id)
        self._calls.append(("card_limits", card_id))
        if card_id in self._limits:
            return self._limits[card_id]
        return ProviderCardLimits(card_id, 0, 0, 0)

    def quote_fee(
        self, operation_type: str, card_bin_code: str, amount_minor: int
    ) -> ProviderFeeQuote:
        self._calls.append(("fee_quote", operation_type))
        return ProviderFeeQuote(
            operation_type,
            card_bin_code,
            amount_minor,
            0,
            0,
            0,
            "USD",
            "2026-08-08T00:00:00Z",
        )

    def _write_result(self, operation_type: str) -> ProviderOperationResult:
        self._calls.append(("write", operation_type))
        if self._operation_script:
            scripted = self._operation_script.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        self._operation_counter += 1
        suffix = str(self._operation_counter)
        return ProviderOperationResult(
            "PENDING",
            "fake_order_" + suffix,
            "fake_request_" + suffix,
            "2026-08-08T00:00:00Z",
        )

    def open_card(
        self,
        idempotency_key: str,
        card_bin_code: str,
        amount_minor: Optional[int],
        card_alias: str,
        cardholder_first_name: str,
        cardholder_last_name: str,
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("OPEN_CARD")

    def read_open_status(self, provider_order_id: str) -> ProviderOperationResult:
        return self._read_status(provider_order_id)

    def recharge_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("RECHARGE")

    def refund_card(
        self, card_id: str, amount_minor: int, idempotency_key: str
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("REFUND")

    def freeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("FREEZE")

    def unfreeze_card(
        self, card_id: str, idempotency_key: str
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("UNFREEZE")

    def update_limits(
        self,
        card_id: str,
        per_transaction_limit_minor: int,
        daily_limit_minor: int,
        monthly_limit_minor: int,
        idempotency_key: str,
    ) -> ProviderOperationResult:
        self._calls.append(("idempotency", idempotency_key))
        return self._write_result("LIMIT_UPDATE")

    def read_operation_status(
        self, provider_order_id: str
    ) -> ProviderOperationResult:
        return self._read_status(provider_order_id)

    def _read_status(self, provider_order_id: str) -> ProviderOperationResult:
        provider_order_id = _opaque_id(provider_order_id)
        self._calls.append(("operation_status", provider_order_id))
        if provider_order_id in self._status_results:
            return self._status_results[provider_order_id]
        return ProviderOperationResult(
            "PENDING",
            provider_order_id,
            "fake_status_request",
            "2026-08-08T00:00:00Z",
        )


def apply_provider_balance(
    domain: MinimalCardPool,
    provider: CardProvider,
    card_id: str,
) -> ProviderBalanceResult:
    """Apply only a successful provider reading to local card metadata."""

    result = provider.read_balance(_opaque_id(card_id))
    if result.card_id != card_id:
        raise IntegrationValidationError("provider returned a different card_id")
    if result.status == "OK":
        assert result.balance_minor is not None
        assert result.available_balance_minor is not None
        assert result.frozen_balance_minor is not None
        assert result.currency is not None
        assert result.ledger_updated_at is not None
        domain.apply_yika_balance(
            card_id,
            balance_minor=result.balance_minor,
            available_balance_minor=result.available_balance_minor,
            frozen_balance_minor=result.frozen_balance_minor,
            currency=result.currency,
            ledger_updated_at=result.ledger_updated_at,
            yika_status=result.yika_status,
        )
    else:
        try:
            domain.mark_balance_stale(card_id)
        except NotFoundError:
            pass
    return result


@dataclass(frozen=True, slots=True, repr=False)
class RedactedExceptionEvent:
    event_code: str
    processing_order_ref: str
    category: str
    occurred_at: str

    def __post_init__(self) -> None:
        _validate_redacted_event(self)


class WeComSendPort(Protocol):
    @property
    def enabled(self) -> bool: ...

    def send(self, event: RedactedExceptionEvent) -> None: ...


@dataclass(frozen=True, slots=True, repr=False)
class WeComTransportRequest:
    method: str
    path: str
    query: tuple[tuple[str, str], ...] = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)
    timeout_seconds: float = 5.0
    allow_redirects: bool = False

    def __post_init__(self) -> None:
        expected_method = {
            WECOM_TOKEN_PATH: "GET",
            WECOM_SEND_PATH: "POST",
        }.get(self.path)
        if expected_method is None or self.method != expected_method:
            raise IntegrationValidationError("WeCom request target is invalid")
        expected_query = {
            WECOM_TOKEN_PATH: ("corpid", "corpsecret"),
            WECOM_SEND_PATH: ("access_token",),
        }[self.path]
        if tuple(name for name, _value in self.query) != expected_query:
            raise IntegrationValidationError("WeCom request query is invalid")
        if any(
            type(name) is not str
            or type(value) is not str
            or not name
            or not value
            or any(character in name + value for character in ("\r", "\n"))
            for name, value in (*self.query, *self.headers)
        ):
            raise IntegrationValidationError("WeCom request metadata is invalid")
        if type(self.body) is not bytes:
            raise IntegrationValidationError("WeCom request body is invalid")
        if self.method == "GET" and self.body:
            raise IntegrationValidationError("WeCom GET body is forbidden")
        if self.method == "POST" and not self.body:
            raise IntegrationValidationError("WeCom POST body is required")
        if type(self.timeout_seconds) not in (int, float) or self.timeout_seconds <= 0:
            raise IntegrationValidationError("WeCom timeout is invalid")
        if self.allow_redirects is not False:
            raise IntegrationValidationError("WeCom redirects must be disabled")

    @property
    def request_target(self) -> str:
        return self.path + "?" + urlencode(self.query)


@dataclass(frozen=True, slots=True, repr=False)
class WeComTransportResponse:
    status_code: int
    body: bytes = field(repr=False)
    redirected: bool = False

    def __post_init__(self) -> None:
        if type(self.status_code) is not int or not 100 <= self.status_code <= 599:
            raise IntegrationValidationError("transport status is invalid")
        if type(self.body) is not bytes or len(self.body) > 1_048_576:
            raise IntegrationValidationError("transport body is invalid")
        if type(self.redirected) is not bool:
            raise IntegrationValidationError("transport redirect status is invalid")


class WeComTransport(Protocol):
    @property
    def end_to_end_tls(self) -> bool: ...

    @property
    def endpoint_host(self) -> str: ...

    def send(self, request: WeComTransportRequest) -> WeComTransportResponse: ...


class WeComAppSendPort:
    """One self-built application sender with an in-memory access token."""

    __slots__ = (
        "_credentials",
        "_transport",
        "_clock",
        "_access_token",
        "_token_expires_at",
    )

    def __init__(
        self,
        credentials: WeComCredentials,
        transport: WeComTransport,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(credentials, WeComCredentials):
            raise IntegrationValidationError("WeCom credentials are invalid")
        if (
            getattr(transport, "end_to_end_tls", False) is not True
            or getattr(transport, "endpoint_host", None) != WECOM_API_HOST
            or not callable(getattr(transport, "send", None))
        ):
            raise IntegrationValidationError("WeCom transport must preserve official TLS")
        if clock is not None and not callable(clock):
            raise IntegrationValidationError("WeCom clock is invalid")
        self._credentials = credentials
        self._transport = transport
        self._clock = clock or time.monotonic
        self._access_token = ""
        self._token_expires_at = 0.0

    def __repr__(self) -> str:
        return f"WeComAppSendPort(enabled={self.enabled!r}, endpoint=official)"

    @property
    def enabled(self) -> bool:
        return self._credentials.enabled

    def send(self, event: RedactedExceptionEvent) -> None:
        if not isinstance(event, RedactedExceptionEvent):
            raise IntegrationValidationError("event type is invalid")
        _validate_redacted_event(event)
        if not self.enabled:
            return None
        content = "\n".join(
            (
                f"event_code={event.event_code}",
                f"processing_order_ref={event.processing_order_ref}",
                f"category={event.category}",
                f"occurred_at={event.occurred_at}",
            )
        )
        for attempt in range(2):
            token = self._token(force_refresh=attempt == 1)
            body = json.dumps(
                {
                    "touser": self._credentials.recipient,
                    "msgtype": "text",
                    "agentid": int(self._credentials.agent_id),
                    "text": {"content": content},
                    "safe": 0,
                },
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            response = self._send(
                WeComTransportRequest(
                    "POST",
                    WECOM_SEND_PATH,
                    (("access_token", token),),
                    (("Accept", "application/json"), ("Content-Type", "application/json")),
                    body,
                )
            )
            payload = self._response_payload(response)
            error_code = payload.get("errcode")
            if error_code in (0, "0"):
                return None
            if attempt == 0 and error_code in (40014, 42001):
                self._clear_token()
                continue
            raise NotificationDeliveryError("notification delivery failed")
        raise NotificationDeliveryError("notification delivery failed")

    def _token(self, *, force_refresh: bool) -> str:
        if (
            not force_refresh
            and self._access_token
            and self._clock() < self._token_expires_at
        ):
            return self._access_token
        response = self._send(
            WeComTransportRequest(
                "GET",
                WECOM_TOKEN_PATH,
                (
                    ("corpid", self._credentials.corp_id),
                    ("corpsecret", self._credentials.secret),
                ),
                (("Accept", "application/json"),),
                b"",
            )
        )
        payload = self._response_payload(response)
        if payload.get("errcode") not in (0, "0"):
            raise NotificationDeliveryError("notification delivery failed")
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if (
            type(token) is not str
            or not token
            or len(token) > 4096
            or type(expires_in) is not int
            or not 60 <= expires_in <= 86_400
        ):
            raise NotificationDeliveryError("notification delivery failed")
        self._access_token = token
        self._token_expires_at = self._clock() + max(60, expires_in - 120)
        return token

    def _send(self, request: WeComTransportRequest) -> WeComTransportResponse:
        try:
            response = self._transport.send(request)
        except Exception:
            raise NotificationDeliveryError("notification delivery failed") from None
        if (
            not isinstance(response, WeComTransportResponse)
            or response.redirected
            or not 200 <= response.status_code < 300
        ):
            raise NotificationDeliveryError("notification delivery failed")
        return response

    @staticmethod
    def _response_payload(response: WeComTransportResponse) -> Mapping[str, object]:
        try:
            payload = json.loads(response.body.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise NotificationDeliveryError("notification delivery failed") from None
        if type(payload) is not dict:
            raise NotificationDeliveryError("notification delivery failed")
        return payload

    def _clear_token(self) -> None:
        self._access_token = ""
        self._token_expires_at = 0.0


class DisabledWeComSendPort:
    __slots__ = ()

    @property
    def enabled(self) -> bool:
        return False

    def send(self, event: RedactedExceptionEvent) -> None:
        if not isinstance(event, RedactedExceptionEvent):
            raise IntegrationValidationError("event type is invalid")
        _validate_redacted_event(event)
        return None


class FakeWeComSendPort:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self._events: list[RedactedExceptionEvent] = []
        self._failure = failure

    @property
    def enabled(self) -> bool:
        return True

    @property
    def events(self) -> tuple[RedactedExceptionEvent, ...]:
        return tuple(self._events)

    def send(self, event: RedactedExceptionEvent) -> None:
        if not isinstance(event, RedactedExceptionEvent):
            raise IntegrationValidationError("event type is invalid")
        _validate_redacted_event(event)
        if self._failure is not None:
            raise self._failure
        self._events.append(event)


class WeComExceptionNotifier:
    """Strict four-field entry over an injected disabled-by-default sender.

    Provider error codes are reserved for one-shot host health checks; callers
    must not emit them from polling loops.
    """

    __slots__ = ("_sender",)

    def __init__(self, sender: WeComSendPort | None = None) -> None:
        self._sender = sender if sender is not None else DisabledWeComSendPort()

    def publish(
        self,
        event_code: str,
        processing_order_ref: str,
        category: str,
        occurred_at: str,
    ) -> None:
        event = RedactedExceptionEvent(
            event_code,
            processing_order_ref,
            category,
            occurred_at,
        )
        if self._sender.enabled is not True:
            return None
        try:
            self._sender.send(event)
        except Exception:
            raise NotificationDeliveryError("notification delivery failed") from None


class DisabledWeComExceptionNotifier(WeComExceptionNotifier):
    """Default closed notifier with no delivery capability."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__(DisabledWeComSendPort())


class FakeWeComExceptionNotifier(WeComExceptionNotifier):
    """In-memory capture adapter for synthetic offline tests."""

    __slots__ = ()

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._sender = FakeWeComSendPort(failure=failure)

    @property
    def events(self) -> tuple[RedactedExceptionEvent, ...]:
        return self._sender.events



def _opaque_id(value: object) -> str:
    if (
        type(value) is not str
        or _OPAQUE_ID_RE.fullmatch(value) is None
        or identifier_has_sensitive_shape(value)
    ):
        raise IntegrationValidationError("card_id must be an opaque identifier")
    return value


def _provider_id(value: object) -> str:
    if (
        type(value) is not str
        or _OPAQUE_ID_RE.fullmatch(value) is None
        or identifier_has_sensitive_shape(value)
    ):
        raise IntegrationValidationError("provider identifier is invalid")
    return value


def _provider_card_id(value: object) -> str:
    if type(value) is not str or _OPAQUE_ID_RE.fullmatch(value) is None:
        raise IntegrationValidationError("provider card identifier is invalid")
    if (
        identifier_has_sensitive_shape(value)
        and _PROVIDER_NUMERIC_CARD_ID_RE.fullmatch(value) is None
    ):
        raise IntegrationValidationError("provider card identifier is invalid")
    return value


def _order_ref(value: object) -> str:
    if (
        type(value) is not str
        or _OPAQUE_ID_RE.fullmatch(value) is None
        or identifier_has_sensitive_shape(value)
    ):
        raise IntegrationValidationError(
            "processing_order_ref must be an opaque internal identifier"
        )
    return value


def _validate_redacted_event(event: RedactedExceptionEvent) -> None:
    if event.event_code not in NOTICE_CODES:
        raise IntegrationValidationError("event_code is invalid")
    _order_ref(event.processing_order_ref)
    if event.category not in CATEGORY_POOLS:
        raise IntegrationValidationError("category is invalid")
    _timestamp(event.occurred_at)


def _timestamp(value: object) -> str:
    if type(value) is not str or not value:
        raise IntegrationValidationError("occurred_at must be a timestamp")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise IntegrationValidationError("occurred_at must be a timestamp") from exc
    if parsed.tzinfo is None:
        raise IntegrationValidationError("occurred_at must include a timezone")
    return value


__all__ = [
    "CardProvider",
    "DirectCardMaterial",
    "DisabledWeComExceptionNotifier",
    "DisabledWeComSendPort",
    "DisabledYikaCardProvider",
    "FakeCardProvider",
    "FakeWeComExceptionNotifier",
    "FakeWeComSendPort",
    "IntegrationValidationError",
    "NotificationDeliveryError",
    "ProviderAccountBalance",
    "ProviderBalanceResult",
    "ProviderCardLimits",
    "ProviderCardSummary",
    "ProviderFeeQuote",
    "ProviderLedgerEntry",
    "ProviderOperationResult",
    "ProviderPingResult",
    "RedactedExceptionEvent",
    "WeComExceptionNotifier",
    "WeComAppSendPort",
    "WeComSendPort",
    "WeComTransport",
    "WeComTransportRequest",
    "WeComTransportResponse",
    "WECOM_API_HOST",
    "WECOM_API_PORT",
    "apply_provider_balance",
]
