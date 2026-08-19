"""Authenticated loopback-only JSON facade for the public recharge frontend.

This adapter owns no database and no proof store.  It delegates preview/final
submission to the same in-process customer bridge used by the SSR flow and
delegates lookup to the same CDK-bound customer-order projection.
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from typing import Mapping, Protocol

from application import (
    CustomerSessionInvalid,
    CustomerSessionPreview,
    CustomerSessionUnavailable,
    SYSTEM_MAINTENANCE_PUBLIC_MESSAGE,
)


INTERNAL_CUSTOMER_API_PREFIX = "/internal/customer/v1"
MAX_JSON_BODY_BYTES = 65_536
_LOOPBACK_ADDRESSES = frozenset(("127.0.0.1", "::1"))
_JSON_HEADERS = (
    ("Content-Type", "application/json; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
)
_STATUS_TEXT = {
    200: "200 OK",
    400: "400 Bad Request",
    401: "401 Unauthorized",
    404: "404 Not Found",
    405: "405 Method Not Allowed",
    409: "409 Conflict",
    413: "413 Content Too Large",
    503: "503 Service Unavailable",
}


class SubmissionChannel(Protocol):
    def is_enabled(self) -> bool: ...


class SessionService(Protocol):
    def preview(self, cdk: str, session_json: str) -> CustomerSessionPreview: ...

    def submit(self, proof: str) -> None: ...


class CdkLookup(Protocol):
    def resolve_customer_code(self, raw_code: str) -> object: ...


class CustomerOrders(Protocol):
    def lookup(self, raw_cdk: str) -> object: ...


@dataclass(frozen=True, slots=True)
class InternalJsonResponse:
    status: int
    payload: Mapping[str, object]


class InternalCustomerApi:
    """Strict JSON methods shared by the WSGI route and synthetic tests."""

    def __init__(
        self,
        *,
        token: str,
        channel: SubmissionChannel,
        session: SessionService,
        cdks: CdkLookup,
        customer_orders: CustomerOrders,
    ) -> None:
        if (
            type(token) is not str
            or not token.isascii()
            or not 32 <= len(token) <= 512
            or any(ord(character) < 33 or ord(character) > 126 for character in token)
        ):
            raise ValueError("internal customer API token is invalid")
        for port, methods in (
            (channel, ("is_enabled",)),
            (session, ("preview", "submit")),
            (cdks, ("resolve_customer_code",)),
            (customer_orders, ("lookup",)),
        ):
            if any(not callable(getattr(port, method, None)) for method in methods):
                raise TypeError("internal customer API port is invalid")
        self._token = token.encode("ascii")
        self._channel = channel
        self._session = session
        self._cdks = cdks
        self._customer_orders = customer_orders

    def authorize(self, environ: Mapping[str, object]) -> bool:
        if environ.get("REMOTE_ADDR") not in _LOOPBACK_ADDRESSES:
            return False
        header = environ.get("HTTP_AUTHORIZATION")
        if type(header) is not str or len(header) > 1024:
            return False
        scheme, separator, supplied = header.partition(" ")
        if not separator or scheme.casefold() != "bearer" or not supplied.isascii():
            return False
        return hmac.compare_digest(supplied.encode("ascii"), self._token)

    def status(self) -> InternalJsonResponse:
        enabled = self._submission_enabled()
        return InternalJsonResponse(
            200,
            {
                "ok": True,
                "submissions_enabled": enabled,
                "status": "open" if enabled else "closed",
                "message": "当前可以提交 CDK" if enabled else SYSTEM_MAINTENANCE_PUBLIC_MESSAGE,
            },
        )

    def precheck(self, document: object) -> InternalJsonResponse:
        closed = self._closed_response()
        if closed is not None:
            return closed
        try:
            values = _exact_document(document, ("code",))
            code = _bounded_text(values["code"], "code", maximum=256)
        except ValueError:
            return InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
        unused = False
        try:
            lookup = self._cdks.resolve_customer_code(code)
            consumed = getattr(lookup, "is_consumed", None)
            unused = type(consumed) is bool and not consumed
        except Exception:
            # Unknown, invalid and non-issued values intentionally collapse to
            # the same non-sensitive answer.
            unused = False
        return InternalJsonResponse(200, {"ok": True, "unused": unused})

    def preview(self, document: object) -> InternalJsonResponse:
        closed = self._closed_response()
        if closed is not None:
            return closed
        try:
            values = _exact_document(document, ("code", "session_json"))
            code = _bounded_text(values["code"], "code", maximum=256)
            session_json = _session_text(values["session_json"])
            preview = self._session.preview(code, session_json)
            if not isinstance(preview, CustomerSessionPreview):
                raise CustomerSessionUnavailable("preview contract is invalid")
        except (ValueError, CustomerSessionInvalid):
            return InternalJsonResponse(
                400,
                {"ok": False, "message": "Session JSON 错误，请重新提交。"},
            )
        except Exception:
            return InternalJsonResponse(
                503,
                {"ok": False, "message": "暂时无法校验 Session，请稍后重试。"},
            )
        return InternalJsonResponse(
            200,
            {
                "ok": True,
                "account_name": preview.account_name,
                "email": preview.email,
                "account_plan": preview.plan,
                "validation_token": (
                    preview.proof if preview.canonical_free else ""
                ),
                "expires_at": preview.expires_at,
                "can_submit": preview.canonical_free,
            },
        )

    def submit(self, document: object) -> InternalJsonResponse:
        closed = self._closed_response()
        if closed is not None:
            return closed
        try:
            values = _exact_document(document, ("validation_token",))
            proof = _bounded_text(
                values["validation_token"], "validation_token", maximum=2048
            )
        except ValueError:
            return InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
        try:
            self._session.submit(proof)
        except Exception:
            return InternalJsonResponse(
                409,
                {"ok": False, "message": "提交凭证无效或已失效"},
            )
        return InternalJsonResponse(
            200,
            {"ok": True, "status": "submitted", "message": "订单已提交"},
        )

    def query(self, document: object) -> InternalJsonResponse:
        try:
            values = _exact_document(document, ("code",))
            code = _bounded_text(values["code"], "code", maximum=256)
        except ValueError:
            return InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
        try:
            view = self._customer_orders.lookup(code)
            found = getattr(view, "found", None)
            if type(found) is not bool:
                raise ValueError("query contract is invalid")
        except Exception:
            return InternalJsonResponse(
                503, {"ok": False, "message": "查询服务暂时不可用"}
            )
        if not found:
            return InternalJsonResponse(200, _not_found_payload())
        try:
            payload = {
                "ok": True,
                "found": True,
                "status": _bounded_text(getattr(view, "status"), "status", maximum=64),
                "status_label": _bounded_text(
                    getattr(view, "status_label"), "status_label", maximum=128
                ),
                "message": _bounded_text(getattr(view, "message"), "message", maximum=512),
                "email": _bounded_text(getattr(view, "email"), "email", maximum=512),
                "account_plan": _bounded_text(
                    getattr(view, "plan"), "account_plan", maximum=128
                ),
            }
        except ValueError:
            return InternalJsonResponse(
                503, {"ok": False, "message": "查询服务暂时不可用"}
            )
        return InternalJsonResponse(200, payload)

    def _submission_enabled(self) -> bool:
        try:
            enabled = self._channel.is_enabled()
        except Exception:
            return False
        return enabled if type(enabled) is bool else False

    def _closed_response(self) -> InternalJsonResponse | None:
        if self._submission_enabled():
            return None
        return InternalJsonResponse(
            503,
            {"ok": False, "closed": True, "message": SYSTEM_MAINTENANCE_PUBLIC_MESSAGE},
        )


class InternalCustomerApiWsgi:
    """Expose the facade without accepting any public or unauthenticated call."""

    def __init__(self, api: InternalCustomerApi) -> None:
        if not isinstance(api, InternalCustomerApi):
            raise TypeError("internal customer API is required")
        self._api = api

    def __call__(self, environ: dict, start_response):
        path = environ.get("PATH_INFO")
        if type(path) is not str or not path.startswith(INTERNAL_CUSTOMER_API_PREFIX + "/"):
            return _send(start_response, InternalJsonResponse(404, {"ok": False, "message": "不存在"}))
        if not self._api.authorize(environ):
            return _send(start_response, InternalJsonResponse(401, {"ok": False, "message": "未授权"}))
        if environ.get("QUERY_STRING") not in ("", None):
            return _send(start_response, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"}))

        method = str(environ.get("REQUEST_METHOD", "")).upper()
        route = path[len(INTERNAL_CUSTOMER_API_PREFIX) :]
        if route == "/status":
            if method != "GET":
                return _send(start_response, InternalJsonResponse(405, {"ok": False, "message": "请求方法无效"}))
            if _declared_length(environ) != 0:
                return _send(start_response, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"}))
            return _send(start_response, self._api.status())

        handler = {
            "/precheck": self._api.precheck,
            "/preview": self._api.preview,
            "/submit": self._api.submit,
            "/query": self._api.query,
        }.get(route)
        if handler is None:
            return _send(start_response, InternalJsonResponse(404, {"ok": False, "message": "不存在"}))
        if method != "POST":
            return _send(start_response, InternalJsonResponse(405, {"ok": False, "message": "请求方法无效"}))
        document, error = _read_json(environ)
        if error is not None:
            return _send(start_response, error)
        return _send(start_response, handler(document))


def _read_json(environ: Mapping[str, object]) -> tuple[object, InternalJsonResponse | None]:
    content_type = environ.get("CONTENT_TYPE")
    if type(content_type) is not str or content_type.split(";", 1)[0].strip().casefold() != "application/json":
        return None, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
    length = _declared_length(environ)
    if length is None:
        return None, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
    if length > MAX_JSON_BODY_BYTES:
        return None, InternalJsonResponse(413, {"ok": False, "message": "请求内容过大"})
    if length == 0:
        return None, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
    stream = environ.get("wsgi.input")
    if not hasattr(stream, "read"):
        return None, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
    try:
        body = stream.read(length)
        if not isinstance(body, bytes) or len(body) != length:
            raise ValueError
        document = json.loads(body.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, InternalJsonResponse(400, {"ok": False, "message": "请求内容无效"})
    return document, None


def _declared_length(environ: Mapping[str, object]) -> int | None:
    value = environ.get("CONTENT_LENGTH")
    if value in (None, ""):
        return 0
    if type(value) is not str or not value.isascii() or not value.isdecimal():
        return None
    return int(value)


def _exact_document(document: object, names: tuple[str, ...]) -> Mapping[str, object]:
    if type(document) is not dict or frozenset(document) != frozenset(names):
        raise ValueError("JSON fields are invalid")
    return document


def _bounded_text(value: object, name: str, *, maximum: int) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{name} is invalid")
    if len(value.encode("utf-8")) > maximum or any(ord(character) < 32 for character in value):
        raise ValueError(f"{name} is invalid")
    return value


def _session_text(value: object) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError("session_json is invalid")
    if len(value.encode("utf-8")) > MAX_JSON_BODY_BYTES:
        raise ValueError("session_json is invalid")
    if any(ord(character) < 32 and character not in ("\t", "\r", "\n") for character in value):
        raise ValueError("session_json is invalid")
    return value


def _not_found_payload() -> Mapping[str, object]:
    return {
        "ok": True,
        "found": False,
        "status": "not_found",
        "status_label": "无效",
        "message": "CDK不存在或已失效",
        "email": "",
        "account_plan": "",
    }


def _send(start_response, response: InternalJsonResponse):
    body = json.dumps(
        dict(response.payload),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    headers = [*_JSON_HEADERS, ("Content-Length", str(len(body)))]
    start_response(_STATUS_TEXT.get(response.status, f"{response.status} Response"), headers)
    return [body]


__all__ = [
    "INTERNAL_CUSTOMER_API_PREFIX",
    "InternalCustomerApi",
    "InternalCustomerApiWsgi",
    "InternalJsonResponse",
    "MAX_JSON_BODY_BYTES",
]
