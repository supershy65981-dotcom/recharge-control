"""Closed-by-default WSGI shell for customer and management SSR routes.

The application owns no database connection. Customer preview and final
submission are explicit injected ports so owner 04 cannot partially write the
separate owner 01 and owner 03 databases.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import html
import io
import re
from dataclasses import dataclass, field
from typing import Callable, Mapping, Protocol, Sequence
from urllib.parse import parse_qs, urlsplit


StartResponse = Callable[..., object]
WsgiApplication = Callable[[dict, StartResponse], Sequence[bytes]]
MAX_BODY_BYTES = 65_536
INVALID_SESSION_PUBLIC_MESSAGE = "Session JSON 码错误，请重新提交。"
SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE = "暂时无法校验 Session，请稍后重试。"
SYSTEM_MAINTENANCE_PUBLIC_MESSAGE = "系统维护中"
_PROOF_RE = re.compile(r"[A-Za-z0-9._~-]{32,2048}\Z", re.ASCII)
_SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
    ("X-Frame-Options", "DENY"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; "
        "script-src 'sha256-W9HiGeOWdFm+Mk2ngASHoPnUhYgprCuM+BjCF85T7UU='; "
        "connect-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    ),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
)
_SECURITY_HEADER_NAMES = frozenset(name.casefold() for name, _ in _SECURITY_HEADERS)
_STATUS_TEXT = {
    200: "200 OK",
    400: "400 Bad Request",
    401: "401 Unauthorized",
    403: "403 Forbidden",
    404: "404 Not Found",
    405: "405 Method Not Allowed",
    409: "409 Conflict",
    413: "413 Content Too Large",
    503: "503 Service Unavailable",
}


class CustomerSessionError(RuntimeError):
    """Value-free base error for customer Session operations."""


class CustomerSessionUnavailable(CustomerSessionError):
    """The read-only preview service is unavailable or returned invalid data."""


class CustomerSessionInvalid(CustomerSessionError):
    """The submitted Session is locally invalid or explicitly rejected."""


class CustomerSubmissionUnavailable(CustomerSessionError):
    """The formal owner 01/03 atomic submission port is unavailable."""


def _safe_text(value: object, field_name: str, *, limit: int = 512) -> str:
    if type(value) is not str or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    if len(value) > limit or any(ord(character) < 32 for character in value):
        raise ValueError(f"{field_name} is invalid")
    return value


def _opaque_proof(value: object) -> str:
    if type(value) is not str or _PROOF_RE.fullmatch(value) is None:
        raise ValueError("proof is invalid")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class CustomerSessionPreview:
    """Non-sensitive subscription profile plus an opaque ten-minute proof."""

    account_name: str
    email: str
    plan: str
    proof: str = field(repr=False)
    expires_at: str
    canonical_free: bool

    def __post_init__(self) -> None:
        _safe_text(self.account_name, "account_name")
        email = _safe_text(self.email, "email")
        if "@" not in email:
            raise ValueError("email is invalid")
        _safe_text(self.plan, "plan", limit=128)
        _opaque_proof(self.proof)
        _safe_text(self.expires_at, "expires_at", limit=128)
        if type(self.canonical_free) is not bool:
            raise TypeError("canonical_free must be boolean")
        if self.canonical_free and self.plan != "Free":
            raise ValueError("canonical Free preview must use the exact Free plan")


class CustomerSessionService(Protocol):
    """Read-only CDK precheck and subscription-profile preview boundary."""

    def preview(self, cdk: str, session_json: str) -> CustomerSessionPreview: ...


class CustomerSubmissionPort(Protocol):
    """Formal owner 01/03 atomic consume-and-create boundary."""

    def submit(self, proof: str) -> None: ...


class SubmissionChannelPort(Protocol):
    """Read-only request-time state shared with the administrator toggle."""

    def is_enabled(self) -> bool: ...


class DisabledCustomerSessionService:
    """Default preview slot; performs no I/O and exposes no input values."""

    def preview(self, _cdk: str, _session_json: str) -> CustomerSessionPreview:
        raise CustomerSessionUnavailable("customer Session preview is disabled")


class DisabledCustomerSubmissionPort:
    """Default final-submit slot until owner 01/03 freeze an atomic contract."""

    def submit(self, _proof: str) -> None:
        raise CustomerSubmissionUnavailable("customer submission is disabled")


class EnabledSubmissionChannel:
    """Compatibility default used until the persisted channel is injected."""

    def is_enabled(self) -> bool:
        return True


def _canonical_https_origin(value: object, *, allow_resource: bool) -> str | None:
    if type(value) is not str or not value or len(value) > 2048:
        return None
    if any(character in value for character in ("\r", "\n", "\t", " ")):
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme.casefold() != "https" or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return None
    if not allow_resource and (parsed.path not in ("", "/") or parsed.query):
        return None
    host = parsed.hostname.casefold().rstrip(".")
    if not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != 443:
        netloc = f"{netloc}:{port}"
    return f"https://{netloc}"


def is_trusted_post_origin(environ: object, trusted_origin: object) -> bool:
    """Validate one browser-supplied POST origin against the configured origin."""

    if not isinstance(environ, Mapping):
        return False
    expected = _canonical_https_origin(trusted_origin, allow_resource=False)
    if (
        expected is None
        or type(trusted_origin) is not str
        or not hmac.compare_digest(expected, trusted_origin)
        or str(environ.get("REQUEST_METHOD", "")).upper() != "POST"
    ):
        return False
    if "HTTP_ORIGIN" in environ:
        supplied = _canonical_https_origin(
            environ.get("HTTP_ORIGIN"), allow_resource=False
        )
    elif "HTTP_REFERER" in environ:
        supplied = _canonical_https_origin(
            environ.get("HTTP_REFERER"), allow_resource=True
        )
    else:
        return False
    return supplied is not None and hmac.compare_digest(supplied, expected)


@dataclass(frozen=True, slots=True)
class SecuritySettings:
    """Console Basic credentials and the sole accepted browser origin."""

    trusted_origin: str | None = None
    admin_username: str | None = None
    admin_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        supplied = (self.admin_username is not None, self.admin_token is not None)
        if supplied[0] != supplied[1]:
            raise ValueError("admin username and token must be supplied together")
        if self.admin_username is not None:
            username = self.admin_username
            token = self.admin_token
            if (
                type(username) is not str
                or not username.isascii()
                or ":" in username
                or not 1 <= len(username) <= 128
                or any(ord(character) < 33 or ord(character) > 126 for character in username)
            ):
                raise ValueError("admin username is invalid")
            if (
                type(token) is not str
                or not token.isascii()
                or not 32 <= len(token) <= 512
                or any(ord(character) < 33 or ord(character) > 126 for character in token)
            ):
                raise ValueError("admin token is invalid")
        if self.trusted_origin is not None:
            canonical = _canonical_https_origin(
                self.trusted_origin, allow_resource=False
            )
            if canonical is None or canonical != self.trusted_origin:
                raise ValueError("trusted_origin must be one canonical HTTPS origin")


class RequestSecurity:
    def __init__(self, settings: SecuritySettings) -> None:
        self._origin = settings.trusted_origin
        self._username = (
            None
            if settings.admin_username is None
            else settings.admin_username.encode("ascii")
        )
        self._token = (
            None if settings.admin_token is None else settings.admin_token.encode("ascii")
        )

    def authorize_console(self, environ: Mapping[str, object]) -> bool:
        if self._username is None or self._token is None:
            return False
        header = environ.get("HTTP_AUTHORIZATION")
        if type(header) is not str or len(header) > 4096:
            return False
        scheme, separator, payload = header.partition(" ")
        if not separator or scheme.casefold() != "basic" or not payload:
            return False
        try:
            decoded = base64.b64decode(payload.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError):
            return False
        username, delimiter, token = decoded.partition(b":")
        return bool(
            delimiter
            and hmac.compare_digest(username, self._username)
            and hmac.compare_digest(token, self._token)
        )

    def verify_post_origin(self, environ: Mapping[str, object]) -> bool:
        return is_trusted_post_origin(environ, self._origin)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    content_type: str
    body: bytes
    extra_headers: tuple[tuple[str, str], ...] = ()

    @classmethod
    def text(
        cls, status: int, body: str, *, content_type: str = "text/plain; charset=utf-8"
    ) -> "HttpResponse":
        return cls(status, content_type, body.encode("utf-8"))


class CustomerSessionController:
    """Three-step SSR flow; only the final proof reaches a write-capable port."""

    def __init__(
        self,
        service: CustomerSessionService,
        submission: CustomerSubmissionPort,
        channel: SubmissionChannelPort | None = None,
    ) -> None:
        self._service = service
        self._submission = submission
        self._channel = (
            EnabledSubmissionChannel() if channel is None else channel
        )

    def submission_enabled(self) -> bool:
        try:
            enabled = self._channel.is_enabled()
        except Exception:
            return False
        return enabled if type(enabled) is bool else False

    @classmethod
    def maintenance_response(cls) -> HttpResponse:
        return cls._page(
            SYSTEM_MAINTENANCE_PUBLIC_MESSAGE,
            status=503,
            submitted=True,
        )

    def handle(self, method: str, query: str, body: bytes) -> HttpResponse:
        if not self.submission_enabled():
            return self.maintenance_response()
        return self._handle_enabled(method, query, body)

    def _handle_enabled(
        self,
        method: str,
        query: str,
        body: bytes,
    ) -> HttpResponse:
        if query:
            return self._page("请求地址无效", status=400)
        if method == "GET":
            if body:
                return self._page("请求内容无效", status=400)
            return self._page("")
        if method != "POST":
            return HttpResponse.text(405, "请求方法无效")
        try:
            fields = self._parse_form(body)
        except ValueError:
            return self._page("提交内容无效", status=400)
        action = fields.get("action")
        if action == "preview":
            return self._preview(fields)
        if action == "final":
            return self._final(fields)
        return self._page("提交内容无效", status=400)

    def _preview(self, fields: Mapping[str, str]) -> HttpResponse:
        if set(fields) != {"action", "cdk", "session_json"}:
            return self._page("提交内容无效", status=400)
        cdk = fields["cdk"].strip()
        session_json = fields["session_json"]
        if not cdk or len(cdk) > 256 or any(ord(character) < 32 for character in cdk):
            return self._page("CDK 无效", status=400)
        if not session_json or len(session_json.encode("utf-8")) > MAX_BODY_BYTES:
            return self._page(INVALID_SESSION_PUBLIC_MESSAGE, status=400)
        try:
            preview = self._service.preview(cdk, session_json)
            if not isinstance(preview, CustomerSessionPreview):
                raise CustomerSessionUnavailable("preview contract is invalid")
        except CustomerSessionInvalid:
            return self._page(INVALID_SESSION_PUBLIC_MESSAGE, status=400)
        except Exception:
            return self._page(
                SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE,
                status=503,
            )
        return self._preview_page(preview)

    def _final(self, fields: Mapping[str, str]) -> HttpResponse:
        if set(fields) != {"action", "proof"}:
            return self._page("最终提交只接受有效凭证", status=400)
        try:
            proof = _opaque_proof(fields["proof"])
            self._submission.submit(proof)
        except Exception:
            return self._page("提交端口尚未开放或凭证已失效", status=503)
        return self._page(
            "订单已提交，可使用原 CDK 查询处理状态", submitted=True
        )

    @staticmethod
    def _parse_form(body: bytes) -> dict[str, str]:
        try:
            text = body.decode("utf-8", errors="strict")
            parsed = parse_qs(
                text,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=3,
            )
        except (UnicodeDecodeError, ValueError):
            raise ValueError("invalid form") from None
        if any(len(values) != 1 for values in parsed.values()):
            raise ValueError("repeated form field")
        return {name: values[0] for name, values in parsed.items()}

    def _preview_page(self, preview: CustomerSessionPreview) -> HttpResponse:
        profile = f"""
