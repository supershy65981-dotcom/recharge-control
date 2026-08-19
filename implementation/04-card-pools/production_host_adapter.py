"""Single-process production WSGI host for the 04 application boundary."""

from __future__ import annotations

import atexit
import base64
import binascii
import hmac
import http.client
import importlib
import os
import sqlite3
import ssl
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import urlsplit
from wsgiref.simple_server import WSGIRequestHandler, make_server

from minimal_credentials import (
    CatCredentials,
    CredentialDocument,
    CredentialStorageError,
    CredentialStore,
    WeComCredentials,
    YIKA_CONNECT_PROXY_HOST,
    YikaCredentials,
)
from minimal_integrations import (
    WECOM_API_HOST,
    WECOM_API_PORT,
    WeComAppSendPort,
    WeComExceptionNotifier,
    WeComTransportRequest,
    WeComTransportResponse,
)


BIND_HOST = "127.0.0.1"
BIND_PORT = 8787
SERVER_TIMEOUT_SECONDS = 1.0
YIKA_CONNECT_PROXY_PORT = 10443
EXPECTED_TABLES = {
    "cdk": frozenset(("cdks",)),
    "orders": frozenset(("processing_orders",)),
    "cards": frozenset(("card_pools", "cards", "yika_card_operations")),
}
_RUNTIME_DIRECTORY = Path(__file__).resolve().parent
_REALM = "recharge-control"
_MAX_WECOM_RESPONSE_BYTES = 1_048_576
_MAX_SESSION_PROOF_SECRET_BYTES = 4_096
_INTERNAL_CUSTOMER_POST_PATHS = frozenset(
    (
        "/internal/customer/v1/precheck",
        "/internal/customer/v1/preview",
        "/internal/customer/v1/submit",
        "/internal/customer/v1/query",
    )
)


class HostConfigurationError(RuntimeError):
    """Host configuration failed without exposing submitted values."""


class SchemaGateError(HostConfigurationError):
    """The SQLite authorities do not have the exact five-table shape."""


class WeComTransportError(RuntimeError):
    """The fixed WeCom TLS transport failed without exposing its request."""


class YikaReadOnlyRefreshCoordinator:
    """Thin host port for one global, pool-independent YIKA read sweep.

    It owns no timer, thread, queue, per-card cursor, or retry state.  The
    release's only polling coordinator provides the 20-second completion
    cadence and the shared non-overlap gate; this port only delegates the two
    read phases to the single YIKA coordinator.
    """

    __slots__ = ("_yika",)

    def __init__(self, yika: object) -> None:
        if not all(
            callable(getattr(yika, name, None))
            for name in ("sync_cards", "refresh_all_active_balances")
        ):
            raise TypeError("YIKA refresh port is invalid")
        self._yika = yika

    def sync_cards(self) -> tuple[object, ...]:
        return tuple(self._yika.sync_cards())

    def refresh_all_active_balances(self) -> tuple[object, ...]:
        return tuple(self._yika.refresh_all_active_balances())


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if value is None or not value.strip():
        raise HostConfigurationError(f"missing required setting: {name}")
    return value.strip()


def _absolute_path(environment: Mapping[str, str], name: str) -> Path:
    path = Path(_required(environment, name))
    if not path.is_absolute():
        raise HostConfigurationError(f"{name} must be an absolute path")
    return path


def _optional_boolean(
    environment: Mapping[str, str], name: str, *, default: bool = False
) -> bool:
    raw = environment.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip()
    if value == "1":
        return True
    if value == "0":
        return False
    raise HostConfigurationError(f"{name} must be 0 or 1")


