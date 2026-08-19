"""Minimal in-process implementation of group 03's frozen card port."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from minimal_card_pool import ConflictError, MinimalCardPool, ValidationError
from minimal_integrations import (
    CardProvider,
    DirectCardMaterial,
    DisabledYikaCardProvider,
    apply_provider_balance,
)


FAILURE_CATEGORIES = ("card", "session", "provider", "unknown")
_FAILURE_OUTCOMES = {
    "card": "card_failure",
    "session": "session_failure",
    "provider": "provider_failure",
    "unknown": "unknown",
}


class CardPortError(RuntimeError):
    """Base value-free error for the local card boundary."""


class CardPortDisabled(CardPortError):
    """No approved in-memory card-material provider is enabled."""


class CardMaterialUnavailable(CardPortError):
    """The locked card has no currently available in-memory material."""


class CardBalanceUnavailable(CardPortError):
    """A required authoritative YIKA balance refresh did not complete."""


@dataclass(frozen=True, slots=True, repr=False)
class DirectCard:
    lock_ref: str
    card_number: str = field(repr=False)
    exp_month: int = field(repr=False)
    exp_year: int = field(repr=False)
    cvv: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.lock_ref) is not str or not self.lock_ref.strip():
            raise ValueError("lock_ref must be a non-empty string")
        if type(self.card_number) is not str or re.fullmatch(
            r"[0-9]{12,19}", self.card_number
        ) is None:
            raise ValueError("card_number must contain 12-19 digits")
        if type(self.exp_month) is not int or not 1 <= self.exp_month <= 12:
            raise ValueError("exp_month must be an integer from 1 to 12")
        if type(self.exp_year) is not int or not 2000 <= self.exp_year <= 9999:
            raise ValueError("exp_year must be an integer from 2000 to 9999")
        if type(self.cvv) is not str or re.fullmatch(r"[0-9]{3,4}", self.cvv) is None:
            raise ValueError("cvv must contain 3-4 digits")


class MinimalGroup03CardPort:
    """Provide the exact two-method 03 contract over local metadata and memory."""

    def __init__(
        self,
        domain: MinimalCardPool,
        provider: CardProvider | None = None,
    ) -> None:
        self._domain = domain
        self._provider = provider if provider is not None else DisabledYikaCardProvider()

    def obtain_card(
        self,
        processing_order_ref: str,
        category: str,
        current_lock_ref: str | None,
    ) -> Optional[DirectCard]:
        if self._provider.enabled is not True:
            raise CardPortDisabled("card material provider is disabled")
        if current_lock_ref is not None:
            lock = self._domain.obtain_card(
                processing_order_ref,
                category,
                current_lock_ref,
            )
            if lock is None:
                return None
            try:
                material = self._provider.read_card_material(lock.card_id)
            except Exception:
                raise CardMaterialUnavailable(
                    "card material is unavailable"
                ) from None
            if not isinstance(material, DirectCardMaterial):
                raise CardMaterialUnavailable("card material is unavailable")
            return DirectCard(
                lock_ref=lock.card_lock_ref,
                card_number=material.card_number,
                exp_month=material.exp_month,
                exp_year=material.exp_year,
                cvv=material.cvv,
            )
        candidate_ids = self._domain.order_candidate_card_ids(
            processing_order_ref,
            category,
            None,
        )
        for card_id in candidate_ids:
            existing = self._domain.get_card(card_id)
            if (
                existing.occupied
                and existing.processing_order_ref == processing_order_ref
            ):
                try:
                    material = self._provider.read_card_material(card_id)
                except Exception:
                    raise CardMaterialUnavailable(
                        "card material is unavailable"
                    ) from None
                if not isinstance(material, DirectCardMaterial):
                    raise CardMaterialUnavailable(
                        "card material is unavailable"
                    )
                lock = self._domain.claim_candidate(
                    processing_order_ref,
                    category,
                    card_id,
                    None,
                )
                if lock is None:
                    continue
                return DirectCard(
                    lock_ref=lock.card_lock_ref,
                    card_number=material.card_number,
                    exp_month=material.exp_month,
                    exp_year=material.exp_year,
                    cvv=material.cvv,
                )
            try:
                result = apply_provider_balance(
                    self._domain, self._provider, card_id
                )
                if result.status != "OK":
                    continue
                refreshed = self._domain.get_card(card_id)
                if (
                    refreshed.processing_order_ref != processing_order_ref
                    and not refreshed.eligible
                ):
                    continue
            except Exception:
                try:
                    self._domain.mark_balance_stale(card_id)
                except Exception:
                    pass
                continue
            try:
                material = self._provider.read_card_material(card_id)
            except Exception:
                try:
                    self._domain.mark_balance_stale(card_id)
                except Exception:
                    pass
                continue
            if not isinstance(material, DirectCardMaterial):
                try:
                    self._domain.mark_balance_stale(card_id)
                except Exception:
                    pass
                continue
            try:
                lock = self._domain.claim_candidate(
                    processing_order_ref,
                    category,
                    card_id,
                    None,
                )
            except ConflictError:
                recovered_ids = self._domain.order_candidate_card_ids(
                    processing_order_ref,
                    category,
                    None,
                )
                if len(recovered_ids) != 1:
                    continue
                recovered = self._domain.get_card(recovered_ids[0])
                if (
                    recovered.processing_order_ref != processing_order_ref
                    and recovered.result_order_ref != processing_order_ref
                ):
                    continue
                lock = self._domain.claim_candidate(
                    processing_order_ref,
                    category,
                    recovered.card_id,
                    None,
                )
                if lock is None:
                    continue
                if recovered.card_id != card_id:
                    try:
                        material = self._provider.read_card_material(
                            recovered.card_id
                        )
                    except Exception:
                        raise CardMaterialUnavailable(
                            "card material is unavailable"
                        ) from None
                    if not isinstance(material, DirectCardMaterial):
                        raise CardMaterialUnavailable(
                            "card material is unavailable"
                        )
            if lock is None:
                continue
            return DirectCard(
                lock_ref=lock.card_lock_ref,
                card_number=material.card_number,
                exp_month=material.exp_month,
                exp_year=material.exp_year,
                cvv=material.cvv,
            )
        return None

    def record_outcome(
        self,
        processing_order_ref: str,
        card_lock_ref: str,
        succeeded: bool,
        failure_category: str | None,
    ) -> None:
        if type(succeeded) is not bool:
            raise ValidationError("succeeded must be boolean")
        if succeeded:
            if failure_category is not None:
                raise ValidationError("successful outcome cannot have a failure category")
            outcome = "success"
        else:
            normalized = "unknown" if failure_category is None else failure_category
            if normalized not in FAILURE_CATEGORIES:
                raise ValidationError("failure_category is invalid")
            outcome = _FAILURE_OUTCOMES[normalized]
        receipt = self._domain.record_outcome(
            processing_order_ref,
            card_lock_ref,
            outcome,
        )
        try:
            result = apply_provider_balance(
                self._domain, self._provider, receipt.card_id
            )
        except Exception:
            try:
                self._domain.mark_balance_stale(receipt.card_id)
            except Exception:
                pass
            return None
        if result.status != "OK":
            return None
        return None


__all__ = [
    "CardBalanceUnavailable",
    "CardMaterialUnavailable",
    "CardPortDisabled",
    "CardPortError",
    "DirectCard",
    "FAILURE_CATEGORIES",
    "MinimalGroup03CardPort",
]