<section class="profile" aria-labelledby="profile-title">
  <h2 id="profile-title">账户预览</h2>
  <dl>
    <dt>账户名称</dt><dd>{html.escape(preview.account_name)}</dd>
    <dt>邮箱</dt><dd>{html.escape(preview.email)}</dd>
    <dt>当前方案</dt><dd>{html.escape(preview.plan)}</dd>
    <dt>凭证有效至</dt><dd>{html.escape(preview.expires_at)}</dd>
  </dl>
</section>"""
        if preview.canonical_free:
            action = f"""
<form method="post" action="/customer/session" class="final-form">
  <input type="hidden" name="action" value="final">
  <input type="hidden" name="proof" value="{html.escape(preview.proof, quote=True)}">
  <button type="submit">确认提交</button>
</form>"""
        else:
            action = (
                '<p class="notice" role="status">当前账户不是标准 Free 方案，'
                "请联系人工支持。</p>"
            )
        return self._page("", content=profile + action)

    @classmethod
    def _page(
        cls,
        message: str,
        *,
        status: int = 200,
        content: str = "",
        submitted: bool = False,
    ) -> HttpResponse:
        notice = (
            f'<p class="notice" role="alert">{html.escape(message)}</p>'
            if message
            else ""
        )
        form = "" if submitted else """