def _bounded_integer(
    environment: Mapping[str, str],
    name: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = environment.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip()
    if not value.isascii() or not value.isdecimal():
        raise HostConfigurationError(f"{name} must be an integer")
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        raise HostConfigurationError(
            f"{name} must be between {minimum} and {maximum}"
        )
    return parsed


def _read_session_proof_secret(path: Path) -> bytes:
    try:
        if path.is_symlink():
            raise HostConfigurationError("Session proof secret file is unsafe")
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
    except HostConfigurationError:
        raise
    except OSError:
        raise HostConfigurationError("Session proof secret file is unavailable") from None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise HostConfigurationError("Session proof secret file is unsafe")
        if metadata.st_size < 32 or metadata.st_size > _MAX_SESSION_PROOF_SECRET_BYTES:
            raise HostConfigurationError("Session proof secret file size is invalid")
        if os.name == "posix":
            mode = stat.S_IMODE(metadata.st_mode)
            if mode & ~0o640 or metadata.st_uid not in (0, os.geteuid()):
                raise HostConfigurationError("Session proof secret file permissions are unsafe")
            groups = {os.getegid(), *os.getgroups()}
            owner_readable = metadata.st_uid == os.geteuid() and bool(mode & 0o400)
            root_readable = os.geteuid() == 0 and metadata.st_uid == 0 and bool(mode & 0o400)
            group_readable = metadata.st_gid in groups and bool(mode & 0o040)
            if not (owner_readable or root_readable or group_readable):
                raise HostConfigurationError("Session proof secret file is not readable")
        chunks: list[bytes] = []
        remaining = _MAX_SESSION_PROOF_SECRET_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        value = b"".join(chunks)
    except OSError:
        raise HostConfigurationError("Session proof secret file is unavailable") from None
    finally:
        os.close(descriptor)
    if (
        len(value) != metadata.st_size
        or len(value) < 32
        or len(value) > _MAX_SESSION_PROOF_SECRET_BYTES
    ):
        raise HostConfigurationError("Session proof secret file size is invalid")
    return value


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


@dataclass(frozen=True, slots=True)
class ConnectProxy:
    host: str
    port: int

    def __post_init__(self) -> None:
        if (
            type(self.host) is not str
            or not self.host
            or self.host != self.host.strip()
            or len(self.host) > 253
            or any(character.isspace() or ord(character) < 33 for character in self.host)
            or any(character in self.host for character in "/?#@[]")
            or self.host.casefold().rstrip(".") == YIKA_CONNECT_PROXY_HOST
        ):
            raise HostConfigurationError("WeCom approved CONNECT proxy is invalid")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise HostConfigurationError("WeCom approved CONNECT proxy is invalid")


def _optional_connect_proxy(
    environment: Mapping[str, str], name: str
) -> ConnectProxy | None:
    value = environment.get(name, "").strip()
    if not value:
        return None
    if any(character.isspace() for character in value):
        raise HostConfigurationError(f"{name} is invalid")
    try:
        parsed = urlsplit("//" + value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise HostConfigurationError(f"{name} is invalid") from None
    if (
        not host
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise HostConfigurationError(f"{name} must be host:port")
    return ConnectProxy(host.casefold().rstrip("."), port)


@dataclass(frozen=True, slots=True)
class HostSettings:
    cdk_database: Path
    order_database: Path
    card_database: Path
    credentials_directory: Path
    admin_username: str
    admin_token: str = field(repr=False)
    trusted_origin: str
    real_writes_enabled: bool = False
    cat_writes_enabled: bool = False
    approved_wecom_proxy: ConnectProxy | None = None
    session_profile_enabled: bool = False
    session_profile_timeout_seconds: int = 8
    session_proof_secret: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if type(self.real_writes_enabled) is not bool:
            raise HostConfigurationError("YIKA real-write state is invalid")
        if type(self.cat_writes_enabled) is not bool:
            raise HostConfigurationError("CAT write state is invalid")
        if type(self.session_profile_enabled) is not bool:
            raise HostConfigurationError("Session profile enabled state is invalid")
        if (
            type(self.session_profile_timeout_seconds) is not int
            or not 1 <= self.session_profile_timeout_seconds <= 10
        ):
            raise HostConfigurationError("Session profile timeout is invalid")
        if self.session_profile_enabled:
            if (
                type(self.session_proof_secret) is not bytes
                or not 32
                <= len(self.session_proof_secret)
                <= _MAX_SESSION_PROOF_SECRET_BYTES
            ):
                raise HostConfigurationError("Session proof secret is invalid")
        elif self.session_proof_secret is not None:
            raise HostConfigurationError(
                "Session proof secret is forbidden while profile lookup is disabled"
            )

    @classmethod
    def from_environment(
        cls, environment: Mapping[str, str] | None = None
    ) -> "HostSettings":
        values = os.environ if environment is None else environment
        if _required(values, "CONTROL_PROCESS_COUNT") != "1":
            raise HostConfigurationError("CONTROL_PROCESS_COUNT must be exactly 1")

        databases = (
            _absolute_path(values, "CONTROL_CDK_DATABASE"),
            _absolute_path(values, "CONTROL_ORDER_DATABASE"),
            _absolute_path(values, "CONTROL_CARD_DATABASE"),
        )
        cdk_database, order_database, card_database = (
            path.resolve() for path in databases
        )
        if card_database in (cdk_database, order_database):
            raise HostConfigurationError(
                "the card database must be distinct from customer data"
            )

        credentials = _absolute_path(values, "CONTROL_CREDENTIALS_DIRECTORY")
        resolved_credentials = credentials.resolve()
        if (
            resolved_credentials == _RUNTIME_DIRECTORY
            or _RUNTIME_DIRECTORY in resolved_credentials.parents
            or resolved_credentials in {path.resolve() for path in databases}
        ):
            raise HostConfigurationError(
                "CONTROL_CREDENTIALS_DIRECTORY must be external to the runtime"
            )

        username = _required(values, "CONTROL_ADMIN_USERNAME")
        if (
            not username.isascii()
            or ":" in username
            or not 1 <= len(username) <= 128
            or any(ord(character) < 33 or ord(character) > 126 for character in username)
        ):
            raise HostConfigurationError("CONTROL_ADMIN_USERNAME is invalid")

        token = _required(values, "CONTROL_ADMIN_TOKEN")
        if (
            not token.isascii()
            or not 32 <= len(token) <= 512
            or any(ord(character) < 33 or ord(character) > 126 for character in token)
        ):
            raise HostConfigurationError("CONTROL_ADMIN_TOKEN is invalid")

        origin = _canonical_https_origin(
            _required(values, "CONTROL_TRUSTED_ORIGIN"), allow_resource=False
        )
        if origin is None:
            raise HostConfigurationError(
                "CONTROL_TRUSTED_ORIGIN must be one HTTPS origin"
            )
        session_profile_enabled = _optional_boolean(
            values, "CONTROL_SESSION_PROFILE_ENABLED"
        )
        session_profile_timeout_seconds = _bounded_integer(
            values,
            "CONTROL_SESSION_PROFILE_TIMEOUT_SECONDS",
            default=8,
            minimum=1,
            maximum=10,
        )
        session_proof_secret = None
        if session_profile_enabled:
            session_proof_secret = _read_session_proof_secret(
                _absolute_path(values, "CONTROL_SESSION_PROOF_SECRET_FILE")
            )
        return cls(
            cdk_database=databases[0],
            order_database=databases[1],
            card_database=databases[2],
            credentials_directory=credentials,
            admin_username=username,
            admin_token=token,
            trusted_origin=origin,
            real_writes_enabled=_optional_boolean(
                values, "CONTROL_REAL_WRITES_ENABLED"
            ),
            cat_writes_enabled=_optional_boolean(
                values, "CONTROL_CAT_WRITES_ENABLED"
            ),
            approved_wecom_proxy=_optional_connect_proxy(
                values, "CONTROL_WECOM_APPROVED_CONNECT_PROXY"
            ),
            session_profile_enabled=session_profile_enabled,
            session_profile_timeout_seconds=session_profile_timeout_seconds,
            session_proof_secret=session_proof_secret,
        )


class SchemaGate:
    """Read-only verification of the two supported five-table layouts."""

    @classmethod
    def verify(
        cls,
        cdk_database: str | Path,
        order_database: str | Path,
        card_database: str | Path,
    ) -> None:
        paths = {
            "cdk": Path(cdk_database),
            "orders": Path(order_database),
            "cards": Path(card_database),
        }
        for owner, path in paths.items():
            if not path.is_file():
                raise SchemaGateError(f"{owner} database is unavailable")

        if cls._same_database(paths["cards"], paths["cdk"]) or cls._same_database(
            paths["cards"], paths["orders"]
        ):
            raise SchemaGateError("the card database must be isolated")

        if cls._same_database(paths["cdk"], paths["orders"]):
            checks = (
                (
                    "customer",
                    paths["cdk"],
                    EXPECTED_TABLES["cdk"] | EXPECTED_TABLES["orders"],
                ),
                ("cards", paths["cards"], EXPECTED_TABLES["cards"]),
            )
        else:
            checks = tuple(
                (owner, path, EXPECTED_TABLES[owner])
                for owner, path in paths.items()
            )

        for owner, path, expected in checks:
            connection: sqlite3.Connection | None = None
            try:
                connection = sqlite3.connect(
                    f"file:{path.resolve().as_posix()}?mode=ro",
                    uri=True,
                    isolation_level=None,
                )
                rows = connection.execute(
                    """
                    SELECT name FROM sqlite_schema
                    WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                    """
                ).fetchall()
            except sqlite3.Error:
                raise SchemaGateError(f"{owner} database cannot be verified") from None
            finally:
                if connection is not None:
                    connection.close()
            actual = frozenset(str(row[0]) for row in rows)
            if actual != expected:
                raise SchemaGateError(
                    f"{owner} database table set does not match the release contract"
                )

    @staticmethod
    def _same_database(left: Path, right: Path) -> bool:
        try:
            return left.samefile(right)
        except OSError:
            return left.resolve() == right.resolve()


class HostSecurity:
    def __init__(self, settings: HostSettings) -> None:
        self._username = settings.admin_username.encode("ascii")
        self._token = settings.admin_token.encode("ascii")
        self._trusted_origin = settings.trusted_origin

    def authorize(self, host_context: object) -> bool:
        if type(host_context) is not dict:
            return False
        header = host_context.get("HTTP_AUTHORIZATION")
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
        if not delimiter:
            return False
        return hmac.compare_digest(username, self._username) and hmac.compare_digest(
            token, self._token
        )

    def verify_csrf(self, host_context: object) -> bool:
        from application import is_trusted_post_origin

        return is_trusted_post_origin(host_context, self._trusted_origin)


def _plain_response(
    start_response: Callable,
    status: str,
    payload: bytes,
    *,
    content_type: str = "text/plain; charset=utf-8",
    extra_headers: tuple[tuple[str, str], ...] = (),
):
    start_response(
        status,
        [
            ("Content-Type", content_type),
            ("Content-Length", str(len(payload))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            *extra_headers,
        ],
    )
    return [payload]


class SecuredApplication:
    """Loopback WSGI security boundary with a public, value-free health check."""

    def __init__(self, inner: Callable, security: HostSecurity) -> None:
        if not callable(inner):
            raise TypeError("inner WSGI application is invalid")
        self._inner = inner
        self._security = security

    def __call__(self, environ: dict, start_response: Callable):
        path = str(environ.get("PATH_INFO", ""))
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        if path == "/health":
            if method != "GET":
                return _plain_response(
                    start_response, "405 Method Not Allowed", b"Method not allowed"
                )
            return _plain_response(
                start_response,
                "200 OK",
                b'{"status":"ok"}',
                content_type="application/json; charset=utf-8",
            )
        if (path == "/console" or path.startswith("/console/")) and not self._security.authorize(
            environ
        ):
            return _plain_response(
                start_response,
                "401 Unauthorized",
                b"Console authorization required",
                extra_headers=(("WWW-Authenticate", f'Basic realm="{_REALM}", charset="UTF-8"'),),
            )
        internal_customer_post = (
            method == "POST" and path in _INTERNAL_CUSTOMER_POST_PATHS
        )
        if (
            method == "POST"
            and not internal_customer_post
            and not self._security.verify_csrf(environ)
        ):
            return _plain_response(
                start_response, "403 Forbidden", b"Same-origin request required"
            )
        return self._inner(environ, start_response)


class _HttpsConnection(Protocol):
    def set_tunnel(self, host: str, port: int) -> None: ...

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None: ...

    def getresponse(self): ...

    def close(self) -> None: ...


def _https_connection(
    host: str, port: int, timeout: float, context: ssl.SSLContext
) -> _HttpsConnection:
    return http.client.HTTPSConnection(
        host, port, timeout=timeout, context=context
    )


class FixedWeComTlsTransport:
    """Official WeCom TLS, direct from Hong Kong or through one approved CONNECT."""

    __slots__ = ("_proxy", "_context", "_connection_factory")

    def __init__(
        self,
        configured_proxy: ConnectProxy | None = None,
        *,
        approved_proxy: ConnectProxy | None = None,
        ssl_context: ssl.SSLContext | None = None,
        connection_factory: Callable[
            [str, int, float, ssl.SSLContext], _HttpsConnection
        ] = _https_connection,
    ) -> None:
        if configured_proxy is not None and configured_proxy != approved_proxy:
            raise HostConfigurationError("WeCom CONNECT proxy is not approved")
        if not callable(connection_factory):
            raise TypeError("WeCom connection factory is invalid")
        self._proxy = configured_proxy
        self._context = ssl_context or ssl.create_default_context()
        self._connection_factory = connection_factory

    def __repr__(self) -> str:
        mode = "approved-connect" if self._proxy is not None else "direct-hk"
        return f"FixedWeComTlsTransport(mode={mode})"

    @property
    def end_to_end_tls(self) -> bool:
        return True

    @property
    def endpoint_host(self) -> str:
        return WECOM_API_HOST

    def send(self, request: WeComTransportRequest) -> WeComTransportResponse:
        if not isinstance(request, WeComTransportRequest):
            raise WeComTransportError("WeCom transport request is invalid")
        host = WECOM_API_HOST if self._proxy is None else self._proxy.host
        port = WECOM_API_PORT if self._proxy is None else self._proxy.port
        connection = self._connection_factory(
            host, port, float(request.timeout_seconds), self._context
        )
        try:
            if self._proxy is not None:
                connection.set_tunnel(WECOM_API_HOST, WECOM_API_PORT)
            connection.request(
                request.method,
                request.request_target,
                body=request.body or None,
                headers=dict(request.headers),
            )
            response = connection.getresponse()
            length = response.getheader("Content-Length")
            if length is not None:
                try:
                    if int(length) > _MAX_WECOM_RESPONSE_BYTES:
                        raise WeComTransportError("WeCom response exceeded size limit")
                except ValueError:
                    raise WeComTransportError("WeCom response length is invalid") from None
            body = response.read(_MAX_WECOM_RESPONSE_BYTES + 1)
            if len(body) > _MAX_WECOM_RESPONSE_BYTES:
                raise WeComTransportError("WeCom response exceeded size limit")
            return WeComTransportResponse(
                int(response.status),
                body,
                redirected=300 <= int(response.status) < 400,
            )
        except WeComTransportError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, ValueError, TypeError):
            raise WeComTransportError("WeCom TLS transport failed") from None
        finally:
            connection.close()


@dataclass(frozen=True, slots=True, repr=False)
class CredentialSnapshot:
    yika: YikaCredentials | None
    cat: CatCredentials | None
    wecom: WeComCredentials | None


@dataclass(frozen=True, slots=True)
class ProviderEnablement:
    yika_configured: bool
    cat_configured: bool
    wecom_configured: bool
    yika_enabled: bool
    cat_enabled: bool
    wecom_enabled: bool
    real_writes_enabled: bool
    cat_writes_enabled: bool
    customer_submission_enabled: bool
    customer_submission_hold_reason: str | None

    @property
    def customer_submission_state(self) -> str:
        return "ENABLED" if self.customer_submission_enabled else "HOLD"


@dataclass(frozen=True, slots=True, repr=False)
class ApplicationBuild:
    settings: HostSettings
    security: HostSecurity
    enablement: ProviderEnablement
    credentials: CredentialSnapshot
    credential_store: CredentialStore
    yika_provider: object | None
    cat_provider: object | None
    wecom_notifier: object | None
    session_service: object | None
    customer_submission_port: object | None
    customer_submission_channel: object
    customer_order_application: Callable | None
    unified_console_application: Callable | None
    cdk_domain: object | None
    order_queue: object | None


class _HoldRuntimeActions:
    """Explicit no-op driver used only while owner ports remain unavailable."""

    def execute_once(self, *, now_ms: int | None = None) -> None:
        del now_ms

    def poll_once(self, *, now_ms: int | None = None) -> None:
        del now_ms


@dataclass(slots=True)
class _DefaultApplicationBundle:
    application: Callable
    actions: object = field(default_factory=_HoldRuntimeActions)
    _closed: bool = False

    def close(self) -> None:
        self._closed = True


@dataclass(frozen=True, slots=True)
class AdapterFactories:
    application: Callable[[ApplicationBuild], object]
    yika_provider: Callable[[YikaCredentials, bool], object]
    cat_provider: Callable[[CatCredentials], object]
    wecom_notifier: Callable[[WeComCredentials, ConnectProxy | None], object]

    def __post_init__(self) -> None:
        if not all(
            callable(value)
            for value in (
                self.application,
                self.yika_provider,
                self.cat_provider,
                self.wecom_notifier,
            )
        ):
            raise TypeError("adapter factories must be callable")

    @classmethod
    def defaults(cls) -> "AdapterFactories":
        return cls(
            _default_application,
            _default_yika_provider,
            _default_cat_provider,
            _default_wecom_notifier,
        )


def build_session_profile_preview_port(settings: HostSettings):
    """Build the fixed read-only owner-03 profile port without network I/O."""

    if not isinstance(settings, HostSettings):
        raise TypeError("host settings are required")
    if not settings.session_profile_enabled:
        raise HostConfigurationError("Session profile lookup is disabled")
    try:
        from minimal_session import (
            FixedSessionProfileTransport,
            Owner03SubscriptionProfileAdapter,
            SubscriptionProfileClient,
        )

        return Owner03SubscriptionProfileAdapter(
            SubscriptionProfileClient(
                FixedSessionProfileTransport(),
                timeout_seconds=settings.session_profile_timeout_seconds,
            )
        )
    except Exception:
        raise HostConfigurationError(
            "Session profile preview port is unavailable"
        ) from None


def _default_yika_provider(
    credentials: YikaCredentials, real_writes_enabled: bool
):
    from minimal_yika import ForcedYikaConnectTransport, YikaHttpProvider

    transport = ForcedYikaConnectTransport(proxy_port=YIKA_CONNECT_PROXY_PORT)
    return YikaHttpProvider(
        credentials.key_id,
        credentials.secret,
        transport,
        enabled=True,
        contract_verified=True,
        host_write_gate=lambda: real_writes_enabled,
    )


def _default_cat_provider(credentials: CatCredentials):
    module = importlib.import_module("cat_direct")
    return module.CatHttpProvider(enabled=True, api_key=credentials.api_key)


def _credential_proxy(credentials: WeComCredentials) -> ConnectProxy | None:
    if not credentials.proxy_host:
        return None
    return ConnectProxy(credentials.proxy_host.casefold().rstrip("."), credentials.proxy_port)


def _default_wecom_notifier(
    credentials: WeComCredentials, approved_proxy: ConnectProxy | None
):
    configured_proxy = _credential_proxy(credentials)
    transport = FixedWeComTlsTransport(
        configured_proxy, approved_proxy=approved_proxy
    )
    return WeComExceptionNotifier(WeComAppSendPort(credentials, transport))


def _default_application(build: ApplicationBuild):
    module = importlib.import_module("application")
    security_settings = module.SecuritySettings(
        trusted_origin=build.settings.trusted_origin,
        admin_username=build.settings.admin_username,
        admin_token=build.settings.admin_token,
    )
    return _DefaultApplicationBundle(
        module.create_application(
            session_service=build.session_service,
            submission_port=build.customer_submission_port,
            submission_channel=build.customer_submission_channel,
            customer_order=build.customer_order_application,
            unified_console=build.unified_console_application,
            security_settings=security_settings,
        )
    )


def _load_credentials(store: CredentialStore) -> CredentialSnapshot:
    try:
        documents: dict[str, CredentialDocument | None] = {
            kind: store.load(kind) for kind in ("yika", "cat", "wecom")
        }
    except CredentialStorageError:
        raise HostConfigurationError("credential store cannot be loaded") from None
    yika = documents["yika"]
    cat = documents["cat"]
    wecom = documents["wecom"]
    if yika is not None and not isinstance(yika, YikaCredentials):
        raise HostConfigurationError("credential store cannot be loaded")
    if cat is not None and not isinstance(cat, CatCredentials):
        raise HostConfigurationError("credential store cannot be loaded")
    if wecom is not None and not isinstance(wecom, WeComCredentials):
        raise HostConfigurationError("credential store cannot be loaded")
    return CredentialSnapshot(yika, cat, wecom)


def _enablement(
    credentials: CredentialSnapshot,
    settings: HostSettings,
    customer_submission_port: object | None,
    customer_submission_channel: object,
) -> ProviderEnablement:
    yika_requested = credentials.yika is not None and credentials.yika.enabled
    cat_requested = credentials.cat is not None and credentials.cat.enabled
    wecom_requested = credentials.wecom is not None and credentials.wecom.enabled
    shared_customer_database = SchemaGate._same_database(
        settings.cdk_database, settings.order_database
    )
    try:
        channel_enabled = customer_submission_channel.is_enabled() is True
    except Exception:
        channel_enabled = False
    if not shared_customer_database:
        customer_hold_reason = "atomic_database_required"
    elif customer_submission_port is None:
        customer_hold_reason = "formal_port_unavailable"
    elif not channel_enabled:
        customer_hold_reason = "channel_disabled"
    else:
        customer_hold_reason = None
    return ProviderEnablement(
        yika_configured=credentials.yika is not None,
        cat_configured=credentials.cat is not None,
        wecom_configured=credentials.wecom is not None,
        yika_enabled=yika_requested,
        cat_enabled=cat_requested and settings.cat_writes_enabled,
        wecom_enabled=wecom_requested,
        real_writes_enabled=settings.real_writes_enabled,
        cat_writes_enabled=settings.cat_writes_enabled,
        customer_submission_enabled=customer_hold_reason is None,
        customer_submission_hold_reason=customer_hold_reason,
    )


def _verify_wecom_proxy(
    credentials: WeComCredentials | None, approved: ConnectProxy | None
) -> None:
    if credentials is None or not credentials.proxy_host:
        return
    configured = _credential_proxy(credentials)
    if configured != approved:
        raise HostConfigurationError("configured WeCom CONNECT proxy is not approved")


@dataclass(frozen=True, slots=True)
class DriveReport:
    execution_failed: bool
    polling_failed: bool


@dataclass(slots=True)
class HostRuntime:
    application: SecuredApplication
    bundle: object
    actions: object
    enablement: ProviderEnablement
    security: HostSecurity
    _closed: bool = False

    def drive_once(self, *, now_ms: int | None = None) -> DriveReport:
        execution_failed = False
        polling_failed = False
        try:
            self.actions.execute_once(now_ms=now_ms)
        except Exception:
            execution_failed = True
        try:
            # PollingCoordinator keeps CAT's 3/10-second due times and YIKA's
            # fixed 20-second refresh while remaining on this WSGI thread.
            self.actions.poll_once(now_ms=now_ms)
        except Exception:
            polling_failed = True
        return DriveReport(execution_failed, polling_failed)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.bundle.close()


def build_host_runtime(
    settings: HostSettings,
    *,
    factories: AdapterFactories | None = None,
    credential_store_factory: Callable[[Path], CredentialStore] = CredentialStore,
    session_service: object | None = None,
    customer_submission_port: object | None = None,
    owner03_customer_session_domain: object | None = None,
    customer_submission_channel: object | None = None,
    customer_order_application: Callable | None = None,
    unified_console_application: Callable | None = None,
    cdk_domain: object | None = None,
    order_queue: object | None = None,
) -> HostRuntime:
    if not isinstance(settings, HostSettings):
        raise TypeError("host settings are required")
    if not callable(credential_store_factory):
        raise TypeError("credential store factory is invalid")
    if session_service is not None and not callable(
        getattr(session_service, "preview", None)
    ):
        raise TypeError("customer Session service is invalid")
    if customer_submission_port is not None and not callable(
        getattr(customer_submission_port, "submit", None)
    ):
        raise TypeError("customer submission port is invalid")
    if owner03_customer_session_domain is not None and (
        session_service is not None or customer_submission_port is not None
    ):
        raise TypeError("owner 03 Session domain cannot be combined with direct ports")
    if customer_submission_channel is not None and not all(
        callable(getattr(customer_submission_channel, method, None))
        for method in ("is_enabled", "set_enabled")
    ):
        raise TypeError("customer submission channel is invalid")
    if settings.session_profile_enabled:
        if owner03_customer_session_domain is None:
            raise HostConfigurationError(
                "enabled Session profile lookup requires the owner 03 Session domain"
            )
    elif owner03_customer_session_domain is not None:
        raise HostConfigurationError(
            "owner 03 Session domain is forbidden while profile lookup is disabled"
        )
    if customer_order_application is not None and not callable(
        customer_order_application
    ):
        raise TypeError("customer order application is invalid")
    if unified_console_application is not None and not callable(
        unified_console_application
    ):
        raise TypeError("unified console application is invalid")
    if cdk_domain is not None and not all(
        callable(getattr(cdk_domain, name, None))
        for name in (
            "generate_codes",
            "acquire_manual_batch",
            "prepare_delete",
            "delete_code",
        )
    ):
        raise TypeError("owner 01 CDK domain is invalid")
    if order_queue is not None and not all(
        callable(getattr(order_queue, name, None))
        for name in ("list_public_queue", "get_order_session_json")
    ):
        raise TypeError("owner 03 order read port is invalid")
    selected = factories or AdapterFactories.defaults()
    SchemaGate.verify(
        settings.cdk_database,
        settings.order_database,
        settings.card_database,
    )
    try:
        store = credential_store_factory(settings.credentials_directory)
    except Exception:
        raise HostConfigurationError("credential store is unavailable") from None
    if not isinstance(store, CredentialStore):
        raise HostConfigurationError("credential store is unavailable")
    credentials = _load_credentials(store)
    _verify_wecom_proxy(credentials.wecom, settings.approved_wecom_proxy)
    if customer_submission_channel is None:
        try:
            from submission_channel import (
                PersistentSubmissionChannel,
                SubmissionChannelStore,
            )

            customer_submission_channel = PersistentSubmissionChannel(
                SubmissionChannelStore(settings.credentials_directory)
            )
        except Exception:
            raise HostConfigurationError(
                "customer submission channel is unavailable"
            ) from None
    if owner03_customer_session_domain is not None:
        try:
            from minimal_session import Owner03SessionBridge

            bridge = Owner03SessionBridge(owner03_customer_session_domain)
        except Exception:
            raise HostConfigurationError(
                "owner 03 customer Session bridge is unavailable"
            ) from None
        session_service = bridge
        customer_submission_port = bridge
    enabled = _enablement(
        credentials,
        settings,
        customer_submission_port,
        customer_submission_channel,
    )
    security = HostSecurity(settings)
    effective_submission_port = (
        customer_submission_port
        if SchemaGate._same_database(
            settings.cdk_database, settings.order_database
        )
        else None
    )

    try:
        yika_provider = (
            selected.yika_provider(credentials.yika, enabled.real_writes_enabled)
            if enabled.yika_enabled and credentials.yika is not None
            else None
        )
        cat_provider = (
            selected.cat_provider(credentials.cat)
            if enabled.cat_enabled and credentials.cat is not None
            else None
        )
        wecom_notifier = (
            selected.wecom_notifier(credentials.wecom, settings.approved_wecom_proxy)
            if enabled.wecom_enabled and credentials.wecom is not None
            else None
        )
        build = ApplicationBuild(
            settings,
            security,
            enabled,
            credentials,
            store,
            yika_provider,
            cat_provider,
            wecom_notifier,
            session_service,
            effective_submission_port,
            customer_submission_channel,
            customer_order_application,
            unified_console_application,
            cdk_domain,
            order_queue,
        )
        bundle = selected.application(build)
    except Exception:
        raise HostConfigurationError("runtime composition failed") from None

    inner = getattr(bundle, "application", None)
    actions = getattr(bundle, "actions", None)
    if (
        not callable(inner)
        or actions is None
        or not callable(getattr(actions, "execute_once", None))
        or not callable(getattr(actions, "poll_once", None))
        or not callable(getattr(bundle, "close", None))
    ):
        close = getattr(bundle, "close", None)
        if callable(close):
            close()
        raise HostConfigurationError("runtime composition returned an invalid bundle")
    return HostRuntime(
        SecuredApplication(inner, security), bundle, actions, enabled, security
    )


class QuietRequestHandler(WSGIRequestHandler):
    def log_message(self, _format: str, *_args: object) -> None:
        return


def _wall_clock_ms() -> int:
    return int(time.time() * 1000)


def serve_runtime(
    runtime: HostRuntime,
    *,
    server_factory: Callable = make_server,
    stop_requested: Callable[[], bool] = lambda: False,
    clock_ms: Callable[[], int] = _wall_clock_ms,
) -> int:
    if not isinstance(runtime, HostRuntime):
        raise TypeError("host runtime is required")
    if not all(callable(value) for value in (server_factory, stop_requested, clock_ms)):
        raise TypeError("server loop dependency is invalid")
    with server_factory(
        BIND_HOST,
        BIND_PORT,
        runtime.application,
        handler_class=QuietRequestHandler,
    ) as server:
        server.timeout = SERVER_TIMEOUT_SECONDS
        while not stop_requested():
            server.handle_request()
            runtime.drive_once(now_ms=clock_ms())
    return 0


class LazyProductionApplication:
    """WSGI import target that performs no I/O until its first request."""

    __slots__ = ("_runtime", "_settings_factory", "_runtime_factory")

    def __init__(
        self,
        settings_factory: Callable[[], HostSettings] = HostSettings.from_environment,
        runtime_factory: Callable[[HostSettings], HostRuntime] = build_host_runtime,
    ) -> None:
        if not callable(settings_factory) or not callable(runtime_factory):
            raise TypeError("lazy application factory is invalid")
        self._runtime: HostRuntime | None = None
        self._settings_factory = settings_factory
        self._runtime_factory = runtime_factory

    @property
    def initialized(self) -> bool:
        return self._runtime is not None

    def runtime(self) -> HostRuntime:
        if self._runtime is None:
            self._runtime = self._runtime_factory(self._settings_factory())
        return self._runtime

    def __call__(self, environ: dict, start_response: Callable):
        try:
            runtime = self.runtime()
        except Exception:
            return _plain_response(
                start_response, "503 Service Unavailable", b"Service unavailable"
            )
        return runtime.application(environ, start_response)

    def close(self) -> None:
        if self._runtime is not None:
            self._runtime.close()


application = LazyProductionApplication()


def close_runtime() -> None:
    application.close()


atexit.register(close_runtime)


def main() -> int:
    runtime = application.runtime()
    try:
        try:
            return serve_runtime(runtime)
        except KeyboardInterrupt:
            return 0
    finally:
        close_runtime()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "AdapterFactories",
    "ApplicationBuild",
    "BIND_HOST",
    "BIND_PORT",
    "ConnectProxy",
    "DriveReport",
    "EXPECTED_TABLES",
    "FixedWeComTlsTransport",
    "HostConfigurationError",
    "HostRuntime",
    "HostSecurity",
    "HostSettings",
    "LazyProductionApplication",
    "ProviderEnablement",
    "QuietRequestHandler",
    "SERVER_TIMEOUT_SECONDS",
    "SchemaGate",
    "SchemaGateError",
    "SecuredApplication",
    "WeComTransportError",
    "YIKA_CONNECT_PROXY_HOST",
    "YIKA_CONNECT_PROXY_PORT",
    "YikaReadOnlyRefreshCoordinator",
    "application",
    "build_host_runtime",
    "build_session_profile_preview_port",
    "close_runtime",
    "main",
    "serve_runtime",
]
