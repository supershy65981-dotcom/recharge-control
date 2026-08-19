import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse


DEFAULT_BASE_URL = "https://www.yikahk.com"
YIKA_MIN_REQUEST_INTERVAL_SECONDS = 0.25
YIKA_US_RELAY_ENV = "YIKA_US_RELAY_ENABLED"
YIKA_US_RELAY_CONNECT_TO = "www.yikahk.com:443:127.0.0.1:18443"
YIKA_US_RELAY_NO_PROXY = "www.yikahk.com"

_YIKA_REQUEST_LOCK = threading.Lock()
_YIKA_LAST_REQUEST_STARTED_AT = 0.0

ERROR_MESSAGES = {
    -400: "参数错误，请检查必填字段、字段类型和请求体格式",
}


class YiKaApiError(RuntimeError):
    def __init__(self, message, detail=None, retryable=False):
        super().__init__(message)
        self.detail = detail or {}
        self.retryable = bool(retryable)


def _curl_executable(platform_name=None):
    platform_name = os.name if platform_name is None else str(platform_name)
    candidates = ("curl.exe", "curl") if platform_name == "nt" else ("curl", "curl.exe")
    for candidate in candidates:
        executable = shutil.which(candidate)
        if executable:
            return executable
    raise YiKaApiError(
        "系统未安装 curl，无法连接 YiKa API",
        {"platform": platform_name},
    )


def _run_rate_limited_curl(command, **kwargs):
    """Serialize YiKa traffic and keep request starts below four per second."""
    global _YIKA_LAST_REQUEST_STARTED_AT
    with _YIKA_REQUEST_LOCK:
        elapsed = time.monotonic() - _YIKA_LAST_REQUEST_STARTED_AT
        wait_seconds = YIKA_MIN_REQUEST_INTERVAL_SECONDS - elapsed
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        _YIKA_LAST_REQUEST_STARTED_AT = time.monotonic()
        # Keep the lock through curl retries so another thread cannot overlap them.
        return subprocess.run(command, **kwargs)


def _utc_text(value):
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dummy_slide_track():
    start = datetime.datetime.now(datetime.timezone.utc)
    end = start + datetime.timedelta(milliseconds=1700)
    return {
        "backgroundImageWidth": 0,
        "backgroundImageHeight": 0,
        "sliderImageWidth": 0,
        "sliderImageHeight": 0,
        "startTime": _utc_text(start),
        "endTime": _utc_text(end),
        "tracks": [
            {"x": 1, "y": 0, "t": 36},
        ],
    }


def normalize_base_url(base_url):
    text = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if not text:
        text = DEFAULT_BASE_URL
    if not text.startswith(("http://", "https://")):
        text = "https://" + text
    return text


def _temporary_us_relay_curl_args(base_url):
    raw_setting = os.environ.get(YIKA_US_RELAY_ENV)
    if raw_setting is None or raw_setting.strip() == "0":
        return []
    if raw_setting.strip() != "1":
        raise YiKaApiError(
            "YIKA_US_RELAY_ENABLED 只能设置为 0 或 1",
            {"transport": "invalid_us_relay_setting"},
        )
    if normalize_base_url(base_url) != DEFAULT_BASE_URL:
        raise YiKaApiError(
            "YiKa 美国临时出口只允许连接固定的官方 HTTPS 地址",
            {"transport": "us_relay", "base_url": "rejected"},
        )
    return [
        "--noproxy",
        YIKA_US_RELAY_NO_PROXY,
        "--connect-to",
        YIKA_US_RELAY_CONNECT_TO,
    ]


def _parse_response(raw_text):
    if not raw_text:
        return {}
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise YiKaApiError(f"YiKa API 返回非 JSON: {raw_text[:200]}") from exc


def _business_error(result):
    code = result.get("code") if isinstance(result, dict) else None
    message = ""
    if isinstance(result, dict):
        message = result.get("message") or result.get("msg") or result.get("error") or ""
    if not message:
        message = ERROR_MESSAGES.get(code) or "请求失败"
    return f"YiKa API 错误 {code}: {message}"


def _mask_account(value):
    text = str(value or "")
    if "@" in text:
        name, domain = text.split("@", 1)
        return (name[:2] or "*") + "***@" + domain
    if len(text) <= 4:
        return "***"
    return text[:2] + "***" + text[-2:]