<form method="post" action="/customer/session" autocomplete="off" class="input-form">
  <input type="hidden" name="action" value="preview">
  <label>CDK<input name="cdk" maxlength="256" required spellcheck="false"></label>
  <label>Session JSON<textarea name="session_json" rows="8" required spellcheck="false"></textarea></label>
  <button type="submit">预览账户</button>
</form>"""
        page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>客户 Session</title>
<style>
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; max-width: 100%; overflow-x: hidden; }}
body {{ background: #f3f5f7; color: #17212b; font-family: "Microsoft YaHei", Arial, sans-serif; }}
header {{ min-height: 56px; padding: 0 20px; display: flex; align-items: center; justify-content: space-between; background: #16232e; color: #fff; }}
header strong {{ font-size: 17px; letter-spacing: 0; }}
header a {{ color: #d7e8f6; text-decoration: none; }}
main {{ width: min(680px, 100%); margin: 0 auto; padding: 28px 16px 48px; }}
h1 {{ margin: 0; font-size: 25px; letter-spacing: 0; }}
h2 {{ margin: 0 0 14px; font-size: 18px; letter-spacing: 0; }}
.lead {{ margin: 7px 0 0; color: #5c6873; }}
form, .profile {{ margin-top: 20px; padding: 18px; border: 1px solid #d4dbe1; background: #fff; }}
label {{ display: grid; gap: 7px; margin-bottom: 14px; font-weight: 600; }}
input, textarea, button {{ width: 100%; border: 1px solid #aeb9c3; border-radius: 4px; padding: 9px 10px; font: inherit; letter-spacing: 0; }}
textarea {{ resize: vertical; min-height: 150px; font-family: Consolas, monospace; font-weight: 400; }}
button {{ min-height: 42px; border-color: #1769a6; background: #1769a6; color: #fff; cursor: pointer; }}
.notice {{ margin: 18px 0 0; padding: 11px 12px; border-left: 3px solid #b8860b; background: #fff7d6; color: #574713; overflow-wrap: anywhere; }}
dl {{ display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 9px 18px; margin: 0; }}
dt {{ color: #66727d; }} dd {{ margin: 0; overflow-wrap: anywhere; }}
.final-form {{ margin-top: 12px; }}
@media (max-width: 480px) {{
  header {{ padding: 0 14px; }} main {{ padding: 22px 12px 36px; }}
  form, .profile {{ padding: 14px; }} dl {{ grid-template-columns: 1fr; gap: 4px; }}
  dd {{ margin-bottom: 7px; }}
}}
</style></head>
<body><header><strong>订阅处理</strong><a href="/customer/order">查询订单</a></header><main>
<h1>客户 Session</h1><p class="lead">账户资料预览</p>{notice}{form}{content}
</main></body></html>"""
        return HttpResponse.text(status, page, content_type="text/html; charset=utf-8")


