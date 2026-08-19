from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field

from cat_direct import (
    CatDirectBusy,
    CatProvider,
    UnlinkedDirectCreateInput,
    _operation_lock_for,
)
from minimal_order_queue import CATEGORIES, MinimalOrderQueue


class ManualCatError(RuntimeError):
    pass


class ManualCatAttemptConsumed(ManualCatError):
    pass


@dataclass(slots=True, repr=False)
class PageAttemptGuard:
    """In-memory guard owned by one open manual-CAT page attempt."""

    _consumed: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )

    @property
    def consumed(self) -> bool:
        with self._lock:
            return self._consumed

    def consume(self) -> None:
        with self._lock:
            if self._consumed:
                raise ManualCatAttemptConsumed(
                    "this page attempt has already submitted to CAT"
                )
            self._consumed = True


@dataclass(frozen=True, slots=True, repr=False)
class ManualCatInput:
    session_json: str = field(repr=False)
    card_number: str = field(repr=False)
    exp_month: int = field(repr=False)
    exp_year: int = field(repr=False)
    cvv: str = field(repr=False)
    category: str


@dataclass(frozen=True, slots=True, repr=False)
class ManualCatResult:
    status: str
    provider_order_no: str | None = field(default=None, repr=False)
    card_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.status not in ("submitted", "uncertain"):
            raise ValueError("invalid manual CAT result")
        has_identity = (
            self.provider_order_no is not None and self.card_key is not None
        )
        if (self.status == "submitted") is not has_identity:
            raise ValueError("manual CAT result identity is inconsistent")


class ManualCatService:
    """Standalone, non-persistent, user-triggered CAT direct operation."""

    def __init__(self, queue: MinimalOrderQueue, provider: CatProvider) -> None:
        if not isinstance(queue, MinimalOrderQueue):
            raise TypeError("queue must be MinimalOrderQueue")
        self._provider = provider
        self._operation_lock = _operation_lock_for(queue)

    def submit_once(
        self,
        guard: PageAttemptGuard,
        request: ManualCatInput,
    ) -> ManualCatResult:
        if not isinstance(guard, PageAttemptGuard):
            raise TypeError("guard must be PageAttemptGuard")
        provider_request = _to_provider_request(request)
        if not self._operation_lock.acquire(blocking=False):
            raise CatDirectBusy("direct CAT operation is already running")
        try:
            # Consuming immediately before the external call makes every
            # ambiguous create result fail closed for this page attempt.
            guard.consume()
            try:
                created = self._provider.create_unlinked_direct(provider_request)
            except Exception:
                return ManualCatResult(status="uncertain")
            return ManualCatResult(
                status="submitted",
                provider_order_no=created.order_no,
                card_key=created.card_key,
            )
        finally:
            self._operation_lock.release()


def _to_provider_request(request: ManualCatInput) -> UnlinkedDirectCreateInput:
    if not isinstance(request, ManualCatInput):
        raise TypeError("request must be ManualCatInput")
    if request.category not in CATEGORIES:
        raise ValueError("unsupported category")
    if not isinstance(request.session_json, str) or not request.session_json:
        raise ValueError("Session JSON must be a non-empty string")
    try:
        session = json.loads(request.session_json)
    except (TypeError, ValueError):
        raise ValueError("Session JSON is invalid") from None
    if not isinstance(session, dict):
        raise ValueError("Session JSON must contain an object")
    user = session.get("user")
    account = session.get("account")
    access_token = session.get("accessToken")
    if not isinstance(user, dict):
        raise ValueError("Session user is required")
    email = user.get("email")
    if (
        not isinstance(email, str)
        or not email
        or email != email.strip()
    ):
        raise ValueError("Session email must be a non-empty trimmed string")
    if not isinstance(account, dict):
        raise ValueError("Session account is required")
    account_id = account.get("id")
    if (
        not isinstance(account_id, str)
        or not account_id
        or account_id != account_id.strip()
    ):
        raise ValueError("Session account.id must be a non-empty string")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("Session accessToken is required")
    if "sessionToken" in session and not isinstance(session["sessionToken"], str):
        raise ValueError("Session sessionToken must be a string when supplied")
    return UnlinkedDirectCreateInput(
        category=request.category,
        email=email,
        session_json=request.session_json,
        card_number=request.card_number,
        exp_month=request.exp_month,
        exp_year=request.exp_year,
        cvv=request.cvv,
    )


__all__ = [
    "ManualCatAttemptConsumed",
    "ManualCatError",
    "ManualCatInput",
    "ManualCatResult",
    "ManualCatService",
    "PageAttemptGuard",
]
