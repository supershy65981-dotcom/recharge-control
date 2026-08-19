"""In-process admin services for provider settings and manual CAT actions."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable, Optional, Protocol

from cat_direct import (
    CatDirectError,
    CatProviderProtocolError,
    CatProviderRejected,
    CatProviderUnavailable,
)
from minimal_credentials import (
    CatCredentials,
    CredentialStorageError,
    CredentialStorageUncertain,
    CredentialStatus,
    CredentialStore,
    WeComCredentials,
    YikaCredentials,
)
from minimal_yika import (
    YikaAuthenticationRejected,
    YikaPermissionRejected,
    YikaProtocolError,
    YikaRejected,
    YikaUncertain,
)


CAT_PLANS = ("plus", "pro_5x", "pro_20x")
_PAN = re.compile(r"[0-9]{12,19}")
_CVV = re.compile(r"[0-9]{3,4}")
_PROVIDER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class AdminIntegrationError(RuntimeError):
    """An admin operation failed without retaining submitted values."""


class YikaCredentialTestError(AdminIntegrationError):
    """A YIKA credential test failed with one stable, non-sensitive reason."""

    _REASONS = frozenset(
        (
            "authentication",
            "network",
            "permission",
            "protocol",
            "provider",
            "storage_failed",
            "storage_uncertain",
            "unavailable",
        )
    )

    def __init__(self, reason: str) -> None:
        if reason not in self._REASONS:
            reason = "unavailable"
        self.reason = reason
        super().__init__("YIKA credential test failed: " + reason)


class CatCredentialTestError(AdminIntegrationError):
    """A CAT credential test failed with one stable, non-sensitive reason."""

    _REASONS = frozenset(
        (
            "authentication",
            "network",
            "protocol",
            "rejected",
            "storage_failed",
            "storage_uncertain",
            "unavailable",
        )
    )

    def __init__(self, reason: str) -> None:
        if reason not in self._REASONS:
            reason = "unavailable"
        self.reason = reason
        super().__init__("CAT credential test failed: " + reason)


class ManualCatRejected(AdminIntegrationError):
    """CAT definitively rejected one explicit manual submission."""


class ManualCatUncertain(AdminIntegrationError):
    """The result of one explicit manual CAT submission is unknown."""


@dataclass(frozen=True, slots=True)
class CatPointsStatus:
    configured: bool
    enabled: bool
    points: Optional[int]
    stale: bool
    checked_at: Optional[str]


@dataclass(frozen=True, slots=True, repr=False)
class ManualCatRequest:
    session_json: str
    pan: str
    exp_month: int
    exp_year: int
    cvv: str
    plan: str

    def __post_init__(self) -> None:
        if type(self.session_json) is not str or not 1 <= len(self.session_json) <= 32_768:
            raise ValueError("Session JSON is invalid")
        try:
            session = json.loads(self.session_json)
        except json.JSONDecodeError:
            raise ValueError("Session JSON is invalid") from None
        if type(session) is not dict:
            raise ValueError("Session JSON is invalid")
        user = session.get("user")
        email = user.get("email") if type(user) is dict else None
        if type(email) is not str or not email.strip() or email != email.strip():
            raise ValueError("Session JSON is invalid")
        if type(session.get("accessToken")) is not str or not session["accessToken"]:
            raise ValueError("Session JSON is invalid")
        if type(self.pan) is not str or _PAN.fullmatch(self.pan) is None:
            raise ValueError("PAN is invalid")
        if type(self.exp_month) is not int or not 1 <= self.exp_month <= 12:
            raise ValueError("expiry month is invalid")
        if type(self.exp_year) is not int or not 2000 <= self.exp_year <= 9999:
            raise ValueError("expiry year is invalid")
        if type(self.cvv) is not str or _CVV.fullmatch(self.cvv) is None:
            raise ValueError("CVV is invalid")
        if self.plan not in CAT_PLANS:
            raise ValueError("CAT plan is invalid")

    @property
    def email(self) -> str:
        session = json.loads(self.session_json)
        return str(session["user"]["email"])


@dataclass(frozen=True, slots=True, repr=False)
class ManualCatResult:
    status: str
    provider_order_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.status not in ("submitted", "rejected", "uncertain"):
            raise ValueError("manual CAT status is invalid")
        if self.status == "submitted":
            if (
                type(self.provider_order_id) is not str
                or _PROVIDER_ID.fullmatch(self.provider_order_id) is None
            ):
                raise ValueError("manual CAT provider id is invalid")
        elif self.provider_order_id is not None:
            raise ValueError("manual CAT failure must not expose a provider id")


class ManualCatPort(Protocol):
    def submit_once(self, request: ManualCatRequest) -> ManualCatResult: ...


class DisabledManualCatPort:
    def submit_once(self, request: ManualCatRequest) -> ManualCatResult:
        if not isinstance(request, ManualCatRequest):
            raise ValueError("manual CAT request is invalid")
        raise ManualCatUncertain("manual CAT submission is disabled")


class IntegrationAdminService:
    """Test-before-save settings and non-persistent CAT status state."""

    def __init__(
        self,
        store: CredentialStore,
        *,
        test_yika: Callable[[YikaCredentials], None] | None = None,
        test_cat: Callable[[CatCredentials], int] | None = None,
        test_wecom: Callable[[WeComCredentials], None] | None = None,
        manual_cat: ManualCatPort | None = None,
        cat_write_enabled: bool = False,
        now: Callable[[], str] | None = None,
    ) -> None:
        if not isinstance(store, CredentialStore):
            raise TypeError("credential store is required")
        for callback in (test_yika, test_cat, test_wecom):
            if callback is not None and not callable(callback):
                raise TypeError("credential tester is invalid")
        if type(cat_write_enabled) is not bool:
            raise TypeError("CAT write gate must be boolean")
        self._store = store
        self._test_yika = test_yika
        self._test_cat = test_cat
        self._test_wecom = test_wecom
        self._manual_cat = manual_cat or DisabledManualCatPort()
        self._cat_write_enabled = cat_write_enabled
        self._now = now or self._utc_now
        self._cat_points: Optional[int] = None
        self._cat_checked_at: Optional[str] = None
        self._cat_stale = False

    def credential_status(self, kind: str) -> CredentialStatus:
        return self._store.status(kind)

    def test_and_save_yika(self, key_id: str, secret: str) -> CredentialStatus:
        candidate = YikaCredentials(key_id, secret, enabled=False)
        self._run_yika_test(self._test_yika, candidate)
        try:
            previous = self._store.load("yika")
            enabled = False if previous is None else previous.enabled
            return self._store.save("yika", replace(candidate, enabled=enabled))
        except CredentialStorageUncertain:
            raise YikaCredentialTestError("storage_uncertain") from None
        except CredentialStorageError:
            raise YikaCredentialTestError("storage_failed") from None

    def test_and_save_cat(self, api_key: str) -> CredentialStatus:
        candidate = CatCredentials(api_key, enabled=False)
        points = self._run_points_test(candidate)
        try:
            previous = self._store.load("cat")
            enabled = False if previous is None else previous.enabled
            status = self._store.save("cat", replace(candidate, enabled=enabled))
        except CredentialStorageUncertain:
            raise CatCredentialTestError("storage_uncertain") from None
        except CredentialStorageError:
            raise CatCredentialTestError("storage_failed") from None
        self._record_points(points)
        return status

    def test_and_save_wecom(
        self,
        corp_id: str,
        agent_id: str,
        secret: str,
        recipient: str,
        proxy_host: str = "",
        proxy_port: int = 0,
    ) -> CredentialStatus:
        test_document = WeComCredentials(
            corp_id,
            agent_id,
            secret,
            recipient,
            proxy_host,
            proxy_port,
            enabled=True,
        )
        self._run_test(self._test_wecom, test_document, "WeCom test send failed")
        previous = self._store.load("wecom")
        enabled = False if previous is None else previous.enabled
        return self._store.save(
            "wecom", replace(test_document, enabled=enabled)
        )

    def set_enabled(self, kind: str, enabled: bool) -> CredentialStatus:
        return self._store.set_enabled(kind, enabled)

    def cat_points(self) -> CatPointsStatus:
        configured = self._store.status("cat")
        return CatPointsStatus(
            configured.configured,
            configured.enabled,
            self._cat_points,
            self._cat_stale,
            self._cat_checked_at,
        )

    def refresh_cat_points(self) -> CatPointsStatus:
        document = self._store.load("cat")
        if not isinstance(document, CatCredentials):
            raise AdminIntegrationError("CAT credential is not configured")
        try:
            points = self._run_points_test(document)
        except AdminIntegrationError:
            self._cat_stale = True
            return self.cat_points()
        self._record_points(points)
        return self.cat_points()

    def submit_manual_cat(self, request: ManualCatRequest) -> ManualCatResult:
        if not isinstance(request, ManualCatRequest):
            raise AdminIntegrationError("manual CAT request is invalid")
        if not self._cat_write_enabled:
            raise AdminIntegrationError("manual CAT submission is disabled")
        try:
            result = self._manual_cat.submit_once(request)
        except ManualCatRejected:
            return ManualCatResult("rejected")
        except ManualCatUncertain:
            return ManualCatResult("uncertain")
        except Exception:
            raise AdminIntegrationError("manual CAT submission failed") from None
        if not isinstance(result, ManualCatResult):
            raise AdminIntegrationError("manual CAT submission failed")
        return result

    @staticmethod
    def _run_test(callback, document, message: str) -> None:
        if callback is None:
            raise AdminIntegrationError(message)
        try:
            callback(document)
        except Exception:
            raise AdminIntegrationError(message) from None

    @staticmethod
    def _run_yika_test(callback, document: YikaCredentials) -> None:
        if callback is None:
            raise YikaCredentialTestError("unavailable")
        try:
            callback(document)
        except YikaCredentialTestError:
            raise
        except YikaAuthenticationRejected:
            raise YikaCredentialTestError("authentication") from None
        except YikaPermissionRejected:
            raise YikaCredentialTestError("permission") from None
        except YikaUncertain:
            raise YikaCredentialTestError("network") from None
        except YikaRejected:
            raise YikaCredentialTestError("provider") from None
        except YikaProtocolError:
            raise YikaCredentialTestError("protocol") from None
        except (ConnectionError, TimeoutError, OSError):
            raise YikaCredentialTestError("network") from None
        except Exception:
            raise YikaCredentialTestError("unavailable") from None

    def _run_points_test(self, document: CatCredentials) -> int:
        if self._test_cat is None:
            raise CatCredentialTestError("unavailable")
        try:
            points = self._test_cat(document)
        except CatCredentialTestError:
            raise
        except CatProviderRejected as exc:
            reason = (
                "authentication"
                if exc.http_status in (401, 403)
                or exc.business_code in (401, 403)
                else "rejected"
            )
            raise CatCredentialTestError(reason) from None
        except CatProviderUnavailable:
            raise CatCredentialTestError("network") from None
        except CatProviderProtocolError:
            raise CatCredentialTestError("protocol") from None
        except (ConnectionError, TimeoutError, OSError):
            raise CatCredentialTestError("network") from None
        except CatDirectError:
            raise CatCredentialTestError("unavailable") from None
        except Exception:
            raise CatCredentialTestError("unavailable") from None
        if type(points) is not int or points < 0:
            raise CatCredentialTestError("protocol")
        return points

    def _record_points(self, points: int) -> None:
        self._cat_points = points
        self._cat_checked_at = self._now()
        self._cat_stale = False

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )


__all__ = [
    "AdminIntegrationError",
    "CAT_PLANS",
    "CatCredentialTestError",
    "CatPointsStatus",
    "DisabledManualCatPort",
    "IntegrationAdminService",
    "ManualCatPort",
    "ManualCatRejected",
    "ManualCatRequest",
    "ManualCatResult",
    "ManualCatUncertain",
    "YikaCredentialTestError",
]