class ClosedInjectedApplication:
    """Default route target for integration points that have not been injected."""

    def __call__(self, _environ: dict, start_response: StartResponse):
        response = HttpResponse.text(503, "服务端口尚未配置")
        return _send(response, start_response)


class SingleLayerApplication:
    """Single WSGI router with no database, provider, scheduler, or logger."""

    def __init__(
        self,
        session: CustomerSessionController,
        *,
        customer_order: WsgiApplication,
        unified_console: WsgiApplication,
        internal_customer_api: WsgiApplication,
        security: RequestSecurity,
    ) -> None:
        self._session = session
        self._customer_order = customer_order
        self._unified_console = unified_console
        self._internal_customer_api = internal_customer_api
        self._security = security

    def __call__(self, environ: dict, start_response: StartResponse):
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        path = str(environ.get("PATH_INFO", ""))
        query = str(environ.get("QUERY_STRING", ""))

        if path == "/health" and method == "GET":
            return _send(
                HttpResponse.text(
                    200,
                    '{"status":"ok"}',
                    content_type="application/json; charset=utf-8",
                ),
                start_response,
            )

        if path == "/customer/order":
            if method == "POST" and not self._security.verify_post_origin(environ):
                return _send(HttpResponse.text(403, "同源校验失败"), start_response)
            return _delegate(self._customer_order, environ, start_response)

        if path == "/customer/session":
            if not self._session.submission_enabled():
                return _send(
                    self._session.maintenance_response(),
                    start_response,
                )
            if method == "POST" and not self._security.verify_post_origin(environ):
                return _send(HttpResponse.text(403, "同源校验失败"), start_response)
            body, error = _read_body(environ)
            if error is not None:
                return _send(error, start_response)
            try:
                response = self._session._handle_enabled(method, query, body)
            except Exception:
                response = HttpResponse.text(503, "服务暂时不可用")
            return _send(response, start_response)

        if path.startswith("/internal/customer/v1/"):
            return _delegate(self._internal_customer_api, environ, start_response)

        if path == "/console" or path.startswith("/console/"):
            if not self._security.authorize_console(environ):
                return _send(
                    HttpResponse.text(
                        401,
                        "Console authorization required",
                    ),
                    start_response,
                    extra_headers=(("WWW-Authenticate", 'Basic realm="recharge-control", charset="UTF-8"'),),
                )
            if method == "POST" and not self._security.verify_post_origin(environ):
                return _send(HttpResponse.text(403, "同源校验失败"), start_response)
            return _delegate(self._unified_console, environ, start_response)

        return _send(HttpResponse.text(404, "页面不存在"), start_response)