def _sanitize_debug(value):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            key_l = str(key).lower()
            compact_key = re.sub(r"[^a-z0-9]", "", key_l)
            if (
                compact_key in {"password", "authorization", "apikey", "jwt"}
                or compact_key.endswith("token")
            ):
                cleaned[key] = "***"
            elif key_l in {"account", "email"}:
                cleaned[key] = _mask_account(item)
            elif key_l in {"cvv", "cvc", "securitycode", "security_code"}:
                cleaned[key] = "[not saved]"
            elif key_l in {"cardnumber", "card_number", "cardno"}:
                text = str(item or "")
                cleaned[key] = "*" * max(0, len(text) - 4) + text[-4:]
            else:
                cleaned[key] = _sanitize_debug(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_debug(item) for item in value]
    return value


class YiKaClient:
    def __init__(self, base_url=DEFAULT_BASE_URL, token=""):
        self.base_url = normalize_base_url(base_url)
        self.token = token or ""

    def request(self, method, path, params=None, body=None, token=None, timeout=30):
        url = self.base_url + path
        clean_params = {
            key: value
            for key, value in (params or {}).items()
            if value not in (None, "")
        }
        if clean_params:
            url += "?" + urllib.parse.urlencode(clean_params)

        curl_executable = _curl_executable()
        relay_args = _temporary_us_relay_curl_args(self.base_url)
        response_file = tempfile.NamedTemporaryFile(delete=False, suffix=".response")
        response_path = response_file.name
        response_file.close()
        body_path = None

        cmd = [
            curl_executable,
            "-q",
            *relay_args,
            "-sS",
            "--max-time",
            str(timeout),
            "--connect-timeout",
            str(max(3, min(8, int(timeout)))),
            "-X",
            method.upper(),
            url,
            "-H",
            "Accept: application/json, text/plain, */*",
            "-H",
            "Content-Type: application/json",
            "-H",
            "X-Time-Zone-Id: Asia/Shanghai",
            "-H",
            f"Origin: {self.base_url}",
            "-H",
            f"Referer: {self.base_url}/",
            "-H",
            "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "-o",
            response_path,
            "-w",
            "%{http_code}",
        ]

        # YiKa card reads are idempotent. Let curl absorb short DNS, proxy and
        # TCP interruptions before the automation controller enters its slower
        # reconnect backoff. Mutating POST requests are deliberately never
        # retried here because the server may have accepted the first request.
        if method.upper() == "GET":
            cmd[2:2] = [
                "--retry",
                "2",
                "--retry-delay",
                "2",
                "--retry-max-time",
                str(max(15, min(60, int(timeout)))),
                "--retry-connrefused",
                "--retry-all-errors",
            ]

        auth_token = token if token is not None else self.token
        sensitive_header_input = None
        if auth_token:
            # Feed the secret header over stdin so it never appears in ps output.
            cmd.extend(["-H", "@-"])
            sensitive_header_input = f"Authorization: Bearer {auth_token}\n"

        if body is not None:
            body_file = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                suffix=".request.json",
            )
            body_path = body_file.name
            json.dump(body, body_file, ensure_ascii=False)
            body_file.close()
            cmd.extend(["--data-binary", f"@{body_path}"])

        debug = {
            "method": method.upper(),
            "url": url,
            "transport": "us_relay" if relay_args else "direct",
        }
        if body is not None:
            debug["body"] = _sanitize_debug(body)

        try:
            try:
                proc = _run_rate_limited_curl(
                    cmd,
                    capture_output=True,
                    input=sensitive_header_input,
                    text=True,
                    timeout=timeout + 10,
                )
            except subprocess.TimeoutExpired as exc:
                debug["subprocess_timeout"] = timeout + 10
                raise YiKaApiError(
                    f"无法连接 YiKa API: 请求在 {timeout + 10} 秒后超时",
                    debug,
                    retryable=True,
                ) from exc
            except OSError as exc:
                debug["exception"] = type(exc).__name__
                raise YiKaApiError(
                    "无法启动 curl，请确认系统已安装 curl",
                    debug,
                ) from exc
            if proc.returncode != 0:
                debug["curl_returncode"] = proc.returncode
                debug["curl_stderr"] = proc.stderr.strip()
                raise YiKaApiError(
                    f"无法连接 YiKa API: {proc.stderr.strip() or proc.returncode}",
                    debug,
                    retryable=True,
                )
            raw_text = open(response_path, "r", encoding="utf-8", errors="replace").read()
            safe_raw_text = (
                raw_text.replace(auth_token, "***") if auth_token else raw_text
            )
            status_text = (proc.stdout or "").strip()
            try:
                http_status = int(status_text[-3:]) if status_text else 0
            except ValueError:
                http_status = 0
            debug["http_status"] = http_status
            if not (200 <= http_status < 300):
                debug["raw_text"] = safe_raw_text[:1000]
                retryable_http = http_status in {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
                raise YiKaApiError(
                    f"YiKa HTTP {http_status}: {safe_raw_text[:300]}",
                    debug,
                    retryable=retryable_http,
                )
            result = _parse_response(safe_raw_text)
            debug["response"] = _sanitize_debug(result)
            code = result.get("code") if isinstance(result, dict) else None
            success = result.get("success") if isinstance(result, dict) else None
            if success is False or (code not in (None, 200, 201) and success is not True):
                raise YiKaApiError(_business_error(result), debug)
            return result
        finally:
            for path_to_remove in (response_path, body_path):
                if path_to_remove:
                    try:
                        os.remove(path_to_remove)
                    except OSError:
                        pass

    def login(self, account, password):
        body = {
            "account": account,
            "password": password,
            "captchaId": "string",
            "slideTrack": _dummy_slide_track(),
        }
        primary_path = "/client-api/v1/auth/login"
        try:
            result = self.request("POST", primary_path, body=body, token="")
        except YiKaApiError as primary_error:
            if primary_error.detail.get("http_status") != 404:
                raise
            fallback_path = "/client-api/v1/Auth/Login"
            try:
                result = self.request("POST", fallback_path, body=body, token="")
            except YiKaApiError as fallback_error:
                raise YiKaApiError(
                    str(fallback_error),
                    {
                        "attempts": [
                            {"path": primary_path, "message": str(primary_error), "detail": primary_error.detail},
                            {"path": fallback_path, "message": str(fallback_error), "detail": fallback_error.detail},
                        ]
                    },
                    retryable=fallback_error.retryable,
                ) from fallback_error
        token = (result.get("data") or {}).get("token")
        if not token:
            raise YiKaApiError("登录成功响应中没有 token", {"response": _sanitize_debug(result)})
        self.token = token
        return result

    def get_balance(self):
        return self.request("GET", "/client-api/v1/Wallet/GetBalance")

    def get_card_open_context(self):
        return self.request("GET", "/client-api/v3/CardBin/GetCardOpenContext")

    def get_card_count(self):
        return self.request("GET", "/client-api/v1/Card/GetCardCount")

    def get_card_list(self, page_index=1, page_size=20, **filters):
        params = {"pageIndex": page_index, "pageSize": page_size, **filters}
        return self.request("GET", "/client-api/v3/Card/GetCardDataList", params=params)

    def get_all_cards(self, page_size=200, max_pages=50, **filters):
        cards = []
        total = None
        current_page = 1
        for page in range(1, max_pages + 1):
            result = self.get_card_list(page_index=page, page_size=page_size, **filters)
            if not isinstance(result, dict):
                raise YiKaApiError("YiKa 卡列表返回格式不正确：顶层不是 JSON 对象")
            data = result.get("data")
            if not isinstance(data, list):
                raise YiKaApiError(
                    "YiKa 卡列表返回格式不正确：data 不是数组",
                    {"response": _sanitize_debug(result)},
                )
            cards.extend(data)
            total = result.get("total", total)
            current_page = result.get("currentPage", page)
            if total is not None and len(cards) >= int(total):
                break
            if not data or len(data) < page_size:
                break
        return {"total": total if total is not None else len(cards), "currentPage": current_page, "data": cards}

    def get_card_detail(self, card_number):
        return self.request("GET", "/client-api/v1/Card/GetCardDetail", params={"cardNumber": card_number})

    def get_bill_records(self, card_number, page_index=1, page_size=50):
        return self.request(
            "GET",
            "/client-api/v1/Bill/GetBillRecordList",
            params={"cardNumber": card_number, "pageIndex": page_index, "pageSize": page_size},
        )

    def get_card_cvv(self, card_number):
        return self.request("GET", "/client-api/v2/Card/GetCardCvv", params={"cardNumber": card_number})

    def open_card(self, card_bin_code, holder_last_name, holder_first_name, card_aliases="", recharge_amount=0):
        return self.request(
            "POST",
            "/client-api/v1/CardOperate/OpenCard",
            body={
                "cardBinCode": card_bin_code,
                "cardHolderLastName": holder_last_name,
                "cardHolderFirstName": holder_first_name,
                "cardAliases": card_aliases,
                "rechargeAmount": recharge_amount,
            },
        )

    def freeze_card(self, card_number):
        return self.request("POST", "/client-api/v3/CardOperate/FreezeCard", body={"cardNumber": card_number})

    def unfreeze_card(self, card_number):
        return self.request("POST", "/client-api/v3/CardOperate/UnfreezeCard", body={"cardNumber": card_number})

    def recharge_card(self, card_number, recharge_amount):
        return self.request(
            "POST",
            "/client-api/v1/CardOperate/RechargeCard",
            body={"cardNumber": card_number, "rechargeAmount": recharge_amount},
        )

    def close_card(self, card_number):
        return self.request("POST", "/client-api/v1/CardOperate/CloseCard", body={"cardNumber": card_number})
