"""Replaceable, credential-free balance provider boundary.

This module has no network client, environment reader, provider endpoint, or
authentication model.  The built-in provider is disabled; the fake provider is
for synthetic tests only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Protocol, Sequence


CATEGORY_POOLS = ("plus", "pro_5x", "pro_20x")
BALANCE_STATUSES = ("ok", "missing", "error")


class BalanceProviderError(RuntimeError):
    """A provider failed without exposing implementation details."""


@dataclass(frozen=True)
class BalanceObservation:
    resource_key: str
    category: str
    status: str
    balance_minor: Optional[int] = None

    def __post_init__(self) -> None:
        if type(self.resource_key) is not str or not self.resource_key.strip():
            raise ValueError("resource_key must be a non-empty opaque string")
        if self.category not in CATEGORY_POOLS:
            raise ValueError("category is invalid")
        if self.status not in BALANCE_STATUSES:
            raise ValueError("balance status is invalid")
        if self.status == "ok":
            if (
                type(self.balance_minor) is not int
                or self.balance_minor < 0
            ):
                raise ValueError("ok balance requires nonnegative minor units")
        elif self.balance_minor is not None:
            raise ValueError("non-ok balance must not carry an amount")


@dataclass(frozen=True)
class BalanceBatch:
    category: str
    observations: tuple[BalanceObservation, ...]
    state: str = "ready"

    def __post_init__(self) -> None:
        if self.category not in CATEGORY_POOLS:
            raise ValueError("category is invalid")
        if self.state not in ("ready", "disabled"):
            raise ValueError("batch state is invalid")
        if type(self.observations) is not tuple:
            raise ValueError("observations must be a tuple")
        if self.state == "disabled" and self.observations:
            raise ValueError("disabled batch cannot contain observations")
        for observation in self.observations:
            if type(observation) is not BalanceObservation:
                raise ValueError("observation type is invalid")
            if observation.category != self.category:
                raise ValueError("observation category does not match batch")


class BalanceProvider(Protocol):
    def read_category(self, category: str) -> BalanceBatch:
        """Return one isolated category snapshot without side effects."""


class DisabledBalanceProvider:
    """Default provider.  It performs no I/O and returns no observations."""

    def read_category(self, category: str) -> BalanceBatch:
        if category not in CATEGORY_POOLS:
            raise BalanceProviderError("category is invalid")
        return BalanceBatch(category=category, observations=(), state="disabled")


class FakeBalanceProvider:
    """Deterministic in-memory provider for synthetic offline tests."""

    def __init__(
        self,
        batches: Optional[Mapping[str, Sequence[BalanceObservation]]] = None,
        *,
        failing_categories: Sequence[str] = (),
    ) -> None:
        self._batches = {
            category: tuple(observations)
            for category, observations in (batches or {}).items()
        }
        self._failing = frozenset(failing_categories)
        self.calls: list[str] = []

    def read_category(self, category: str) -> BalanceBatch:
        if category not in CATEGORY_POOLS:
            raise BalanceProviderError("category is invalid")
        self.calls.append(category)
        if category in self._failing:
            raise BalanceProviderError("synthetic provider failure")
        try:
            observations = self._batches.get(category, ())
            return BalanceBatch(category=category, observations=observations)
        except (TypeError, ValueError) as exc:
            raise BalanceProviderError("synthetic batch is invalid") from exc


__all__ = [
    "BALANCE_STATUSES",
    "BalanceBatch",
    "BalanceObservation",
    "BalanceProvider",
    "BalanceProviderError",
    "DisabledBalanceProvider",
    "FakeBalanceProvider",
]