def _read_body(environ: Mapping[str, object]) -> tuple[bytes, HttpResponse | None]:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        length = -1
    if length < 0 or length > MAX_BODY_BYTES:
        return b"", HttpResponse.text(413, "请求内容过大")
    stream = environ.get("wsgi.input")
    if length == 0 or stream is None:
        return b"", None
    try:
        body = stream.read(length)
    except Exception:
        return b"", HttpResponse.text(400, "请求内容无效")
    if not isinstance(body, bytes) or len(body) != length:
        return b"", HttpResponse.text(400, "请求内容无效")
    return body, None


def _secured_headers(
    headers: Sequence[tuple[str, str]],
    extra_headers: Sequence[tuple[str, str]] = (),
) -> list[tuple[str, str]]:
    clean = [
        (str(name), str(value))
        for name, value in headers
        if str(name).casefold() not in _SECURITY_HEADER_NAMES
    ]
    clean.extend(_SECURITY_HEADERS)
    clean.extend((str(name), str(value)) for name, value in extra_headers)
    return clean


def _send(
    response: HttpResponse,
    start_response: StartResponse,
    *,
    extra_headers: Sequence[tuple[str, str]] = (),
):
    headers = [
        ("Content-Type", response.content_type),
        ("Content-Length", str(len(response.body))),
        *response.extra_headers,
    ]
    headers = _secured_headers(headers, extra_headers)
    start_response(_STATUS_TEXT.get(response.status, f"{response.status} Response"), headers)
    return [response.body]


def _delegate(
    application: WsgiApplication,
    environ: dict,
    start_response: StartResponse,
):
    def secured_start_response(status, headers, exc_info=None):
        secured = _secured_headers(headers)
        if exc_info is None:
            return start_response(status, secured)
        return start_response(status, secured, exc_info)

    try:
        return application(environ, secured_start_response)
    except Exception:
        return _send(HttpResponse.text(503, "服务暂时不可用"), start_response)


def create_application(
    *,
    session_service: CustomerSessionService | None = None,
    submission_port: CustomerSubmissionPort | None = None,
    customer_order: WsgiApplication | None = None,
    unified_console: WsgiApplication | None = None,
    internal_customer_api: WsgiApplication | None = None,
    security_settings: SecuritySettings | None = None,
    submission_channel: SubmissionChannelPort | None = None,
) -> SingleLayerApplication:
    settings = security_settings or SecuritySettings()
    controller = CustomerSessionController(
        session_service or DisabledCustomerSessionService(),
        submission_port or DisabledCustomerSubmissionPort(),
        submission_channel,
    )
    return SingleLayerApplication(
        controller,
        customer_order=customer_order or ClosedInjectedApplication(),
        unified_console=unified_console or ClosedInjectedApplication(),
        internal_customer_api=internal_customer_api or ClosedInjectedApplication(),
        security=RequestSecurity(settings),
    )


application = create_application()


__all__ = [
    "CustomerSessionError",
    "CustomerSessionInvalid",
    "CustomerSessionPreview",
    "CustomerSessionService",
    "CustomerSessionUnavailable",
    "CustomerSubmissionPort",
    "CustomerSubmissionUnavailable",
    "DisabledCustomerSessionService",
    "DisabledCustomerSubmissionPort",
    "EnabledSubmissionChannel",
    "HttpResponse",
    "INVALID_SESSION_PUBLIC_MESSAGE",
    "is_trusted_post_origin",
    "MAX_BODY_BYTES",
    "RequestSecurity",
    "SecuritySettings",
    "SESSION_PROFILE_UNAVAILABLE_PUBLIC_MESSAGE",
    "SYSTEM_MAINTENANCE_PUBLIC_MESSAGE",
    "SingleLayerApplication",
    "SubmissionChannelPort",
    "application",
    "create_application",
]
