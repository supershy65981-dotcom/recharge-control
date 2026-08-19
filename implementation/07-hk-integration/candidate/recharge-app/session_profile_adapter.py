import json
import socket
import urllib.error
import urllib.request


DEFAULT_SESSION_PROFILE_API_BASE_URL = "https://gptserve.freespaces.app"
INVALID_SESSION_PUBLIC_MESSAGE = "Session JSON 码错误，请重新提交。"
UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE = "暂时无法校验 Session，请稍后重试。"


class SessionProfileAdapterError(RuntimeError):
    def __init__(self, kind, public_message, internal_reason):
        super().__init__(public_message)
        self.kind = str(kind or "upstream_unavailable")
        self.public_message = str(public_message or UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE)
        self.internal_reason = str(internal_reason or self.kind)


def _default_transport(url, body, timeout_seconds):
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "wo-session-profile-adapter/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as error:
        return int(error.code), error.read()


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_invalid_session_response(code, message):
    if code in {400, 401, 403, 404, 422}:
        return True
    normalized = str(message or "").lower()
    return any(
        marker in normalized
        for marker in (
            "token无效",
            "token 无效",
            "token已过期",
            "token 已过期",
            "invalid token",
            "token expired",
            "unauthorized",
        )
    )


class AideSessionProfileAdapter:
    """Adapter for the API used by https://gpt.aide.freespaces.app/.

    The public page currently delegates subscription lookup to
    https://gptserve.freespaces.app/api/subscription/info.  Keeping the base
    URL configurable makes the Hong Kong service independent from that
    implementation detail and lets tests inject an in-memory transport.
    """

    def __init__(
        self,
        base_url=DEFAULT_SESSION_PROFILE_API_BASE_URL,
        timeout_seconds=25,
        transport=None,
    ):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.timeout_seconds = max(1, _as_int(timeout_seconds, 25))
        self.transport = transport or _default_transport
        if not self.base_url.startswith("https://"):
            raise ValueError("Session profile API base URL must use HTTPS")

    @property
    def endpoint(self):
        return self.base_url + "/api/subscription/info"

    def lookup(self, session_payload):
        if not isinstance(session_payload, dict):
            raise SessionProfileAdapterError(
                "invalid_session",
                INVALID_SESSION_PUBLIC_MESSAGE,
                "session payload is not a JSON object",
            )

        body = json.dumps(
            {"token": session_payload},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            status, raw_response = self.transport(
                self.endpoint,
                body,
                self.timeout_seconds,
            )
        except (TimeoutError, socket.timeout, urllib.error.URLError, OSError):
            raise SessionProfileAdapterError(
                "upstream_unavailable",
                UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE,
                "session profile API transport failed",
            ) from None

        try:
            if isinstance(raw_response, dict):
                response = raw_response
            else:
                if isinstance(raw_response, bytes):
                    raw_response = raw_response.decode("utf-8")
                response = json.loads(raw_response)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            raise SessionProfileAdapterError(
                "upstream_unavailable",
                UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE,
                f"session profile API returned invalid JSON (HTTP {status})",
            ) from None

        if not isinstance(response, dict):
            raise SessionProfileAdapterError(
                "upstream_unavailable",
                UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE,
                f"session profile API returned a non-object response (HTTP {status})",
            )

        code = _as_int(response.get("code"), _as_int(status, 500))
        message = response.get("message") or ""
        if code != 200:
            if _is_invalid_session_response(code, message):
                raise SessionProfileAdapterError(
                    "invalid_session",
                    INVALID_SESSION_PUBLIC_MESSAGE,
                    f"session profile API rejected the session (code {code})",
                )
            raise SessionProfileAdapterError(
                "upstream_unavailable",
                UPSTREAM_UNAVAILABLE_PUBLIC_MESSAGE,
                f"session profile API failed (code {code})",
            )
        return response


def _first_text(*values):
    for value in values:
        if isinstance(value, (str, int, float)):
            text = str(value).strip()
            if text:
                return text
    return ""


def _plan_label(value):
    raw = _first_text(value)
    normalized = raw.lower().replace("_", " ").replace("-", " ").strip()
    labels = {
        "default": "免费版",
        "free": "免费版",
        "chatgpt default": "免费版",
        "chatgpt free": "免费版",
        "go": "ChatGPT Go",
        "chatgpt go": "ChatGPT Go",
        "plus": "ChatGPT Plus",
        "chatgpt plus": "ChatGPT Plus",
        "pro": "ChatGPT Pro",
        "chatgpt pro": "ChatGPT Pro",
        "team": "ChatGPT Team",
        "business": "ChatGPT Business",
        "chatgpt business": "ChatGPT Business",
        "enterprise": "ChatGPT Enterprise",
    }
    return labels.get(normalized, raw)


def normalize_session_profile(session_payload, upstream_response):
    if not isinstance(session_payload, dict):
        session_payload = {}
    if not isinstance(upstream_response, dict):
        upstream_response = {}

    user = session_payload.get("user")
    if not isinstance(user, dict):
        user = {}
    account = session_payload.get("account")
    if not isinstance(account, dict):
        account = {}

    data = upstream_response.get("data")
    if not isinstance(data, dict):
        data = {}

    email = _first_text(
        user.get("email"),
        session_payload.get("email"),
        account.get("email"),
    )
    account_name = _first_text(
        user.get("name"),
        session_payload.get("name"),
        account.get("name"),
        user.get("username"),
        session_payload.get("username"),
        email,
    )

    remote_plan = _first_text(data.get("account_type"))
    if not remote_plan:
        remote_plan = "free"
    plan = _plan_label(remote_plan) or "未识别"

    payment_channel = {
        0: "未开通",
        1: "卡付",
        2: "Google Pay",
        3: "iOS",
    }.get(_as_int(data.get("payChannelType"), -1), "未知")

    return {
        "account_name": account_name or "未识别",
        "email": email or "未识别",
        "account_plan": plan,
        "subscription": {
            "start_time": _first_text(data.get("start_time")),
            "expire_time": _first_text(data.get("expire_time")),
            "billing_period": _first_text(data.get("payment_cycle")) or "未识别",
            "auto_renew": bool(data.get("auto_renew")),
            "currency": _first_text(data.get("currency")) or "未识别",
            "account_status": "逾期" if bool(data.get("is_overdue")) else "正常",
            "payment_channel": payment_channel,
            "seats_used": _as_int(data.get("seats_used"), 0),
            "seats_total": _as_int(data.get("seats_total"), 0),
        },
    }
