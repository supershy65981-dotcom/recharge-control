"""Single-process live credential adapters for the three existing integrations."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable

from cat_direct import CatDirectError, CatProviderDisabled
from minimal_credentials import (
    CatCredentials,
    CredentialStore,
    WeComCredentials,
    YikaCredentials,
)
from minimal_integrations import DisabledYikaCardProvider
from minimal_yika import (
    YikaContractIncomplete,
    YikaError,
    YikaProviderDisabled,
)


class DynamicIntegrationError(RuntimeError):
    """A live integration cannot be resolved without exposing credentials."""


class DynamicIntegrationUnavailable(DynamicIntegrationError):
    """The current credential document or client factory is unavailable."""


@dataclass(frozen=True, slots=True, repr=False)
class DynamicIntegrationFactories:
    yika: Callable[[YikaCredentials], object] = field(repr=False)
    cat: Callable[[CatCredentials], object] = field(repr=False)
    wecom: Callable[[WeComCredentials], object] = field(repr=False)

    def __post_init__(self) -> None:
        if not all(callable(factory) for factory in (self.yika, self.cat, self.wecom)):
            raise TypeError("dynamic integration factories must be callable")


class _LiveSlot:
    __slots__ = (
        "_store",
        "_kind",
        "_document_type",
        "_factory",
        "_document",
        "_client",
    )

    def __init__(
        self,
        store: CredentialStore,
        kind: str,
        document_type: type,
        factory: Callable[[object], object],
    ) -> None:
        self._store = store
        self._kind = kind
        self._document_type = document_type
        self._factory = factory
        self._document = None
        self._client = None

    def enabled(self) -> bool:
        try:
            return self._active_document() is not None
        except DynamicIntegrationUnavailable:
            return False

    def client(self) -> object | None:
        document = self._active_document()
        if document is None:
            return None
        if self._client is not None and self._document == document:
            return self._client
        self._clear()
        try:
            client = self._factory(document)
        except Exception:
            raise DynamicIntegrationUnavailable(
                self._kind + " client is unavailable"
            ) from None
        if client is None:
            raise DynamicIntegrationUnavailable(
                self._kind + " client is unavailable"
            )
        self._document = document
        self._client = client
        return client

    def cached_current_client(self) -> object | None:
        try:
            document = self._active_document()
        except DynamicIntegrationUnavailable:
            return None
        if document is None or self._document != document:
            self._clear()
            return None
        return self._client

    def test_client(self, document: object) -> object:
        if type(document) is not self._document_type:
            raise TypeError(self._kind + " credentials are invalid")
        candidate = replace(document, enabled=True)
        try:
            client = self._factory(candidate)
        except Exception:
            raise DynamicIntegrationUnavailable(
                self._kind + " credential test is unavailable"
            ) from None
        if client is None:
            raise DynamicIntegrationUnavailable(
                self._kind + " credential test is unavailable"
            )
        return client

    def _active_document(self) -> object | None:
        try:
            document = self._store.load(self._kind)
        except Exception:
            self._clear()
            raise DynamicIntegrationUnavailable(
                self._kind + " credentials are unavailable"
            ) from None
        if document is None:
            self._clear()
            return None
        if type(document) is not self._document_type:
            self._clear()
            raise DynamicIntegrationUnavailable(
                self._kind + " credentials are unavailable"
            )
        if document.enabled is not True:
            self._clear()
            return None
        if self._document is not None and self._document != document:
            self._clear()
        return document

    def _clear(self) -> None:
        self._document = None
        self._client = None


def _gate_open(gate: Callable[[], bool]) -> bool:
    try:
        return gate() is True
    except Exception:
        return False


class DynamicYikaProvider:
    """Stable CardProvider facade with live read credentials and write gating."""

    __slots__ = ("_slot", "_host_write_gate", "_disabled")

    def __init__(self, slot: _LiveSlot, host_write_gate: Callable[[], bool]) -> None:
        self._slot = slot
        self._host_write_gate = host_write_gate
        self._disabled = DisabledYikaCardProvider()

    def __repr__(self) -> str:
        return "DynamicYikaProvider(credentials=live, secrets=hidden)"

    @property
    def enabled(self) -> bool:
        return self._slot.enabled()

    @property
    def contract_verified(self) -> bool:
        try:
            client = self._slot.client()
        except DynamicIntegrationUnavailable:
            return False
        return client is not None and getattr(client, "contract_verified", False) is True

    @property
    def host_write_enabled(self) -> bool:
        return _gate_open(self._host_write_gate) and self.contract_verified

    def _read(self, method: str, *args):
        client = self._slot.client()
        if client is None:
            return getattr(self._disabled, method)(*args)
        if getattr(client, "enabled", None) is not True:
            raise DynamicIntegrationUnavailable("yika client is unavailable")
        return getattr(client, method)(*args)

    def _write(self, method: str, *args):
        if not _gate_open(self._host_write_gate):
            raise YikaProviderDisabled("host has not enabled YIKA writes")
        client = self._slot.client()
        if client is None or getattr(client, "enabled", None) is not True:
            raise YikaProviderDisabled("YIKA provider is disabled")
        if getattr(client, "contract_verified", False) is not True:
            raise YikaContractIncomplete("YIKA write contract is not verified")
        return getattr(client, method)(*args)

    def ping(self):
        return self._read("ping")

    def read_account_balance(self):
        return self._read("read_account_balance")

    def read_account_ledger(self):
        return self._read("read_account_ledger")

    def list_cards(self):
        return self._read("list_cards")

    def read_card_status(self, card_id: str):
        return self._read("read_card_status", card_id)

    def read_balance(self, card_id: str):
        return self._read("read_balance", card_id)

    def read_card_material(self, card_id: str):
        return self._read("read_card_material", card_id)

    def read_limits(self, card_id: str):
        return self._read("read_limits", card_id)

    def quote_fee(self, operation_type: str, card_bin_code: str, amount_minor: int):
        return self._read("quote_fee", operation_type, card_bin_code, amount_minor)

    def open_card(
        self,
        idempotency_key: str,
        card_bin_code: str,
        amount_minor: int | None,
        card_alias: str,
        cardholder_first_name: str,
        cardholder_last_name: str,
    ):
        return self._write(
            "open_card",
            idempotency_key,
            card_bin_code,
            amount_minor,
            card_alias,
            cardholder_first_name,
            cardholder_last_name,
        )

    def read_open_status(self, provider_order_id: str):
        return self._read("read_open_status", provider_order_id)

    def recharge_card(self, card_id: str, amount_minor: int, idempotency_key: str):
        return self._write("recharge_card", card_id, amount_minor, idempotency_key)

    def refund_card(self, card_id: str, amount_minor: int, idempotency_key: str):
        return self._write("refund_card", card_id, amount_minor, idempotency_key)

    def freeze_card(self, card_id: str, idempotency_key: str):
        return self._write("freeze_card", card_id, idempotency_key)

    def unfreeze_card(self, card_id: str, idempotency_key: str):
        return self._write("unfreeze_card", card_id, idempotency_key)

    def update_limits(
        self,
        card_id: str,
        per_transaction_limit_minor: int,
        daily_limit_minor: int,
        monthly_limit_minor: int,
        idempotency_key: str,
    ):
        return self._write(
            "update_limits",
            card_id,
            per_transaction_limit_minor,
            daily_limit_minor,
            monthly_limit_minor,
            idempotency_key,
        )

    def read_operation_status(self, provider_order_id: str):
        return self._read("read_operation_status", provider_order_id)


class DynamicCatProvider:
    """Stable CAT facade; only account checks bypass the host business gate."""

    __slots__ = ("_slot", "_host_business_gate")

    def __init__(self, slot: _LiveSlot, host_business_gate: Callable[[], bool]) -> None:
        self._slot = slot
        self._host_business_gate = host_business_gate

    def __repr__(self) -> str:
        return "DynamicCatProvider(credentials=live, secrets=hidden)"

    @property
    def enabled(self) -> bool:
        return self._slot.enabled()

    @property
    def host_business_enabled(self) -> bool:
        return _gate_open(self._host_business_gate) and self.enabled

    def _client(self):
        client = self._slot.client()
        if client is None:
            raise CatProviderDisabled("CAT provider is disabled")
        return client

    def _business_client(self):
        if not _gate_open(self._host_business_gate):
            raise CatProviderDisabled("host has not enabled CAT business calls")
        return self._client()

    def check_account(self):
        return self._client().check_account()

    def create_direct(self, request):
        return self._business_client().create_direct(request)

    def create_unlinked_direct(self, request):
        return self._business_client().create_unlinked_direct(request)

    def query_status(self, card_key: str):
        return self._business_client().query_status(card_key)

    def has_pending_sensitive_status_audit(self) -> bool:
        client = self._slot.cached_current_client()
        if client is None:
            return False
        check = getattr(client, "has_pending_sensitive_status_audit", None)
        if not callable(check):
            return False
        try:
            return check() is True
        except Exception:
            return False

    def discard_sensitive_status_audit(self) -> None:
        client = self._slot.cached_current_client()
        discard = None if client is None else getattr(
            client, "discard_sensitive_status_audit", None
        )
        if callable(discard):
            discard()
        return None


class DynamicWeComNotifier:
    """Stable notifier facade that resolves the enabled credential per call."""

    __slots__ = ("_slot",)

    def __init__(self, slot: _LiveSlot) -> None:
        self._slot = slot

    def __repr__(self) -> str:
        return "DynamicWeComNotifier(credentials=live, secrets=hidden)"

    @property
    def enabled(self) -> bool:
        return self._slot.enabled()

    def publish(
        self,
        event_code: str,
        processing_order_ref: str,
        category: str,
        occurred_at: str,
    ) -> None:
        client = self._slot.client()
        if client is None:
            return None
        return client.publish(
            event_code,
            processing_order_ref,
            category,
            occurred_at,
        )


class DynamicIntegrations:
    """One read-through cache per integration; no loop, thread, table, or write."""

    __slots__ = (
        "_yika_slot",
        "_cat_slot",
        "_wecom_slot",
        "_clock",
        "yika",
        "cat",
        "wecom",
    )

    def __init__(
        self,
        store: CredentialStore,
        factories: DynamicIntegrationFactories,
        *,
        host_yika_writes_enabled: Callable[[], bool],
        host_cat_writes_enabled: Callable[[], bool],
        clock: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(store, CredentialStore):
            raise TypeError("credential store is required")
        if not isinstance(factories, DynamicIntegrationFactories):
            raise TypeError("dynamic integration factories are required")
        if not callable(host_yika_writes_enabled):
            raise TypeError("host YIKA-write gate is required")
        if not callable(host_cat_writes_enabled):
            raise TypeError("host CAT-write gate is required")
        if clock is not None and not callable(clock):
            raise TypeError("dynamic integration clock is invalid")
        self._yika_slot = _LiveSlot(
            store, "yika", YikaCredentials, factories.yika
        )
        self._cat_slot = _LiveSlot(store, "cat", CatCredentials, factories.cat)
        self._wecom_slot = _LiveSlot(
            store, "wecom", WeComCredentials, factories.wecom
        )
        self._clock = clock or self._utc_now
        self.yika = DynamicYikaProvider(
            self._yika_slot, host_yika_writes_enabled
        )
        self.cat = DynamicCatProvider(
            self._cat_slot, host_cat_writes_enabled
        )
        self.wecom = DynamicWeComNotifier(self._wecom_slot)

    def __repr__(self) -> str:
        return "DynamicIntegrations(store=credential-files, secrets=hidden)"

    def test_yika(self, credentials: YikaCredentials) -> None:
        client = self._yika_slot.test_client(credentials)
        try:
            client.ping()
        except YikaError:
            raise
        except Exception:
            raise DynamicIntegrationUnavailable(
                "yika credential test failed"
            ) from None
        return None

    def test_cat(self, credentials: CatCredentials) -> int:
        client = self._cat_slot.test_client(credentials)
        try:
            account = client.check_account()
            points = account.points
        except CatDirectError:
            raise
        except Exception:
            raise DynamicIntegrationUnavailable(
                "cat credential test failed"
            ) from None
        if type(points) is not int or points < 0:
            raise DynamicIntegrationUnavailable("cat credential test failed")
        return points

    def test_wecom(self, credentials: WeComCredentials) -> None:
        client = self._wecom_slot.test_client(credentials)
        try:
            client.publish(
                "CONFIG_TEST",
                "configuration-test",
                "plus",
                self._clock(),
            )
        except Exception:
            raise DynamicIntegrationUnavailable(
                "wecom credential test failed"
            ) from None
        return None

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )


__all__ = [
    "DynamicCatProvider",
    "DynamicIntegrationError",
    "DynamicIntegrationFactories",
    "DynamicIntegrationUnavailable",
    "DynamicIntegrations",
    "DynamicWeComNotifier",
    "DynamicYikaProvider",
]
