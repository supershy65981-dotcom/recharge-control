from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse
import base64
import ctypes
import datetime
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from xml.sax.saxutils import escape as xml_escape

import business_v2_control
from exchange_rate_floor import (
    ExchangeRateFloorError,
    calculate_usd_balance_floor,
    fetch_ecb_daily_rates,
)
from yika_api import DEFAULT_BASE_URL as YIKA_DEFAULT_BASE_URL
from yika_api import YiKaApiError, YiKaClient


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(
    os.environ.get("LOCAL_CONSOLE_DB_PATH", BASE_DIR / "local_console.db")
).resolve()
EXPORT_DIR = Path(
    os.environ.get("LOCAL_CONSOLE_EXPORT_DIR", BASE_DIR / "exports")
).resolve()
DEFAULT_SERVER_URL = "https://recharge.superchange.top"
MANUAL_SUCCESS_MESSAGE = "该订单手动处理完成，账号已经升级成功"
TOKEN_CANDIDATES = [
    BASE_DIR / "worker_token.txt",
    BASE_DIR.parent / "worker_token.txt",
]
V2_HELPER_DIR = Path(os.environ.get("V2_HELPER_DIR", BASE_DIR.parent / "local-chatgpt-plus-helper-v2")).resolve()
V2_GUI_PATH = V2_HELPER_DIR / "gui.ps1"
V2_TRIGGER_PATH = V2_HELPER_DIR / "auto-intake-trigger.json"
V2_HEARTBEAT_PATH = V2_HELPER_DIR / "auto-intake-heartbeat.json"
V2_CONFIG_PATH = V2_HELPER_DIR / "config.json"
AUTOMATION_HEARTBEAT_MAX_AGE = 8
AUTOMATION_CHECK_INTERVAL = 3
AUTOMATION_LAUNCH_COOLDOWN = 15
AUTOMATION_YIKA_CHECK_INTERVAL = 10
AUTOMATIC_BALANCE_REFRESH_INTERVAL = 2 * 60 * 60
AUTOMATIC_BALANCE_BUFFER_USD = 0.10
AUTOMATION_YIKA_RETRY_BASE_SECONDS = 5
AUTOMATION_YIKA_RETRY_MAX_SECONDS = 60
AUTOMATION_CLOUD_RETRY_BASE_SECONDS = 5
AUTOMATION_CLOUD_RETRY_MAX_SECONDS = 60
CLOUD_HEARTBEAT_INTERVAL = 15
REMOTE_LIVENESS_POLL_SECONDS = 15
REMOTE_WORKER_ID = "us-chrome-01"
REMOTE_BROWSER_TYPE = "chrome"
REMOTE_DISPLAY_ID = ":101"
REMOTE_RESULT_STATUSES = {"success", "manual_review"}
REMOTE_ORDER_FIELDS = (
    "order_id",
    "code",
    "account",
    "email",
    "data_type",
    "submitted_at",
)
RETIRED_REMOTE_FIELDS = {
    "attempt_id",
    "attempt_count",
    "lease_token",
    "lease_expires_at",
    "stage",
    "stage_message",
    "stage_updated_at",
    "current_stage",
    "profile",
    "account_profile",
    "customer_name",
    "account_plan",
    "verified_email",
    "account_profile_error",
    "subscription_status",
    "subscription_succeeded_at",
    "renewal_cancel_status",
    "renewal_cancelled_at",
    "renewal_cancel_message",
    "stop_requested",
    "resume",
}
WORKER_ID = os.environ.get(
    "RECHARGE_WORKER_ID", f"{socket.gethostname()}-local-console"
).strip()[:120]
ALLOW_LEGACY_V2_AUTOMATION = (
    os.environ.get("ALLOW_LEGACY_V2_AUTOMATION", "0").strip().lower()
    not in {"0", "false", "no", "off"}
)
_AUTOMATION_CHECK_LOCK = threading.Lock()
_YIKA_REFRESH_LOCK = threading.Lock()
_AUTOMATION_WAKE = threading.Event()
_AUTOMATION_LAST_LAUNCH = 0.0
_AUTOMATION_LAST_YIKA_CHECK = 0.0
_AUTOMATION_LAST_YIKA_RESULT = None
_AUTOMATION_YIKA_TRANSIENT_FAILURES = 0
_AUTOMATION_YIKA_NEXT_RETRY_AT = 0.0
_AUTOMATION_YIKA_RECOVERY_LOCK = threading.Lock()
_AUTOMATION_CLOUD_TRANSIENT_FAILURES = 0
_AUTOMATION_CLOUD_NEXT_RETRY_AT = 0.0
_AUTOMATION_CLOUD_RECOVERY_LOCK = threading.Lock()
_LAST_CLOUD_HEARTBEAT = 0.0
_FAULT_NOTIFICATION_CACHE = {}
_AUTOMATIC_BALANCE_REFRESH_LOCK = threading.Lock()
_AUTOMATIC_BALANCE_LAST_ATTEMPT = 0.0
_VERIFICATION_RESUME_LOCK = threading.Lock()
_VERIFICATION_RESUME_REQUESTS = {}
_REMOTE_CLAIM_LOCK = threading.Lock()


class CloudTransportError(RuntimeError):
    def __init__(self, message, retryable=True, detail=None):
        super().__init__(message)
        self.retryable = bool(retryable)
        self.detail = detail or {}


class CloudApiError(RuntimeError):
    def __init__(self, status_code, payload=None):
        self.status_code = int(status_code)
        self.payload = payload if isinstance(payload, dict) else {}
        super().__init__(
            str(self.payload.get("message") or f"云端接口返回 HTTP {self.status_code}")
        )

CARD_EXTRA_COLUMNS = {
    "source_type": "text default 'manual'",
    "provider_name": "text",
    "provider_card_id": "text",
    "provider_meta": "text",
    "needs_runtime_cvv": "integer default 1",
    "failure_limit": "integer default 0",
    "reserved_order_id": "integer",
    "reserved_at": "text",
    "reservation_token": "text",
}

PROVIDER_EXTRA_COLUMNS = {
    "account": "text",
    "api_token": "text",
    "token_updated_at": "text",
}

AUTOMATION_EXTRA_COLUMNS = {
    "minimum_balance": "real default 0",
    "balance_floor_checkout_amount": "real default 0",
    "balance_floor_checkout_currency": "text default 'PHP'",
    "balance_floor_estimated_usd": "real",
    "balance_floor_rate": "real",
    "balance_floor_source": "text default 'ECB'",
    "balance_floor_source_date": "text",
    "balance_floor_last_checked_at": "text",
    "balance_floor_last_updated_at": "text",
    "balance_floor_last_message": "text default ''",
    "last_yika_check_at": "text",
    "last_yika_message": "text default ''",
    "notification_mode": "text default 'disabled'",
    "notification_url": "text default ''",
    "last_notification_at": "text",
    "last_notification_message": "text default ''",
    "wecom_corp_id": "text default ''",
    "wecom_agent_id": "text default ''",
    "wecom_secret_protected": "text default ''",
    "wecom_proxy_protected": "text default ''",
    "wecom_to_user": "text default '@all'",
    "remote_dispatch_enabled": "integer default 0",
    "emergency_stop_active": "integer default 0",
    "remote_dispatch_updated_at": "text",
    "remote_dispatch_message": "text default '美国 worker 调度已关闭'",
    "remote_protocol_version": "text default ''",
    "remote_cloud_close_pending": "integer default 0",
    "remote_cloud_close_message": "text default ''",
    "remote_liveness_fault_notified": "integer default 0",
}

_WECOM_APP_TOKEN_CACHE = {
    "key": None,
    "token": "",
    "expires_at": 0.0,
}
LINUX_SECRET_ENV_NAMES = {
    "WECOM_SECRET",
    "WECOM_PROXY_URL",
}


def windows_secret_backend():
    return os.name == "nt"


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_ulong),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def protect_local_secret(value):
    raw = str(value or "").encode("utf-8")
    if not raw:
        return ""
    if not windows_secret_backend():
        raise RuntimeError("企业微信密钥加密仅支持当前 Windows 中控台")
    source = ctypes.create_string_buffer(raw)
    source_blob = _DataBlob(
        len(raw), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte))
    )
    protected_blob = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not crypt32.CryptProtectData(
        ctypes.byref(source_blob),
        "LocalRechargeConsole",
        None,
        None,
        None,
        0x1,
        ctypes.byref(protected_blob),
    ):
        raise OSError(ctypes.get_last_error(), "Windows 无法加密企业微信配置")
    try:
        protected = ctypes.string_at(protected_blob.pbData, protected_blob.cbData)
        return base64.b64encode(protected).decode("ascii")
    finally:
        kernel32.LocalFree(protected_blob.pbData)


def unprotect_local_secret(value):
    token = str(value or "").strip()
    if not token:
        return ""
    if not windows_secret_backend():
        if not token.startswith("env:"):
            raise RuntimeError("Linux 中控只能读取环境变量形式的企业微信密钥")
        env_name = token[4:]
        if env_name not in LINUX_SECRET_ENV_NAMES:
            raise RuntimeError("Linux 企业微信密钥引用不在允许列表中")
        resolved = os.environ.get(env_name, "").strip()
        if not resolved:
            raise RuntimeError(f"Linux 环境变量 {env_name} 未配置")
        return resolved
    try:
        raw = base64.b64decode(token, validate=True)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("本机企业微信加密配置已损坏") from exc
    source = ctypes.create_string_buffer(raw)
    source_blob = _DataBlob(
        len(raw), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte))
    )
    clear_blob = _DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source_blob),
        None,
        None,
        None,
        None,
        0x1,
        ctypes.byref(clear_blob),
    ):
        raise OSError(ctypes.get_last_error(), "Windows 无法解密企业微信配置")
    try:
        return ctypes.string_at(clear_blob.pbData, clear_blob.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(clear_blob.pbData)


def ensure_columns(c, table, columns):
    existing = {row["name"] for row in c.execute(f"pragma table_info({table})").fetchall()}
    for name, ddl in columns.items():
        if name not in existing:
            c.execute(f"alter table {table} add column {name} {ddl}")


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def export_stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def write_export_payload(prefix, payload):
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"{prefix}_{export_stamp()}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def clean_filename_part(value):
    text = str(value or "").strip()
    if not text:
        return "unknown"
    cleaned = []
    for ch in text:
        if ch.isalnum() or ch in ("-", "_"):
            cleaned.append(ch)
        elif ch in (" ", ":", "/", "\\", "."):
            cleaned.append("-")
    result = "".join(cleaned).strip("-_")
    while "--" in result:
        result = result.replace("--", "-")
    return result or "unknown"


def time_for_filename(value):
    text = str(value or "").strip()
    if not text:
        return ""
    digits = "".join(ch if ch.isdigit() else " " for ch in text).split()
    joined = "".join(digits)
    if len(joined) >= 14:
        return f"{joined[:8]}-{joined[8:14]}"
    if len(joined) >= 8:
        return joined[:8]
    return clean_filename_part(text)


def export_range_label(rows, time_keys, start_at="", end_at=""):
    values = []
    for row in rows:
        for key in time_keys:
            value = row.get(key)
            if value:
                values.append(str(value))
                break
    if values:
        start_value = min(values)
        end_value = max(values)
    else:
        start_value = start_at
        end_value = end_at
    start_part = time_for_filename(start_value) or "no-start"
    end_part = time_for_filename(end_value) or "no-end"
    return f"{start_part}_to_{end_part}"


def excel_column_name(index):
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def xlsx_cell(ref, value, style=None):
    style_attr = f' s="{int(style)}"' if style is not None else ""
    if value is None:
        value = ""
    if isinstance(value, bool):
        return f'<c r="{ref}"{style_attr} t="inlineStr"><is><t>{"是" if value else "否"}</t></is></c>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{ref}"{style_attr}><v>{value}</v></c>'
    safe = []
    for ch in str(value):
        code = ord(ch)
        if ch in ("\t", "\n", "\r") or code >= 32:
            safe.append(ch)
        else:
            safe.append(" ")
    text = xml_escape("".join(safe))
    return f'<c r="{ref}"{style_attr} t="inlineStr"><is><t>{text}</t></is></c>'


def write_xlsx(path, sheet_name, headers, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_sheet = xml_escape(str(sheet_name or "Sheet1")[:31])
    all_rows = [headers] + rows
    row_xml = []
    for row_index, row in enumerate(all_rows, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            cells.append(xlsx_cell(
                f"{excel_column_name(col_index)}{row_index}",
                value,
                style=1 if row_index == 1 else None,
            ))
        row_attrs = ' ht="22" customHeight="1"' if row_index == 1 else ""
        row_xml.append(f'<row r="{row_index}"{row_attrs}>{"".join(cells)}</row>')

    col_defs = []
    for col_index, header in enumerate(headers, start=1):
        max_len = len(str(header or ""))
        for row in rows[:200]:
            if col_index - 1 < len(row):
                max_len = max(max_len, len(str(row[col_index - 1] or "")))
        width = min(max(max_len + 2, 10), 60)
        col_defs.append(f'<col min="{col_index}" max="{col_index}" width="{width}" customWidth="1"/>')

    last_col = excel_column_name(max(1, len(headers)))
    last_row = max(1, len(all_rows))
    dimension = f"A1:{last_col}{last_row}"
    sheet_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <dimension ref="{dimension}"/>
  <sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>
  <cols>{"".join(col_defs)}</cols>
  <sheetData>{"".join(row_xml)}</sheetData>
  <autoFilter ref="{dimension}"/>
</worksheet>'''
    workbook_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="{safe_sheet}" sheetId="1" r:id="rId1"/></sheets>
</workbook>'''
    workbook_rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>'''
    root_rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>'''
    content_types = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>'''
    styles_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="2">
    <font><sz val="11"/><name val="Calibri"/><family val="2"/></font>
    <font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/><family val="2"/></font>
  </fonts>
  <fills count="3">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF2563EB"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="2">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>'''
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return path


def conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute(
        "create table if not exists cards("
        "id integer primary key autoincrement,"
        "label text,"
        "enabled integer default 1,"
        "use_count integer default 0,"
        "success_count integer default 0,"
        "fail_count integer default 0,"
        "max_use integer default 0,"
        "cardholder_name text,"
        "card_number text,"
        "expiry text,"
        "address_line1 text,"
        "address_line2 text,"
        "city text,"
        "state text,"
        "postal_code text,"
        "country text,"
        "note text,"
        "last_used_at text,"
        "created_at text,"
        "updated_at text)"
    )
    ensure_columns(c, "cards", CARD_EXTRA_COLUMNS)
    c.execute(
        "create table if not exists card_usage_logs("
        "id integer primary key autoincrement,"
        "card_id integer,"
        "order_id integer,"
        "code text,"
        "email text,"
        "status text,"
        "message text,"
        "created_at text)"
    )
    ensure_columns(c, "card_usage_logs", {"event_key": "text"})
    c.execute(
        "create unique index if not exists idx_card_usage_event_key "
        "on card_usage_logs(event_key) where event_key is not null and event_key<>''"
    )
    c.execute(
        "create table if not exists provider_settings("
        "id integer primary key check(id=1),"
        "mode text default 'not_configured',"
        "provider_name text,"
        "api_base_url text,"
        "auth_mode text,"
        "public_config text,"
        "enabled integer default 0,"
        "notes text,"
        "created_at text,"
        "updated_at text)"
    )
    ensure_columns(c, "provider_settings", PROVIDER_EXTRA_COLUMNS)
    c.execute(
        "create table if not exists automation_settings("
        "id integer primary key check(id=1),"
        "enabled integer default 0,"
        "mode text default 'auto_intake',"
        "last_state text default 'disabled',"
        "last_message text default '自动接单已关闭',"
        "last_order_id integer,"
        "last_check_at text,"
        "last_launch_at text,"
        "updated_at text)"
    )
    ensure_columns(c, "automation_settings", AUTOMATION_EXTRA_COLUMNS)
    c.execute(
        "insert or ignore into automation_settings("
        "id,enabled,mode,last_state,last_message,updated_at"
        ") values(1,0,'auto_intake','disabled','自动接单已关闭',?)",
        (now(),),
    )
    c.execute("update automation_settings set mode='auto_run' where mode='auto_intake'")
    c.execute(
        "update automation_settings set remote_dispatch_enabled=0,emergency_stop_active=0,"
        "remote_dispatch_message='美国 Chrome 派单默认关闭',"
        "remote_dispatch_updated_at=?,remote_protocol_version='single_chrome_v1',"
        "last_state='disabled',last_message='美国 Chrome 派单默认关闭',updated_at=? "
        "where coalesce(remote_protocol_version,'')<>'single_chrome_v1'",
        (now(), now()),
    )
    if not ALLOW_LEGACY_V2_AUTOMATION:
        c.execute(
            "update automation_settings set enabled=0 "
            "where enabled<>0"
        )
    c.execute(
        "update automation_settings set notification_mode='disabled' "
        "where notification_mode not in ('disabled','wecom_app')"
    )
    c.execute("update automation_settings set notification_url='' where notification_url<>''")
    if (
        not windows_secret_backend()
        and os.environ.get("WECOM_NOTIFICATION_MODE", "").strip().lower()
        == "wecom_app"
    ):
        corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
        agent_id = os.environ.get("WECOM_AGENT_ID", "").strip()
        secret = os.environ.get("WECOM_SECRET", "").strip()
        proxy_url = os.environ.get("WECOM_PROXY_URL", "").strip()
        to_user = os.environ.get("WECOM_TO_USER", "@all").strip() or "@all"
        if corp_id and agent_id and secret and proxy_url:
            c.execute(
                "update automation_settings set notification_mode='wecom_app',"
                "wecom_corp_id=?,wecom_agent_id=?,"
                "wecom_secret_protected='env:WECOM_SECRET',"
                "wecom_proxy_protected='env:WECOM_PROXY_URL',"
                "wecom_to_user=?,updated_at=? where id=1",
                (corp_id, agent_id, to_user, now()),
            )
    c.commit()
    return c


def read_token():
    env_token = os.environ.get("WORKER_API_TOKEN", "").strip()
    if env_token:
        return env_token
    for path in TOKEN_CANDIDATES:
        if path.exists():
            token = path.read_text(encoding="utf-8").strip()
            if token:
                return token
    return ""


def server_url():
    return os.environ.get("RECHARGE_SERVER_URL", DEFAULT_SERVER_URL).rstrip("/")


def remote_worker_token():
    return os.environ.get("REMOTE_WORKER_API_TOKEN", "").strip()


def remote_identity_payload():
    return {
        "worker_id": REMOTE_WORKER_ID,
        "browser_type": REMOTE_BROWSER_TYPE,
        "display_id": REMOTE_DISPLAY_ID,
    }


def validate_remote_request(data, allowed_fields, required_fields):
    if not isinstance(data, dict):
        return 400, "请求体必须是 JSON 对象"
    extra = sorted(set(data) - set(allowed_fields))
    if extra:
        return 400, f"请求包含已删除的协议字段：{', '.join(extra)}"
    missing = sorted(field for field in required_fields if field not in data)
    if missing:
        return 400, f"请求缺少字段：{', '.join(missing)}"
    if data.get("worker_id") != REMOTE_WORKER_ID:
        return 403, "worker_id 不属于获准的美国 Chrome 工作机"
    if data.get("browser_type") != REMOTE_BROWSER_TYPE:
        return 403, "仅允许固定 Chrome 工作机，Edge 派单已永久关闭"
    if data.get("display_id") != REMOTE_DISPLAY_ID:
        return 403, "display_id 必须精确等于 :101"
    return 0, ""


def strict_positive_int(value):
    return value if type(value) is int and value > 0 else 0


def strip_retired_remote_fields(value):
    if isinstance(value, dict):
        return {
            key: strip_retired_remote_fields(item)
            for key, item in value.items()
            if key not in RETIRED_REMOTE_FIELDS
        }
    if isinstance(value, list):
        return [strip_retired_remote_fields(item) for item in value]
    return value


def validated_remote_order(value, expected_order_id):
    if not isinstance(value, dict):
        raise RuntimeError("云端领取响应缺少订单对象")
    if strict_positive_int(value.get("order_id")) != expected_order_id:
        raise RuntimeError("云端领取响应与候选订单不一致")
    for key in REMOTE_ORDER_FIELDS[1:]:
        if not isinstance(value.get(key), str):
            raise RuntimeError(f"云端领取响应中的 {key} 字段不正确")
    return {key: value[key] for key in REMOTE_ORDER_FIELDS}


def remote_payment_payload(card):
    allowed = {
        "cardholder_name",
        "card_number",
        "expiry",
        "address_line1",
        "address_line2",
        "city",
        "state",
        "postal_code",
        "country",
        "cvv",
    }
    return {key: card.get(key) for key in allowed if card.get(key) not in (None, "")}


def validated_cloud_service_state(value, context):
    if not isinstance(value, dict) or value.get("ok") is not True:
        raise RuntimeError(f"{context} 未返回权威成功响应")
    if type(value.get("submissions_enabled")) is not bool:
        raise RuntimeError(f"{context} 缺少精确的 submissions_enabled 状态")
    dispatch = value.get("remote_dispatch")
    if (
        not isinstance(dispatch, dict)
        or type(dispatch.get("enabled")) is not bool
        or type(dispatch.get("faulted")) is not bool
    ):
        raise RuntimeError(f"{context} 缺少精确的远程派单状态")
    return dispatch


def validated_cloud_heartbeat(value, context):
    dispatch = validated_cloud_service_state(value, context)
    worker = value.get("worker")
    if not isinstance(worker, dict) or type(worker.get("online")) is not bool:
        raise RuntimeError(f"{context} 缺少精确的工作机在线状态")
    if type(value.get("heartbeat_timeout_detected")) is not bool:
        raise RuntimeError(f"{context} 缺少精确的心跳超时状态")
    return dispatch, worker


def validated_cloud_preview(value):
    if not isinstance(value, dict) or value.get("ok") is not True:
        raise RuntimeError("云端候选订单响应不是权威成功响应")
    tasks = value.get("tasks")
    count = value.get("count")
    if (
        not isinstance(tasks, list)
        or len(tasks) > 1
        or type(count) is not int
        or count != len(tasks)
    ):
        raise RuntimeError("云端候选订单响应数量不明确")
    if tasks and (
        not isinstance(tasks[0], dict)
        or not strict_positive_int(tasks[0].get("order_id"))
    ):
        raise RuntimeError("云端候选订单缺少有效 order_id")
    return tasks


def cloud_api_error_message(status_code, detail):
    try:
        payload = json.loads(detail or "{}")
    except (TypeError, json.JSONDecodeError):
        payload = {}
    message = str(payload.get("message") or "").strip() if isinstance(payload, dict) else ""
    return message or f"云端接口返回 HTTP {status_code}"


def cloud_post_with_curl(url, body, token):
    with tempfile.TemporaryDirectory(prefix="recharge-cloud-") as temp_dir:
        temp_path = Path(temp_dir)
        headers_path = temp_path / "headers.txt"
        body_path = temp_path / "body.json"
        headers_path.write_text(
            "Content-Type: application/json\n"
            f"Authorization: Bearer {token}\n",
            encoding="utf-8",
        )
        body_path.write_bytes(body)
        host = urlparse(url).hostname or ""
        marker = b"\n__RECHARGE_HTTP_STATUS__:"
        command = [
            "curl.exe",
            "-sS",
            "--connect-timeout",
            "10",
            "--max-time",
            "30",
            "--request",
            "POST",
            "--header",
            f"@{headers_path}",
            "--data-binary",
            f"@{body_path}",
            "--write-out",
            marker.decode("ascii") + "%{http_code}",
        ]
        if host:
            command.extend(["--noproxy", host])
        command.append(url)
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=35,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise CloudTransportError(
                f"无法启动 Windows 云端连接：{exc}",
                detail={"exception": type(exc).__name__},
            ) from exc

    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise CloudTransportError(
            f"无法连接云端：curl 错误 {completed.returncode}: {detail}",
            detail={"curl_returncode": completed.returncode},
        )
    try:
        response_body, status_raw = completed.stdout.rsplit(marker, 1)
        status_code = int(status_raw.strip())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("云端响应缺少 HTTP 状态码") from exc
    detail = response_body.decode("utf-8", errors="replace")
    if not 200 <= status_code < 300:
        if status_code in {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}:
            raise CloudTransportError(
                f"云端接口暂时不可用（HTTP {status_code}）",
                detail={"http_status": status_code},
            )
        try:
            error_payload = json.loads(detail or "{}")
        except (TypeError, json.JSONDecodeError):
            error_payload = {"message": cloud_api_error_message(status_code, detail)}
        raise CloudApiError(status_code, error_payload)
    try:
        return json.loads(detail)
    except json.JSONDecodeError as exc:
        raise RuntimeError("云端接口返回了无法识别的数据") from exc


def cloud_post(path, payload):
    token = read_token()
    if not token:
        raise RuntimeError("没有找到 worker_token.txt。请把云端 worker_token.txt 放到本目录或 outputs 目录。")

    body = json.dumps(payload or {}).encode("utf-8")
    url = server_url() + path
    if os.name == "nt" and shutil.which("curl.exe"):
        return cloud_post_with_curl(url, body, token)
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if exc.code in {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}:
            raise CloudTransportError(
                f"云端接口暂时不可用（HTTP {exc.code}）",
                detail={"http_status": exc.code},
            ) from exc
        try:
            error_payload = json.loads(detail or "{}")
        except (TypeError, json.JSONDecodeError):
            error_payload = {"message": cloud_api_error_message(exc.code, detail)}
        raise CloudApiError(exc.code, error_payload) from exc
    except urllib.error.URLError as exc:
        raise CloudTransportError(f"无法连接云端：{exc}") from exc


def send_cloud_heartbeat(status="online", force=False):
    global _LAST_CLOUD_HEARTBEAT
    status = str(status or "online").strip().lower()
    if status not in ("online", "offline"):
        status = "online"
    if (
        status == "online"
        and not force
        and time.monotonic() - _LAST_CLOUD_HEARTBEAT < CLOUD_HEARTBEAT_INTERVAL
    ):
        return None
    heartbeat = read_v2_heartbeat()
    runtime_state = (
        "busy"
        if heartbeat.get("fresh") and heartbeat.get("state") in ("busy", "running")
        else "idle"
    )
    result = cloud_post(
        "/api/worker/heartbeat",
        {
            "worker_id": WORKER_ID,
            "browser_type": "chrome",
            "status": status,
            "runtime_state": runtime_state,
            "current_order_id": heartbeat.get("order_id") if runtime_state == "busy" else None,
            "current_stage": heartbeat.get("stage") or "",
        },
    )
    if status == "online":
        _LAST_CLOUD_HEARTBEAT = time.monotonic()
    return result


def close_cloud_submissions(message):
    try:
        return cloud_post(
            "/api/worker/submission-status",
            {
                "enabled": False,
                "message": str(message or "本地工作机已停止，暂不接收新订单")[:160],
            },
        )
    except Exception:
        return None


def read_automation_settings():
    c = conn()
    try:
        row = c.execute("select * from automation_settings where id=1").fetchone()
        return dict(row) if row else {}
    finally:
        c.close()


def remote_dispatch_payload(settings=None):
    settings = settings or read_automation_settings()
    return {
        "enabled": bool(settings.get("remote_dispatch_enabled")),
        "emergency_stop_active": bool(settings.get("emergency_stop_active")),
        "message": str(
            settings.get("remote_dispatch_message") or "美国 worker 调度已关闭"
        ),
        "updated_at": settings.get("remote_dispatch_updated_at") or "",
    }


def latch_remote_dispatch_fault(message, sync_cloud=False):
    safe_message = str(
        message or "美国 Chrome 工作机异常，派单和客户提交已关闭"
    )[:300]
    timestamp = now()
    c = conn()
    try:
        c.execute(
            "update automation_settings set remote_dispatch_enabled=0,"
            "remote_dispatch_updated_at=?,remote_dispatch_message=?,"
            "remote_cloud_close_pending=case when ?=1 then 1 else remote_cloud_close_pending end,"
            "remote_cloud_close_message=case when ?=1 then ? else remote_cloud_close_message end,"
            "last_state='remote_fault',last_message=?,last_check_at=?,updated_at=? where id=1",
            (
                timestamp,
                safe_message,
                1 if sync_cloud else 0,
                1 if sync_cloud else 0,
                safe_message,
                safe_message,
                timestamp,
                timestamp,
            ),
        )
        c.commit()
    finally:
        c.close()
    if sync_cloud:
        sync_pending_remote_cloud_close()
    _AUTOMATION_WAKE.set()
    return remote_dispatch_payload()


def sync_pending_remote_cloud_close():
    settings = read_automation_settings()
    if not bool(settings.get("remote_cloud_close_pending")):
        return True
    safe_message = str(
        settings.get("remote_cloud_close_message")
        or settings.get("remote_dispatch_message")
        or "美国 Chrome 工作机异常，派单和客户提交已关闭"
    )[:300]
    try:
        result = cloud_post(
            "/api/worker/submission-status",
            {
                "enabled": False,
                "message": safe_message,
                "remote_dispatch_enabled": False,
                "remote_dispatch_faulted": True,
                "remote_dispatch_message": safe_message,
            },
        )
        dispatch = validated_cloud_service_state(result, "云端闭门同步")
        if (
            result["submissions_enabled"] is not False
            or dispatch["enabled"] is not False
            or dispatch["faulted"] is not True
        ):
            raise RuntimeError("云端闭门状态尚未全部持久生效")
    except Exception:
        return False
    c = conn()
    try:
        c.execute(
            "update automation_settings set remote_cloud_close_pending=0,"
            "remote_cloud_close_message='',updated_at=? where id=1 "
            "and remote_cloud_close_pending=1 and remote_cloud_close_message=?",
            (now(), safe_message),
        )
        c.commit()
    finally:
        c.close()
    return True


def mark_remote_order_manual_review(order_id, message, fault_message):
    latch_remote_dispatch_fault(
        fault_message,
        sync_cloud=True,
    )
    notify_remote_liveness_fault_once(fault_message)
    try:
        result = cloud_post(
            "/api/worker/result",
            {
                **remote_identity_payload(),
                "order_id": order_id,
                "status": "manual_review",
                "message": str(message or "领取确认不明确，请人工核对")[:500],
            },
        )
        return bool(
            isinstance(result, dict)
            and result.get("ok") is True
            and result.get("accepted") is True
            and type(result.get("order_id")) is int
            and result.get("order_id") == order_id
            and type(result.get("status")) is str
            and result.get("status") == "manual_review"
            and type(result.get("idempotent")) is bool
        )
    except Exception:
        return False


def notify_remote_liveness_fault_once(message):
    c = conn()
    try:
        c.execute("begin immediate")
        row = c.execute(
            "select remote_liveness_fault_notified from automation_settings where id=1"
        ).fetchone()
        if row and bool(row["remote_liveness_fault_notified"]):
            c.rollback()
            return False
        c.execute(
            "update automation_settings set remote_liveness_fault_notified=1,updated_at=? where id=1",
            (now(),),
        )
        c.commit()
    finally:
        c.close()
    try:
        send_fault_notification_once(
            "remote-worker:liveness-timeout",
            "美国 Chrome 工作机需要人工复核",
            str(message or "美国 Chrome 工作机异常，已关闭新派单和客户提交")[:500],
            cooldown_seconds=24 * 60 * 60,
        )
    except Exception:
        pass
    return True


def remote_liveness_check_once():
    local_dispatch = remote_dispatch_payload()
    try:
        sync_pending_remote_cloud_close()
        result = cloud_post("/api/worker/submission-status", {})
        cloud_dispatch = validated_cloud_service_state(result, "云端 liveness")
        faulted = bool(
            cloud_dispatch.get("faulted")
            or (local_dispatch["enabled"] and not cloud_dispatch.get("enabled"))
        )
        if not faulted:
            return {"ok": True, "faulted": False}
        message = str(
            cloud_dispatch.get("message")
            or result.get("message")
            or "美国 Chrome 工作机心跳超时，已关闭新派单和客户提交"
        )[:300]
        latch_remote_dispatch_fault(message, sync_cloud=False)
        notify_remote_liveness_fault_once(message)
        return {"ok": True, "faulted": True, "message": message}
    except Exception as exc:
        if not local_dispatch["enabled"]:
            return {"ok": False, "faulted": False, "message": str(exc)}
        message = f"无法确认美国 Chrome 工作机在线状态：{exc}"
        latch_remote_dispatch_fault(message, sync_cloud=True)
        notify_remote_liveness_fault_once(message)
        return {"ok": False, "faulted": True, "message": message}


def remote_liveness_loop(stop_event):
    while not stop_event.wait(REMOTE_LIVENESS_POLL_SECONDS):
        remote_liveness_check_once()


def set_remote_dispatch_enabled(enabled, message=""):
    enabled = bool(enabled)
    if enabled and not remote_worker_token():
        raise RuntimeError("无法开启美国 worker 调度：REMOTE_WORKER_API_TOKEN 尚未配置")

    if enabled:
        heartbeat = read_v2_heartbeat()
        if heartbeat.get("fresh") and (
            heartbeat.get("order_id")
            or str(heartbeat.get("state") or "").lower() in {"busy", "running"}
        ):
            raise RuntimeError("旧 V2 仍有运行中的订单，不能切换到美国 worker 调度")
        clear_automation_trigger_for_setting(False)
        reset_yika_recovery_state()
        reset_cloud_recovery_state()
        state = "remote_waiting"
        safe_message = str(
            message or "美国 Chrome 工作机派单已开启，旧 V2 自动接单已关闭"
        )[:300]
    else:
        state = "disabled"
        safe_message = str(message or "美国 worker 调度已关闭")[:300]

    cloud_post(
        "/api/worker/submission-status",
        {
            "remote_dispatch_enabled": enabled,
            "remote_dispatch_faulted": False,
            "remote_dispatch_message": safe_message,
        },
    )
    timestamp = now()
    c = conn()
    try:
        c.execute(
            "update automation_settings set remote_dispatch_enabled=?,"
            "emergency_stop_active=0,remote_dispatch_updated_at=?,"
            "remote_dispatch_message=?,remote_cloud_close_pending=0,"
            "remote_cloud_close_message='',remote_liveness_fault_notified=0,"
            "enabled=case when ?=1 then 0 else enabled end,"
            "last_state=case when ?=1 then ? else last_state end,"
            "last_message=case when ?=1 then ? else last_message end,updated_at=? where id=1",
            (
                1 if enabled else 0,
                timestamp,
                safe_message,
                1 if enabled else 0,
                1 if enabled else 0,
                state,
                1 if enabled else 0,
                safe_message,
                timestamp,
            ),
        )
        c.commit()
    finally:
        c.close()
    if not enabled:
        close_cloud_submissions("美国 worker 调度已关闭，暂不接收新订单")
    _AUTOMATION_WAKE.set()
    return automation_payload()


def activate_emergency_stop(message):
    safe_message = str(message or "操作员触发紧急停止")[:300]
    timestamp = now()
    c = conn()
    try:
        c.execute(
            "update automation_settings set enabled=0,remote_dispatch_enabled=0,"
            "emergency_stop_active=1,remote_dispatch_updated_at=?,"
            "remote_dispatch_message=?,last_state='emergency_stop',"
            "last_message=?,last_check_at=?,updated_at=? where id=1",
            (timestamp, safe_message, safe_message, timestamp, timestamp),
        )
        c.commit()
    finally:
        c.close()
    reset_yika_recovery_state()
    reset_cloud_recovery_state()
    _AUTOMATION_WAKE.set()
    return automation_payload()


def as_float(value, default=0.0):
    try:
        return float(value)
    except Exception:
        return default


def read_v2_expected_checkout():
    try:
        config = json.loads(V2_CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ExchangeRateFloorError("V2 配置不存在，无法读取预期结账金额") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ExchangeRateFloorError("V2 配置无法读取或不是有效 JSON") from exc

    amount = as_float(config.get("expectedCheckoutAmount"), 0.0)
    currency = str(config.get("expectedCheckoutCurrency") or "PHP").strip().upper()
    if amount <= 0:
        raise ExchangeRateFloorError("请先在 V2 中设置大于 0 的预期结账金额")
    if len(currency) != 3 or not currency.isalpha():
        raise ExchangeRateFloorError("V2 预期结账币种必须是三位字母代码")
    return amount, currency


def automatic_balance_floor_payload(settings=None):
    settings = settings or read_automation_settings()
    return {
        "enabled": True,
        "refresh_interval_seconds": AUTOMATIC_BALANCE_REFRESH_INTERVAL,
        "refresh_interval_hours": AUTOMATIC_BALANCE_REFRESH_INTERVAL // 3600,
        "fixed_buffer_usd": AUTOMATIC_BALANCE_BUFFER_USD,
        "checkout_amount": max(
            0.0,
            as_float(settings.get("balance_floor_checkout_amount"), 0.0),
        ),
        "checkout_currency": str(
            settings.get("balance_floor_checkout_currency") or "PHP"
        ).strip().upper(),
        "estimated_usd": (
            None
            if settings.get("balance_floor_estimated_usd") is None
            else max(
                0.0,
                as_float(settings.get("balance_floor_estimated_usd"), 0.0),
            )
        ),
        "usd_per_checkout_currency": (
            None
            if settings.get("balance_floor_rate") is None
            else max(0.0, as_float(settings.get("balance_floor_rate"), 0.0))
        ),
        "source": str(settings.get("balance_floor_source") or "ECB"),
        "source_date": settings.get("balance_floor_source_date") or "",
        "last_checked_at": settings.get("balance_floor_last_checked_at") or "",
        "last_updated_at": settings.get("balance_floor_last_updated_at") or "",
        "message": settings.get("balance_floor_last_message") or "",
    }


def _record_automatic_balance_floor_failure(message):
    safe_message = str(message or "自动汇率余额下限更新失败")[:300]
    c = conn()
    try:
        c.execute(
            "update automation_settings set balance_floor_last_checked_at=?,"
            "balance_floor_last_message=? where id=1",
            (now(), safe_message),
        )
        c.commit()
    finally:
        c.close()


def refresh_automatic_balance_floor(force=False, rate_fetcher=None):
    global _AUTOMATIC_BALANCE_LAST_ATTEMPT
    current_monotonic = time.monotonic()
    if (
        not force
        and _AUTOMATIC_BALANCE_LAST_ATTEMPT
        and current_monotonic - _AUTOMATIC_BALANCE_LAST_ATTEMPT
        < AUTOMATIC_BALANCE_REFRESH_INTERVAL
    ):
        settings = read_automation_settings()
        return {
            "ok": True,
            "updated": False,
            "due": False,
            "minimum_balance": max(
                0.0,
                as_float(settings.get("minimum_balance"), 0.0),
            ),
            "automatic_balance_floor": automatic_balance_floor_payload(settings),
        }

    if not _AUTOMATIC_BALANCE_REFRESH_LOCK.acquire(blocking=False):
        settings = read_automation_settings()
        return {
            "ok": True,
            "updated": False,
            "due": True,
            "message": "汇率余额下限正在更新",
            "minimum_balance": max(
                0.0,
                as_float(settings.get("minimum_balance"), 0.0),
            ),
            "automatic_balance_floor": automatic_balance_floor_payload(settings),
        }

    try:
        current_monotonic = time.monotonic()
        if (
            not force
            and _AUTOMATIC_BALANCE_LAST_ATTEMPT
            and current_monotonic - _AUTOMATIC_BALANCE_LAST_ATTEMPT
            < AUTOMATIC_BALANCE_REFRESH_INTERVAL
        ):
            settings = read_automation_settings()
            return {
                "ok": True,
                "updated": False,
                "due": False,
                "minimum_balance": max(
                    0.0,
                    as_float(settings.get("minimum_balance"), 0.0),
                ),
                "automatic_balance_floor": automatic_balance_floor_payload(settings),
            }
        _AUTOMATIC_BALANCE_LAST_ATTEMPT = current_monotonic

        try:
            checkout_amount, checkout_currency = read_v2_expected_checkout()
            quote = (rate_fetcher or fetch_ecb_daily_rates)()
            calculation = calculate_usd_balance_floor(
                checkout_amount,
                checkout_currency,
                quote.get("rates") or {},
                fixed_buffer_usd=AUTOMATIC_BALANCE_BUFFER_USD,
            )
            minimum_balance = float(calculation["minimum_balance"])
            estimated_usd = float(calculation["estimated_usd"])
            usd_rate = float(calculation["usd_per_checkout_currency"])
            source = str(quote.get("source") or "ECB")[:40]
            source_date = str(quote.get("published_date") or "")[:40]
            checked_at = now()
            message = (
                f"每 2 小时自动更新：{checkout_amount:g} {checkout_currency} "
                f"≈ {estimated_usd:.4f} USD，结果加 0.10 USD，"
                f"余额下限为 {minimum_balance:.2f} USD"
            )
            c = conn()
            try:
                c.execute(
                    "update automation_settings set minimum_balance=?,"
                    "balance_floor_checkout_amount=?,balance_floor_checkout_currency=?,"
                    "balance_floor_estimated_usd=?,balance_floor_rate=?,"
                    "balance_floor_source=?,balance_floor_source_date=?,"
                    "balance_floor_last_checked_at=?,balance_floor_last_updated_at=?,"
                    "balance_floor_last_message=?,updated_at=? where id=1",
                    (
                        minimum_balance,
                        checkout_amount,
                        checkout_currency,
                        estimated_usd,
                        usd_rate,
                        source,
                        source_date,
                        checked_at,
                        checked_at,
                        message[:300],
                        checked_at,
                    ),
                )
                c.commit()
            finally:
                c.close()
            return {
                "ok": True,
                "updated": True,
                "due": True,
                "minimum_balance": minimum_balance,
                "automatic_balance_floor": automatic_balance_floor_payload(),
            }
        except CloudApiError as exc:
            return json_response(self, exc.status_code, exc.payload)
        except Exception as exc:
            message = f"自动汇率余额下限更新失败，继续保留上次有效值：{exc}"
            _record_automatic_balance_floor_failure(message)
            settings = read_automation_settings()
            return {
                "ok": False,
                "updated": False,
                "due": True,
                "message": message,
                "minimum_balance": max(
                    0.0,
                    as_float(settings.get("minimum_balance"), 0.0),
                ),
                "automatic_balance_floor": automatic_balance_floor_payload(settings),
            }
    finally:
        _AUTOMATIC_BALANCE_REFRESH_LOCK.release()


def read_v2_heartbeat():
    result = {
        "fresh": False,
        "state": "offline",
        "order_id": None,
        "pid": None,
        "age_seconds": None,
        "stage": "",
    }
    if not V2_HEARTBEAT_PATH.exists():
        return result
    try:
        age = max(0.0, time.time() - V2_HEARTBEAT_PATH.stat().st_mtime)
        data = json.loads(V2_HEARTBEAT_PATH.read_text(encoding="utf-8"))
        result.update({
            "fresh": age <= AUTOMATION_HEARTBEAT_MAX_AGE,
            "state": str(data.get("state") or "idle"),
            "order_id": data.get("orderId", data.get("order_id")),
            "pid": data.get("pid"),
            "age_seconds": round(age, 1),
            "stage": str(data.get("stage") or ""),
        })
    except Exception:
        result["state"] = "invalid"
    return result


def automation_payload():
    settings = read_automation_settings()
    wecom_proxy_hint = ""
    if settings.get("wecom_proxy_protected"):
        try:
            parsed_proxy = urlparse(unprotect_local_secret(settings["wecom_proxy_protected"]))
            if parsed_proxy.scheme and parsed_proxy.netloc:
                wecom_proxy_hint = f"{parsed_proxy.scheme}://{parsed_proxy.netloc}/***"
        except Exception:
            wecom_proxy_hint = "本机加密配置无法读取"
    notification_mode = settings.get("notification_mode") or "disabled"
    if notification_mode not in ("disabled", "wecom_app"):
        notification_mode = "disabled"
    wecom_app_ready = all(
        str(settings.get(key) or "").strip()
        for key in (
            "wecom_corp_id",
            "wecom_agent_id",
            "wecom_secret_protected",
            "wecom_proxy_protected",
        )
    )
    notification_configured = notification_mode == "wecom_app" and wecom_app_ready
    corp_id = str(settings.get("wecom_corp_id") or "").strip()
    corp_hint = ""
    if corp_id:
        corp_hint = corp_id if len(corp_id) <= 8 else f"{corp_id[:4]}***{corp_id[-4:]}"
    return {
        "ok": True,
        "enabled": bool(settings.get("enabled")),
        "legacy_v2_allowed": ALLOW_LEGACY_V2_AUTOMATION,
        "mode": settings.get("mode") or "auto_intake",
        "state": settings.get("last_state") or "disabled",
        "message": settings.get("last_message") or "",
        "order_id": settings.get("last_order_id"),
        "last_check_at": settings.get("last_check_at") or "",
        "last_launch_at": settings.get("last_launch_at") or "",
        "updated_at": settings.get("updated_at") or "",
        "minimum_balance": max(0.0, as_float(settings.get("minimum_balance"), 0.0)),
        "remote_dispatch": remote_dispatch_payload(settings),
        "automatic_balance_floor": automatic_balance_floor_payload(settings),
        "last_yika_check_at": settings.get("last_yika_check_at") or "",
        "last_yika_message": settings.get("last_yika_message") or "",
        "notification": {
            "mode": notification_mode,
            "configured": notification_configured,
            "secret_backend": "windows_dpapi"
            if windows_secret_backend()
            else "linux_environment",
            "url_hint": wecom_proxy_hint if notification_mode == "wecom_app" else "",
            "last_at": settings.get("last_notification_at") or "",
            "last_message": settings.get("last_notification_message") or "",
            "wecom_app": {
                "corp_id_hint": corp_hint,
                "agent_id": str(settings.get("wecom_agent_id") or ""),
                "to_user": str(settings.get("wecom_to_user") or "@all"),
                "secret_configured": bool(settings.get("wecom_secret_protected")),
                "proxy_configured": bool(settings.get("wecom_proxy_protected")),
            },
        },
        "v2_online": read_v2_heartbeat(),
    }


def save_notification_settings(
    mode,
    webhook_url="",
    wecom_corp_id="",
    wecom_agent_id="",
    wecom_secret="",
    wecom_to_user="",
):
    allowed = {"disabled", "wecom_app"}
    mode = str(mode or "disabled").strip()
    if mode not in allowed:
        raise ValueError("不支持的通知方式")

    existing = read_automation_settings()
    webhook_url = str(webhook_url or "").strip()

    corp_id = str(wecom_corp_id or "").strip() or str(existing.get("wecom_corp_id") or "").strip()
    agent_id = str(wecom_agent_id or "").strip() or str(existing.get("wecom_agent_id") or "").strip()
    to_user = str(wecom_to_user or "").strip() or str(existing.get("wecom_to_user") or "@all").strip()
    secret_protected = str(existing.get("wecom_secret_protected") or "").strip()
    proxy_protected = str(existing.get("wecom_proxy_protected") or "").strip()
    if mode == "wecom_app":
        if not windows_secret_backend():
            if wecom_secret or webhook_url:
                raise ValueError(
                    "Linux 中控禁止通过网页提交企业微信 Secret 或代理 URL；"
                    "请写入受保护的服务环境变量"
                )
            corp_id = os.environ.get("WECOM_CORP_ID", corp_id).strip()
            agent_id = os.environ.get("WECOM_AGENT_ID", agent_id).strip()
            to_user = os.environ.get("WECOM_TO_USER", to_user).strip() or "@all"
            if os.environ.get("WECOM_SECRET", "").strip():
                secret_protected = "env:WECOM_SECRET"
            if os.environ.get("WECOM_PROXY_URL", "").strip():
                proxy_protected = "env:WECOM_PROXY_URL"
        if not re.fullmatch(r"ww[A-Za-z0-9_-]+", corp_id):
            raise ValueError("企业 ID 格式不正确，应以 ww 开头")
        if not agent_id.isdigit() or int(agent_id) <= 0:
            raise ValueError("AgentId 必须是大于 0 的数字")
        if any(ord(ch) < 32 for ch in to_user) or len(to_user) > 500:
            raise ValueError("接收人 UID 格式不正确")
        if wecom_secret and windows_secret_backend():
            secret_protected = protect_local_secret(str(wecom_secret).strip())
        if not secret_protected:
            raise ValueError("请填写企业微信自建应用 Secret")
        if webhook_url and windows_secret_backend():
            parsed_proxy = urlparse(webhook_url)
            if (
                parsed_proxy.scheme != "https"
                or not parsed_proxy.netloc
                or "/serverchan/" not in parsed_proxy.path
                or parsed_proxy.query
                or parsed_proxy.fragment
            ):
                raise ValueError("云端代理 URL 不正确，请点击“读取云端代理配置”自动填写")
            proxy_protected = protect_local_secret(webhook_url.rstrip("/"))
        if not proxy_protected:
            raise ValueError("请先点击“读取云端代理配置”取得代理 URL")
    webhook_url = ""

    c = conn()
    try:
        c.execute(
            "update automation_settings set notification_mode=?,notification_url=?,"
            "wecom_corp_id=?,wecom_agent_id=?,wecom_secret_protected=?,"
            "wecom_proxy_protected=?,wecom_to_user=?,updated_at=? where id=1",
            (
                mode,
                webhook_url,
                corp_id,
                agent_id,
                secret_protected,
                proxy_protected,
                to_user,
                now(),
            ),
        )
        c.commit()
    finally:
        c.close()
    return automation_payload()


def record_notification_result(message):
    safe_message = str(message or "")[:500]
    c = conn()
    try:
        c.execute(
            "update automation_settings set last_notification_at=?,last_notification_message=?,updated_at=? where id=1",
            (now(), safe_message, now()),
        )
        c.commit()
    finally:
        c.close()


def notification_request_with_curl(method, url, body=None, headers=None):
    method = str(method or "GET").upper()
    if method not in ("GET", "POST"):
        raise RuntimeError("不支持的通知请求方法")
    headers = dict(headers or {})
    with tempfile.TemporaryDirectory(prefix="recharge-notification-") as temp_dir:
        temp_path = Path(temp_dir)
        headers_path = temp_path / "headers.txt"
        body_path = temp_path / "body.bin"
        request_config_path = temp_path / "request.cfg"
        header_lines = []
        for name, value in headers.items():
            if "\r" in str(name) or "\n" in str(name) or "\r" in str(value) or "\n" in str(value):
                raise RuntimeError("通知请求头格式不正确")
            header_lines.append(f"{name}: {value}")
        headers_path.write_text("\n".join(header_lines) + "\n", encoding="utf-8")
        body_path.write_bytes(body or b"")
        escaped_url = str(url).replace("\\", "\\\\").replace('"', '\\"')
        request_config_path.write_text(f'url = "{escaped_url}"\n', encoding="utf-8")
        host = urlparse(url).hostname or ""
        marker = b"\n__RECHARGE_HTTP_STATUS__:"
        command = [
            "curl.exe",
            "-sS",
            "--connect-timeout",
            "8",
            "--max-time",
            "15",
            "--request",
            method,
            "--header",
            f"@{headers_path}",
            "--write-out",
            marker.decode("ascii") + "%{http_code}",
        ]
        if method == "POST":
            command.extend(["--data-binary", f"@{body_path}"])
        if host:
            command.extend(["--noproxy", host])
        command.extend(["--config", str(request_config_path)])
        completed = subprocess.run(command, capture_output=True, check=False, timeout=20)

    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"curl 错误 {completed.returncode}: {detail}")
    try:
        response_body, status_raw = completed.stdout.rsplit(marker, 1)
        status_code = int(status_raw.strip())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("通知接口响应缺少 HTTP 状态码") from exc
    return status_code, response_body.decode("utf-8", errors="replace").strip()


def notification_http_request(method, url, body=None, headers=None):
    headers = dict(headers or {})
    if os.name == "nt" and shutil.which("curl.exe"):
        return notification_request_with_curl(method, url, body, headers)
    request = urllib.request.Request(
        url,
        data=body if str(method).upper() == "POST" else None,
        method=str(method).upper(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return int(response.status), response.read(1000000).decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read(1000000).decode("utf-8", errors="replace").strip()


def parse_wecom_response(status_code, response_text, action):
    try:
        payload = json.loads(response_text or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"企业微信{action}返回了无法识别的数据") from exc
    if not 200 <= int(status_code) < 300:
        raise RuntimeError(f"企业微信{action}返回 HTTP {status_code}")
    error_code = payload.get("errcode", payload.get("code", -1))
    if error_code not in (0, "0"):
        message = payload.get("errmsg") or payload.get("message") or "请求失败"
        raise RuntimeError(f"企业微信{action}失败（{error_code}）：{message}")
    return payload


def get_wecom_app_token(settings, force_refresh=False):
    corp_id = str(settings.get("wecom_corp_id") or "").strip()
    secret_protected = str(settings.get("wecom_secret_protected") or "").strip()
    proxy_protected = str(settings.get("wecom_proxy_protected") or "").strip()
    if not corp_id or not secret_protected or not proxy_protected:
        raise RuntimeError("企业微信应用直连配置不完整")
    secret = unprotect_local_secret(secret_protected)
    proxy_url = unprotect_local_secret(proxy_protected).rstrip("/")
    cache_key = (corp_id, secret_protected, proxy_protected)
    if (
        not force_refresh
        and _WECOM_APP_TOKEN_CACHE["key"] == cache_key
        and _WECOM_APP_TOKEN_CACHE["token"]
        and time.time() < float(_WECOM_APP_TOKEN_CACHE["expires_at"] or 0)
    ):
        return _WECOM_APP_TOKEN_CACHE["token"], proxy_url

    token_url = f"{proxy_url}/cgi-bin/gettoken?{urlencode({'corpid': corp_id, 'corpsecret': secret})}"
    status_code, response_text = notification_http_request(
        "GET",
        token_url,
        headers={"Accept": "application/json", "User-Agent": "LocalRechargeConsole/1.0"},
    )
    payload = parse_wecom_response(status_code, response_text, "获取令牌")
    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("企业微信获取令牌成功，但响应中没有 access_token")
    expires_in = max(300, int(payload.get("expires_in") or 7200))
    _WECOM_APP_TOKEN_CACHE.update(
        {
            "key": cache_key,
            "token": access_token,
            "expires_at": time.time() + max(60, expires_in - 120),
        }
    )
    return access_token, proxy_url


def send_wecom_app_notification(settings, title, content):
    agent_id = int(str(settings.get("wecom_agent_id") or "0"))
    to_user = str(settings.get("wecom_to_user") or "@all").strip() or "@all"
    for attempt in range(2):
        access_token, proxy_url = get_wecom_app_token(settings, force_refresh=attempt > 0)
        message_url = (
            f"{proxy_url}/cgi-bin/message/send?access_token={quote(access_token, safe='')}"
        )
        body = json.dumps(
            {
                "touser": to_user,
                "msgtype": "text",
                "agentid": agent_id,
                "text": {"content": f"{title}\n{content}"},
                "safe": 0,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        status_code, response_text = notification_http_request(
            "POST",
            message_url,
            body=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "User-Agent": "LocalRechargeConsole/1.0",
            },
        )
        try:
            return parse_wecom_response(status_code, response_text, "发送应用消息")
        except RuntimeError:
            try:
                payload = json.loads(response_text or "{}")
            except json.JSONDecodeError:
                payload = {}
            if attempt == 0 and payload.get("errcode") in (40014, 42001):
                _WECOM_APP_TOKEN_CACHE.update({"key": None, "token": "", "expires_at": 0.0})
                continue
            raise
    raise RuntimeError("企业微信应用消息发送失败")


def send_configured_notification(title, content, event=None):
    settings = read_automation_settings()
    mode = str(settings.get("notification_mode") or "disabled")
    wecom_app_ready = all(
        str(settings.get(key) or "").strip()
        for key in (
            "wecom_corp_id",
            "wecom_agent_id",
            "wecom_secret_protected",
            "wecom_proxy_protected",
        )
    )
    if mode != "wecom_app" or not wecom_app_ready:
        result = {"sent": False, "message": "手机通知未配置"}
        record_notification_result(result["message"])
        return result

    try:
        send_wecom_app_notification(settings, title, content)
        message = "企业微信应用通知发送成功"
        record_notification_result(message)
        return {"sent": True, "message": message}
    except Exception as exc:
        message = f"企业微信应用通知发送失败：{exc}"
        record_notification_result(message)
        return {"sent": False, "message": message}


def send_fault_notification_once(key, title, content, cooldown_seconds=300):
    cache_key = str(key or title or "fault")[:120]
    previous = float(_FAULT_NOTIFICATION_CACHE.get(cache_key) or 0)
    if time.monotonic() - previous < max(30, int(cooldown_seconds)):
        return {"sent": False, "message": "同类异常通知已在冷却时间内发送"}
    _FAULT_NOTIFICATION_CACHE[cache_key] = time.monotonic()
    return send_configured_notification(title, content, {"event": cache_key})


def queue_verification_resume(worker_id, order_id):
    key = (str(worker_id or "").strip()[:120], int(order_id))
    checkpoint = secrets.token_urlsafe(18)
    with _VERIFICATION_RESUME_LOCK:
        cutoff = time.monotonic() - 6 * 60 * 60
        stale = [
            item_key
            for item_key, item in _VERIFICATION_RESUME_REQUESTS.items()
            if float(item.get("requested_at") or 0) < cutoff
        ]
        for item_key in stale:
            _VERIFICATION_RESUME_REQUESTS.pop(item_key, None)
        _VERIFICATION_RESUME_REQUESTS[key] = {
            "checkpoint": checkpoint,
            "requested_at": time.monotonic(),
        }
    return checkpoint


def consume_verification_resume(worker_id, order_id):
    key = (str(worker_id or "").strip()[:120], int(order_id))
    with _VERIFICATION_RESUME_LOCK:
        return _VERIFICATION_RESUME_REQUESTS.pop(key, None)


def is_transient_yika_error(error):
    if isinstance(error, YiKaApiError) and bool(getattr(error, "retryable", False)):
        return True
    detail = getattr(error, "detail", None)
    if isinstance(detail, dict):
        try:
            if int(detail.get("curl_returncode") or 0) in {5, 6, 7, 18, 28, 35, 47, 52, 55, 56, 92}:
                return True
            if int(detail.get("http_status") or 0) in {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}:
                return True
        except (TypeError, ValueError):
            pass
    text = str(error or "").lower()
    return any(
        marker in text
        for marker in (
            "curl: (5)", "curl: (6)", "curl: (7)", "curl: (28)", "curl 错误 28",
            "could not connect", "connection refused", "connection reset", "timed out", "timeout",
            "temporary failure in name resolution", "could not resolve host", "tls connect error",
        )
    )


def reset_yika_recovery_state():
    global _AUTOMATION_YIKA_TRANSIENT_FAILURES, _AUTOMATION_YIKA_NEXT_RETRY_AT
    with _AUTOMATION_YIKA_RECOVERY_LOCK:
        _AUTOMATION_YIKA_TRANSIENT_FAILURES = 0
        _AUTOMATION_YIKA_NEXT_RETRY_AT = 0.0


def yika_retry_seconds_remaining():
    with _AUTOMATION_YIKA_RECOVERY_LOCK:
        remaining = _AUTOMATION_YIKA_NEXT_RETRY_AT - time.monotonic()
    return max(0, int(remaining + 0.999))


def pause_automation_for_yika_network(error, context="YiKa 实时校验", force_enable=False, minimum_balance=None):
    global _AUTOMATION_YIKA_TRANSIENT_FAILURES, _AUTOMATION_YIKA_NEXT_RETRY_AT
    with _AUTOMATION_YIKA_RECOVERY_LOCK:
        _AUTOMATION_YIKA_TRANSIENT_FAILURES += 1
        failure_count = _AUTOMATION_YIKA_TRANSIENT_FAILURES
        delay = min(
            AUTOMATION_YIKA_RETRY_MAX_SECONDS,
            AUTOMATION_YIKA_RETRY_BASE_SECONDS * (2 ** min(max(failure_count - 1, 0), 4)),
        )
        _AUTOMATION_YIKA_NEXT_RETRY_AT = time.monotonic() + delay

    reason = str(error or "网络连接失败").strip()[:180]
    message = (
        f"{context}遇到临时网络故障（第 {failure_count} 次）：{reason}；"
        f"自动接单保持开启但暂停领单，约 {delay} 秒后自动重试"
    )
    c = conn()
    try:
        if force_enable:
            minimum = max(0.0, as_float(minimum_balance, 0.0))
            c.execute(
                "update automation_settings set enabled=1,mode='auto_run',minimum_balance=?,"
                "last_state='yika_reconnecting',last_message=?,last_check_at=?,"
                "last_yika_check_at=?,last_yika_message=?,updated_at=? where id=1",
                (minimum, message, now(), now(), message, now()),
            )
        else:
            c.execute(
                "update automation_settings set last_state='yika_reconnecting',last_message=?,"
                "last_check_at=?,last_yika_check_at=?,last_yika_message=?,updated_at=? where id=1",
                (message, now(), now(), message, now()),
            )
        c.commit()
    finally:
        c.close()

    # A transient outage must not create a V2 fault trigger or close a running
    # browser. Notify only after repeated failures, then rely on the existing
    # notification cooldown while background retries continue.
    if failure_count == 3:
        try:
            send_fault_notification_once(
                "automation:yika_reconnecting",
                "YiKa 网络暂时不可用，正在自动重试",
                message,
                cooldown_seconds=900,
            )
        except Exception:
            pass
    _AUTOMATION_WAKE.set()
    return automation_payload()


def is_transient_cloud_error(error):
    return isinstance(error, CloudTransportError) and bool(getattr(error, "retryable", False))


def reset_cloud_recovery_state():
    global _AUTOMATION_CLOUD_TRANSIENT_FAILURES, _AUTOMATION_CLOUD_NEXT_RETRY_AT
    with _AUTOMATION_CLOUD_RECOVERY_LOCK:
        _AUTOMATION_CLOUD_TRANSIENT_FAILURES = 0
        _AUTOMATION_CLOUD_NEXT_RETRY_AT = 0.0


def cloud_retry_seconds_remaining():
    with _AUTOMATION_CLOUD_RECOVERY_LOCK:
        remaining = _AUTOMATION_CLOUD_NEXT_RETRY_AT - time.monotonic()
    return max(0, int(remaining + 0.999))


def pause_automation_for_cloud_network(error, context="云端订单检查", force_enable=False, minimum_balance=None):
    global _AUTOMATION_CLOUD_TRANSIENT_FAILURES, _AUTOMATION_CLOUD_NEXT_RETRY_AT
    with _AUTOMATION_CLOUD_RECOVERY_LOCK:
        _AUTOMATION_CLOUD_TRANSIENT_FAILURES += 1
        failure_count = _AUTOMATION_CLOUD_TRANSIENT_FAILURES
        delay = min(
            AUTOMATION_CLOUD_RETRY_MAX_SECONDS,
            AUTOMATION_CLOUD_RETRY_BASE_SECONDS * (2 ** min(max(failure_count - 1, 0), 4)),
        )
        _AUTOMATION_CLOUD_NEXT_RETRY_AT = time.monotonic() + delay

    reason = str(error or "网络连接失败").strip()[:180]
    message = (
        f"{context}遇到临时网络故障（第 {failure_count} 次）：{reason}；"
        f"自动接单保持开启但暂停领单，约 {delay} 秒后自动重试"
    )
    c = conn()
    try:
        if force_enable:
            minimum = max(0.0, as_float(minimum_balance, 0.0))
            c.execute(
                "update automation_settings set enabled=1,mode='auto_run',minimum_balance=?,"
                "last_state='cloud_reconnecting',last_message=?,last_check_at=?,updated_at=? where id=1",
                (minimum, message, now(), now()),
            )
        else:
            c.execute(
                "update automation_settings set last_state='cloud_reconnecting',last_message=?,"
                "last_check_at=?,updated_at=? where id=1",
                (message, now(), now()),
            )
        c.commit()
    finally:
        c.close()

    if failure_count == 3:
        try:
            send_fault_notification_once(
                "automation:cloud_reconnecting",
                "云端网络暂时不可用，正在自动重试",
                message,
                cooldown_seconds=900,
            )
        except Exception:
            pass
    _AUTOMATION_WAKE.set()
    return automation_payload()


def clear_automation_trigger_for_setting(enabled):
    if not V2_TRIGGER_PATH.exists():
        return
    try:
        trigger = json.loads(V2_TRIGGER_PATH.read_text(encoding="utf-8"))
        kind = str(trigger.get("kind") or "")
        if (enabled and kind == "automation_fault") or (not enabled and kind in {"auto_run", "auto_intake"}):
            V2_TRIGGER_PATH.unlink(missing_ok=True)
    except Exception:
        if not enabled:
            V2_TRIGGER_PATH.unlink(missing_ok=True)


def disable_automation_manual(message, order_id=None):
    safe_message = str(message or "订单需要手动处理")[:300]
    c = conn()
    try:
        c.execute(
            "update automation_settings set enabled=0,last_state='manual_required',last_message=?,"
            "last_order_id=?,last_check_at=?,updated_at=? where id=1",
            (safe_message, order_id, now(), now()),
        )
        c.commit()
    finally:
        c.close()
    _AUTOMATION_WAKE.set()
    return automation_payload()


def continue_automation_after_manual(message, order_id=None):
    safe_message = str(message or "订单需要手动处理")[:300]
    settings = read_automation_settings()
    enabled = bool(settings.get("enabled"))
    state = "waiting" if enabled else "manual_required"
    next_message = (
        f"{safe_message}；该订单已转人工，自动流程继续等待下一订单"
        if enabled
        else safe_message
    )
    c = conn()
    try:
        c.execute(
            "update automation_settings set last_state=?,last_message=?,last_order_id=?,"
            "last_check_at=?,updated_at=? where id=1",
            (state, next_message, None if enabled else order_id, now(), now()),
        )
        c.commit()
    finally:
        c.close()
    _AUTOMATION_WAKE.set()
    return automation_payload()


def set_automation_enabled(enabled, minimum_balance=None):
    enabled = bool(enabled)
    if enabled and not ALLOW_LEGACY_V2_AUTOMATION:
        raise RuntimeError("当前中控配置为美国 worker 模式，禁止开启旧 Windows V2 自动接单")
    current_settings = read_automation_settings()
    if enabled and bool(current_settings.get("remote_dispatch_enabled")):
        raise RuntimeError("请先关闭美国 worker 调度并确认没有运行中的订单，再开启旧 V2")
    if minimum_balance is None:
        minimum_balance = current_settings.get("minimum_balance", 0)
    minimum_balance = max(0.0, as_float(minimum_balance, 0.0))
    clear_automation_trigger_for_setting(enabled)
    if not enabled:
        reset_yika_recovery_state()
        reset_cloud_recovery_state()

    candidate = None
    if enabled:
        try:
            heartbeat = send_cloud_heartbeat("online", force=True)
            if heartbeat is not None and not bool(heartbeat.get("worker_online", True)):
                raise RuntimeError("云端没有确认本地工作机在线")
        except Exception as exc:
            if is_transient_cloud_error(exc):
                return pause_automation_for_cloud_network(
                    exc,
                    context="开启自动接单时的云端在线校验",
                    force_enable=True,
                    minimum_balance=minimum_balance,
                )
            disable_automation_fault(
                f"无法开启自动接单：{exc}",
                notify_v2=False,
                state="cloud_error",
            )
            raise RuntimeError(f"无法开启自动接单：{exc}") from exc
        reset_cloud_recovery_state()
        try:
            candidate = select_automation_card(minimum_balance=minimum_balance, force_refresh=True)
        except Exception as exc:
            if is_transient_yika_error(exc):
                return pause_automation_for_yika_network(
                    exc,
                    context="开启自动接单时的 YiKa 校验",
                    force_enable=True,
                    minimum_balance=minimum_balance,
                )
            disable_automation_fault(
                f"无法开启自动接单：{exc}",
                notify_v2=False,
                state="yika_error",
            )
            raise RuntimeError(f"无法开启自动接单：{exc}") from exc
        reset_yika_recovery_state()
        if not candidate:
            message = f"没有余额高于 {minimum_balance:g} 且未达使用/失败上限的可用卡"
            disable_automation_fault(message, notify_v2=False, state="no_card")
            raise RuntimeError(message)

    message = "自动接单已关闭"
    state = "disabled"
    if enabled:
        state = "waiting"
        message = "YiKa 已验证，正在等待新订单"

    c = conn()
    try:
        c.execute(
            "update automation_settings set enabled=?,mode='auto_run',minimum_balance=?,last_state=?,"
            "last_message=?,last_order_id=null,"
            "remote_dispatch_enabled=case when ?=1 then 0 else remote_dispatch_enabled end,"
            "emergency_stop_active=case when ?=1 then 0 else emergency_stop_active end,"
            "remote_dispatch_updated_at=case when ?=1 then ? else remote_dispatch_updated_at end,"
            "remote_dispatch_message=case when ?=1 then ? else remote_dispatch_message end,"
            "updated_at=? where id=1",
            (
                1 if enabled else 0,
                minimum_balance,
                state,
                message,
                1 if enabled else 0,
                1 if enabled else 0,
                1 if enabled else 0,
                now(),
                1 if enabled else 0,
                "旧 V2 模式已开启，美国 worker 调度已关闭"
                if enabled
                else "",
                now(),
            ),
        )
        c.commit()
    finally:
        c.close()
    _AUTOMATION_WAKE.set()
    return automation_payload()


def update_automation_yika(message):
    c = conn()
    try:
        c.execute(
            "update automation_settings set last_yika_check_at=?,last_yika_message=?,updated_at=? where id=1",
            (now(), str(message or "")[:300], now()),
        )
        c.commit()
    finally:
        c.close()


def write_automation_fault_trigger(message):
    V2_HELPER_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "kind": "automation_fault",
        "message": str(message or "自动接单已安全停止")[:300],
        "requested_at": now(),
    }
    temp_path = V2_TRIGGER_PATH.with_name(V2_TRIGGER_PATH.name + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, V2_TRIGGER_PATH)


def disable_automation_fault(message, notify_v2=True, state="automation_fault", notify_mobile=True):
    safe_message = str(message or "自动接单已安全停止")[:300]
    c = conn()
    try:
        c.execute(
            "update automation_settings set enabled=0,last_state=?,last_message=?,"
            "last_yika_check_at=?,last_yika_message=?,updated_at=? where id=1",
            (str(state or "automation_fault")[:80], safe_message, now(), safe_message, now()),
        )
        c.commit()
    finally:
        c.close()
    if notify_v2:
        try:
            write_automation_fault_trigger(safe_message)
        except Exception:
            pass
    if notify_mobile:
        try:
            send_fault_notification_once(
                f"automation:{state}",
                "充值自动执行已安全停止",
                safe_message,
            )
        except Exception:
            pass
    _AUTOMATION_WAKE.set()
    return automation_payload()


def update_automation_runtime(state, message, order_id=None, launched_at=None):
    c = conn()
    try:
        c.execute(
            "update automation_settings set last_state=?,last_message=?,last_order_id=?,"
            "last_check_at=?,last_launch_at=coalesce(?,last_launch_at),updated_at=? where id=1",
            (state, message, order_id, now(), launched_at, now()),
        )
        c.commit()
    finally:
        c.close()


def write_auto_intake_trigger(order):
    V2_HELPER_DIR.mkdir(parents=True, exist_ok=True)
    order_id = as_int(order.get("order_id"))
    if V2_TRIGGER_PATH.exists():
        try:
            existing = json.loads(V2_TRIGGER_PATH.read_text(encoding="utf-8"))
            age = time.time() - V2_TRIGGER_PATH.stat().st_mtime
            if as_int(existing.get("order_id")) == order_id and age < 30:
                return False
        except Exception:
            pass
    payload = {
        "kind": "auto_run",
        "order_id": order_id,
        "requested_at": now(),
    }
    temp_path = V2_TRIGGER_PATH.with_name(V2_TRIGGER_PATH.name + ".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temp_path, V2_TRIGGER_PATH)
    return True


def launch_v2_helper():
    global _AUTOMATION_LAST_LAUNCH
    if not V2_GUI_PATH.exists():
        raise RuntimeError(f"找不到 V2 启动脚本：{V2_GUI_PATH}")
    elapsed = time.monotonic() - _AUTOMATION_LAST_LAUNCH
    if elapsed < AUTOMATION_LAUNCH_COOLDOWN:
        return None
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = [
        str(powershell),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(V2_GUI_PATH),
    ]
    process = subprocess.Popen(
        command,
        cwd=str(V2_HELPER_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        close_fds=True,
    )
    _AUTOMATION_LAST_LAUNCH = time.monotonic()
    return process.pid


def automation_check_once():
    if not _AUTOMATION_CHECK_LOCK.acquire(blocking=False):
        return automation_payload()
    try:
        settings = read_automation_settings()
        if not bool(settings.get("enabled")):
            return automation_payload()

        # Never let a background provider health check interrupt an order that
        # V2 is already processing. Runtime/card checks happen inside the order
        # flow at their actual point of use.
        heartbeat = read_v2_heartbeat()
        if heartbeat.get("fresh") and heartbeat.get("state") in ("busy", "running"):
            order_id = as_int(heartbeat.get("order_id")) or None
            update_automation_runtime(
                "v2_busy",
                f"V2 正在处理订单 {order_id}" if order_id else "V2 正在运行",
                order_id,
            )
            return automation_payload()

        cloud_retry_remaining = cloud_retry_seconds_remaining()
        if cloud_retry_remaining > 0:
            update_automation_runtime(
                "cloud_reconnecting",
                f"云端网络暂时不可用，自动接单保持开启并暂停领单，约 {cloud_retry_remaining} 秒后自动重试",
            )
            return automation_payload()

        retry_remaining = yika_retry_seconds_remaining()
        if retry_remaining > 0:
            update_automation_runtime(
                "yika_reconnecting",
                f"YiKa 网络暂时不可用，自动接单保持开启并暂停领单，约 {retry_remaining} 秒后自动重试",
            )
            return automation_payload()

        minimum_balance = max(0.0, as_float(settings.get("minimum_balance"), 0.0))
        try:
            candidate = select_automation_card(minimum_balance=minimum_balance, force_refresh=False)
        except Exception as exc:
            if is_transient_yika_error(exc):
                return pause_automation_for_yika_network(exc)
            return disable_automation_fault(
                f"YiKa 实时校验失败，自动接单已停止：{exc}",
                state="yika_error",
            )
        reset_yika_recovery_state()

        if not candidate:
            return disable_automation_fault(
                f"没有符合条件的卡：需启用、未被其他订单占用、未达次数上限，且余额必须高于 {minimum_balance:g}",
                state="no_card",
            )
            return automation_payload()

        try:
            result = cloud_post("/api/worker/peek", {"limit": 1})
        except Exception as exc:
            if is_transient_cloud_error(exc):
                return pause_automation_for_cloud_network(exc)
            raise
        reset_cloud_recovery_state()
        tasks = result.get("tasks") or []
        if not tasks:
            update_automation_runtime("waiting", "自动接单已开启，正在等待新订单")
            return automation_payload()

        try:
            candidate = select_automation_card(minimum_balance=minimum_balance, force_refresh=True)
        except Exception as exc:
            if is_transient_yika_error(exc):
                return pause_automation_for_yika_network(exc, context="订单到达时的 YiKa 校验")
            return disable_automation_fault(
                f"订单到达时 YiKa 实时校验失败，自动接单已停止：{exc}",
                state="yika_error",
            )
        reset_yika_recovery_state()
        if not candidate:
            return disable_automation_fault(
                f"检测到待处理订单，但没有余额高于 {minimum_balance:g} 且未达上限的可用卡",
                state="no_card",
            )
            return automation_payload()

        # The switch may have been turned off while the cloud request was in flight.
        if not bool(read_automation_settings().get("enabled")):
            update_automation_runtime("disabled", "自动接单已关闭")
            return automation_payload()

        task = tasks[0]
        order_id = as_int(task.get("order_id"))
        write_auto_intake_trigger(task)
        if heartbeat.get("fresh"):
            update_automation_runtime("notified", f"已通知正在运行的 V2 领取订单 {order_id}", order_id)
            return automation_payload()

        pid = launch_v2_helper()
        launch_time = now() if pid else None
        message = (
            f"检测到订单 {order_id}，已启动 V2（进程 {pid}）"
            if pid
            else f"检测到订单 {order_id}，正在等待 V2 启动"
        )
        update_automation_runtime("launching", message, order_id, launch_time)
        return automation_payload()
    except Exception as exc:
        return disable_automation_fault(f"自动接单检查失败，已安全停止：{exc}")
    finally:
        _AUTOMATION_CHECK_LOCK.release()


def automation_loop(stop_event):
    while not stop_event.is_set():
        _AUTOMATION_WAKE.wait(AUTOMATION_CHECK_INTERVAL)
        _AUTOMATION_WAKE.clear()
        if stop_event.is_set():
            break
        if ALLOW_LEGACY_V2_AUTOMATION:
            try:
                send_cloud_heartbeat("online")
            except Exception:
                pass
        refresh_automatic_balance_floor()
        if ALLOW_LEGACY_V2_AUTOMATION:
            automation_check_once()


def as_int(value, default=0):
    try:
        return int(value)
    except Exception:
        return default


def bool_value(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off", "停用", "不可用")


def normalize_date_boundary(value, end=False):
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text + (" 23:59:59" if end else " 00:00:00")
    if "T" in text:
        text = text.replace("T", " ")
    if len(text) == 16:
        return text + ":59" if end else text + ":00"
    return text


def read_time_range(data, start_key="start_at", end_key="end_at"):
    start_at = normalize_date_boundary(data.get(start_key) or data.get("start_date"), end=False)
    end_at = normalize_date_boundary(data.get(end_key) or data.get("end_date"), end=True)
    if not start_at or not end_at:
        raise ValueError("请填写归档开始日期和结束日期")
    if start_at > end_at:
        raise ValueError("开始日期不能晚于结束日期")
    return start_at, end_at


def mask_card(number):
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())
    if len(digits) <= 8:
        return "****" if digits else ""
    return f"{digits[:4]} **** **** {digits[-4:]}"


ORDER_EXPORT_HEADERS = [
    "订单ID",
    "CDK",
    "邮箱",
    "账户名称",
    "当前套餐",
    "状态",
    "状态说明",
    "提交时间",
    "更新时间",
    "结果说明",
    "数据类型",
    "客户数据长度",
    "客户数据预览",
    "完整客户数据",
]


def order_export_rows(orders):
    rows = []
    for order in orders:
        rows.append([
            order.get("order_id", ""),
            order.get("code", ""),
            order.get("email", ""),
            order.get("customer_name", ""),
            order.get("account_plan", ""),
            order.get("status", ""),
            order.get("status_label", ""),
            order.get("submitted_at", ""),
            order.get("updated_at", ""),
            order.get("result_message", ""),
            order.get("data_type", ""),
            order.get("account_length", ""),
            order.get("account_preview", ""),
            order.get("account", ""),
        ])
    return rows


LOG_EXPORT_HEADERS = [
    "记录ID",
    "时间",
    "卡ID",
    "卡标签",
    "卡号",
    "订单ID",
    "CDK",
    "邮箱",
    "状态",
    "说明",
]


CDK_EXPORT_HEADERS = [
    "CDK",
    "状态",
    "状态说明",
    "发放状态",
    "发放给",
    "发放时间",
    "发放备注",
    "发放记录更新时间",
    "创建时间",
    "使用时间",
    "更新时间",
]


def cdk_export_rows(cdks):
    rows = []
    for cdk in cdks:
        rows.append([
            cdk.get("code", ""),
            cdk.get("status", ""),
            cdk.get("status_label", ""),
            cdk.get("issuance_status_label", "已发放" if cdk.get("issued") else "未发放"),
            cdk.get("issued_to", ""),
            cdk.get("issued_at", ""),
            cdk.get("issue_note", ""),
            cdk.get("issue_updated_at", ""),
            cdk.get("created_at", ""),
            cdk.get("used_at", ""),
            cdk.get("updated_at", ""),
        ])
    return rows


def log_export_rows(logs):
    rows = []
    for log in logs:
        rows.append([
            log.get("id", ""),
            log.get("created_at", ""),
            log.get("card_id", ""),
            log.get("label", ""),
            log.get("card_number_masked", ""),
            log.get("order_id", ""),
            log.get("code", ""),
            log.get("email", ""),
            log.get("status", ""),
            log.get("message", ""),
        ])
    return rows


def write_orders_xlsx(prefix, result, start_at="", end_at=""):
    orders = result.get("orders") or []
    range_part = export_range_label(orders, ["submitted_at", "updated_at"], start_at, end_at)
    path = EXPORT_DIR / f"{prefix}_{range_part}_{export_stamp()}.xlsx"
    return write_xlsx(path, "云端订单", ORDER_EXPORT_HEADERS, order_export_rows(orders))


def write_logs_xlsx(prefix, logs, start_at="", end_at=""):
    range_part = export_range_label(logs, ["created_at"], start_at, end_at)
    path = EXPORT_DIR / f"{prefix}_{range_part}_{export_stamp()}.xlsx"
    return write_xlsx(path, "使用记录", LOG_EXPORT_HEADERS, log_export_rows(logs))


def write_cdks_xlsx(prefix, cdks):
    range_part = export_range_label(cdks, ["created_at", "updated_at"])
    path = EXPORT_DIR / f"{prefix}_{range_part}_{export_stamp()}.xlsx"
    return write_xlsx(path, "CDK", CDK_EXPORT_HEADERS, cdk_export_rows(cdks))


def card_payload(row, reveal=False):
    data = dict(row)
    data["enabled"] = bool(row["enabled"])
    data["needs_runtime_cvv"] = bool(row["needs_runtime_cvv"])
    data["use_count"] = as_int(data.get("use_count"), 0)
    data["success_count"] = as_int(data.get("success_count"), 0)
    data["fail_count"] = as_int(data.get("fail_count"), 0)
    data["max_use"] = as_int(data.get("max_use"), 0)
    data["failure_limit"] = as_int(data.get("failure_limit"), 0)
    data["reserved_order_id"] = as_int(data.get("reserved_order_id"), 0) or None
    data["card_number_masked"] = mask_card(row["card_number"])
    skip_reason = ""
    if not data["enabled"]:
        skip_reason = "卡片已停用"
    elif data["max_use"] <= 0:
        skip_reason = "使用上限为 0，已停止使用"
    elif data["failure_limit"] <= 0:
        skip_reason = "失败上限为 0，已停止使用"
    elif data["use_count"] >= data["max_use"]:
        skip_reason = "已达到使用上限"
    elif data["fail_count"] >= data["failure_limit"]:
        skip_reason = "失败次数已达上限"
    data["worker_usable_base"] = not skip_reason
    if not skip_reason and data["reserved_order_id"]:
        skip_reason = f"已被订单 {data['reserved_order_id']} 占用"
    data["worker_usable"] = not skip_reason
    data["worker_skip_reason"] = skip_reason
    if not reveal:
        data["card_number"] = data["card_number_masked"]
    return data


def drop_sensitive_provider_fields(value):
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            key_l = str(key).lower()
            if key_l in {"cvv", "cvc", "securitycode", "security_code"}:
                continue
            if "cvv" in key_l or "cvc" in key_l:
                continue
            clean[key] = drop_sensitive_provider_fields(item)
        return clean
    if isinstance(value, list):
        return [drop_sensitive_provider_fields(item) for item in value]
    return value


def yika_card_fields(item, existing_created_at=""):
    t = now()
    card_number = str(item.get("cardNumber") or "").strip()
    expiry = str(item.get("cardExpireTime") or "").strip()
    label = str(item.get("cardAliases") or "").strip() or mask_card(card_number) or "YiKa Card"
    try:
        status_code = int(item.get("cardStatus"))
    except Exception:
        status_code = 1
    meta = drop_sensitive_provider_fields({
        "cardBinCode": item.get("cardBinCode"),
        "cardBrand": item.get("cardBrand"),
        "cardCurrency": item.get("cardCurrency"),
        "balance": item.get("balance"),
        "cardStatus": item.get("cardStatus"),
        "cardType": item.get("cardType"),
        "groupName": item.get("groupName"),
        "raw": item,
        "synced_at": t,
    })
    return {
        "label": label,
        "enabled": 1 if status_code == 1 else 0,
        "max_use": 0,
        "failure_limit": 0,
        "cardholder_name": "",
        "card_number": card_number,
        "expiry": expiry,
        "address_line1": "",
        "address_line2": "",
        "city": "",
        "state": "",
        "postal_code": "",
        "country": "",
        "source_type": "api",
        "provider_name": "YiKa",
        "provider_card_id": card_number,
        "provider_meta": json.dumps(meta, ensure_ascii=False),
        "needs_runtime_cvv": 1,
        "note": "YiKa API 同步卡片。CVV 不保存，运行时临时读取。",
        "created_at": existing_created_at or t,
        "updated_at": t,
    }


def first_value(data, *keys, default=""):
    if not isinstance(data, dict):
        return default
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def yika_card_status_label(value):
    labels = {
        0: "未知",
        1: "已激活",
        2: "已冻结",
        3: "已注销",
        4: "待激活",
    }
    try:
        return labels.get(int(value), str(value))
    except Exception:
        return str(value or "-")


def yika_bill_type_label(value):
    labels = {
        0: "消费",
        1: "消费",
        2: "验证",
        3: "退款",
        4: "转入",
        5: "转出",
        6: "卡充值",
        11: "开卡",
    }
    try:
        return labels.get(int(value), str(value))
    except Exception:
        return str(value or "-")


def yika_live_card_payload(item):
    card_number = str(first_value(item, "cardNumber", "card_number")).strip()
    return drop_sensitive_provider_fields({
        "card_number": card_number,
        "card_number_masked": mask_card(card_number),
        "alias": first_value(item, "cardAliases", "cardAlias", "alias"),
        "currency": first_value(item, "cardCurrency", "currency"),
        "balance": first_value(item, "balance", "availableBalance"),
        "expiry": first_value(item, "cardExpireTime", "expireTime", "expiry"),
        "status": first_value(item, "cardStatus", "status"),
        "status_label": yika_card_status_label(first_value(item, "cardStatus", "status")),
        "brand": first_value(item, "cardBrand", "brandName", "brand"),
        "bin": first_value(item, "cardBinCode", "binCode"),
        "group_name": first_value(item, "groupName", "group_name"),
        "raw": item,
    })


def yika_bill_payload(item):
    bill_type = first_value(item, "billType", "type", "businessType")
    status = first_value(item, "billStatus", "status", "state")
    amount = first_value(
        item,
        "transactionAmount",
        "transaction_amount",
        "billAmount",
        "amount",
        "money",
        default="-",
    )
    return drop_sensitive_provider_fields({
        "time": first_value(item, "createTime", "createdAt", "transactionTime", "billTime", "time"),
        "type": bill_type,
        "type_label": yika_bill_type_label(bill_type),
        "status": status,
        "success": first_value(item, "success", "isSuccess", "paymentFailed", default=""),
        "amount": amount,
        "currency": first_value(item, "transactionCurrency", "currency", "cardCurrency"),
        "merchant": first_value(item, "merchant", "merchantName", "description", "remark"),
        "order_no": first_value(item, "orderNo", "orderNumber", "transactionNo", "billNo", "id"),
        "raw": item,
    })


def extract_cvv(value):
    if isinstance(value, str):
        text = value.strip()
        return text if text and len(text) <= 8 else ""
    if isinstance(value, dict):
        for key in ("cvv", "cvc", "securityCode", "security_code"):
            item = value.get(key)
            if item not in (None, ""):
                return str(item).strip()
        for item in value.values():
            found = extract_cvv(item)
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = extract_cvv(item)
            if found:
                return found
    return ""


def local_yika_client():
    c = conn()
    try:
        row = c.execute("select * from provider_settings where id=1").fetchone()
        raw = dict(row) if row else {}
    finally:
        c.close()
    token = require_current_yika_token(raw, require_enabled=True)
    base_url = validated_yika_base_url(raw.get("api_base_url"))
    return YiKaClient(base_url=base_url, token=token)


def _refresh_yika_cards_unlocked():
    global _AUTOMATION_LAST_YIKA_CHECK, _AUTOMATION_LAST_YIKA_RESULT
    result = local_yika_client().get_all_cards(page_size=200)
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise RuntimeError("YiKa 卡列表回应格式不正确，data 必须是数组")

    raw_cards = result["data"]
    reported_total = as_int(result.get("total"), len(raw_cards))
    if reported_total > 0 and not raw_cards:
        raise RuntimeError("YiKa 卡列表回应不完整：total 大于 0，但 data 为空")
    if raw_cards and not any(
        isinstance(item, dict) and str(item.get("cardNumber") or "").strip()
        for item in raw_cards
    ):
        raise RuntimeError("YiKa 卡列表回应格式不正确：没有任何有效 cardNumber")
    created = 0
    updated = 0
    skipped = 0
    seen_ids = set()
    merged_cards = []
    c = conn()
    try:
        for item in raw_cards:
            if not isinstance(item, dict):
                skipped += 1
                continue
            card_number = str(item.get("cardNumber") or "").strip()
            if not card_number:
                skipped += 1
                continue

            existing = c.execute(
                "select id,created_at from cards where provider_name=? and provider_card_id=?",
                ("YiKa", card_number),
            ).fetchone()
            if not existing:
                existing = c.execute("select id,created_at from cards where card_number=?", (card_number,)).fetchone()

            fields = yika_card_fields(item, existing["created_at"] if existing else "")
            if existing:
                keep_local = {"created_at", "max_use", "failure_limit"}
                assignments = ",".join(f"{key}=?" for key in fields if key not in keep_local)
                values = [value for key, value in fields.items() if key not in keep_local]
                c.execute(f"update cards set {assignments} where id=?", values + [existing["id"]])
                card_id = existing["id"]
                updated += 1
            else:
                cols = ",".join(fields.keys())
                placeholders = ",".join("?" for _ in fields)
                c.execute(f"insert into cards({cols}) values({placeholders})", list(fields.values()))
                card_id = c.execute("select last_insert_rowid()").fetchone()[0]
                created += 1

            row = c.execute("select * from cards where id=?", (card_id,)).fetchone()
            live = yika_live_card_payload(item)
            card = card_payload(row, reveal=True)
            card.update({
                "live": True,
                "live_balance": live.get("balance"),
                "live_currency": live.get("currency"),
                "live_expiry": live.get("expiry"),
                "live_status": live.get("status"),
                "live_status_label": live.get("status_label"),
                "live_group_name": live.get("group_name"),
                "live_alias": live.get("alias"),
                "live_brand": live.get("brand"),
                "live_bin": live.get("bin"),
            })
            seen_ids.add(card_id)
            merged_cards.append(card)

        if seen_ids:
            placeholders = ",".join("?" for _ in seen_ids)
            local_only = c.execute(
                f"select * from cards where id not in ({placeholders}) order by enabled desc, id desc",
                tuple(seen_ids),
            ).fetchall()
        else:
            local_only = c.execute("select * from cards order by enabled desc, id desc").fetchall()

        for row in local_only:
            card = card_payload(row, reveal=True)
            card.update({
                "live": False,
                "live_balance": "",
                "live_currency": "",
                "live_expiry": card.get("expiry") or "",
                "live_status": "",
                "live_status_label": "本地记录",
                "live_group_name": "",
                "live_alias": card.get("label") or "",
                "live_brand": "",
                "live_bin": "",
            })
            merged_cards.append(card)
        c.commit()
    finally:
        c.close()

    payload = {
        "ok": True,
        "message": f"实时卡库已更新：读取 {len(raw_cards)} 张，新增 {created}，更新 {updated}，跳过 {skipped}",
        "total": result.get("total", len(raw_cards)),
        "fetched": len(raw_cards),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "cards": merged_cards,
        "updated_at": now(),
    }
    try:
        payload["business_v2_sync"] = business_v2_control.sync_yika_refresh_metadata(
            [
                {"id": card.get("id"), "live_balance": card.get("live_balance")}
                for card in merged_cards
                if card.get("live")
            ],
            legacy_db_path=DB_PATH,
        )
    except Exception:
        payload["business_v2_sync"] = {
            "ok": False,
            "error": "METADATA_SYNC_FAILED",
        }
    _AUTOMATION_LAST_YIKA_CHECK = time.monotonic()
    _AUTOMATION_LAST_YIKA_RESULT = payload
    reset_yika_recovery_state()
    update_automation_yika(f"YiKa 回应正常，读取 {len(raw_cards)} 张卡")
    return payload


def refresh_yika_cards():
    with _YIKA_REFRESH_LOCK:
        return _refresh_yika_cards_unlocked()


def yika_live_refresh_configured():
    c = conn()
    try:
        row = c.execute(
            "select mode,enabled,api_token from provider_settings where id=1"
        ).fetchone()
        return bool(
            row
            and row["enabled"]
            and str(row["mode"] or "") == "yika_api"
            and str(row["api_token"] or "").strip()
        )
    finally:
        c.close()


def refresh_yika_cards_after_order():
    if not yika_live_refresh_configured():
        return {"attempted": False, "ok": False, "message": "YiKa 尚未登录"}
    try:
        result = refresh_yika_cards()
        return {
            "attempted": True,
            "ok": True,
            "message": result.get("message") or "订单结束后已更新实时卡库",
            "updated_at": result.get("updated_at") or now(),
        }
    except Exception as exc:
        message = f"订单结束后实时卡库更新失败；本次不会后台重试，请转人工核验：{exc}"
        update_automation_yika(message)
        return {"attempted": True, "ok": False, "message": message}


def select_automation_card(
    minimum_balance=None,
    force_refresh=False,
    order_id=0,
    card_id=0,
    reservation_token="",
):
    global _AUTOMATION_LAST_YIKA_RESULT
    if minimum_balance is None:
        minimum_balance = read_automation_settings().get("minimum_balance", 0)
    minimum_balance = max(0.0, as_float(minimum_balance, 0.0))
    cache_fresh = (
        _AUTOMATION_LAST_YIKA_RESULT is not None
        and time.monotonic() - _AUTOMATION_LAST_YIKA_CHECK < AUTOMATION_YIKA_CHECK_INTERVAL
    )
    result = _AUTOMATION_LAST_YIKA_RESULT if cache_fresh and not force_refresh else refresh_yika_cards()
    order_id = as_int(order_id, 0)
    card_id = as_int(card_id, 0)
    candidates = []
    for card in result.get("cards") or []:
        if not card.get("live") or str(card.get("provider_name") or "") != "YiKa":
            continue
        try:
            active = int(card.get("live_status")) == 1
        except Exception:
            active = False
        balance = as_float(card.get("live_balance"), float("-inf"))
        reserved_order_id = as_int(card.get("reserved_order_id"), 0)
        if card_id and as_int(card.get("id"), 0) != card_id:
            continue
        if reserved_order_id and reserved_order_id != order_id:
            continue
        base_usable = card.get("worker_usable_base", card.get("worker_usable"))
        if not active or not base_usable or balance <= minimum_balance:
            continue
        selected = dict(card)
        selected["automation_balance"] = balance
        candidates.append(selected)
    candidates.sort(
        key=lambda card: (
            0 if order_id and as_int(card.get("reserved_order_id"), 0) == order_id else 1,
            as_int(card.get("use_count"), 0),
            as_int(card.get("fail_count"), 0),
            -as_float(card.get("automation_balance"), 0),
            as_int(card.get("id"), 0),
        )
    )
    selected = candidates[0] if candidates else None
    if not selected or not order_id:
        return selected

    selected_id = as_int(selected.get("id"), 0)
    c = conn()
    try:
        c.execute("begin immediate")
        row = c.execute("select * from cards where id=?", (selected_id,)).fetchone()
        if not row:
            c.rollback()
            raise RuntimeError("自动选中的卡已经不存在")
        current_order = as_int(row["reserved_order_id"], 0)
        if current_order and current_order != order_id:
            c.rollback()
            raise RuntimeError(f"该卡刚刚已被订单 {current_order} 占用，请重新选卡")
        base = card_payload(row, reveal=True)
        if not base.get("worker_usable_base"):
            c.rollback()
            raise RuntimeError(base.get("worker_skip_reason") or "该卡当前不可用")
        c.execute(
            "update cards set reserved_order_id=?,reserved_at=?,reservation_token=?,updated_at=? "
            "where id=? and (reserved_order_id is null or reserved_order_id=?)",
            (order_id, now(), str(reservation_token or "")[:200], now(), selected_id, order_id),
        )
        if c.execute("select changes()").fetchone()[0] != 1:
            c.rollback()
            raise RuntimeError("卡片占用冲突，请重新选卡")
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()
    selected["reserved_order_id"] = order_id
    selected["reserved_at"] = now()
    selected["worker_usable"] = True
    selected["worker_skip_reason"] = ""
    return selected


def release_card_reservation(order_id):
    order_id = as_int(order_id, 0)
    if not order_id:
        return 0
    c = conn()
    try:
        c.execute(
            "update cards set reserved_order_id=null,reserved_at=null,reservation_token=null,updated_at=? "
            "where reserved_order_id=?",
            (now(), order_id),
        )
        changed = c.total_changes
        c.commit()
        return changed
    finally:
        c.close()


def finalize_reserved_card_outcome(order_id, status, code="", email="", message=""):
    order_id = as_int(order_id, 0)
    if not order_id or status not in ("success", "failed"):
        return {"ok": False, "updated": 0, "idempotent": False, "message": "卡片结果参数不正确"}
    c = conn()
    try:
        c.execute("begin immediate")
        cards = c.execute("select * from cards where reserved_order_id=?", (order_id,)).fetchall()
        event_key = f"order:{order_id}:result"
        events = c.execute(
            "select * from card_usage_logs where event_key=? order by id",
            (event_key,),
        ).fetchall()
        if events:
            if len(events) == 1 and not cards and str(events[0]["status"] or "") == status:
                c.commit()
                return {"ok": True, "updated": 0, "idempotent": True, "message": "卡片结果已落账"}
            c.rollback()
            return {
                "ok": False,
                "updated": 0,
                "idempotent": False,
                "message": "卡片落账事件与占用状态不一致",
            }
        if len(cards) != 1:
            c.rollback()
            return {
                "ok": False,
                "updated": 0,
                "idempotent": False,
                "message": f"订单必须恰好占用一张卡，当前为 {len(cards)} 张",
            }
        card = cards[0]
        c.execute(
            "insert into card_usage_logs(card_id,order_id,code,email,status,message,created_at,event_key) "
            "values(?,?,?,?,?,?,?,?)",
            (
                card["id"],
                order_id,
                str(code or "")[:120],
                str(email or "")[:200],
                status,
                str(message or "")[:500],
                now(),
                event_key,
            ),
        )
        if c.execute("select changes()").fetchone()[0] != 1:
            c.rollback()
            return {"ok": False, "updated": 0, "idempotent": False, "message": "卡片落账事件写入失败"}
        timestamp = now()
        c.execute(
            "update cards set use_count=coalesce(use_count,0)+1,"
            "success_count=coalesce(success_count,0)+?,fail_count=coalesce(fail_count,0)+?,"
            "last_used_at=?,reserved_order_id=null,reserved_at=null,reservation_token=null,"
            "updated_at=? where id=? and reserved_order_id=?",
            (
                1 if status == "success" else 0,
                1 if status == "failed" else 0,
                timestamp,
                timestamp,
                card["id"],
                order_id,
            ),
        )
        if c.execute("select changes()").fetchone()[0] != 1:
            c.rollback()
            return {"ok": False, "updated": 0, "idempotent": False, "message": "卡片占用状态在落账时发生变化"}
        c.commit()
        return {"ok": True, "updated": 1, "idempotent": False, "message": "卡片结果已落账"}
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def finalize_reserved_card(order_id, status, code="", email="", message=""):
    return int(
        finalize_reserved_card_outcome(
            order_id,
            status,
            code,
            email,
            message,
        ).get("updated")
        or 0
    )


def validated_yika_base_url(value):
    base_url = str(value or YIKA_DEFAULT_BASE_URL).strip().rstrip("/")
    if base_url != YIKA_DEFAULT_BASE_URL:
        raise ValueError("YiKa 接口只允许使用固定的 HTTPS 地址")
    return base_url


def require_current_yika_token(raw, require_enabled=False):
    raw = raw or {}
    token = str(raw.get("api_token") or "").strip()
    if not token:
        raise RuntimeError("还没有登录 YiKa，请先在“虚拟卡 API”页面登录。")
    if require_enabled and (
        str(raw.get("mode") or "") != "yika_api" or not bool(raw.get("enabled"))
    ):
        raise RuntimeError("YiKa 卡台接入尚未启用。")
    return token


def validate_yika_login_token(value):
    token = str(value or "").strip()
    if not token:
        raise ValueError("YiKa 登录响应中没有可用 Token")
    if len(token) > 16384:
        raise ValueError("YiKa 登录响应中的 Token 长度异常")
    if any(char in token for char in ("\r", "\n", "\0")):
        raise ValueError("YiKa 登录响应中的 Token 格式异常")
    return token


def store_yika_login_token(token, base_url=YIKA_DEFAULT_BASE_URL, account=""):
    global _AUTOMATION_LAST_YIKA_CHECK, _AUTOMATION_LAST_YIKA_RESULT
    token = validate_yika_login_token(token)
    base_url = validated_yika_base_url(base_url)
    updated_at = now()
    with _YIKA_REFRESH_LOCK:
        c = conn()
        try:
            existing = c.execute("select id from provider_settings where id=1").fetchone()
            if existing:
                c.execute(
                    "update provider_settings set mode='yika_api',provider_name='YiKa',"
                    "api_base_url=?,auth_mode='Bearer',enabled=0,account=?,api_token=?,"
                    "token_updated_at=?,updated_at=? where id=1",
                    (base_url, str(account or "").strip(), token, updated_at, updated_at),
                )
            else:
                c.execute(
                    "insert into provider_settings("
                    "id,mode,provider_name,api_base_url,auth_mode,enabled,account,api_token,"
                    "token_updated_at,created_at,updated_at"
                    ") values(1,'yika_api','YiKa',?,'Bearer',0,?,?,?,?,?)",
                    (
                        base_url,
                        str(account or "").strip(),
                        token,
                        updated_at,
                        updated_at,
                        updated_at,
                    ),
                )
            c.commit()
            row = c.execute("select * from provider_settings where id=1").fetchone()
            payload = provider_payload(row)
        finally:
            c.close()
        _AUTOMATION_LAST_YIKA_CHECK = 0.0
        _AUTOMATION_LAST_YIKA_RESULT = None
        return payload


def provider_payload(row):
    if not row:
        return {
            "mode": "not_configured",
            "provider_name": "",
            "api_base_url": "",
            "auth_mode": "",
            "public_config": "",
            "enabled": False,
            "notes": "",
            "account": "",
            "token_saved": False,
            "token_updated_at": "",
        }
    data = dict(row)
    data["enabled"] = bool(row["enabled"])
    data["token_saved"] = bool(row["api_token"])
    data.pop("api_token", None)
    for retired_field in ("token_expires_at", "token_source", "token_validated_at"):
        data.pop(retired_field, None)
    return data


CLIENT_DISCONNECT_WINERRORS = {10053, 10054}
MAX_JSON_BODY_BYTES = 1024 * 1024


def is_client_disconnect_error(exc):
    if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
        return True
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in CLIENT_DISCONNECT_WINERRORS


def write_response(handler, status, body, content_type, no_cache=False):
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        if no_cache:
            handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            handler.send_header("Pragma", "no-cache")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    except Exception as exc:
        if is_client_disconnect_error(exc):
            return False
        raise


def json_response(handler, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return write_response(handler, status, body, "application/json; charset=utf-8")


def text_response(handler, status, body, content_type="text/html; charset=utf-8"):
    raw = body.encode("utf-8")
    return write_response(handler, status, raw, content_type, no_cache=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalAdminConsole/0.1"

    def log_message(self, fmt, *args):
        sys.stdout.write("[%s] %s\n" % (now(), fmt % args))

    def read_json(self):
        raw_length = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid Content-Length") from exc
        if length <= 0:
            return {}
        if length > MAX_JSON_BODY_BYTES:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw or "{}")

    def get_query(self):
        return {k: v[-1] for k, v in parse_qs(urlparse(self.path).query).items()}

    def require_remote_worker(self):
        expected = remote_worker_token()
        authorization = str(self.headers.get("Authorization") or "")
        supplied = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if not expected:
            json_response(
                self,
                503,
                {"ok": False, "message": "本地模拟 worker API 尚未配置测试 Token"},
            )
            return False
        if not supplied or not secrets.compare_digest(supplied, expected):
            json_response(self, 401, {"ok": False, "message": "worker API Token 错误或缺失"})
            return False
        return True

    def do_GET(self):
        try:
            path = urlparse(self.path).path
            if business_v2_control.dispatch_get(
                self,
                path,
                self.get_query(),
                legacy_db_path=DB_PATH,
            ):
                return None
            if path == "/":
                return text_response(self, 200, HTML)
            if path == "/api/config":
                return self.api_config()
            if path == "/api/automation":
                return self.api_automation()
            if path == "/api/submissions":
                return self.api_submissions()
            if path == "/api/cloud/stats":
                return self.api_cloud_stats()
            if path == "/api/cloud/orders":
                return self.api_cloud_orders()
            if path == "/api/cloud/order":
                return self.api_cloud_order()
            if path == "/api/worker/peek":
                return self.api_worker_peek()
            if path == "/api/workers":
                return self.api_workers()
            if path == "/api/cloud/cdks":
                return self.api_cloud_cdks()
            if path == "/api/cards":
                return self.api_cards()
            if path == "/api/provider":
                return self.api_provider()
            if path == "/api/usage-logs":
                return self.api_usage_logs()
            return json_response(self, 404, {"ok": False, "message": "not found"})
        except Exception as exc:
            if is_client_disconnect_error(exc):
                return None
            traceback.print_exc()
            return json_response(self, 500, {"ok": False, "message": str(exc)})

    def do_POST(self):
        try:
            path = urlparse(self.path).path
            if business_v2_control.is_resource_endpoint(path):
                if not self.require_remote_worker():
                    return None
            if business_v2_control.dispatch_post(
                self,
                path,
                read_json=self.read_json,
                legacy_db_path=DB_PATH,
            ):
                return None
            if path.startswith("/api/remote-worker/"):
                if not self.require_remote_worker():
                    return None
                if path == "/api/remote-worker/heartbeat":
                    return self.api_remote_worker_heartbeat()
                if path == "/api/remote-worker/claim":
                    return self.api_remote_worker_claim()
                if path == "/api/remote-worker/result":
                    return self.api_remote_worker_result()
                return json_response(self, 404, {"ok": False, "message": "not found"})
            if path == "/api/cards/save":
                return self.api_cards_save()
            if path == "/api/automation/settings":
                return self.api_automation_settings()
            if path == "/api/remote-dispatch/settings":
                return self.api_remote_dispatch_settings()
            if path == "/api/automation/check":
                return self.api_automation_check()
            if path == "/api/automation/exchange-rate-check":
                return self.api_automation_exchange_rate_check()
            if path == "/api/automation/select-card":
                return self.api_automation_select_card()
            if path == "/api/automation/fault":
                return self.api_automation_fault()
            if path == "/api/automation/manual-required":
                return self.api_automation_manual_required()
            if path == "/api/automation/card-result":
                return self.api_automation_card_result()
            if path == "/api/automation/sync-terminal":
                return self.api_automation_sync_terminal()
            if path == "/api/automation/emergency-stop":
                return self.api_automation_emergency_stop()
            if path == "/api/notifications/settings":
                return self.api_notifications_settings()
            if path == "/api/notifications/test":
                return self.api_notifications_test()
            if path == "/api/system/shutdown":
                return self.api_system_shutdown()
            if path == "/api/wecom-proxy/setup":
                return self.api_wecom_proxy_setup()
            if path == "/api/submissions/settings":
                return self.api_submissions_settings()
            if path == "/api/cards/toggle":
                return self.api_cards_toggle()
            if path == "/api/cards/usage":
                return self.api_cards_usage()
            if path == "/api/cards/batch-limits":
                return self.api_cards_batch_limits()
            if path == "/api/cards/live-refresh":
                return self.api_cards_live_refresh()
            if path == "/api/provider/save":
                return self.api_provider_save()
            if path == "/api/cloud/order-result":
                return self.api_cloud_order_result()
            if path == "/api/cloud/orders/export":
                return self.api_cloud_orders_export()
            if path == "/api/cloud/orders/archive":
                return self.api_cloud_orders_archive()
            if path == "/api/cloud/orders/delete":
                return self.api_cloud_orders_delete()
            if path == "/api/cloud/cdks/generate":
                return self.api_cloud_cdks_generate()
            if path == "/api/cloud/cdks/issue":
                return self.api_cloud_cdks_issue()
            if path == "/api/cloud/cdks/issue-batch":
                return self.api_cloud_cdks_issue_batch()
            if path == "/api/cloud/cdks/delete":
                return self.api_cloud_cdks_delete()
            if path == "/api/cloud/cdks/export":
                return self.api_cloud_cdks_export()
            if path == "/api/usage-logs/export":
                return self.api_usage_logs_export()
            if path == "/api/usage-logs/archive":
                return self.api_usage_logs_archive()
            if path == "/api/usage-logs/delete":
                return self.api_usage_logs_delete()
            if path == "/api/yika/login":
                return self.api_yika_login()
            if path == "/api/yika/balance":
                return self.api_yika_balance()
            if path == "/api/yika/card-cvv":
                return self.api_yika_card_cvv()
            if path == "/api/yika/open-context":
                return self.api_yika_open_context()
            if path == "/api/yika/sync-cards":
                return self.api_yika_sync_cards()
            if path == "/api/yika/live-cards":
                return self.api_yika_live_cards()
            if path == "/api/yika/live-card-profile":
                return self.api_yika_live_card_profile()
            return json_response(self, 404, {"ok": False, "message": "not found"})
        except CloudApiError as exc:
            return json_response(self, exc.status_code, exc.payload)
        except Exception as exc:
            if is_client_disconnect_error(exc):
                return None
            traceback.print_exc()
            return json_response(self, 500, {"ok": False, "message": str(exc)})

    def api_config(self):
        payload = {
            "ok": True,
            "server_url": server_url(),
            "token_found": bool(read_token()),
            "db_path": str(DB_PATH),
        }
        return json_response(self, 200, payload)

    def api_automation(self):
        return json_response(self, 200, automation_payload())

    def api_submissions(self):
        return json_response(self, 200, cloud_post("/api/worker/submission-status", {}))

    def api_submissions_settings(self):
        data = self.read_json()
        payload = {}
        if "enabled" in data:
            enabled = bool_value(data.get("enabled", False))
            if enabled:
                settings = read_automation_settings()
                dispatch = remote_dispatch_payload(settings)
                if dispatch["emergency_stop_active"]:
                    return json_response(
                        self,
                        409,
                        {"ok": False, "message": "紧急停止尚未解除，不能开启客户提交"},
                    )
                if dispatch["enabled"]:
                    pass
                elif ALLOW_LEGACY_V2_AUTOMATION and bool(settings.get("enabled")):
                    send_cloud_heartbeat("online", force=True)
                else:
                    return json_response(
                        self,
                        409,
                        {
                            "ok": False,
                            "message": "请先开启美国 worker 调度并确认 worker 在线，再开启客户提交",
                        },
                    )
            payload.update(
                {
                    "enabled": enabled,
                    "message": str(data.get("message") or "当前暂停接单，请稍后再试").strip(),
                }
            )
        if "account_retention_days" in data:
            payload["account_retention_days"] = max(
                1, min(as_int(data.get("account_retention_days"), 7), 365)
            )
        return json_response(self, 200, cloud_post("/api/worker/submission-status", payload))

    def api_automation_settings(self):
        data = self.read_json()
        try:
            result = set_automation_enabled(
                bool_value(data.get("enabled", False)),
                data.get("minimum_balance"),
            )
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc), "automation": automation_payload()})
        return json_response(self, 200, result)

    def api_remote_dispatch_settings(self):
        data = self.read_json()
        try:
            result = set_remote_dispatch_enabled(
                bool_value(data.get("enabled", False)),
                data.get("message") or "",
            )
        except Exception as exc:
            return json_response(
                self,
                400,
                {
                    "ok": False,
                    "message": str(exc),
                    "automation": automation_payload(),
                },
            )
        return json_response(self, 200, result)

    def api_automation_check(self):
        return json_response(self, 200, automation_check_once())

    def api_automation_exchange_rate_check(self):
        result = refresh_automatic_balance_floor(force=True)
        return json_response(self, 200 if result.get("ok") else 503, result)

    def api_automation_select_card(self):
        data = self.read_json()
        settings = read_automation_settings()
        manual_reservation = as_int(data.get("order_id"), 0) > 0 and as_int(data.get("card_id"), 0) > 0
        if not bool(settings.get("enabled")) and not manual_reservation:
            return json_response(self, 409, {"ok": False, "message": "自动接单已关闭"})
        try:
            card = select_automation_card(
                minimum_balance=settings.get("minimum_balance", 0),
                force_refresh=True,
                order_id=as_int(data.get("order_id"), 0),
                card_id=as_int(data.get("card_id"), 0),
                reservation_token=str(data.get("lease_token") or ""),
            )
        except Exception as exc:
            if is_transient_yika_error(exc):
                message = f"YIKA_RETRYABLE: YiKa 网络暂时不可用，安全暂停本次选卡：{exc}"
                if bool(settings.get("enabled")):
                    automation = pause_automation_for_yika_network(
                        exc,
                        context="已领取订单的 YiKa 选卡",
                    )
                else:
                    update_automation_yika(message)
                    automation = automation_payload()
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": message, "retryable": True, "automation": automation},
                )
            disable_automation_fault(f"YiKa 实时校验失败，自动接单已停止：{exc}")
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        if not card:
            minimum = max(0.0, as_float(settings.get("minimum_balance"), 0.0))
            return json_response(
                self,
                409,
                {"ok": False, "message": f"没有符合条件的卡：余额必须高于 {minimum:g}，使用/失败上限都必须为正数且尚未达到上限"},
            )
        return json_response(self, 200, {"ok": True, "card": card})

    def api_automation_fault(self):
        data = self.read_json()
        message = str(data.get("message") or "V2 报告自动流程错误").strip()
        return json_response(self, 200, disable_automation_fault(message, notify_v2=False))

    def api_automation_manual_required(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        reason = str(data.get("message") or "自动流程已停止，需要人工检查").strip()
        continue_automation = bool(data.get("continue_automation", False))
        fatal_error = bool(data.get("fatal_error", False))
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})

        cloud_result = cloud_post(
            "/api/worker/manual-required",
            {
                "order_id": order_id,
                "message": reason,
                "lease_token": str(data.get("lease_token") or ""),
            },
        )
        # A manual handoff is not a payment attempt. Release the card without
        # writing a usage log or incrementing success/failure counters.
        card_updates = release_card_reservation(order_id)
        card_refresh = refresh_yika_cards_after_order() if card_updates else {
            "attempted": False,
            "ok": True,
            "message": "该订单没有待释放的卡片",
        }
        automation_message = f"订单 {order_id} 需要手动处理：{reason}"
        if fatal_error:
            automation = disable_automation_fault(
                automation_message,
                notify_v2=False,
                state="automation_fault",
                notify_mobile=False,
            )
        elif continue_automation:
            automation = continue_automation_after_manual(automation_message, order_id)
        else:
            automation = disable_automation_manual(automation_message, order_id)
        order = cloud_result.get("order") or {}
        notification = send_configured_notification(
            "充值脚本异常，已停止自动执行" if fatal_error else "充值订单需要手动处理",
            f"订单：{order_id}\nCDK：{order.get('code') or '-'}\n邮箱：{order.get('email') or '-'}\n原因：{reason}",
            {
                "event": "automation_fault" if fatal_error else "manual_required",
                "order_id": order_id,
                "code": order.get("code") or "",
                "email": order.get("email") or "",
                "reason": reason,
                "continue_automation": continue_automation and not fatal_error,
            },
        )
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": cloud_result.get("message") or "订单已转人工",
                "order": order,
                "automation": automation,
                "notification": notification,
                "card_action": "released",
                "card_updates": card_updates,
                "card_refresh": card_refresh,
                "continue_automation": continue_automation and not fatal_error,
                "fatal_error": fatal_error,
            },
        )

    def api_automation_card_result(self):
        data = self.read_json()
        order_id = strict_positive_int(data.get("order_id"))
        status = data.get("status")
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        if status not in ("success", "failed"):
            return json_response(self, 400, {"ok": False, "message": "卡片结果只支持 success 或 failed"})

        event_key = f"order:{order_id}:result"
        card_updates = finalize_reserved_card(
            order_id,
            status,
            str(data.get("code") or ""),
            str(data.get("email") or ""),
            str(data.get("message") or ""),
        )
        card_refresh = refresh_yika_cards_after_order() if card_updates else {
            "attempted": False,
            "ok": True,
            "message": "重复结果未再次更新卡库",
        }
        c = conn()
        try:
            recorded = c.execute(
                "select status from card_usage_logs where event_key=? limit 1",
                (event_key,),
            ).fetchone()
        finally:
            c.close()
        if not recorded:
            return json_response(self, 409, {"ok": False, "message": "没有找到该订单占用的卡片，无法记录付款结果"})
        if str(recorded["status"] or "") != status:
            return json_response(self, 409, {"ok": False, "message": "该订单已经记录了不同的卡片结果，已拒绝覆盖"})

        notification = {"sent": False, "message": "重复结果未再次通知"}
        if card_updates:
            label = "成功" if status == "success" else "失败"
            notification = send_configured_notification(
                f"充值付款{label}",
                f"订单：{order_id}\nCDK：{str(data.get('code') or '-')[:120]}\n邮箱：{str(data.get('email') or '-')[:200]}\n结果：{str(data.get('message') or label)[:500]}",
                {
                    "event": f"payment_{status}",
                    "order_id": order_id,
                    "code": str(data.get("code") or "")[:120],
                    "email": str(data.get("email") or "")[:200],
                    "status": status,
                },
            )
        return json_response(
            self,
            200,
            {
                "ok": True,
                "order_id": order_id,
                "status": status,
                "card_action": "finalized",
                "card_updates": card_updates,
                "duplicate": card_updates == 0,
                "card_refresh": card_refresh,
                "notification": notification,
                "message": "卡片付款结果已记录" if card_updates else "卡片付款结果此前已记录，本次未重复计数",
            },
        )

    def api_automation_sync_terminal(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        status = str(data.get("status") or "").strip()
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        if status not in ("success", "failed", "manual_required", "submitted"):
            return json_response(self, 400, {"ok": False, "message": "不支持的订单终态"})

        if status in ("success", "failed"):
            card_updates = finalize_reserved_card(
                order_id,
                status,
                str(data.get("code") or ""),
                str(data.get("email") or ""),
                str(data.get("message") or ""),
            )
            card_action = "finalized"
        else:
            card_updates = release_card_reservation(order_id)
            card_action = "released"
        card_refresh = refresh_yika_cards_after_order() if card_updates else {
            "attempted": False,
            "ok": True,
            "message": "没有需要在订单结束后更新的卡片",
        }

        return json_response(
            self,
            200,
            {
                "ok": True,
                "order_id": order_id,
                "status": status,
                "card_action": card_action,
                "card_updates": card_updates,
                "card_refresh": card_refresh,
                "message": f"Local card state synchronized for order {order_id}",
            },
        )

    def api_automation_emergency_stop(self):
        data = self.read_json()
        reason = str(data.get("message") or "操作员关闭接单与新派单").strip()[:300]
        activate_emergency_stop(reason)
        try:
            cloud_post(
                "/api/worker/submission-status",
                {
                    "enabled": False,
                    "message": reason,
                    "remote_dispatch_enabled": False,
                    "remote_dispatch_faulted": False,
                    "remote_dispatch_message": reason,
                },
            )
        except Exception:
            close_cloud_submissions(reason)
        if ALLOW_LEGACY_V2_AUTOMATION and bool(read_automation_settings().get("enabled")):
            try:
                write_automation_fault_trigger(reason)
            except Exception:
                pass
        try:
            send_fault_notification_once(
                "automation:emergency_stop",
                "充值自动化已紧急停止",
                reason,
                cooldown_seconds=60,
            )
        except Exception:
            pass
        automation = automation_payload()
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": "已关闭客户提交和新派单；当前美国订单不会被远程停止",
                "automation": automation,
            },
        )

    def api_notifications_settings(self):
        data = self.read_json()
        try:
            payload = save_notification_settings(
                data.get("mode"),
                data.get("webhook_url"),
                data.get("wecom_corp_id"),
                data.get("wecom_agent_id"),
                data.get("wecom_secret"),
                data.get("wecom_to_user"),
            )
        except (ValueError, RuntimeError, OSError) as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        return json_response(self, 200, payload)

    def api_notifications_test(self):
        result = send_configured_notification(
            "本地充值中控台测试通知",
            "通知通道配置成功。后续订单转为需要手动处理时，会通过此通道提醒。",
            {"event": "notification_test"},
        )
        status = 200 if result.get("sent") else 400
        return json_response(self, status, {"ok": bool(result.get("sent")), **result})

    def api_wecom_proxy_setup(self):
        return json_response(self, 200, cloud_post("/api/worker/serverchan/setup", {}))

    def api_cloud_stats(self):
        return json_response(self, 200, cloud_post("/api/worker/stats", {}))

    def api_cloud_orders(self):
        q = self.get_query()
        payload = {
            "status": q.get("status", "all"),
            "keyword": q.get("keyword", ""),
            "limit": as_int(q.get("limit"), 50),
            "offset": as_int(q.get("offset"), 0),
            "include_account": q.get("include_account", "0") == "1",
        }
        result = cloud_post("/api/worker/orders", payload)
        return json_response(self, 200, strip_retired_remote_fields(result))

    def api_cloud_order(self):
        q = self.get_query()
        payload = {}
        if q.get("order_id"):
            payload["order_id"] = as_int(q.get("order_id"))
        if q.get("code"):
            payload["code"] = q.get("code", "").strip()
        result = cloud_post("/api/worker/order", payload)
        return json_response(self, 200, strip_retired_remote_fields(result))

    def api_worker_peek(self):
        try:
            result = cloud_post("/api/worker/peek", {"limit": 1})
            tasks = result.get("tasks") or []
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise
            fallback = cloud_post(
                "/api/worker/orders",
                {"status": "submitted", "limit": 200, "offset": 0, "include_account": True},
            )
            pending = fallback.get("orders") or []
            pending.sort(key=lambda item: as_int(item.get("order_id"), 0))
            tasks = pending[:1]
        return json_response(
            self,
            200,
            {
                "ok": True,
                "count": len(tasks),
                "task": strip_retired_remote_fields(tasks[0]) if tasks else None,
                "message": "已读取下一笔待处理订单" if tasks else "当前没有待处理订单",
            },
        )

    def api_workers(self):
        result = strip_retired_remote_fields(
            cloud_post("/api/worker/workers", {})
        )
        workers = [
            item
            for item in result.get("workers", [])
            if isinstance(item, dict) and item.get("worker_id") == REMOTE_WORKER_ID
        ] if isinstance(result, dict) else []
        return json_response(
            self,
            200,
            {
                "ok": True,
                "count": len(workers),
                "online_count": sum(1 for item in workers if item.get("online") is True),
                "workers": workers,
            },
        )

    def api_remote_worker_heartbeat(self):
        data = self.read_json()
        error_status, error_message = validate_remote_request(
            data,
            {"worker_id", "browser_type", "display_id", "current_order_id"},
            {"worker_id", "browser_type", "display_id", "current_order_id"},
        )
        if error_status:
            return json_response(
                self,
                error_status,
                {"ok": False, "message": error_message},
            )
        order_id = strict_positive_int(data.get("current_order_id"))
        if not order_id:
            return json_response(
                self,
                400,
                {"ok": False, "message": "current_order_id 必须是正整数"},
            )
        try:
            sync_pending_remote_cloud_close()
            result = cloud_post(
                "/api/worker/heartbeat",
                {
                    **remote_identity_payload(),
                    "runtime_state": "busy",
                    "current_order_id": order_id,
                },
            )
            cloud_dispatch, worker = validated_cloud_heartbeat(
                result, "云端 busy 心跳"
            )
        except Exception as exc:
            latch_remote_dispatch_fault(
                f"无法确认美国 Chrome 当前订单心跳：{exc}",
                sync_cloud=True,
            )
            return json_response(
                self,
                503,
                {
                    "ok": False,
                    "current_order_id": order_id,
                    "message": "当前订单心跳未获云端权威确认；新派单和客户提交已关闭",
                },
            )
        local_dispatch = remote_dispatch_payload()
        if result.get("heartbeat_timeout_detected") or cloud_dispatch.get("faulted"):
            local_dispatch = latch_remote_dispatch_fault(
                cloud_dispatch.get("message")
                or "美国 Chrome 工作机心跳超时，派单和客户提交已关闭"
            )
        elif local_dispatch["enabled"] and not cloud_dispatch.get("enabled"):
            local_dispatch = latch_remote_dispatch_fault(
                cloud_dispatch.get("message") or "云端派单门已关闭"
            )
        return json_response(
            self,
            200,
            {
                "ok": True,
                "online": bool(worker.get("online", True)),
                "state": "processing",
                "current_order_id": order_id,
                "dispatch_enabled": bool(
                    local_dispatch["enabled"] and cloud_dispatch.get("enabled")
                ),
                "submissions_enabled": bool(result.get("submissions_enabled")),
            },
        )

    def api_remote_worker_claim(self):
        data = self.read_json()
        error_status, error_message = validate_remote_request(
            data,
            {"worker_id", "browser_type", "display_id"},
            {"worker_id", "browser_type", "display_id"},
        )
        if error_status:
            return json_response(
                self,
                error_status,
                {"ok": False, "message": error_message},
            )
        with _REMOTE_CLAIM_LOCK:
            sync_pending_remote_cloud_close()
            try:
                heartbeat = cloud_post(
                    "/api/worker/heartbeat",
                    {**remote_identity_payload(), "runtime_state": "idle"},
                )
                cloud_dispatch, _worker = validated_cloud_heartbeat(
                    heartbeat, "云端 idle 心跳"
                )
            except CloudApiError as exc:
                if exc.status_code == 409:
                    return json_response(
                        self,
                        200,
                        {"ok": True, "claimed": False, "task": None},
                    )
                latch_remote_dispatch_fault(
                    f"云端 idle 心跳拒绝：{exc}", sync_cloud=True
                )
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "无法安全确认派单状态；派单和客户提交已关闭"},
                )
            except Exception as exc:
                latch_remote_dispatch_fault(
                    f"云端 idle 心跳异常：{exc}", sync_cloud=True
                )
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "无法安全确认派单状态；派单和客户提交已关闭"},
                )
            if heartbeat.get("heartbeat_timeout_detected") or cloud_dispatch.get("faulted"):
                latch_remote_dispatch_fault(
                    cloud_dispatch.get("message")
                    or "美国 Chrome 工作机心跳超时，派单和客户提交已关闭"
                )
            elif remote_dispatch_payload()["enabled"] and not cloud_dispatch.get("enabled"):
                latch_remote_dispatch_fault(
                    cloud_dispatch.get("message") or "云端派单门已关闭"
                )

            settings = read_automation_settings()
            dispatch = remote_dispatch_payload(settings)
            if (
                not dispatch["enabled"]
                or dispatch["emergency_stop_active"]
                or not cloud_dispatch.get("enabled")
            ):
                return json_response(
                    self,
                    200,
                    {"ok": True, "claimed": False, "task": None},
                )
            if bool(settings.get("enabled")):
                return json_response(
                    self,
                    409,
                    {
                        "ok": False,
                        "message": "旧 V2 与美国 Chrome 派单同时开启，已拒绝领取订单",
                    },
                )

            try:
                preview = cloud_post(
                    "/api/worker/peek",
                    {**remote_identity_payload(), "limit": 1},
                )
                candidates = validated_cloud_preview(preview)
            except Exception as exc:
                latch_remote_dispatch_fault(
                    f"云端候选订单响应异常：{exc}", sync_cloud=True
                )
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "无法安全读取候选订单；派单和客户提交已关闭"},
                )
            if not candidates:
                return json_response(
                    self,
                    200,
                    {"ok": True, "claimed": False, "task": None},
                )
            candidate = candidates[0]
            order_id = strict_positive_int(candidate.get("order_id"))
            if not order_id:
                latch_remote_dispatch_fault("云端候选订单缺少 order_id", sync_cloud=True)
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "暂时无法安全领取订单"},
                )

            try:
                card = select_automation_card(
                    minimum_balance=settings.get("minimum_balance", 0),
                    force_refresh=True,
                    order_id=order_id,
                    reservation_token="",
                )
                if not card:
                    raise RuntimeError("没有符合条件且未被其他订单占用的可用卡")
                if card.get("needs_runtime_cvv"):
                    cvv_result = self.yika_client().get_card_cvv(
                        str(card.get("card_number") or "")
                    )
                    cvv = extract_cvv(
                        cvv_result.get("data")
                        if isinstance(cvv_result, dict)
                        else cvv_result
                    ) or extract_cvv(cvv_result)
                    if not cvv:
                        raise RuntimeError("已占用卡片，但 YiKa 没有返回运行期 CVV")
                    card["cvv"] = cvv
            except Exception:
                release_card_reservation(order_id)
                latch_remote_dispatch_fault(
                    "领取前无法安全准备付款卡，派单和客户提交已关闭",
                    sync_cloud=True,
                )
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "暂时无法安全准备付款卡"},
                )

            try:
                claimed = cloud_post(
                    "/api/worker/claim",
                    {
                        **remote_identity_payload(),
                        "expected_order_id": order_id,
                    },
                )
                if (
                    not isinstance(claimed, dict)
                    or claimed.get("ok") is not True
                    or type(claimed.get("claimed")) is not bool
                    or "task" not in claimed
                ):
                    raise RuntimeError("云端领取响应不是权威确认")
                if claimed["claimed"] is True:
                    claimed_task = validated_remote_order(claimed.get("task"), order_id)
                elif claimed.get("task") is not None:
                    raise RuntimeError("云端未领取响应仍携带了任务")
            except Exception:
                mark_remote_order_manual_review(
                    order_id,
                    "领取确认响应异常，请人工核对订单是否已送达",
                    "领取确认响应异常，派单和客户提交已关闭",
                )
                return json_response(
                    self,
                    503,
                    {"ok": False, "message": "领取确认失败，订单已转人工核对"},
                )

            if claimed["claimed"] is False:
                release_card_reservation(order_id)
                return json_response(
                    self,
                    200,
                    {"ok": True, "claimed": False, "task": None},
                )
            order = claimed_task
            response_payload = {
                "ok": True,
                "claimed": True,
                "task": {
                    "order": order,
                    "payment": remote_payment_payload(card),
                    "worker": remote_identity_payload(),
                },
            }
            try:
                delivered = json_response(self, 200, response_payload)
            except Exception:
                delivered = False
            if delivered is False:
                mark_remote_order_manual_review(
                    order_id,
                    "领取响应未完成，订单保留供人工核对",
                    "领取响应未完成，派单和客户提交已关闭",
                )
                return None
            return delivered

    def api_remote_worker_lease(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        if not order_id or not worker_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID 或 worker_id"})
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/lease",
                {
                    "order_id": order_id,
                    "worker_id": worker_id,
                    "lease_token": str(data.get("lease_token") or ""),
                    "stage": str(data.get("stage") or "")[:80],
                    "message": str(data.get("message") or "")[:500],
                },
            ),
        )

    def api_remote_worker_stage(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        stage = str(data.get("stage") or "").strip()[:80]
        if not order_id or not worker_id or not stage:
            return json_response(
                self,
                400,
                {"ok": False, "message": "缺少订单 ID、worker_id 或执行阶段"},
            )
        result = cloud_post(
            "/api/worker/stage",
            {
                "order_id": order_id,
                "worker_id": worker_id,
                "lease_token": str(data.get("lease_token") or ""),
                "stage": stage,
                "message": str(data.get("message") or "")[:500],
            },
        )
        if stage == "payment_succeeded":
            order = result.get("order") or {}
            card_updates = finalize_reserved_card(
                order_id,
                "success",
                order.get("code") or "",
                order.get("email") or "",
                str(data.get("message") or ""),
            )
            result["card_updates"] = card_updates
            result["card_result_idempotent"] = card_updates == 0
        return json_response(self, 200, result)

    def api_remote_worker_verification_required(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        browser_type = str(data.get("browser_type") or "").strip().lower()
        display_id = str(data.get("display_id") or "").strip()[:120]
        message = str(
            data.get("message")
            or "付款页面要求人工完成人机验证，自动点击已经暂停"
        ).strip()[:500]
        subscribe_already_clicked = bool(data.get("subscribe_already_clicked"))
        if not order_id or not worker_id or browser_type not in {"chrome", "edge"}:
            return json_response(
                self,
                400,
                {"ok": False, "message": "订单、worker 或浏览器类型不正确"},
            )
        result = cloud_post(
            "/api/worker/stage",
            {
                "order_id": order_id,
                "worker_id": worker_id,
                "lease_token": str(data.get("lease_token") or ""),
                "stage": "verification_required",
                "message": message,
            },
        )
        browser_label = "Chrome" if browser_type == "chrome" else "Edge"
        notification = send_fault_notification_once(
            f"verification:{worker_id}:{order_id}",
            "订单需要人工完成人机验证",
            (
                f"订单：{order_id}\n"
                f"浏览器：{browser_label}\n"
                f"Worker：{worker_id}\n"
                f"可视会话：{display_id or '未设置'}\n"
                f"订阅按钮已点击：{'是' if subscribe_already_clicked else '否'}\n"
                "请通过原有 SSH 隧道连接该可视会话，在原浏览器中完成验证；"
                "不要关闭窗口或另开浏览器。完成后回到中控台点击“验证完成，继续执行”。"
            ),
            cooldown_seconds=300,
        )
        result["notification"] = notification
        result["action"] = "wait"
        return json_response(self, 200, result)

    def api_remote_worker_verification_status(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        if not order_id or not worker_id:
            return json_response(
                self,
                400,
                {"ok": False, "message": "缺少订单 ID 或 worker_id"},
            )
        lease_payload = {
            "order_id": order_id,
            "worker_id": worker_id,
            "lease_token": str(data.get("lease_token") or ""),
            "stage": "verification_required",
            "message": "原浏览器等待人工完成人机验证，租约保持中",
        }
        cloud_post("/api/worker/lease", lease_payload)
        resume = consume_verification_resume(worker_id, order_id)
        if not resume:
            return json_response(
                self,
                200,
                {"ok": True, "action": "wait", "message": "仍在等待人工确认"},
            )
        cloud_post(
            "/api/worker/stage",
            {
                **lease_payload,
                "stage": "verification_resuming",
                "message": "人工已确认验证完成，原 worker 正在重新核对页面",
            },
        )
        return json_response(
            self,
            200,
            {
                "ok": True,
                "action": "resume",
                "checkpoint": resume["checkpoint"],
                "message": "允许原 worker 进行一次安全复核",
            },
        )

    def api_verification_resume(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        if not order_id or not worker_id:
            return json_response(
                self,
                400,
                {"ok": False, "message": "缺少订单 ID 或 worker_id"},
            )
        order_result = cloud_post("/api/worker/order", {"order_id": order_id})
        order = order_result.get("order") or {}
        if (
            order.get("status") != "processing"
            or str(order.get("worker_id") or "") != worker_id
            or str(order.get("stage") or "")
            not in {"verification_required", "verification_waiting", "verification_resuming"}
        ):
            return json_response(
                self,
                409,
                {
                    "ok": False,
                    "message": "该订单当前不处于此 worker 的人机验证暂停状态",
                },
            )
        workers_result = cloud_post("/api/worker/workers", {})
        worker = next(
            (
                item
                for item in workers_result.get("workers") or []
                if str(item.get("worker_id") or "") == worker_id
            ),
            None,
        )
        if not worker or not worker.get("online"):
            return json_response(
                self,
                409,
                {"ok": False, "message": "原 worker 当前离线，不能发送继续指令"},
            )
        queue_verification_resume(worker_id, order_id)
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": "继续指令已发送；原浏览器将先复核验证是否消失，再决定是否恢复",
            },
        )

    def api_remote_worker_account_profile(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        if not order_id or not worker_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID 或 worker_id"})
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/account-profile",
                {
                    "order_id": order_id,
                    "worker_id": worker_id,
                    "lease_token": str(data.get("lease_token") or ""),
                    "customer_name": str(data.get("customer_name") or "未识别")[:200],
                    "account_email": str(data.get("account_email") or "未识别")[:200],
                    "account_plan": str(data.get("account_plan") or "未识别")[:200],
                    "internal_reason": str(data.get("internal_reason") or "")[:500],
                },
            ),
        )

    def api_remote_worker_result(self):
        data = self.read_json()
        error_status, error_message = validate_remote_request(
            data,
            {
                "worker_id",
                "browser_type",
                "display_id",
                "order_id",
                "status",
                "message",
            },
            {
                "worker_id",
                "browser_type",
                "display_id",
                "order_id",
                "status",
                "message",
            },
        )
        if error_status:
            return json_response(
                self,
                error_status,
                {"ok": False, "message": error_message},
            )
        order_id = strict_positive_int(data.get("order_id"))
        status = data.get("status")
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "order_id 必须是正整数"})
        if not isinstance(status, str) or status not in REMOTE_RESULT_STATUSES:
            return json_response(
                self,
                400,
                {"ok": False, "message": "status 只能是 success 或 manual_review"},
            )
        if not isinstance(data.get("message"), str):
            return json_response(
                self,
                400,
                {"ok": False, "message": "message 必须是字符串"},
            )
        sync_pending_remote_cloud_close()
        if status == "success":
            detail = cloud_post("/api/worker/order", {"order_id": order_id})
            order = detail.get("order") if isinstance(detail, dict) else None
            if not isinstance(order, dict):
                return json_response(
                    self,
                    502,
                    {
                        "ok": False,
                        "accepted": False,
                        "order_id": order_id,
                        "status": status,
                        "message": "云端未返回可核对的订单，卡片和回执均保持待确认",
                    },
                )
            financial_outcome = finalize_reserved_card_outcome(
                order_id,
                "success",
                order.get("code") or "",
                order.get("email") or "",
                data.get("message") or "",
            )
            if financial_outcome.get("ok") is not True:
                mark_remote_order_manual_review(
                    order_id,
                    f"卡片落账异常：{financial_outcome.get('message') or '状态不一致'}",
                    "远端成功结果的卡片落账异常，派单和客户提交已关闭",
                )
                return json_response(
                    self,
                    503,
                    {
                        "ok": False,
                        "accepted": False,
                        "order_id": order_id,
                        "status": status,
                        "message": "卡片落账未得到唯一确认，结果已转人工且回执必须保留",
                    },
                )
        result = cloud_post(
            "/api/worker/result",
            {
                **remote_identity_payload(),
                "order_id": order_id,
                "status": status,
                "message": str(data.get("message") or "")[:500],
            },
        )
        confirmed = (
            isinstance(result, dict)
            and result.get("ok") is True
            and result.get("accepted") is True
            and type(result.get("order_id")) is int
            and result.get("order_id") == order_id
            and type(result.get("status")) is str
            and result.get("status") == status
            and type(result.get("idempotent")) is bool
        )
        if not confirmed:
            return json_response(
                self,
                502,
                {
                    "ok": False,
                    "accepted": False,
                    "order_id": order_id,
                    "status": status,
                    "message": "云端未返回可确认的一致结果，回执必须保留并重试",
                },
            )
        if status == "manual_review":
            manual_message = data.get("message") or "美国 Chrome 请求人工复核"
            latch_remote_dispatch_fault(manual_message, sync_cloud=False)
            notify_remote_liveness_fault_once(manual_message)
        return json_response(
            self,
            200,
            {
                "ok": True,
                "accepted": True,
                "idempotent": result["idempotent"],
                "order_id": order_id,
                "status": status,
            },
        )

    def api_remote_worker_manual_required(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        worker_id = str(data.get("worker_id") or "").strip()[:120]
        if not order_id or not worker_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID 或 worker_id"})
        result = cloud_post(
            "/api/worker/manual-required",
            {
                "order_id": order_id,
                "worker_id": worker_id,
                "lease_token": str(data.get("lease_token") or ""),
                "message": str(data.get("message") or "自动流程已停止，需要人工检查")[:500],
            },
        )
        preserve_card = bool(data.get("preserve_card_reservation"))
        result["card_updates"] = 0 if preserve_card else release_card_reservation(order_id)
        result["card_reservation_preserved"] = preserve_card
        return json_response(self, 200, result)

    def api_worker_claim(self):
        data = self.read_json()
        try:
            cloud_post("/api/worker/peek", {"limit": 1})
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return json_response(
                    self,
                    409,
                    {
                        "ok": False,
                        "message": "云端尚未部署订单释放接口。请先更新云端 app.py，再领取测试订单。",
                    },
                )
            raise
        result = cloud_post(
            "/api/worker/claim",
            {"limit": max(1, min(as_int(data.get("limit"), 1), 1)), "worker_id": WORKER_ID},
        )
        tasks = result.get("tasks") or []
        return json_response(
            self,
            200,
            {
                "ok": True,
                "count": len(tasks),
                "task": tasks[0] if tasks else None,
                "message": "订单已领取并锁定" if tasks else "当前没有可领取订单",
            },
        )

    def api_worker_release(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        result = cloud_post(
            "/api/worker/release",
            {
                "order_id": order_id,
                "reason": data.get("reason") or "本地 V2 测试任务已释放",
                "lease_token": str(data.get("lease_token") or ""),
                "worker_id": WORKER_ID,
                "force": bool(data.get("force", False)),
            },
        )
        release_card_reservation(order_id)
        return json_response(self, 200, result)

    def api_system_shutdown(self):
        json_response(
            self,
            200,
            {
                "ok": True,
                "message": "本地中控台正在退出，后台服务也会一并停止。",
            },
        )
        threading.Thread(
            target=self.server.shutdown,
            name="local-console-shutdown",
            daemon=True,
        ).start()

    def api_worker_lease(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/lease",
                {
                    "order_id": order_id,
                    "lease_token": str(data.get("lease_token") or ""),
                    "worker_id": WORKER_ID,
                    "stage": str(data.get("stage") or ""),
                    "message": str(data.get("message") or ""),
                },
            ),
        )

    def api_worker_stage(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        stage = str(data.get("stage") or "").strip()
        if not order_id or not stage:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID 或执行阶段"})
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/stage",
                {
                    "order_id": order_id,
                    "lease_token": str(data.get("lease_token") or ""),
                    "worker_id": WORKER_ID,
                    "stage": stage,
                    "message": str(data.get("message") or ""),
                },
            ),
        )

    def api_worker_account_profile(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        customer_name = str(data.get("customer_name") or "").strip()
        account_email = str(data.get("account_email") or "").strip()
        account_plan = str(data.get("account_plan") or "").strip()
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        if not customer_name and not account_email and not account_plan:
            return json_response(
                self,
                400,
                {"ok": False, "message": "账户名称、邮箱和当前套餐至少填写一项"},
            )
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/account-profile",
                {
                    "order_id": order_id,
                    "lease_token": str(data.get("lease_token") or ""),
                    "worker_id": WORKER_ID,
                    "customer_name": customer_name,
                    "account_email": account_email,
                    "account_plan": account_plan,
                    "internal_reason": str(data.get("internal_reason") or "")[:500],
                },
            ),
        )

    def api_cloud_order_result(self):
        data = self.read_json()
        order_id = as_int(data.get("order_id"), 0)
        status = data.get("status", "").strip()
        message = data.get("message", "").strip()
        if not order_id:
            return json_response(self, 400, {"ok": False, "message": "缺少订单 ID"})
        if status not in ("success", "failed"):
            return json_response(self, 400, {"ok": False, "message": "状态只能选择成功或失败"})
        if status == "success":
            # This endpoint is the operator's manual-result path. Never let a
            # previously displayed failure reason become the new success text.
            message = MANUAL_SUCCESS_MESSAGE
        elif not message:
            message = "手动标记处理失败"
        detail = cloud_post("/api/worker/order", {"order_id": order_id})
        order = detail.get("order") if isinstance(detail, dict) else None
        if not isinstance(order, dict):
            return json_response(
                self,
                502,
                {"ok": False, "message": "云端未返回可核对的订单状态；卡片占用保持不变"},
            )
        remote_order = bool(
            order.get("remote_claimed") is True
            or order.get("worker_id") == REMOTE_WORKER_ID
        )
        manual_close_allowed = bool(
            order.get("status") == "manual_required"
            and order.get("result_source") in {
                "heartbeat_timeout",
                "remote_worker_manual_review",
            }
        )
        if remote_order and not manual_close_allowed:
            return json_response(
                self,
                409,
                {
                    "ok": False,
                    "message": "远端订单仍在线处理中或领取结果存在歧义；卡片继续保持占用",
                },
            )
        remote_card_outcome = None
        if remote_order:
            remote_card_outcome = finalize_reserved_card_outcome(
                order_id,
                status,
                order.get("code") or "",
                order.get("email") or "",
                message,
            )
            if remote_card_outcome.get("ok") is not True:
                latch_remote_dispatch_fault(
                    "人工结案时卡片落账状态不一致，派单和客户提交已关闭",
                    sync_cloud=True,
                )
                return json_response(
                    self,
                    409,
                    {
                        "ok": False,
                        "message": "卡片占用或落账状态不一致，人工结案未提交",
                    },
                )
        result = cloud_post(
            "/api/worker/result",
            {
                "order_id": order_id,
                "status": status,
                "message": message,
                "lease_token": str(data.get("lease_token") or ""),
                "force": True,
                "manual_result": True,
                "replace_message": status == "success",
            },
        )
        confirmed = (
            isinstance(result, dict)
            and result.get("ok") is True
            and type(result.get("order_id")) is int
            and result.get("order_id") == order_id
            and result.get("status") == status
        )
        if not confirmed:
            return json_response(
                self,
                502,
                {"ok": False, "message": "云端未确认人工结案；卡片占用保持不变"},
            )
        card_updates = (
            int(remote_card_outcome.get("updated") or 0)
            if remote_card_outcome is not None
            else finalize_reserved_card(
                order_id,
                status,
                result.get("code") or "",
                result.get("email") or data.get("email") or "",
                message,
            )
        )
        if card_updates:
            result["card_refresh"] = refresh_yika_cards_after_order()
        return json_response(self, 200, result)

    def api_cloud_orders_export(self):
        data = self.read_json()
        start_at = normalize_date_boundary(data.get("start_at") or data.get("start_date"))
        end_at = normalize_date_boundary(data.get("end_at") or data.get("end_date"), end=True)
        payload = {
            "status": data.get("status", "all"),
            "statuses": data.get("statuses") or [],
            "keyword": data.get("keyword", ""),
            "limit": as_int(data.get("limit"), 10000),
            "order_ids": data.get("order_ids") or [],
            "start_at": start_at,
            "end_at": end_at,
        }
        result = cloud_post("/api/worker/orders/export", payload)
        if data.get("format") == "xlsx":
            export_path = write_orders_xlsx("cloud_orders", result, start_at, end_at)
            result["export_path"] = str(export_path)
            result["message"] = f"云端订单 Excel 已导出到本地：{export_path}"
            return json_response(self, 200, result)

        export_path = write_export_payload("cloud_orders", result)
        result["export_path"] = str(export_path)
        result["message"] = f"云端订单已导出到本地：{export_path}"
        return json_response(self, 200, result)

    def api_cloud_orders_archive(self):
        data = self.read_json()
        try:
            start_at, end_at = read_time_range(data)
        except ValueError as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})

        result = cloud_post(
            "/api/worker/orders/export",
            {
                "statuses": ["success", "failed"],
                "start_at": start_at,
                "end_at": end_at,
                "limit": as_int(data.get("limit"), 10000),
            },
        )
        filters = result.get("filters") or {}
        if filters.get("start_at") != start_at or filters.get("end_at") != end_at:
            return json_response(
                self,
                409,
                {
                    "ok": False,
                    "message": "云端程序还没有更新到支持按时间归档的版本。请先上传并重启云端 recharge-app 后再归档，避免误删数据。",
                },
            )
        orders = result.get("orders") or []
        if not orders:
            return json_response(self, 200, {"ok": True, "archived": 0, "deleted": 0, "message": "该时间段没有可归档的成功/失败订单"})

        export_path = write_orders_xlsx("cloud_orders_archive", result, start_at, end_at)
        order_ids = [order.get("order_id") for order in orders if order.get("order_id")]
        delete_result = cloud_post("/api/worker/orders/delete", {"order_ids": order_ids})
        return json_response(
            self,
            200,
            {
                "ok": True,
                "archived": len(orders),
                "deleted": delete_result.get("deleted", 0),
                "blocked": delete_result.get("blocked", []),
                "missing": delete_result.get("missing", []),
                "export_path": str(export_path),
                "message": f"已归档 {len(orders)} 个云端订单，删除 {delete_result.get('deleted', 0)} 个；Excel：{export_path}",
            },
        )

    def api_cloud_orders_delete(self):
        data = self.read_json()
        return json_response(self, 200, cloud_post("/api/worker/orders/delete", {"order_ids": data.get("order_ids") or []}))

    def api_cloud_cdks(self):
        q = self.get_query()
        payload = {
            "status": q.get("status", "all"),
            "issue_status": q.get("issue_status", "all"),
            "keyword": q.get("keyword", ""),
            "limit": as_int(q.get("limit"), 50),
            "offset": as_int(q.get("offset"), 0),
        }
        return json_response(self, 200, cloud_post("/api/worker/cdks", payload))

    def api_cloud_cdks_generate(self):
        data = self.read_json()
        return json_response(self, 200, cloud_post("/api/worker/cdks/generate", {"count": data.get("count")}))

    def api_cloud_cdks_issue(self):
        data = self.read_json()
        payload = {
            "code": str(data.get("code") or "").strip(),
            "issued_to": str(data.get("issued_to") or "").strip(),
            "issue_note": str(data.get("issue_note") or "").strip(),
        }
        return json_response(self, 200, cloud_post("/api/worker/cdks/issue", payload))

    def api_cloud_cdks_issue_batch(self):
        data = self.read_json()
        payload = {
            "codes": data.get("codes") or [],
            "issued_to": str(data.get("issued_to") or "").strip(),
            "issue_note": str(data.get("issue_note") or "").strip(),
        }
        return json_response(self, 200, cloud_post("/api/worker/cdks/issue-batch", payload))

    def api_cloud_cdks_delete(self):
        data = self.read_json()
        return json_response(
            self,
            200,
            cloud_post(
                "/api/worker/cdks/delete",
                {
                    "codes": data.get("codes") or [],
                    "confirm_issued": bool(data.get("confirm_issued")),
                },
            ),
        )

    def api_cloud_cdks_export(self):
        data = self.read_json()
        status = str(data.get("status") or "all").strip()
        issue_status = str(data.get("issue_status") or "all").strip()
        keyword = str(data.get("keyword") or "").strip()
        page_size = 200
        offset = 0
        cdks = []
        total = None

        while True:
            result = cloud_post(
                "/api/worker/cdks",
                {
                    "status": status,
                    "issue_status": issue_status,
                    "keyword": keyword,
                    "limit": page_size,
                    "offset": offset,
                },
            )
            if result.get("ok") is False:
                raise RuntimeError(result.get("message") or "云端 CDK 查询失败")
            page = result.get("cdks") or []
            if not isinstance(page, list):
                raise RuntimeError("云端 CDK 列表格式不正确")
            if total is None:
                total = max(0, as_int(result.get("total"), len(page)))
                if total > 100000:
                    raise RuntimeError("符合条件的 CDK 超过 100000 条，请缩小筛选范围后导出")
            cdks.extend(page)
            if not page or len(cdks) >= total:
                break
            offset += len(page)

        export_path = write_cdks_xlsx("cloud_cdks", cdks)
        return json_response(
            self,
            200,
            {
                "ok": True,
                "exported": len(cdks),
                "export_path": str(export_path),
                "message": f"CDK Excel 已导出到本地：{export_path}",
            },
        )

    def api_cards(self):
        q = self.get_query()
        reveal = q.get("reveal", "0") == "1"
        usable_only = q.get("usable", "0") == "1"
        c = conn()
        rows = c.execute("select * from cards order by enabled desc, id desc").fetchall()
        cards = [card_payload(row, reveal=reveal) for row in rows]
        if usable_only:
            cards = [card for card in cards if card.get("worker_usable")]
        return json_response(self, 200, {"ok": True, "cards": cards})

    def api_cards_save(self):
        data = self.read_json()
        t = now()
        fields = {
            "label": data.get("label", "").strip(),
            "enabled": 1 if bool_value(data.get("enabled", True)) else 0,
            "max_use": max(0, as_int(data.get("max_use"), 0)),
            "failure_limit": max(0, as_int(data.get("failure_limit"), 0)),
            "cardholder_name": data.get("cardholder_name", "").strip(),
            "card_number": data.get("card_number", "").strip(),
            "expiry": data.get("expiry", "").strip(),
            "address_line1": data.get("address_line1", "").strip(),
            "address_line2": data.get("address_line2", "").strip(),
            "city": data.get("city", "").strip(),
            "state": data.get("state", "").strip(),
            "postal_code": data.get("postal_code", "").strip(),
            "country": data.get("country", "").strip(),
            "source_type": data.get("source_type", "manual").strip() or "manual",
            "provider_name": data.get("provider_name", "").strip(),
            "provider_card_id": data.get("provider_card_id", "").strip(),
            "provider_meta": data.get("provider_meta", "").strip(),
            "needs_runtime_cvv": 1 if bool_value(data.get("needs_runtime_cvv", True)) else 0,
            "note": data.get("note", "").strip(),
            "updated_at": t,
        }
        if not fields["label"]:
            fields["label"] = mask_card(fields["card_number"]) or "未命名卡"
        if not fields["card_number"]:
            return json_response(self, 400, {"ok": False, "message": "请填写卡号"})
        if not fields["expiry"]:
            return json_response(self, 400, {"ok": False, "message": "请填写有效期"})

        c = conn()
        card_id = as_int(data.get("id"), 0)
        if card_id:
            assignments = ",".join(f"{k}=?" for k in fields)
            c.execute(
                f"update cards set {assignments} where id=?",
                list(fields.values()) + [card_id],
            )
        else:
            fields["created_at"] = t
            cols = ",".join(fields.keys())
            placeholders = ",".join("?" for _ in fields)
            c.execute(f"insert into cards({cols}) values({placeholders})", list(fields.values()))
            card_id = c.execute("select last_insert_rowid()").fetchone()[0]
        c.commit()
        row = c.execute("select * from cards where id=?", (card_id,)).fetchone()
        return json_response(self, 200, {"ok": True, "card": card_payload(row, reveal=True)})

    def api_cards_toggle(self):
        data = self.read_json()
        card_id = as_int(data.get("id"), 0)
        enabled = 1 if bool_value(data.get("enabled", True)) else 0
        if not card_id:
            return json_response(self, 400, {"ok": False, "message": "缺少卡 ID"})
        c = conn()
        c.execute("update cards set enabled=?, updated_at=? where id=?", (enabled, now(), card_id))
        c.commit()
        return json_response(self, 200, {"ok": True})

    def api_cards_batch_limits(self):
        data = self.read_json()
        ids = []
        for value in data.get("ids") or []:
            card_id = as_int(value, 0)
            if card_id > 0 and card_id not in ids:
                ids.append(card_id)
        if not ids:
            return json_response(self, 400, {"ok": False, "message": "请先选择要设置的卡"})

        updates = []
        values = []
        if "max_use" in data and str(data.get("max_use", "")).strip() != "":
            updates.append("max_use=?")
            values.append(max(0, as_int(data.get("max_use"), 0)))
        if "failure_limit" in data and str(data.get("failure_limit", "")).strip() != "":
            updates.append("failure_limit=?")
            values.append(max(0, as_int(data.get("failure_limit"), 0)))
        if not updates:
            return json_response(self, 400, {"ok": False, "message": "请填写使用上限或失败上限"})

        placeholders = ",".join("?" for _ in ids)
        c = conn()
        c.execute(
            f"update cards set {','.join(updates)}, updated_at=? where id in ({placeholders})",
            values + [now()] + ids,
        )
        changed = c.total_changes
        c.commit()
        stopped = any(value == 0 for value in values)
        message = f"已批量设置 {changed} 张卡"
        if stopped:
            message += "；上限为 0 的卡已停止供脚本使用"
        return json_response(self, 200, {"ok": True, "message": message, "updated": changed})

    def api_cards_usage(self):
        data = self.read_json()
        card_id = as_int(data.get("card_id"), 0)
        status = data.get("status", "").strip()
        if status not in ("success", "failed", "used"):
            return json_response(self, 400, {"ok": False, "message": "status 只能是 success、failed 或 used"})
        if not card_id:
            return json_response(self, 400, {"ok": False, "message": "缺少 card_id"})

        c = conn()
        card = c.execute("select * from cards where id=?", (card_id,)).fetchone()
        if not card:
            return json_response(self, 404, {"ok": False, "message": "卡不存在"})
        t = now()
        c.execute(
            "insert into card_usage_logs(card_id,order_id,code,email,status,message,created_at) values(?,?,?,?,?,?,?)",
            (
                card_id,
                as_int(data.get("order_id"), 0),
                data.get("code", "").strip(),
                data.get("email", "").strip(),
                status,
                data.get("message", "").strip(),
                t,
            ),
        )
        c.execute(
            "update cards set use_count=coalesce(use_count,0)+1,"
            "success_count=coalesce(success_count,0)+?,"
            "fail_count=coalesce(fail_count,0)+?,"
            "last_used_at=?, updated_at=? where id=?",
            (1 if status == "success" else 0, 1 if status == "failed" else 0, t, t, card_id),
        )
        c.commit()
        return json_response(self, 200, {"ok": True})

    def api_cards_live_refresh(self):
        heartbeat = read_v2_heartbeat()
        if heartbeat.get("fresh") and heartbeat.get("state") in ("busy", "running"):
            cached = dict(_AUTOMATION_LAST_YIKA_RESULT or {})
            if not cached:
                c = conn()
                try:
                    rows = c.execute("select * from cards order by enabled desc,id desc").fetchall()
                    cached = {
                        "cards": [card_payload(row, reveal=True) for row in rows],
                        "fetched": len(rows),
                        "updated_at": now(),
                    }
                finally:
                    c.close()
            cached.update(
                {
                    "ok": True,
                    "paused_for_order": True,
                    "message": "订单处理中，沿用处理前的实时卡库；订单结束后会立即更新",
                }
            )
            return json_response(self, 200, cached)
        try:
            result = refresh_yika_cards()
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        return json_response(self, 200, result)

    def api_provider(self):
        c = conn()
        row = c.execute("select * from provider_settings where id=1").fetchone()
        return json_response(
            self,
            200,
            {
                "ok": True,
                "provider": provider_payload(row),
                "reserved_fields": [
                    "provider_name",
                    "api_base_url",
                    "auth_mode",
                    "public_config",
                    "enabled",
                    "notes",
                ],
                "secret_policy": "YiKa Token 仅保存在受权限保护的本机数据库中，接口永不回显；密码和 CVV 不保存。",
            },
        )

    def api_provider_save(self):
        data = self.read_json()
        t = now()
        mode = data.get("mode", "not_configured").strip() or "not_configured"
        enabled = 1 if bool_value(data.get("enabled", False)) else 0
        api_base_url = data.get("api_base_url", "").strip()
        if mode == "yika_api":
            try:
                api_base_url = validated_yika_base_url(api_base_url)
            except ValueError as exc:
                return json_response(self, 400, {"ok": False, "message": str(exc)})
        fields = {
            "id": 1,
            "mode": mode,
            "provider_name": data.get("provider_name", "").strip(),
            "api_base_url": api_base_url,
            "auth_mode": data.get("auth_mode", "").strip(),
            "public_config": data.get("public_config", "").strip(),
            "enabled": enabled,
            "notes": data.get("notes", "").strip(),
            "account": data.get("account", "").strip(),
            "updated_at": t,
        }
        c = conn()
        existing = c.execute("select * from provider_settings where id=1").fetchone()
        if mode == "yika_api" and enabled:
            raw = dict(existing) if existing else {}
            try:
                require_current_yika_token(raw)
            except RuntimeError as exc:
                c.close()
                return json_response(self, 400, {"ok": False, "message": str(exc)})
        if existing:
            c.execute(
                "update provider_settings set mode=?,provider_name=?,api_base_url=?,"
                "auth_mode=?,public_config=?,enabled=?,notes=?,account=?,updated_at=? where id=1",
                (
                    fields["mode"],
                    fields["provider_name"],
                    fields["api_base_url"],
                    fields["auth_mode"],
                    fields["public_config"],
                    fields["enabled"],
                    fields["notes"],
                    fields["account"],
                    fields["updated_at"],
                ),
            )
        else:
            fields["created_at"] = t
            cols = ",".join(fields.keys())
            placeholders = ",".join("?" for _ in fields)
            c.execute(f"insert into provider_settings({cols}) values({placeholders})", list(fields.values()))
        c.commit()
        row = c.execute("select * from provider_settings where id=1").fetchone()
        payload = provider_payload(row)
        c.close()
        return json_response(self, 200, {"ok": True, "provider": payload})

    def yika_config(self):
        c = conn()
        try:
            row = c.execute("select * from provider_settings where id=1").fetchone()
            data = provider_payload(row)
            raw = dict(row) if row else {}
        finally:
            c.close()
        base_url = validated_yika_base_url(raw.get("api_base_url"))
        return raw, data, base_url

    def yika_client(self, require_enabled=True):
        raw, _data, base_url = self.yika_config()
        token = require_current_yika_token(raw, require_enabled=require_enabled)
        return YiKaClient(base_url=base_url, token=token)

    def api_yika_login(self):
        data = self.read_json()
        account = data.get("account", "").strip()
        password = data.get("password", "")
        try:
            base_url = validated_yika_base_url(data.get("api_base_url"))
        except ValueError as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        if not account:
            return json_response(self, 400, {"ok": False, "message": "请填写 YiKa 账号"})
        if not password:
            return json_response(self, 400, {"ok": False, "message": "请填写 YiKa 密码"})
        try:
            client = YiKaClient(base_url=base_url)
            result = client.login(account, password)
        except YiKaApiError as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc), "detail": exc.detail})

        token = (result.get("data") or {}).get("token")
        provider = store_yika_login_token(token, base_url, account)
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": "YiKa 登录成功，Token 已保存；卡台接入保持停用，定时卡库刷新保持关闭。",
                "provider": provider,
            },
        )

    def api_yika_balance(self):
        try:
            client = self.yika_client(require_enabled=False)
            result = client.get_balance()
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        return json_response(self, 200, {"ok": True, "result": result})

    def api_yika_card_cvv(self):
        data = self.read_json()
        card_number = str(data.get("card_number") or "").strip()
        if not card_number:
            return json_response(self, 400, {"ok": False, "message": "缺少卡号"})
        try:
            result = self.yika_client().get_card_cvv(card_number)
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        cvv = extract_cvv(result.get("data") if isinstance(result, dict) else result)
        if not cvv:
            cvv = extract_cvv(result)
        if not cvv:
            return json_response(self, 400, {"ok": False, "message": "YiKa 没有返回 CVV"})
        return json_response(self, 200, {"ok": True, "cvv": cvv, "expires_in": 30})

    def api_yika_open_context(self):
        try:
            result = self.yika_client().get_card_open_context()
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})
        data = result.get("data") or {}
        bins = data.get("allCardBins") or []
        simplified = [
            {
                "cardBinName": item.get("cardBinName"),
                "cardBinCode": item.get("cardBinCode"),
                "brandName": item.get("brandName"),
                "currency": item.get("currency"),
                "minRechargeAmount": item.get("minRechargeAmount"),
                "openCardFee": item.get("openCardFee"),
                "payScenarios": item.get("payScenarios"),
            }
            for item in bins
        ]
        return json_response(self, 200, {"ok": True, "result": result, "card_bins": simplified})

    def api_yika_sync_cards(self):
        try:
            result = self.yika_client().get_all_cards(page_size=200)
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})

        cards = result.get("data") or []
        if not isinstance(cards, list):
            cards = []

        created = 0
        updated = 0
        skipped = 0
        c = conn()
        for item in cards:
            if not isinstance(item, dict):
                skipped += 1
                continue
            card_number = str(item.get("cardNumber") or "").strip()
            if not card_number:
                skipped += 1
                continue
            existing = c.execute(
                "select id,created_at from cards where provider_name=? and provider_card_id=?",
                ("YiKa", card_number),
            ).fetchone()
            if not existing:
                existing = c.execute("select id,created_at from cards where card_number=?", (card_number,)).fetchone()
            fields = yika_card_fields(item, existing["created_at"] if existing else "")
            if existing:
                assignments = ",".join(f"{k}=?" for k in fields if k != "created_at")
                values = [v for k, v in fields.items() if k != "created_at"]
                c.execute(f"update cards set {assignments} where id=?", values + [existing["id"]])
                updated += 1
            else:
                cols = ",".join(fields.keys())
                placeholders = ",".join("?" for _ in fields)
                c.execute(f"insert into cards({cols}) values({placeholders})", list(fields.values()))
                created += 1
        c.commit()
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": f"YiKa 卡片同步完成：新增 {created}，更新 {updated}，跳过 {skipped}",
                "total": result.get("total", len(cards)),
                "fetched": len(cards),
                "created": created,
                "updated": updated,
                "skipped": skipped,
            },
        )

    def api_yika_live_cards(self):
        try:
            client = self.yika_client()
            list_result = client.get_all_cards(page_size=200)
            try:
                count_result = client.get_card_count()
            except Exception:
                count_result = {}
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})

        raw_cards = list_result.get("data") or []
        if not isinstance(raw_cards, list):
            raw_cards = []
        cards = [yika_live_card_payload(item) for item in raw_cards if isinstance(item, dict)]
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": "YiKa 实时卡库读取完成",
                "total": list_result.get("total", len(cards)),
                "fetched": len(cards),
                "cards": cards,
                "count_result": drop_sensitive_provider_fields(count_result),
            },
        )

    def api_yika_live_card_profile(self):
        data = self.read_json()
        card_number = str(data.get("card_number") or "").strip()
        if not card_number:
            return json_response(self, 400, {"ok": False, "message": "缺少卡号"})

        try:
            client = self.yika_client()
            detail_result = client.get_card_detail(card_number)
            bill_result = client.get_bill_records(card_number, page_index=1, page_size=200)
        except Exception as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})

        detail_data = detail_result.get("data") or {}
        if not isinstance(detail_data, dict):
            detail_data = {}
        bill_items = bill_result.get("data") or []
        if isinstance(bill_items, dict):
            for key in ("records", "items", "list", "data"):
                nested = bill_items.get(key)
                if isinstance(nested, list):
                    bill_items = nested
                    break
            else:
                bill_items = []
        if not isinstance(bill_items, list):
            bill_items = []

        detail = yika_live_card_payload({**detail_data, "cardNumber": card_number})
        detail.update(drop_sensitive_provider_fields({
            "credit_limit": first_value(detail_data, "creditLimit", "credit_limit"),
            "available_credit": first_value(detail_data, "availableCredit", "available_credit"),
            "payment_count": first_value(detail_data, "paymentCount", "payment_count", default=0),
            "chargeback_count": first_value(detail_data, "chargebackCount", "chargeback_count", default=0),
            "payment_failed_count": first_value(detail_data, "paymentFailedCount", "payment_failed_count", default=0),
            "scenario": first_value(detail_data, "cardScenarioDesc", "payScenarios"),
        }))
        bills = [yika_bill_payload(item) for item in bill_items if isinstance(item, dict)]
        return json_response(
            self,
            200,
            {
                "ok": True,
                "message": "YiKa 实时卡详情读取完成",
                "card": detail,
                "bills": bills,
                "bill_total": bill_result.get("total", len(bills)),
                "detail_result": drop_sensitive_provider_fields(detail_result),
                "bill_result": drop_sensitive_provider_fields(bill_result),
            },
        )

    def api_usage_logs(self):
        c = conn()
        rows = c.execute(
            "select l.*, c.label, c.card_number from card_usage_logs l "
            "left join cards c on c.id=l.card_id order by l.id desc limit 200"
        ).fetchall()
        logs = []
        for row in rows:
            item = dict(row)
            item["card_number_masked"] = mask_card(row["card_number"])
            item.pop("card_number", None)
            logs.append(item)
        return json_response(self, 200, {"ok": True, "logs": logs})

    def api_usage_logs_export(self):
        data = self.read_json()
        raw_ids = data.get("ids") or []
        ids = []
        seen = set()
        if isinstance(raw_ids, list):
            for item in raw_ids:
                log_id = as_int(item, 0)
                if log_id > 0 and log_id not in seen:
                    ids.append(log_id)
                    seen.add(log_id)

        c = conn()
        if ids:
            placeholders = ",".join("?" for _ in ids)
            rows = c.execute(
                "select l.*, c.label, c.card_number from card_usage_logs l "
                "left join cards c on c.id=l.card_id "
                f"where l.id in ({placeholders}) order by l.id desc",
                ids,
            ).fetchall()
        else:
            rows = c.execute(
                "select l.*, c.label, c.card_number from card_usage_logs l "
                "left join cards c on c.id=l.card_id order by l.id desc limit 10000"
            ).fetchall()

        logs = []
        for row in rows:
            item = dict(row)
            item["card_number_masked"] = mask_card(row["card_number"])
            item.pop("card_number", None)
            logs.append(item)

        payload = {
            "ok": True,
            "exported_at": now(),
            "exported": len(logs),
            "logs": logs,
        }
        if data.get("format") == "xlsx":
            export_path = write_logs_xlsx("usage_logs", logs)
            payload["export_path"] = str(export_path)
            payload["message"] = f"使用记录 Excel 已导出到本地：{export_path}"
            return json_response(self, 200, payload)

        export_path = write_export_payload("usage_logs", payload)
        payload["export_path"] = str(export_path)
        payload["message"] = f"使用记录已导出到本地：{export_path}"
        return json_response(self, 200, payload)

    def api_usage_logs_archive(self):
        data = self.read_json()
        try:
            start_at, end_at = read_time_range(data)
        except ValueError as exc:
            return json_response(self, 400, {"ok": False, "message": str(exc)})

        c = conn()
        rows = c.execute(
            "select l.*, c.label, c.card_number from card_usage_logs l "
            "left join cards c on c.id=l.card_id "
            "where l.created_at >= ? and l.created_at <= ? "
            "order by l.id desc limit 10000",
            (start_at, end_at),
        ).fetchall()

        logs = []
        ids = []
        for row in rows:
            item = dict(row)
            ids.append(row["id"])
            item["card_number_masked"] = mask_card(row["card_number"])
            item.pop("card_number", None)
            logs.append(item)

        if not logs:
            return json_response(self, 200, {"ok": True, "archived": 0, "deleted": 0, "message": "该时间段没有可归档的使用记录"})

        export_path = write_logs_xlsx("usage_logs_archive", logs, start_at, end_at)
        placeholders = ",".join("?" for _ in ids)
        delete_cursor = c.execute(f"delete from card_usage_logs where id in ({placeholders})", ids)
        deleted = delete_cursor.rowcount
        c.commit()
        return json_response(
            self,
            200,
            {
                "ok": True,
                "archived": len(logs),
                "deleted": deleted,
                "export_path": str(export_path),
                "message": f"已归档 {len(logs)} 条使用记录，删除 {deleted} 条；Excel：{export_path}",
            },
        )

    def api_usage_logs_delete(self):
        data = self.read_json()
        raw_ids = data.get("ids") or []
        if not isinstance(raw_ids, list):
            return json_response(self, 400, {"ok": False, "message": "ids 必须是数组"})

        ids = []
        seen = set()
        for item in raw_ids:
            log_id = as_int(item, 0)
            if log_id > 0 and log_id not in seen:
                ids.append(log_id)
                seen.add(log_id)

        if not ids:
            return json_response(self, 400, {"ok": False, "message": "请选择要删除的使用记录"})
        if len(ids) > 1000:
            return json_response(self, 400, {"ok": False, "message": "单次最多删除 1000 条使用记录"})

        placeholders = ",".join("?" for _ in ids)
        c = conn()
        delete_cursor = c.execute(f"delete from card_usage_logs where id in ({placeholders})", ids)
        deleted = delete_cursor.rowcount
        c.commit()
        return json_response(self, 200, {"ok": True, "deleted": deleted, "message": f"已删除 {deleted} 条使用记录"})


HTML = r"""
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>本地充值中控台</title>
  <style>
    :root {
      --bg: #f5f6fa;
      --panel: #fff;
      --text: #111827;
      --muted: #6b7280;
      --line: #e5e7eb;
      --primary: #2563eb;
      --dark: #111827;
      --good: #047857;
      --bad: #b91c1c;
      --warn: #b45309;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", Arial, sans-serif;
    }
    header {
      background: #fff;
      border-bottom: 1px solid var(--line);
      padding: 18px 24px 14px;
      position: sticky;
      top: 0;
      z-index: 10;
    }
    .header-title-row {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
    }
    .header-title-copy { min-width: 0; }
    .exit-console {
      flex: 0 0 auto;
      border: 1px solid #fecaca;
      background: #fff;
      color: var(--bad);
      padding: 8px 12px;
      border-radius: 6px;
      cursor: pointer;
      font-weight: 700;
    }
    h1 { margin: 0 0 8px; font-size: 24px; }
    .sub { color: var(--muted); }
    nav {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-top: 14px;
    }
    nav button, .toolbar button, .form-actions button {
      border: 1px solid var(--line);
      background: #fff;
      color: var(--text);
      padding: 8px 12px;
      border-radius: 6px;
      cursor: pointer;
      font-weight: 650;
    }
    nav button.active, .primary {
      background: var(--primary) !important;
      color: #fff !important;
      border-color: var(--primary) !important;
    }
    main { padding: 18px 24px 42px; }
    section { display: none; }
    section.active { display: block; }
    .band {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
      margin-bottom: 14px;
    }
    h2 { margin: 0 0 12px; font-size: 18px; }
    .grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(140px, 1fr));
      gap: 10px;
    }
    .metric {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 12px;
      background: #fafafa;
    }
    .metric span { display: block; color: var(--muted); }
    .metric strong { display: block; font-size: 22px; margin-top: 4px; }
    .toolbar {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      align-items: center;
      margin-bottom: 12px;
    }
    input, select, textarea {
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      padding: 8px 10px;
      font: inherit;
      background: #fff;
      min-width: 0;
    }
    textarea { width: 100%; min-height: 180px; resize: vertical; }
    table {
      width: 100%;
      border-collapse: collapse;
      background: #fff;
      border: 1px solid var(--line);
    }
    th, td {
      text-align: left;
      border-bottom: 1px solid var(--line);
      padding: 9px 10px;
      vertical-align: top;
    }
    th { background: #f8fafc; color: #374151; }
    tr:hover td { background: #f9fafb; }
    .pill {
      display: inline-flex;
      align-items: center;
      padding: 2px 8px;
      border-radius: 999px;
      background: #eef2ff;
      color: #3730a3;
      font-weight: 700;
      white-space: nowrap;
    }
    .pill.success { background: #ecfdf5; color: var(--good); }
    .pill.failed { background: #fef2f2; color: var(--bad); }
    .pill.processing { background: #fff7ed; color: var(--warn); }
    .pill.manual_required { background: #fff7ed; color: #b45309; }
    .muted { color: var(--muted); }
    .split {
      display: grid;
      grid-template-columns: 1fr 420px;
      gap: 14px;
      align-items: start;
    }
    .form-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    label span { display: block; margin-bottom: 4px; color: var(--muted); }
    label input, label select, label textarea { width: 100%; }
    .wide { grid-column: 1 / -1; }
    .message {
      display: none;
      padding: 10px 12px;
      border: 1px solid var(--line);
      border-radius: 6px;
      margin-bottom: 12px;
      background: #fff;
    }
    .message.show { display: block; }
    .message.err { border-color: #fecaca; background: #fef2f2; color: #7f1d1d; }
    .message.ok { border-color: #bbf7d0; background: #f0fdf4; color: #14532d; }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Consolas, "Liberation Mono", monospace;
      word-break: break-all;
    }
    .account-box {
      min-height: 260px;
      max-height: 58vh;
      overflow: auto;
      white-space: pre-wrap;
    }
    .small-btn {
      padding: 5px 8px;
      border-radius: 5px;
      border: 1px solid var(--line);
      background: #fff;
      cursor: pointer;
    }
    .small-btn.active {
      border-color: var(--primary);
      color: var(--primary);
      font-weight: 700;
    }
    .small-btn:disabled {
      opacity: .65;
      cursor: wait;
    }
    .detail-actions {
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 10px;
      margin: 10px 0 12px;
      background: #f8fafc;
    }
    .detail-actions .row {
      display: grid;
      grid-template-columns: 120px 1fr;
      gap: 8px;
      margin-bottom: 8px;
    }
    .detail-actions .buttons {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .danger {
      background: #b91c1c !important;
      border-color: #b91c1c !important;
      color: #fff !important;
    }
    .toggle-control {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-weight: 700;
      cursor: pointer;
    }
    .toggle-control input { width: 18px; height: 18px; }
    dialog.issue-dialog {
      width: min(560px, calc(100vw - 28px));
      max-height: calc(100vh - 24px);
      max-height: calc(100dvh - 24px);
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 0;
      color: var(--text);
      box-shadow: 0 24px 70px rgba(15, 23, 42, .25);
      overflow: hidden;
    }
    dialog.issue-dialog::backdrop { background: rgba(15, 23, 42, .48); }
    .issue-dialog form {
      max-height: calc(100vh - 24px);
      max-height: calc(100dvh - 24px);
      display: flex;
      flex-direction: column;
      padding: 0;
      overflow: hidden;
    }
    .issue-dialog-body {
      min-height: 0;
      padding: 16px 18px 12px;
      overflow-y: auto;
      overflow-x: hidden;
    }
    .issue-dialog h2 { margin: 0 0 4px; }
    .issue-dialog-body > .muted { margin: 4px 0 8px; line-height: 1.4; }
    .issue-dialog label { display: block; margin-top: 10px; }
    .issue-dialog textarea { min-height: 72px; max-height: 120px; }
    .issue-warning {
      margin: 12px 0 0;
      padding: 10px 12px;
      border: 1px solid #fed7aa;
      border-radius: 7px;
      background: #fff7ed;
      color: #9a3412;
    }
    .issue-batch-target {
      margin-top: 10px;
      padding: 10px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #f8fafc;
    }
    .issue-batch-target[hidden] { display: none; }
    .issue-batch-target details { margin-top: 6px; }
    .issue-batch-target summary { cursor: pointer; color: var(--primary); }
    .issue-batch-codes {
      max-height: 100px;
      margin-top: 8px;
      padding: 8px;
      border-radius: 5px;
      background: #fff;
      overflow: auto;
      white-space: pre-wrap;
    }
    .issue-dialog .issue-confirm {
      display: grid !important;
      grid-template-columns: 18px minmax(0, 1fr);
      align-items: start;
      gap: 8px;
      width: 100%;
    }
    .issue-dialog .issue-confirm input[type="checkbox"] {
      width: 18px !important;
      min-width: 18px;
      height: 18px;
      padding: 0;
      margin: 2px 0 0;
    }
    .issue-dialog .issue-confirm span {
      min-width: 0;
      margin: 0;
      color: var(--text);
      line-height: 1.45;
      overflow-wrap: anywhere;
    }
    .dialog-actions {
      display: flex;
      justify-content: flex-end;
      gap: 8px;
      flex: 0 0 auto;
      margin: 0;
      padding: 10px 18px 16px;
      border-top: 1px solid var(--line);
      flex-wrap: wrap;
      background: #fff;
    }
    .dialog-actions button {
      border: 1px solid var(--line);
      background: #fff;
      color: var(--text);
      padding: 8px 12px;
      border-radius: 6px;
      cursor: pointer;
      font-weight: 650;
    }
    @media (max-width: 980px) {
      main, header { padding-left: 12px; padding-right: 12px; }
      .grid { grid-template-columns: repeat(2, minmax(120px, 1fr)); }
      .split { grid-template-columns: 1fr; }
      .form-grid { grid-template-columns: 1fr; }
      .detail-actions .row { grid-template-columns: 1fr; }
      .header-title-row { align-items: center; }
      table { font-size: 13px; }
    }
    @media (max-width: 560px) {
      .issue-dialog .dialog-actions {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
      .issue-dialog .dialog-actions button { width: 100%; }
      .issue-dialog #cdkIssueSubmitBtn { grid-column: 1 / -1; }
      .issue-dialog textarea { min-height: 60px; }
    }
  </style>
</head>
<body>
  <header>
    <div class="header-title-row">
      <div class="header-title-copy">
        <h1>本地充值中控台</h1>
        <div class="sub" id="configLine">读取配置中...</div>
      </div>
      <button class="exit-console" onclick="shutdownConsole()">退出并停止</button>
    </div>
    <nav>
      <button data-tab="dashboard" class="active">概览</button>
      <button data-tab="orders">云端订单</button>
      <button data-tab="cdks">CDK</button>
      <button data-tab="cards">本地卡库</button>
      <button data-tab="provider">虚拟卡 API</button>
      <button data-tab="logs">使用记录</button>
    </nav>
  </header>

  <main>
    <div id="msg" class="message"></div>

    <section id="dashboard" class="active">
      <div class="band">
        <h2>客户提交开关</h2>
        <div class="toolbar">
          <label class="toggle-control">
            <input id="submissionsEnabled" type="checkbox" onchange="toggleSubmissions(this)" disabled>
            <span>允许客户提交 CDK 和账户数据</span>
          </label>
          <span id="submissionStatePill" class="pill">读取中</span>
        </div>
        <p id="submissionMessage" style="margin:10px 0 4px">正在读取云端接单状态...</p>
        <div class="toolbar" style="margin-top:10px">
          <span id="workerOnlineState" class="muted"></span>
        </div>
        <p class="muted">关闭后云端会立即拒绝新的提交，已有订单和 CDK 查询不受影响。本地中控失联超过约 90 秒时，云端也会自动暂停新提交；订单进入成功、失败或需要人工处理后，原始 Session 会立即清除，只保留账户摘要和内部处理结果。</p>
      </div>
      <div class="band">
        <h2>自动执行订单</h2>
        <div class="toolbar">
          <label class="toggle-control">
            <input id="autoIntakeEnabled" type="checkbox" onchange="toggleAutoIntake(this)">
            <span>旧 Windows V2 自动接单</span>
          </label>
          <label class="toggle-control">
            <input id="remoteDispatchEnabled" type="checkbox" onchange="toggleRemoteDispatch(this)">
            <span>美国 Chrome 接单</span>
          </label>
          <label>自动选卡余额下限（USD）
            <input id="autoMinimumBalance" type="number" min="0" step="0.01" value="0" style="width:120px">
          </label>
          <button onclick="saveAutomationMinimumBalance()">保存余额下限</button>
          <button onclick="refreshAutomaticBalanceFloor()">立即更新汇率</button>
          <button onclick="checkAutomationNow()">立即检查</button>
          <button class="danger" onclick="emergencyStopAutomation()">关闭接单与新派单</button>
          <span id="automationStatePill" class="pill">读取中</span>
          <span id="remoteDispatchStatePill" class="pill">远程调度读取中</span>
          <span id="automationV2State" class="muted"></span>
        </div>
        <p id="automationMessage" style="margin:10px 0 4px">正在读取自动接单状态...</p>
        <p id="automationFxState" class="muted"></p>
        <p id="automationYikaState" class="muted"></p>
        <div style="margin-top:12px">
          <strong>美国 Chrome 状态</strong>
          <div class="table-wrap" style="margin-top:8px">
            <table>
              <thead><tr><th>Worker</th><th>在线状态</th><th>处理状态</th><th>当前订单</th><th>最近心跳</th></tr></thead>
              <tbody id="workerRows"><tr><td colspan="5" class="muted">正在读取 worker 状态...</td></tr></tbody>
            </table>
          </div>
        </div>
        <div class="toolbar" style="margin-top:12px">
          <label>企业微信通知
            <select id="notificationMode" onchange="notificationModeChanged()">
              <option value="disabled">关闭</option>
              <option value="wecom_app">企业微信应用直连（推荐）</option>
            </select>
          </label>
          <button onclick="saveNotificationSettings()">保存通知</button>
          <button onclick="testNotification()">发送测试通知</button>
          <span id="notificationState" class="muted">尚未配置</span>
        </div>
        <div id="wecomAppBox" style="display:none;margin-top:14px;padding-top:14px;border-top:1px solid var(--line)">
          <h3 style="margin-top:0">企业微信应用直连</h3>
          <p class="muted">由本机通过你的云服务器代理发送。应用 Secret 和代理地址使用 Windows 当前账户加密，仅保存在本机。</p>
          <div class="toolbar">
            <label>企业 ID
              <input id="wecomDirectCorpId" autocomplete="off" oninput="notificationFormDirty=true" placeholder="以 ww 开头" style="width:250px">
            </label>
            <label>AgentId
              <input id="wecomDirectAgentId" inputmode="numeric" autocomplete="off" oninput="notificationFormDirty=true" placeholder="自建应用 AgentId" style="width:160px">
            </label>
            <label>应用 Secret
              <input id="wecomDirectSecret" type="password" autocomplete="new-password" oninput="notificationFormDirty=true" placeholder="留空保留已加密配置" style="width:300px">
            </label>
            <label>接收人 UID
              <input id="wecomDirectToUser" autocomplete="off" oninput="notificationFormDirty=true" value="@all" style="width:160px">
            </label>
          </div>
          <div class="toolbar">
            <label>云端代理 URL
              <input id="wecomDirectProxyUrl" type="password" autocomplete="off" oninput="notificationFormDirty=true" placeholder="点击右侧按钮自动读取；留空保留" style="width:min(620px,78vw)">
            </label>
            <button onclick="loadWecomProxySetup()">读取云端代理配置</button>
          </div>
          <p class="muted">接收人填 <code>@all</code> 会向该应用可见范围内的企业成员发送；也可以填写指定企业微信成员 UID。消息默认进入企业微信客户端，不会直接进入普通微信好友聊天；个人微信需要另外启用企业微信“微信插件”并绑定该成员。</p>
        </div>
        <p class="muted">开启前必须已登录 YiKa。系统会实时核验卡状态，跳过上限为 0、已达到使用/失败上限或余额小于等于下限的卡；临时网络异常时会暂停领单并自动退避重试，鉴权或数据格式异常才会安全关闭并提醒。是否继续自动订阅与取消续费，由 V2“运行”页的正式全自动开关控制。</p>
      </div>
      <div class="band">
        <div class="toolbar">
          <button class="primary" onclick="loadStats()">刷新概览</button>
        </div>
        <div class="grid" id="statsGrid"></div>
      </div>
      <div class="band">
        <h2>最近订单</h2>
        <div id="recentOrders"></div>
      </div>
    </section>

    <section id="orders">
      <div class="split">
        <div class="band">
          <h2>云端订单</h2>
          <div id="ordersLiveState" class="muted" style="margin-bottom:10px">进入本页后自动同步订单状态</div>
          <div class="toolbar">
            <select id="orderStatus">
              <option value="all">全部状态</option>
              <option value="submitted">待处理</option>
              <option value="processing">处理中</option>
              <option value="manual_required">需要手动处理</option>
              <option value="success">成功</option>
              <option value="failed">失败</option>
            </select>
            <input id="orderKeyword" placeholder="搜索 CDK / 邮箱 / 用户数据">
            <button class="primary" onclick="loadOrders()">查询</button>
            <button onclick="exportCurrentOrders()">导出当前筛选</button>
            <button onclick="exportSelectedOrders()">导出选中</button>
            <button onclick="exportCurrentOrdersXlsx()">导出当前筛选 Excel</button>
            <button onclick="exportSelectedOrdersXlsx()">导出选中 Excel</button>
            <button onclick="selectDeletableOrders()">全选可删除</button>
            <button onclick="clearOrderSelection()">取消选择</button>
            <button class="danger" onclick="deleteSelectedOrders()">删除选中订单</button>
            <input id="orderArchiveStart" type="date" title="归档开始日期">
            <input id="orderArchiveEnd" type="date" title="归档结束日期">
            <button class="danger" onclick="archiveOrders()">归档成功/失败订单</button>
          </div>
          <div id="ordersTable"></div>
        </div>
        <div class="band">
          <h2>订单详情</h2>
          <div id="orderDetail" class="muted">点击订单查看完整用户数据。</div>
        </div>
      </div>
    </section>

    <section id="cdks">
      <div class="band">
        <h2>生成 CDK</h2>
        <div class="toolbar">
          <input id="cdkGenerateCount" type="number" min="1" max="5000" value="10" placeholder="生成数量">
          <button class="primary" id="cdkGenerateBtn" onclick="generateCdks()">生成并写入云端</button>
          <button onclick="copyGeneratedCdks()">复制本次生成（未登记）</button>
          <span class="muted">规则：21 位，以 SS 开头，后面包含数字和大写字母；单次最多 5000 个。</span>
        </div>
        <div id="cdkGenerateResult" class="account-box mono" style="display:none; max-height:260px"></div>
      </div>
      <div class="band">
        <h2>CDK 列表</h2>
        <div class="toolbar">
          <select id="cdkStatus">
            <option value="all">全部状态</option>
            <option value="unused">未使用</option>
            <option value="submitted">已提交</option>
            <option value="processing">处理中</option>
            <option value="manual_required">需要手动处理</option>
            <option value="success">成功</option>
            <option value="failed">失败</option>
          </select>
          <select id="cdkIssueStatus">
            <option value="all">全部发放记录</option>
            <option value="unissued">无发放记录</option>
            <option value="issued">有发放记录</option>
          </select>
          <input id="cdkKeyword" placeholder="搜索 CDK / 领取人 / 备注">
          <button class="primary" onclick="loadCdks()">查询</button>
          <button onclick="exportCurrentCdksXlsx()">导出当前筛选 Excel</button>
          <button onclick="selectIssuableCdks()">全选可发放</button>
          <button class="primary" onclick="openBatchCdkIssueDialog()">批量登记选中 CDK</button>
          <button onclick="selectUsedCdks()">选中已使用</button>
          <button onclick="selectDeletableCdks()">全选可删除</button>
          <button onclick="clearCdkSelection()">取消选择</button>
          <button class="danger" onclick="deleteSelectedCdks()">删除选中 CDK</button>
          <span class="muted">未使用或已完成的 CDK 可以删除；删除已登记发放的 CDK 时会单独弹出高风险确认。</span>
        </div>
        <p class="issue-warning"><strong>安全顺序：</strong>日常发放请只用列表中的“登记并复制”。领取人和备注均可留空；系统会先登记发放记录，再执行复制。</p>
        <div id="cdksTable"></div>
      </div>
    </section>

    <section id="cards">
      <div class="split">
        <div class="band">
          <h2>本地卡库</h2>
          <div class="toolbar">
            <button class="primary" onclick="clearCardForm()">新增卡</button>
            <button onclick="loadCards()">刷新卡库</button>
            <span id="cardsLiveState" class="muted">YiKa 定时刷新已关闭；订单领取前会即时读取，平时仅手动刷新。</span>
          </div>
          <div class="toolbar">
            <button onclick="selectAllVisibleCards()">全选本页</button>
            <button onclick="clearSelectedCards()">清空选择</button>
            <label><span>批量使用上限</span><input id="batchMaxUse" type="number" min="0" placeholder="0 = 停止使用" style="width:130px"></label>
            <label><span>批量失败上限</span><input id="batchFailureLimit" type="number" min="0" placeholder="0 = 停止使用" style="width:130px"></label>
            <button class="primary" onclick="applyCardBatchLimits()">应用批量设置</button>
            <span id="cardSelectionState" class="muted"></span>
          </div>
          <p class="muted">安全规则：使用上限或失败上限任意一个为 0，脚本都会停止使用该卡；需要参与自动选卡时，两项都必须设置为正整数。</p>
          <div id="cardsTable"></div>
          <div id="cardsLiveBillPanel" class="band" style="display:none;margin-top:12px"></div>
        </div>
        <div class="band">
          <h2>卡资料</h2>
          <p class="muted">卡资料只保存在本地 `local_console.db`。CVC/CVV 建议运行充值时临时输入，不在这里保存。</p>
          <form id="cardForm" class="form-grid" onsubmit="saveCard(event)">
            <input type="hidden" id="cardId">
            <label><span>标签</span><input id="cardLabel" placeholder="例如 Visa 01"></label>
            <label><span>启用</span><select id="cardEnabled"><option value="1">可用</option><option value="0">停用</option></select></label>
            <label><span>最大使用次数，0 = 停止使用</span><input id="cardMaxUse" type="number" min="0" value="0"></label>
            <label><span>失败上限，0 = 停止使用</span><input id="cardFailureLimit" type="number" min="0" value="0"></label>
            <label><span>持卡人姓名</span><input id="cardholderName"></label>
            <label><span>卡号</span><input id="cardNumber" autocomplete="off"></label>
            <label><span>有效期</span><input id="cardExpiry" placeholder="MM/YY"></label>
            <label><span>账单地址 1</span><input id="addressLine1"></label>
            <label><span>账单地址 2</span><input id="addressLine2"></label>
            <label><span>城市</span><input id="city"></label>
            <label><span>省/州</span><input id="state"></label>
            <label><span>邮编</span><input id="postalCode"></label>
            <label><span>账单国家</span><input id="country"></label>
            <label><span>卡来源</span><select id="sourceType"><option value="manual">本地手动卡</option><option value="api">虚拟卡 API</option></select></label>
            <label><span>平台名称</span><input id="providerName" placeholder="明天按 API 平台填写"></label>
            <label><span>平台卡 ID</span><input id="providerCardId" placeholder="API 返回的 card_id，可留空"></label>
            <label><span>运行时需要 CVV</span><select id="needsRuntimeCvv"><option value="1">需要临时输入/临时获取</option><option value="0">不需要</option></select></label>
            <label class="wide"><span>平台扩展信息</span><textarea id="providerMeta" style="min-height:72px" placeholder="只放非敏感字段，例如 card_last4、currency、limit_id；不要填写 API Key/CVV"></textarea></label>
            <label class="wide"><span>备注</span><textarea id="cardNote" style="min-height:80px"></textarea></label>
            <div class="form-actions wide">
              <button class="primary" type="submit">保存卡资料</button>
            </div>
          </form>
        </div>
      </div>
    </section>

    <section id="provider">
      <div class="split">
        <div class="band">
          <h2>虚拟卡 API 预留</h2>
          <p class="muted">YiKa 登录取得的 Token 仅保存在受权限保护的本机数据库中且永不回显；账号密码和 CVV/CVC 不保存。登录不会自动启用接入，也不会启动定时卡库刷新。</p>
          <form id="providerForm" class="form-grid" onsubmit="saveProvider(event)">
            <label><span>启用</span><select id="providerEnabled"><option value="0">暂不启用</option><option value="1">启用预留配置</option></select></label>
            <label><span>接入模式</span><select id="providerMode"><option value="not_configured">未配置</option><option value="yika_api">YiKa API</option><option value="api_placeholder">API 待接入</option><option value="manual_runtime">运行时临时输入</option></select></label>
            <label><span>平台名称</span><input id="providerConfigName" placeholder="例如某虚拟卡平台"></label>
            <label><span>API Base URL</span><input id="providerApiBaseUrl" placeholder="https://api.example.com"></label>
            <label><span>鉴权模式</span><input id="providerAuthMode" placeholder="Bearer / HMAC / Header Key 等"></label>
            <label><span>YiKa 账号</span><input id="providerAccount" autocomplete="username" placeholder="登录账号/邮箱"></label>
            <label><span>YiKa 密码，不保存</span><input id="providerPassword" type="password" autocomplete="current-password" placeholder="只用于本次登录换取 token"></label>
            <label class="wide"><span>公开配置 JSON</span><textarea id="providerPublicConfig" class="mono" style="min-height:96px" placeholder='{"currency":"USD","card_type":"virtual"}'></textarea></label>
            <label class="wide"><span>接入备注</span><textarea id="providerNotes" style="min-height:100px" placeholder="明天把接口能力、字段名、限制写在这里；不要贴真实 API Key。"></textarea></label>
            <div class="form-actions wide">
              <button class="primary" type="submit">保存预留配置</button>
              <button type="button" onclick="yikaLogin()">登录 YiKa</button>
              <button type="button" onclick="yikaBalance()">查钱包余额（一次）</button>
              <button type="button" onclick="yikaOpenContext()">读取开卡 BIN</button>
              <button type="button" onclick="yikaLiveCards()">手动读取 YiKa 卡库（一次）</button>
              <button type="button" onclick="yikaSyncCards()">同步 YiKa 卡片到本地卡库</button>
              <button type="button" onclick="loadProvider()">刷新配置</button>
            </div>
          </form>
          <div id="yikaResult" class="band" style="margin-top:12px; display:none"></div>
        </div>
        <div class="band">
          <h2>明天需要确认的 API 能力</h2>
          <ul class="muted">
            <li>是否能创建/领取一张虚拟卡</li>
            <li>是否能查询卡状态、余额、可用额度</li>
            <li>是否支持冻结/作废卡</li>
            <li>是否能按订单号/CDK 绑定备注</li>
            <li>是否有交易结果查询或 webhook</li>
            <li>是否返回一次性支付 token，或者只在运行时返回卡资料</li>
          </ul>
        </div>
      </div>
    </section>

    <section id="logs">
      <div class="band">
        <h2>本地卡使用记录</h2>
        <div class="toolbar">
          <button class="primary" onclick="loadLogs()">刷新记录</button>
          <button onclick="exportAllLogs()">导出全部记录</button>
          <button onclick="exportSelectedLogs()">导出选中</button>
          <button onclick="exportAllLogsXlsx()">导出全部 Excel</button>
          <button onclick="exportSelectedLogsXlsx()">导出选中 Excel</button>
          <button onclick="selectAllLogs()">全选本页</button>
          <button onclick="clearLogSelection()">取消选择</button>
          <button class="danger" onclick="deleteSelectedLogs()">删除选中记录</button>
          <input id="logArchiveStart" type="date" title="归档开始日期">
          <input id="logArchiveEnd" type="date" title="归档结束日期">
          <button class="danger" onclick="archiveLogs()">归档使用记录</button>
        </div>
        <div id="logsTable"></div>
      </div>
    </section>
  </main>

  <dialog id="cdkIssueDialog" class="issue-dialog">
    <form id="cdkIssueForm" onsubmit="submitCdkIssue(event)">
      <div class="issue-dialog-body">
        <h2 id="cdkIssueDialogTitle">登记 CDK 发放</h2>
        <p id="cdkIssueDialogHelp" class="muted">登记后客户仍可正常兑换；领取人和备注均为可选项。以后删除该记录时，系统会再次单独确认。</p>
        <label>
          <span id="cdkIssueCodeLabel">CDK</span>
          <input id="cdkIssueCode" class="mono" readonly>
        </label>
        <div id="cdkIssueBatchTarget" class="issue-batch-target" hidden>
          <strong id="cdkIssueBatchCount"></strong>
          <details>
            <summary>查看所选 CDK</summary>
            <div id="cdkIssueBatchCodes" class="issue-batch-codes mono"></div>
          </details>
        </div>
        <label>
          <span>发放给谁（可选）</span>
          <input id="cdkIssuedTo" maxlength="200" autocomplete="off" placeholder="例如：张三 / 微信昵称 / 客户编号">
        </label>
        <label>
          <span>发放备注（可选）</span>
          <textarea id="cdkIssueNote" maxlength="500" placeholder="例如：2026-07-18 微信发放、渠道或其他核对信息"></textarea>
        </label>
      </div>
      <div class="dialog-actions">
        <button type="button" onclick="closeCdkIssueDialog()">取消</button>
        <button id="cdkIssueRegisterBtn" type="submit" data-copy="0">仅登记已发放</button>
        <button id="cdkIssueSubmitBtn" class="primary" type="submit" data-copy="1">登记并复制</button>
      </div>
    </form>
  </dialog>

  <script>
    const $ = (id) => document.getElementById(id);
    let orderDetailSeq = 0;
    let orderDetailAbort = null;
    let activeOrderDetailId = null;
    let activeOrderDetailSignature = "";
    let ordersLiveTimer = null;
    let ordersLiveLoading = false;
    let ordersReloadQueued = false;
    let ordersLastSignature = "";
    let cardsLiveActive = false;
    let cardsLiveTimer = null;
    let cardsLiveLoading = false;
    let cardsLiveLastSignature = "";
    let lastGeneratedCdks = [];
    let cdkIssueSubmitting = false;
    let cdkIssueCodes = [];
    let automationSaving = false;
    let submissionSaving = false;
    let notificationSaving = false;
    let notificationFormDirty = false;
    let automationLastAlertKey = "";

    function esc(value) {
      return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
    }

    function pill(status, label) {
      return `<span class="pill ${esc(status)}">${esc(label || status || "-")}</span>`;
    }

    function subscriptionStatusLabel(status) {
      return ({
        pending: "等待确认",
        success: "订阅成功",
        failed: "付款失败",
        error: "异常待人工"
      })[status] || status || "等待确认";
    }

    function renewalCancelStatusLabel(status) {
      return ({
        not_started: "尚未开始",
        in_progress: "正在取消",
        success: "已取消自动续费",
        manual_required: "需人工检查",
        not_reported: "脚本尚未确认"
      })[status] || status || "尚未开始";
    }

    function showMsg(text, type = "ok") {
      const el = $("msg");
      el.textContent = text;
      el.className = `message show ${type}`;
      setTimeout(() => { el.className = "message"; }, 4200);
    }

    async function getJson(url, options = {}) {
      const res = await fetch(url, options);
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        const err = new Error(data.message || "请求失败");
        err.detail = data.detail;
        err.payload = data;
        throw err;
      }
      return data;
    }

    async function postJson(url, payload) {
      const res = await fetch(url, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
      });
      const data = await res.json();
      if (!res.ok || data.ok === false) {
        const err = new Error(data.message || "请求失败");
        err.detail = data.detail;
        err.payload = data;
        throw err;
      }
      return data;
    }

    async function shutdownConsole() {
      if (!confirm("退出本地中控台，并停止自动接单、实时更新和本地后台服务？")) return;
      try {
        const data = await postJson("/api/system/shutdown", {});
        showMsg(data.message || "本地中控台正在退出");
        setTimeout(() => window.close(), 250);
      } catch (err) {
        showMsg(`退出失败：${err.message}`, "err");
      }
    }

    function table(headers, rows) {
      if (!rows.length) return `<p class="muted">暂无数据</p>`;
      const normalizedHeaders = [...headers];
      const cellCount = (String(rows[0] || "").match(/<td/g) || []).length;
      if (cellCount === 12 && normalizedHeaders.length === 10) {
        normalizedHeaders.splice(0, normalizedHeaders.length, "选", "卡号", "别名", "余额", "币种", "有效期", "状态", "CVV", "分组", "使用/上限", "成功/失败/失败上限", "操作");
      }
      if (cellCount === 10 && normalizedHeaders.length === 9) {
        normalizedHeaders.splice(0, normalizedHeaders.length, "选", "ID", "标签", "状态", "来源", "卡号", "有效期", "使用/上限", "成功/失败/失败上限", "操作");
      }
      if (cellCount === normalizedHeaders.length + 1) normalizedHeaders.splice(6, 0, "CVV");
      return `<table><thead><tr>${normalizedHeaders.map(h => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
    }

    async function loadConfig() {
      try {
        const data = await getJson("/api/config");
        $("configLine").textContent = `云端：${data.server_url} ｜ worker_token：${data.token_found ? "已读取" : "未找到"} ｜ 本地库：${data.db_path}`;
      } catch (err) {
        $("configLine").textContent = err.message;
      }
    }

    function automationStateLabel(state) {
      const labels = {
        disabled: "已关闭",
        waiting: "等待订单",
        no_card: "暂无可用卡",
        notified: "已通知 V2",
        launching: "正在启动 V2",
        v2_busy: "V2 处理中",
        yika_reconnecting: "YiKa 断线重试中",
        cloud_reconnecting: "云端断线重试中",
        manual_required: "需要手动处理",
        yika_error: "YiKa 异常，已停止",
        cloud_error: "云端异常，已停止",
        error: "检查失败",
      };
      return labels[state] || state || "未知";
    }

    function renderAutomation(data) {
      const toggle = $("autoIntakeEnabled");
      toggle.checked = Boolean(data.enabled);
      toggle.disabled = automationSaving || data.legacy_v2_allowed === false;
      toggle.title = data.legacy_v2_allowed === false
        ? "香港中控已配置为美国 worker 模式，旧 V2 被禁止"
        : "";
      const remote = data.remote_dispatch || {};
      const remoteToggle = $("remoteDispatchEnabled");
      remoteToggle.checked = Boolean(remote.enabled);
      remoteToggle.disabled = automationSaving;
      const remotePill = $("remoteDispatchStatePill");
      remotePill.textContent = remote.emergency_stop_active
        ? "接单：已关闭"
        : (remote.enabled ? "接单：已开启" : "接单：已关闭");
      remotePill.className = `pill ${remote.emergency_stop_active ? "failed" : (remote.enabled ? "processing" : "")}`;
      const pillEl = $("automationStatePill");
      pillEl.textContent = automationStateLabel(data.state);
      pillEl.className = `pill ${data.state === "manual_required" ? "manual_required" : (["error", "yika_error", "cloud_error"].includes(data.state) ? "failed" : (data.enabled ? "processing" : ""))}`;
      $("automationMessage").textContent = data.message || "-";
      const minimumInput = $("autoMinimumBalance");
      if (document.activeElement !== minimumInput) minimumInput.value = Number(data.minimum_balance || 0);
      const fx = data.automatic_balance_floor || {};
      $("automationFxState").textContent = fx.last_checked_at
        ? `汇率自动下限：${fx.message || "-"} ｜ 汇率日期：${fx.source_date || "-"} ｜ 最近检查：${fx.last_checked_at}`
        : "汇率自动下限：等待首次更新；请先在 V2 设置实际预期结账金额和币种";
      $("automationYikaState").textContent = data.last_yika_check_at
        ? `YiKa 最近校验：${data.last_yika_check_at} ｜ ${data.last_yika_message || "-"}`
        : "YiKa 尚未进行自动校验";
      const heartbeat = data.v2_online || {};
      $("automationV2State").textContent = heartbeat.fresh
        ? `V2 在线：${heartbeat.state === "busy" || heartbeat.state === "running" ? "处理中" : "空闲"}${heartbeat.order_id ? `（订单 ${heartbeat.order_id}）` : ""}`
        : "V2 当前未运行";
      const notification = data.notification || {};
      const modeSelect = $("notificationMode");
      if (modeSelect && !notificationFormDirty) modeSelect.value = notification.mode || "disabled";
      const wecomApp = notification.wecom_app || {};
      if (!notificationFormDirty) {
        const corpInput = $("wecomDirectCorpId");
        const agentInput = $("wecomDirectAgentId");
        const secretInput = $("wecomDirectSecret");
        const proxyInput = $("wecomDirectProxyUrl");
        const toUserInput = $("wecomDirectToUser");
        if (corpInput && !corpInput.value) corpInput.placeholder = wecomApp.corp_id_hint ? `已配置：${wecomApp.corp_id_hint}；留空保留` : "以 ww 开头";
        if (agentInput && !agentInput.value) agentInput.placeholder = wecomApp.agent_id ? `已配置：${wecomApp.agent_id}；留空保留` : "自建应用 AgentId";
        const linuxSecretBackend = notification.secret_backend === "linux_environment";
        if (secretInput) {
          secretInput.disabled = linuxSecretBackend;
          if (!secretInput.value) secretInput.placeholder = linuxSecretBackend
            ? "由 Linux 服务环境变量提供"
            : (wecomApp.secret_configured ? "已用 Windows 加密保存；留空保留" : "填写自建应用 Secret");
        }
        if (proxyInput) {
          proxyInput.disabled = linuxSecretBackend;
          if (!proxyInput.value) proxyInput.placeholder = linuxSecretBackend
            ? "由 Linux 服务环境变量提供"
            : (wecomApp.proxy_configured ? "已用 Windows 加密保存；留空保留" : "点击右侧按钮自动读取");
        }
        if (toUserInput && document.activeElement !== toUserInput) toUserInput.value = wecomApp.to_user || "@all";
      }
      notificationModeChanged(false);
      if ($("notificationState")) {
        const recent = notification.last_at
          ? ` ｜ 最近：${notification.last_at} ${notification.last_message || ""}`
          : "";
        $("notificationState").textContent = `${notification.configured && notification.mode !== "disabled" ? "已启用" : "未启用"}${recent}`;
      }
      if (["yika_error", "cloud_error", "manual_required"].includes(data.state)) {
        const key = `${data.updated_at || ""}|${data.message || ""}`;
        if (key && key !== automationLastAlertKey) {
          automationLastAlertKey = key;
          showMsg(data.message || "自动流程已停止，需要人工检查", "err");
        }
      }
    }

    function renderSubmissions(data) {
      const enabled = Boolean(data.submissions_enabled);
      const toggle = $("submissionsEnabled");
      toggle.checked = enabled;
      toggle.disabled = submissionSaving;
      const pillEl = $("submissionStatePill");
      pillEl.textContent = enabled ? "接单中" : "已暂停";
      pillEl.className = `pill ${enabled ? "success" : "failed"}`;
      $("submissionMessage").textContent = data.message || (enabled ? "当前可以提交 CDK" : "当前暂停接单");
      if ($("accountRetentionDays") && document.activeElement !== $("accountRetentionDays")) {
        $("accountRetentionDays").value = Number(data.account_retention_days || 7);
      }
      if ($("workerOnlineState")) {
        $("workerOnlineState").textContent = data.worker_online
          ? `本地工作机在线 ｜ 最近心跳：${data.worker_last_seen_at || "刚刚"}`
          : "本地工作机离线，云端安全停单";
      }
    }

    async function loadSubmissions(silent = true) {
      try {
        renderSubmissions(await getJson("/api/submissions", {cache: "no-store"}));
      } catch (err) {
        $("submissionsEnabled").disabled = true;
        $("submissionStatePill").textContent = "云端未就绪";
        $("submissionStatePill").className = "pill failed";
        $("submissionMessage").textContent = "请先部署新版云端程序：" + err.message;
        if (!silent) showMsg(err.message, "err");
      }
    }

    async function toggleSubmissions(checkbox) {
      if (submissionSaving) return;
      const enabled = Boolean(checkbox.checked);
      const promptText = enabled
        ? "确认开放客户提交吗？请确保本地中控、YiKa 和处理脚本已准备好。"
        : "确认暂停客户提交吗？已有订单仍可继续处理和查询。";
      if (!confirm(promptText)) {
        checkbox.checked = !enabled;
        return;
      }
      submissionSaving = true;
      checkbox.disabled = true;
      try {
        const data = await postJson("/api/submissions/settings", {enabled});
        renderSubmissions(data);
        showMsg(enabled ? "云端已开放客户提交" : "云端已暂停客户提交");
      } catch (err) {
        checkbox.checked = !enabled;
        showMsg(err.message, "err");
      } finally {
        submissionSaving = false;
        checkbox.disabled = false;
      }
    }

    async function saveAccountRetention() {
      const days = Number($("accountRetentionDays").value);
      if (!Number.isInteger(days) || days < 1 || days > 365) {
        showMsg("客户数据保留天数必须是 1 到 365 的整数", "err");
        return;
      }
      try {
        const data = await postJson("/api/submissions/settings", {account_retention_days: days});
        renderSubmissions(data);
        showMsg(`已保存：完成订单客户数据保留 ${days} 天`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function loadAutomation(silent = true) {
      try {
        const data = await getJson("/api/automation", {cache: "no-store"});
        renderAutomation(data);
      } catch (err) {
        if (!silent) showMsg(err.message, "err");
      }
    }

    function renderWorkers(data) {
      const workers = data.workers || [];
      $("workerRows").innerHTML = workers.length ? workers.map(worker => `
        <tr>
          <td>${esc(worker.worker_id || "-")}</td>
          <td>${worker.online ? "在线" : "离线"}</td>
          <td>${worker.state === "processing" ? "处理中" : (worker.online ? "在线" : "离线")}</td>
          <td>${worker.current_order_id ? esc(worker.current_order_id) : "-"}</td>
          <td>${esc(worker.last_seen_at || "-")}</td>
        </tr>
      `).join("") : '<tr><td colspan="5" class="muted">固定 Chrome 工作机尚未上线</td></tr>';
    }

    async function loadWorkers(silent = true) {
      try {
        renderWorkers(await getJson("/api/workers", {cache: "no-store"}));
      } catch (err) {
        if (!silent) showMsg(err.message, "err");
      }
    }

    async function toggleAutoIntake(checkbox) {
      if (automationSaving) return;
      const enabled = Boolean(checkbox.checked);
      if (enabled && !confirm("开启后会先实时验证 YiKa。新订单到达时将自动领取、选卡、临时获取 CVV，并启动无痕浏览器。\n\n流程仍会停在最终付款确认之前。确认开启吗？")) {
        checkbox.checked = false;
        return;
      }
      automationSaving = true;
      checkbox.disabled = true;
      try {
        const data = await postJson("/api/automation/settings", {
          enabled,
          minimum_balance: $("autoMinimumBalance").value
        });
        renderAutomation(data);
        showMsg(data.message || (enabled ? "自动执行已开启" : "自动执行已关闭"));
      } catch (err) {
        checkbox.checked = !enabled;
        if (err.payload?.automation) renderAutomation(err.payload.automation);
        showMsg(err.message, "err");
      } finally {
        automationSaving = false;
        checkbox.disabled = false;
      }
    }

    async function toggleRemoteDispatch(checkbox) {
      if (automationSaving) return;
      const enabled = Boolean(checkbox.checked);
      if (enabled && !confirm("开启后只允许固定美国 Chrome 工作机主动接单，旧 Windows V2 自动接单会被关闭。\n\n客户提交仍需单独手动开启。确认开启派单吗？")) {
        checkbox.checked = false;
        return;
      }
      automationSaving = true;
      checkbox.disabled = true;
      try {
        const data = await postJson("/api/remote-dispatch/settings", {
          enabled,
          message: enabled
            ? "操作员已开启美国 Chrome 派单"
            : "操作员已关闭美国 Chrome 派单"
        });
        renderAutomation(data);
        showMsg(data.remote_dispatch?.message || (enabled ? "美国 worker 调度已开启" : "美国 worker 调度已关闭"));
      } catch (err) {
        checkbox.checked = !enabled;
        if (err.payload?.automation) renderAutomation(err.payload.automation);
        showMsg(err.message, "err");
      } finally {
        automationSaving = false;
        checkbox.disabled = false;
      }
    }

    async function saveAutomationMinimumBalance() {
      const enabled = Boolean($("autoIntakeEnabled").checked);
      try {
        const data = await postJson("/api/automation/settings", {
          enabled,
          minimum_balance: $("autoMinimumBalance").value
        });
        renderAutomation(data);
        showMsg("自动选卡余额下限已临时保存；下一次两小时汇率更新会自动覆盖");
      } catch (err) {
        if (err.payload?.automation) renderAutomation(err.payload.automation);
        showMsg(err.message, "err");
      }
    }

    async function refreshAutomaticBalanceFloor() {
      try {
        const result = await postJson("/api/automation/exchange-rate-check", {});
        renderAutomation(await getJson("/api/automation", {cache: "no-store"}));
        showMsg(result.automatic_balance_floor?.message || "汇率余额下限已更新");
      } catch (err) {
        await loadAutomation(true);
        showMsg(err.message, "err");
      }
    }

    async function checkAutomationNow() {
      try {
        const data = await postJson("/api/automation/check", {});
        renderAutomation(data);
        showMsg(data.message || "检查完成");
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function emergencyStopAutomation() {
      if (!confirm("确定关闭客户提交和新派单吗？\n\n当前美国订单可以继续心跳并回传最终结果，不会收到远程停止指令。")) return;
      try {
        const data = await postJson("/api/automation/emergency-stop", {
          message: "操作员从香港中控关闭客户提交和新派单"
        });
        if (data.automation) renderAutomation(data.automation);
        await loadSubmissions(false);
        showMsg(data.message || "客户提交和新派单已关闭");
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function saveNotificationSettings() {
      if (notificationSaving) return;
      notificationSaving = true;
      try {
        const mode = $("notificationMode").value;
        const data = await postJson("/api/notifications/settings", {
          mode,
          webhook_url: mode === "wecom_app" ? $("wecomDirectProxyUrl").value.trim() : "",
          wecom_corp_id: $("wecomDirectCorpId").value.trim(),
          wecom_agent_id: $("wecomDirectAgentId").value.trim(),
          wecom_secret: $("wecomDirectSecret").value,
          wecom_to_user: $("wecomDirectToUser").value.trim()
        });
        $("wecomDirectSecret").value = "";
        $("wecomDirectProxyUrl").value = "";
        $("wecomDirectCorpId").value = "";
        $("wecomDirectAgentId").value = "";
        notificationFormDirty = false;
        renderAutomation(data);
        showMsg("手机通知配置已保存");
      } catch (err) {
        showMsg(err.message, "err");
      } finally {
        notificationSaving = false;
      }
    }

    function notificationModeChanged(markDirty = true) {
      if (markDirty) notificationFormDirty = true;
      const direct = $("notificationMode").value === "wecom_app";
      $("wecomAppBox").style.display = direct ? "block" : "none";
    }

    async function testNotification() {
      try {
        const data = await postJson("/api/notifications/test", {});
        showMsg(data.message || "测试通知已发送");
        loadAutomation(false);
      } catch (err) {
        showMsg(err.message, "err");
        loadAutomation(false);
      }
    }

    async function loadWecomProxySetup() {
      if ($("wecomDirectProxyUrl").disabled) {
        showMsg("Linux 中控的代理 URL 由受保护的服务环境变量提供，网页不会读取或保存该值", "err");
        return;
      }
      try {
        const data = await postJson("/api/wecom-proxy/setup", {});
        $("wecomDirectProxyUrl").value = data.proxy_url || "";
        notificationFormDirty = true;
        showMsg("企业微信云端代理配置已安全读取");
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function loadStats() {
      try {
        const data = await getJson("/api/cloud/stats");
        const items = [];
        for (const [k, v] of Object.entries(data.order_status || {})) items.push([`订单 ${k}`, v]);
        for (const [k, v] of Object.entries(data.cdk_status || {})) items.push([`CDK ${k}`, v]);
        $("statsGrid").innerHTML = items.map(([label, value]) => `<div class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join("") || "<p class='muted'>暂无统计</p>";
        renderRecentOrders(data.recent_orders || []);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function renderRecentOrders(orders) {
      const rows = orders.map(o => `<tr>
        <td>${esc(o.order_id)}</td>
        <td class="mono">${esc(o.code)}</td>
        <td>${esc(o.email || "-")}</td>
        <td>${pill(o.status, o.status_label)}</td>
        <td>${esc(o.submitted_at || "-")}</td>
      </tr>`);
      $("recentOrders").innerHTML = table(["订单", "CDK", "邮箱", "状态", "提交时间"], rows);
    }

    function orderSummarySignature(order) {
      return JSON.stringify([
        Number(order?.order_id || 0),
        order?.code || "",
        order?.email || "",
        order?.status || "",
        order?.status_label || "",
        order?.submitted_at || "",
        order?.claimed_at || "",
        order?.updated_at || "",
        order?.result_message || "",
        order?.completed_at || "",
      ]);
    }

    function orderListSignature(data) {
      return JSON.stringify([
        Number(data?.total || 0),
        ...(data?.orders || []).map(orderSummarySignature),
      ]);
    }

    function setOrdersLiveState(text) {
      const el = $("ordersLiveState");
      if (el) el.textContent = text || "";
    }

    function renderOrdersTable(data, selectedIds = new Set()) {
      const rows = (data.orders || []).map(o => {
        const orderId = Number(o.order_id);
        const checked = selectedIds.has(orderId) ? " checked" : "";
        return `<tr>
          <td><input type="checkbox" class="order-check" value="${orderId}" data-status="${esc(o.status)}"${checked}></td>
          <td>${esc(o.order_id)}</td>
          <td class="mono">${esc(o.code)}</td>
          <td>${esc(o.email || "-")}</td>
          <td>${pill(o.status, o.status_label)}</td>
          <td>${esc(o.claimed_at || "-")}</td>
          <td>${esc(o.result_message || "-")}</td>
          <td><button class="small-btn order-detail-btn" data-order-id="${orderId}" onclick="loadOrderDetail(${orderId}, this)">详情</button></td>
        </tr>`;
      });
      $("ordersTable").innerHTML = `<p class="muted">共 ${esc(data.total)} 条</p>` + table(["选择", "订单", "CDK", "邮箱", "状态", "接单时间", "最终结果", "操作"], rows);
      if (activeOrderDetailId) setOrderDetailButtons(activeOrderDetailId, null);
    }

    async function refreshOrderDetailSilently(orderId) {
      try {
        const data = await getJson(
          `/api/cloud/order?order_id=${encodeURIComponent(orderId)}`,
          {cache: "no-store"}
        );
        if (Number(activeOrderDetailId) !== Number(orderId)) return;
        renderOrderDetail(data.order);
        setOrderDetailButtons(orderId, null);
      } catch (err) {
        // The table remains usable; the next poll or manual detail refresh can retry.
      }
    }

    function startOrdersLiveTimer() {
      if (ordersLiveTimer) clearInterval(ordersLiveTimer);
      setOrdersLiveState("自动同步中（每 2 秒）");
      ordersLiveTimer = setInterval(() => {
        if (!$('orders')?.classList.contains("active")) return;
        if (document.visibilityState !== "visible") return;
        loadOrders({silent: true});
      }, 2000);
    }

    function stopOrdersLiveTimer() {
      if (ordersLiveTimer) clearInterval(ordersLiveTimer);
      ordersLiveTimer = null;
    }

    async function loadOrders(options = {}) {
      const silent = options?.silent === true;
      const force = options?.force === true || !silent;
      if (ordersLiveLoading) {
        if (!silent) ordersReloadQueued = true;
        return;
      }
      ordersLiveLoading = true;
      try {
        const selectedIds = new Set(selectedOrderIds());
        const status = encodeURIComponent($("orderStatus").value);
        const keyword = encodeURIComponent($("orderKeyword").value);
        const data = await getJson(
          `/api/cloud/orders?status=${status}&keyword=${keyword}&limit=80`,
          {cache: "no-store"}
        );
        const signature = orderListSignature(data);
        const changed = signature !== ordersLastSignature;
        if (force || changed || $("ordersTable").dataset.loaded !== "1") {
          renderOrdersTable(data, selectedIds);
          $("ordersTable").dataset.loaded = "1";
        }
        ordersLastSignature = signature;
        setOrdersLiveState(`自动同步中（每 2 秒）｜最后检查：${new Date().toLocaleTimeString()}`);

        if (changed && activeOrderDetailId) {
          const activeSummary = (data.orders || []).find(
            o => Number(o.order_id) === Number(activeOrderDetailId)
          );
          if (activeSummary && orderSummarySignature(activeSummary) !== activeOrderDetailSignature) {
            refreshOrderDetailSilently(activeOrderDetailId);
          }
        }
      } catch (err) {
        if (silent) setOrdersLiveState("自动同步暂时失败，正在重试...");
        else showMsg(err.message, "err");
      } finally {
        ordersLiveLoading = false;
        if (ordersReloadQueued) {
          ordersReloadQueued = false;
          setTimeout(() => loadOrders({force: true}), 0);
        }
      }
    }

    function selectedOrderIds() {
      return Array.from(document.querySelectorAll(".order-check:checked"))
        .map(cb => Number(cb.value))
        .filter(id => Number.isInteger(id) && id > 0);
    }

    function selectDeletableOrders() {
      let count = 0;
      document.querySelectorAll(".order-check").forEach(cb => {
        const canDelete = ["success", "failed"].includes(cb.dataset.status);
        cb.checked = canDelete;
        if (canDelete) count += 1;
      });
      showMsg(`已选中 ${count} 个可删除订单`);
    }

    function clearOrderSelection() {
      document.querySelectorAll(".order-check").forEach(cb => { cb.checked = false; });
      showMsg("已取消选择");
    }

    async function exportCurrentOrders() {
      try {
        const data = await postJson("/api/cloud/orders/export", {
          status: $("orderStatus").value,
          keyword: $("orderKeyword").value,
          limit: 10000,
        });
        showMsg(data.message || `已导出 ${data.exported || 0} 条云端订单`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportCurrentOrdersXlsx() {
      try {
        const data = await postJson("/api/cloud/orders/export", {
          format: "xlsx",
          status: $("orderStatus").value,
          keyword: $("orderKeyword").value,
          limit: 10000,
        });
        showMsg(data.message || `已导出 ${data.exported || 0} 条云端订单 Excel`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportSelectedOrders() {
      const orderIds = selectedOrderIds();
      if (!orderIds.length) {
        showMsg("请选择要导出的订单", "err");
        return;
      }
      try {
        const data = await postJson("/api/cloud/orders/export", {order_ids: orderIds});
        showMsg(data.message || `已导出 ${data.exported || 0} 条云端订单`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportSelectedOrdersXlsx() {
      const orderIds = selectedOrderIds();
      if (!orderIds.length) {
        showMsg("请选择要导出的订单", "err");
        return;
      }
      try {
        const data = await postJson("/api/cloud/orders/export", {format: "xlsx", order_ids: orderIds});
        showMsg(data.message || `已导出 ${data.exported || 0} 条云端订单 Excel`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function archiveOrders() {
      const startDate = $("orderArchiveStart").value;
      const endDate = $("orderArchiveEnd").value;
      if (!startDate || !endDate) {
        showMsg("请填写云端订单归档开始和结束日期", "err");
        return;
      }
      if (!confirm(`确定归档 ${startDate} 到 ${endDate} 的成功/失败订单吗？\n归档会先导出 Excel，成功后删除云端对应订单。`)) {
        return;
      }
      try {
        const data = await postJson("/api/cloud/orders/archive", {start_date: startDate, end_date: endDate});
        showMsg(data.message || `已归档 ${data.archived || 0} 个云端订单`);
        loadOrders();
        loadStats();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function deleteSelectedOrders() {
      const orderIds = selectedOrderIds();
      if (!orderIds.length) {
        showMsg("请选择要删除的订单", "err");
        return;
      }
      if (!confirm(`确定删除选中的 ${orderIds.length} 个订单吗？\n云端只允许删除成功和失败状态，待处理/处理中不会被删除。`)) {
        return;
      }
      try {
        const data = await postJson("/api/cloud/orders/delete", {order_ids: orderIds});
        showMsg(data.message || `已删除 ${data.deleted || 0} 个订单`);
        loadOrders();
        loadStats();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function setOrderDetailButtons(activeOrderId, loadingOrderId = null) {
      document.querySelectorAll(".order-detail-btn").forEach(btn => {
        const id = Number(btn.dataset.orderId);
        btn.classList.toggle("active", id === Number(activeOrderId));
        btn.disabled = id === Number(loadingOrderId);
        btn.textContent = id === Number(loadingOrderId) ? "加载中" : "详情";
      });
    }

    function renderOrderDetail(o) {
      activeOrderDetailId = Number(o.order_id);
      activeOrderDetailSignature = orderSummarySignature(o);
      const canManualClose = o.manual_close_allowed === true;
      $("orderDetail").innerHTML = `
        <p><strong>订单：</strong>${esc(o.order_id)}</p>
        <p><strong>CDK：</strong><span class="mono">${esc(o.code)}</span></p>
        <p><strong>邮箱：</strong>${esc(o.email || "-")}</p>
        <p><strong>处理状态：</strong>${pill(o.status, o.status_label)}</p>
        <p><strong>提交时间：</strong>${esc(o.submitted_at || "-")}</p>
        <p><strong>完成时间：</strong>${esc(o.completed_at || "-")}</p>
        <p><strong>最终结果：</strong>${esc(o.result_message || "尚未回传")}</p>
        ${o.account_purged ? `<p class="muted">客户敏感数据已按保留策略于 ${esc(o.account_purged_at || "-")} 清理。</p>` : ""}
        ${canManualClose ? `<div class="detail-actions">
          <div class="row">
            <span class="muted">回传说明</span>
            <input id="manualResultMessage" placeholder="标记失败时可填写原因；标记成功会使用统一成功提示" value="">
          </div>
          <div class="buttons">
            <button class="small-btn primary" onclick="manualSetOrderResult(${Number(o.order_id)}, 'success')">标记成功</button>
            <button class="small-btn danger" onclick="manualSetOrderResult(${Number(o.order_id)}, 'failed')">标记失败</button>
            <button class="small-btn" onclick="copyAccountData()">复制用户数据</button>
            <button class="small-btn" onclick="loadOrderDetail(${Number(o.order_id)})">刷新详情</button>
          </div>
        </div>` : `<p class="muted">远端订单仍在处理中；人工结案已锁定，卡片继续保持占用。</p>`}
        <label><span>用户提交数据</span><textarea id="accountDataBox" readonly class="mono account-box"></textarea></label>
      `;
      $("accountDataBox").value = o.account || "";
    }

    async function copyAccountData() {
      const value = $("accountDataBox")?.value || "";
      if (!value) {
        showMsg("没有可复制的用户数据", "err");
        return;
      }
      try {
        await navigator.clipboard.writeText(value);
        showMsg("用户数据已复制");
      } catch (err) {
        const box = $("accountDataBox");
        box.focus();
        box.select();
        document.execCommand("copy");
        showMsg("用户数据已复制");
      }
    }

    async function manualSetOrderResult(orderId, status) {
      const label = status === "success" ? "成功" : "失败";
      const input = $("manualResultMessage");
      const message = status === "success"
        ? "该订单手动处理完成，账号已经升级成功"
        : (input?.value || "").trim() || "手动标记处理失败";
      if (!confirm(`确定要把订单 ${orderId} 标记为${label}吗？`)) return;
      try {
        await postJson("/api/cloud/order-result", {order_id: orderId, status, message});
        showMsg(`订单已标记为${label}`);
        await loadOrderDetail(orderId);
        loadOrders();
        loadStats();
        if ($("cdks").classList.contains("active")) loadCdks();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function loadOrderDetail(orderId, clickedButton = null) {
      activeOrderDetailId = Number(orderId);
      const seq = ++orderDetailSeq;
      if (orderDetailAbort) orderDetailAbort.abort();
      orderDetailAbort = new AbortController();
      setOrderDetailButtons(orderId, orderId);
      $("orderDetail").innerHTML = `<p class="muted">正在加载订单 ${esc(orderId)} 的详情...</p>`;
      try {
        const data = await getJson(
          `/api/cloud/order?order_id=${encodeURIComponent(orderId)}`,
          {signal: orderDetailAbort.signal, cache: "no-store"}
        );
        if (seq !== orderDetailSeq) return;
        renderOrderDetail(data.order);
        setOrderDetailButtons(orderId, null);
      } catch (err) {
        if (err.name === "AbortError") return;
        if (seq !== orderDetailSeq) return;
        setOrderDetailButtons(orderId, null);
        showMsg(err.message, "err");
        $("orderDetail").innerHTML = `<p class="muted">加载失败，请重新点击详情。</p>`;
      }
    }

    async function loadCdks() {
      try {
        const status = encodeURIComponent($("cdkStatus").value);
        const issueStatus = encodeURIComponent($("cdkIssueStatus").value);
        const keyword = encodeURIComponent($("cdkKeyword").value);
        const data = await getJson(`/api/cloud/cdks?status=${status}&issue_status=${issueStatus}&keyword=${keyword}&limit=100`);
        const rows = (data.cdks || []).map(c => {
          const issued = Boolean(c.issued || c.issued_at);
          const canIssue = c.status === "unused" && !issued;
          const canDelete = typeof c.can_delete === "boolean"
            ? c.can_delete
            : ["unused", "success"].includes(c.status);
          const selectable = canIssue || canDelete;
          const selectTitle = canIssue
            ? "可登记发放，也可删除"
            : (canDelete ? "可删除" : (c.delete_block_reason || "当前状态不可选择"));
          let operation = "-";
          if (c.status === "unused" && !issued) {
            operation = `<button class="small-btn" data-code="${esc(c.code)}" onclick="openCdkIssueDialog(this.dataset.code)">登记发放</button>`;
          } else if (c.status === "unused" && issued) {
            operation = `<button class="small-btn" data-code="${esc(c.code)}" data-issued-to="${esc(c.issued_to || "")}" onclick="copyIssuedCdk(this.dataset.code, this.dataset.issuedTo)">复制给同一人</button>`;
          }
          return `<tr>
          <td><input type="checkbox" class="cdk-delete-check" value="${esc(c.code)}" data-status="${esc(c.status)}" data-issued="${issued ? "1" : "0"}" data-issued-to="${esc(c.issued_to || "")}" data-can-delete="${canDelete ? "1" : "0"}" data-can-issue="${canIssue ? "1" : "0"}" ${selectable ? "" : "disabled"} title="${esc(selectTitle)}"></td>
          <td class="mono">${esc(c.code)}</td>
          <td>${pill(c.status, c.status_label)}</td>
          <td>${pill(issued ? "success" : "", c.issuance_status_label || (issued ? "已登记发放" : (c.status === "unused" ? "未发放" : "历史未登记")))}</td>
          <td>${esc(c.issued_to || "-")}</td>
          <td>${esc(c.issue_note || "-")}</td>
          <td>${esc(c.issued_at || "-")}</td>
          <td>${esc(c.created_at || "-")}</td>
          <td>${esc(c.used_at || "-")}</td>
          <td>${esc(c.latest_order?.email || "-")}</td>
          <td>${esc(c.latest_order?.result_message || "-")}</td>
          <td>${operation}</td>
        </tr>`;
        });
        $("cdksTable").innerHTML = `<p class="muted">共 ${esc(data.total)} 条</p>` + table(["选择", "CDK", "业务状态", "发放状态", "发放给", "发放备注", "发放时间", "创建时间", "使用时间", "邮箱", "结果", "操作"], rows);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportCurrentCdksXlsx() {
      try {
        const data = await postJson("/api/cloud/cdks/export", {
          status: $("cdkStatus").value,
          issue_status: $("cdkIssueStatus").value,
          keyword: $("cdkKeyword").value.trim()
        });
        showMsg(data.message || `已导出 ${data.exported || 0} 个 CDK Excel`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function prepareCdkIssueDialog(codes) {
      if (cdkIssueSubmitting) return;
      const normalized = [...new Set((codes || []).map(code => String(code || "").trim()).filter(Boolean))];
      if (!normalized.length) {
        showMsg("请选择要登记发放的 CDK", "err");
        return;
      }
      if (normalized.length > 200) {
        showMsg("单次最多批量登记 200 个 CDK", "err");
        return;
      }

      const isBatch = normalized.length > 1;
      cdkIssueCodes = normalized;
      $("cdkIssueDialogTitle").textContent = isBatch ? "批量登记 CDK 发放" : "登记 CDK 发放";
      $("cdkIssueDialogHelp").textContent = isBatch
        ? "所选 CDK 将使用同一份可选领取人和备注；任意一个不可发放时，整批都不会写入或复制。"
        : "领取人和备注均可留空；登记后客户仍可正常兑换，删除时会单独确认。";
      $("cdkIssueCodeLabel").textContent = isBatch ? "已选 CDK" : "CDK";
      $("cdkIssueCode").value = isBatch ? `已选择 ${normalized.length} 个 CDK` : normalized[0];
      $("cdkIssueBatchTarget").hidden = !isBatch;
      $("cdkIssueBatchCount").textContent = `本次统一登记 ${normalized.length} 个 CDK`;
      $("cdkIssueBatchCodes").textContent = normalized.join("\n");
      $("cdkIssueRegisterBtn").textContent = isBatch ? "仅批量登记" : "仅登记已发放";
      $("cdkIssueSubmitBtn").textContent = isBatch ? "批量登记并复制" : "登记并复制";
      $("cdkIssuedTo").value = "";
      $("cdkIssueNote").value = "";
      const dialog = $("cdkIssueDialog");
      if (typeof dialog.showModal === "function") dialog.showModal();
      else dialog.setAttribute("open", "");
      setTimeout(() => $("cdkIssuedTo").focus(), 0);
    }

    function openCdkIssueDialog(code) {
      prepareCdkIssueDialog([code]);
    }

    function selectedIssuableCdkCodes() {
      const selected = Array.from(document.querySelectorAll(".cdk-delete-check:checked"));
      if (!selected.length) return [];
      const blocked = selected.filter(cb => cb.dataset.canIssue !== "1");
      if (blocked.length) {
        throw new Error(`选中的 CDK 中有 ${blocked.length} 个已发放或不再是未使用状态，请取消选择后重试`);
      }
      return [...new Set(selected.map(cb => cb.value))];
    }

    function openBatchCdkIssueDialog() {
      if (cdkIssueSubmitting) return;
      try {
        const codes = selectedIssuableCdkCodes();
        if (!codes.length) {
          showMsg("请先勾选要批量登记发放的 CDK", "err");
          return;
        }
        prepareCdkIssueDialog(codes);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function closeCdkIssueDialog() {
      if (cdkIssueSubmitting) return;
      const dialog = $("cdkIssueDialog");
      if (typeof dialog.close === "function") dialog.close();
      else dialog.removeAttribute("open");
      cdkIssueCodes = [];
      $("cdkIssueForm").reset();
    }

    async function submitCdkIssue(event) {
      event.preventDefault();
      if (cdkIssueSubmitting) return;
      const codes = [...cdkIssueCodes];
      const isBatch = codes.length > 1;
      const issuedTo = $("cdkIssuedTo").value.trim();
      const issueNote = $("cdkIssueNote").value.trim();
      if (!codes.length) {
        showMsg("请选择要登记发放的 CDK", "err");
        return;
      }

      const btn = $("cdkIssueSubmitBtn");
      const registerBtn = $("cdkIssueRegisterBtn");
      const shouldCopy = event.submitter?.dataset.copy === "1";
      cdkIssueSubmitting = true;
      btn.disabled = true;
      registerBtn.disabled = true;
      btn.textContent = "正在登记...";
      registerBtn.textContent = "正在登记...";
      let registered = false;
      try {
        const endpoint = isBatch ? "/api/cloud/cdks/issue-batch" : "/api/cloud/cdks/issue";
        const payload = isBatch
          ? {codes, issued_to: issuedTo, issue_note: issueNote}
          : {code: codes[0], issued_to: issuedTo, issue_note: issueNote};
        const data = await postJson(endpoint, payload);
        registered = true;
        let copied = false;
        if (shouldCopy) {
          try {
            await writeClipboardText(codes.join("\n"));
            copied = true;
          } catch (copyError) {
            copied = false;
          }
        }
        const dialog = $("cdkIssueDialog");
        if (typeof dialog.close === "function") dialog.close();
        else dialog.removeAttribute("open");
        cdkIssueCodes = [];
        await loadCdks();
        const fallbackMessage = isBatch
          ? (issuedTo ? `已批量登记 ${codes.length} 个 CDK 发放给：${issuedTo}` : `已批量登记 ${codes.length} 个 CDK（未填写发放对象）`)
          : (issuedTo ? `已登记发放给：${issuedTo}` : "已登记发放（未填写发放对象）");
        showMsg(
          !shouldCopy
            ? `${data.message || fallbackMessage}，未执行复制`
            : copied
            ? `${data.message || fallbackMessage}，${isBatch ? "CDK 已按每行一个复制" : "CDK 已复制"}`
            : `${fallbackMessage}，但复制失败。发放记录已锁定，请在列表中核对后逐项复制给同一人。`,
          !shouldCopy || copied ? "ok" : "err"
        );
      } catch (err) {
        showMsg(err.message, "err");
        await loadCdks();
      } finally {
        cdkIssueSubmitting = false;
        btn.disabled = false;
        registerBtn.disabled = false;
        btn.textContent = isBatch ? "批量登记并复制" : "登记并复制";
        registerBtn.textContent = isBatch ? "仅批量登记" : "仅登记已发放";
        if (registered) $("cdkIssueForm").reset();
      }
    }

    async function copyIssuedCdk(code, issuedTo) {
      const recipient = issuedTo || "原领取人";
      if (!confirm(`该 CDK 已登记发放给：${recipient}\n只允许再次发送给同一领取人。确定复制吗？`)) return;
      try {
        await writeClipboardText(code);
        showMsg(`CDK 已复制，请只发送给：${recipient}`);
      } catch (err) {
        showMsg("复制失败，请手动核对并复制", "err");
      }
    }

    function selectedCdkCodes() {
      return Array.from(document.querySelectorAll(".cdk-delete-check:checked"))
        .filter(cb => !cb.disabled && cb.dataset.canDelete === "1")
        .map(cb => cb.value);
    }

    function selectIssuableCdks() {
      const boxes = Array.from(document.querySelectorAll(".cdk-delete-check"));
      let count = 0;
      boxes.forEach(cb => {
        cb.checked = !cb.disabled && cb.dataset.canIssue === "1";
        if (cb.checked) count += 1;
      });
      showMsg(`已选中 ${count} 个可登记发放的 CDK`);
    }

    function selectDeletableCdks() {
      const boxes = Array.from(document.querySelectorAll(".cdk-delete-check"));
      let count = 0;
      boxes.forEach(cb => {
        cb.checked = !cb.disabled && cb.dataset.canDelete === "1";
        if (cb.checked) count += 1;
      });
      showMsg(`已选中 ${count} 个可删除 CDK`);
    }

    function selectUsedCdks() {
      const boxes = Array.from(document.querySelectorAll(".cdk-delete-check"));
      let count = 0;
      boxes.forEach(cb => {
        cb.checked = !cb.disabled && cb.dataset.canDelete === "1" && cb.dataset.status === "success";
        if (cb.checked) count += 1;
      });
      showMsg(`已选中 ${count} 个已使用 CDK`);
    }

    function clearCdkSelection() {
      document.querySelectorAll(".cdk-delete-check").forEach(cb => { cb.checked = false; });
      showMsg("已取消选择");
    }

    async function deleteSelectedCdks() {
      const codes = selectedCdkCodes();
      if (!codes.length) {
        showMsg("请选择未使用或已完成的 CDK", "err");
        return;
      }
      const selectedBoxes = Array.from(document.querySelectorAll(".cdk-delete-check:checked"))
        .filter(cb => !cb.disabled && cb.dataset.canDelete === "1");
      const issuedBoxes = selectedBoxes.filter(cb => cb.dataset.issued === "1");
      const confirmIssued = issuedBoxes.length > 0;
      const confirmationText = confirmIssued
        ? `警告：选中的 ${codes.length} 个 CDK 中有 ${issuedBoxes.length} 个已经登记发放。\n\n删除后该 CDK 将无法兑换，发放登记也会被删除且不可恢复。\n\n确认仍要删除吗？`
        : `确定删除选中的 ${codes.length} 个 CDK 吗？\n只能删除未使用和已完成状态。`;
      if (!confirm(confirmationText)) {
        return;
      }
      try {
        const data = await postJson("/api/cloud/cdks/delete", {codes, confirm_issued: confirmIssued});
        showMsg(data.message || `已删除 ${data.deleted || 0} 个 CDK`);
        loadCdks();
        loadStats();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function generateCdks() {
      const count = Number($("cdkGenerateCount").value);
      if (!Number.isInteger(count) || count <= 0) {
        showMsg("请输入正确的生成数量", "err");
        return;
      }
      if (count > 5000) {
        showMsg("单次最多生成 5000 个 CDK", "err");
        return;
      }

      const btn = $("cdkGenerateBtn");
      const originalText = btn.textContent;
      btn.disabled = true;
      btn.textContent = "生成中...";
      try {
        const data = await postJson("/api/cloud/cdks/generate", {count});
        lastGeneratedCdks = data.cdks || [];
        const box = $("cdkGenerateResult");
        box.style.display = "block";
        box.textContent = lastGeneratedCdks.join("\n");
        showMsg(data.message || `已生成 ${lastGeneratedCdks.length} 个 CDK`);
        loadCdks();
      } catch (err) {
        showMsg(err.message, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = originalText;
      }
    }

    function copyGeneratedCdks() {
      if (!lastGeneratedCdks.length) {
        showMsg("还没有本次生成的 CDK", "err");
        return;
      }
      if (!confirm("这些 CDK 尚未登记领取人。此复制功能只用于库存备份，不要直接发给客户。\n日常发放请使用列表中的“登记并复制”。确定继续复制吗？")) return;
      copyText(encodeURIComponent(lastGeneratedCdks.join("\n")));
    }

    window.cardSelection = window.cardSelection || new Set();

    function cardSelectChecked(id) {
      return window.cardSelection.has(String(id)) ? "checked" : "";
    }

    function toggleCardSelection(checkbox) {
      const id = String(checkbox.value || "");
      if (!id) return;
      if (checkbox.checked) window.cardSelection.add(id);
      else window.cardSelection.delete(id);
      updateCardSelectionState();
    }

    function selectedLocalCardIds() {
      return Array.from(window.cardSelection || []).map(v => Number(v)).filter(Boolean);
    }

    function updateCardSelectionState() {
      const el = $("cardSelectionState");
      const count = selectedLocalCardIds().length;
      if (el) el.textContent = count ? `已选 ${count} 张卡` : "";
    }

    function selectAllVisibleCards() {
      document.querySelectorAll(".card-select").forEach(cb => {
        cb.checked = true;
        if (cb.value) window.cardSelection.add(String(cb.value));
      });
      updateCardSelectionState();
    }

    function clearSelectedCards() {
      window.cardSelection.clear();
      document.querySelectorAll(".card-select").forEach(cb => { cb.checked = false; });
      updateCardSelectionState();
    }

    async function applyCardBatchLimits() {
      const ids = selectedLocalCardIds();
      if (!ids.length) {
        showMsg("请先选中要批量设置的卡", "err");
        return;
      }
      const maxUse = $("batchMaxUse").value.trim();
      const failureLimit = $("batchFailureLimit").value.trim();
      if (maxUse === "" && failureLimit === "") {
        showMsg("请填写使用上限或失败上限；任意一项设为 0 都会停止使用该卡", "err");
        return;
      }
      try {
        const payload = {ids};
        if (maxUse !== "") payload.max_use = maxUse;
        if (failureLimit !== "") payload.failure_limit = failureLimit;
        const data = await postJson("/api/cards/batch-limits", payload);
        showMsg(data.message || "批量设置完成");
        if (cardsLiveActive) refreshLiveCardsAfterTransaction("batch_limits");
        else loadCards();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function loadCards() {
      try {
        const data = await getJson("/api/cards?reveal=1");
        window.cardsById = {};
        for (const card of (data.cards || [])) window.cardsById[card.id] = card;
        const rows = (data.cards || []).map(c => `<tr>
          <td><input type="checkbox" class="card-select" value="${Number(c.id)}" onchange="toggleCardSelection(this)" ${cardSelectChecked(Number(c.id))}></td>
          <td>${esc(c.id)}</td>
          <td>${esc(c.label)}</td>
          <td>${!c.enabled ? pill("failed", "停用") : (c.worker_usable ? pill("success", "可用") : pill("failed", "脚本停用"))}${c.worker_usable ? "" : `<div class="muted">${esc(c.worker_skip_reason || "脚本将跳过")}</div>`}</td>
          <td>${esc(c.source_type === "api" ? "API" : "本地")}</td>
          <td>${esc(c.card_number_masked)}</td>
          <td>${esc(c.expiry || "-")}</td>
          <td>${esc(c.use_count || 0)} / ${esc(c.max_use || 0)}</td>
          <td>${esc(c.success_count || 0)} / ${esc(c.fail_count || 0)} / ${esc(c.failure_limit || 0)}</td>
          <td>
            <button class="small-btn" onclick="editCardById(${Number(c.id)})">编辑</button>
            <button class="small-btn" onclick="toggleCard(${Number(c.id)}, ${c.enabled ? 0 : 1})">${c.enabled ? "停用" : "启用"}</button>
            <button class="small-btn" onclick="markUsage(${Number(c.id)}, 'used')">记使用</button>
          </td>
        </tr>`);
        $("cardsTable").innerHTML = table(["ID", "标签", "状态", "来源", "卡号", "有效期", "使用/上限", "成功/失败", "操作"], rows);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function liveCardsSignature(cards) {
      return JSON.stringify((cards || []).map(c => [
        c.id,
        c.card_number,
        c.live_balance,
        c.live_currency,
        c.live_expiry,
        c.live_status,
        c.enabled,
        c.needs_runtime_cvv,
        c.use_count,
        c.max_use,
        c.failure_limit,
        c.worker_usable,
        c.worker_skip_reason,
        c.success_count,
        c.fail_count,
      ]));
    }

    function renderLiveCardsTable(cards) {
      window.cardsById = {};
      for (const card of (cards || [])) {
        if (card.id) window.cardsById[card.id] = card;
      }
      const rows = (cards || []).map(c => {
        const id = Number(c.id || 0);
        const cardNumber = c.card_number || c.card_number_masked || "";
        const enabledLabel = c.enabled ? "停用" : "启用";
        const status = c.live
          ? pill(String(c.live_status || ""), c.live_status_label || c.live_status || "-")
          : (c.enabled ? pill("success", "本地可用") : pill("failed", "本地停用"));
        const workerStatus = c.worker_usable ? "" : pill("failed", "脚本停用");
        const cvvState = c.needs_runtime_cvv && id ? `
          <span id="cvv-slot-${id}">
            <button class="small-btn" onclick="showCardCvv('${encodeURIComponent(cardNumber)}', ${id})">获取CVV</button>
          </span>
        ` : "-";
        const actions = id ? `
          <button class="small-btn" onclick="editCardById(${id})">编辑</button>
          <button class="small-btn" onclick="toggleCard(${id}, ${c.enabled ? 0 : 1})">${enabledLabel}</button>
          <button class="small-btn" onclick="markUsage(${id}, 'used')">记使用</button>
          <button class="small-btn" onclick="yikaLiveCardProfile('${encodeURIComponent(cardNumber)}', 'cardsLiveBillPanel')">实时账单</button>
        ` : "-";
        const skip = c.worker_usable ? "" : `<div class="muted">${esc(c.worker_skip_reason || "脚本将跳过")}</div>`;
        return `<tr>
          <td><input type="checkbox" class="card-select" value="${id}" onchange="toggleCardSelection(this)" ${cardSelectChecked(id)}></td>
          <td class="mono">${esc(cardNumber || "-")}</td>
          <td>${esc(c.live_alias || c.label || "-")}</td>
          <td>${esc(c.live_balance ?? "-")}</td>
          <td>${esc(c.live_currency || "-")}</td>
          <td>${esc(c.live_expiry || c.expiry || "-")}</td>
          <td>${status}${workerStatus}${skip}</td>
          <td>${cvvState}</td>
          <td>${esc(c.live_group_name || "-")}</td>
          <td>${esc(c.use_count || 0)} / ${esc(c.max_use || 0)}</td>
          <td>${esc(c.success_count || 0)} / ${esc(c.fail_count || 0)} / ${esc(c.failure_limit || 0)}</td>
          <td>${actions}</td>
        </tr>`;
      });
      $("cardsTable").dataset.live = "1";
      $("cardsTable").innerHTML = table(
        ["卡号", "别名", "余额", "币种", "有效期", "状态", "分组", "使用/上限", "成功/失败", "操作"],
        rows
      );
    }

    function setCardsLiveState(text) {
      const el = $("cardsLiveState");
      if (el) el.textContent = text || "";
    }

    function startLiveCardsTimer() {
      if (cardsLiveTimer) clearInterval(cardsLiveTimer);
      cardsLiveTimer = null;
    }

    function stopLiveCards(showToast = true) {
      cardsLiveActive = false;
      if (cardsLiveTimer) clearInterval(cardsLiveTimer);
      cardsLiveTimer = null;
      setCardsLiveState("YiKa 定时刷新已关闭；订单领取前会即时读取，平时仅手动刷新。");
      if (showToast) showMsg("定时刷新已关闭");
    }

    async function loadLiveCards(userStarted = false, reason = "manual") {
      if (cardsLiveLoading) return;
      cardsLiveActive = false;
      cardsLiveLoading = true;
      if (userStarted) setCardsLiveState("正在手动读取一次...");
      try {
        const data = await postJson("/api/cards/live-refresh", {});
        const cards = data.cards || [];
        const signature = liveCardsSignature(cards);
        const shouldRender = userStarted || signature !== cardsLiveLastSignature || $("cardsTable").dataset.live !== "1";
        if (shouldRender) {
          renderLiveCardsTable(cards);
          cardsLiveLastSignature = signature;
        }
        setCardsLiveState(
          data.paused_for_order
            ? `订单处理中：显示处理前快照；订单结束后自动更新｜共 ${data.fetched ?? cards.length} 张`
            : `本次读取完成｜${data.updated_at || new Date().toLocaleTimeString()}｜共 ${data.fetched ?? cards.length} 张｜定时刷新保持关闭`
        );
        if (userStarted) showMsg(data.message || "实时卡库已更新");
      } catch (err) {
        setCardsLiveState("实时更新失败");
        showMsg(err.message, "err");
      } finally {
        cardsLiveLoading = false;
      }
    }

    function refreshLiveCardsAfterTransaction(reason = "transaction") {
      if (cardsLiveActive) loadLiveCards(false, reason);
    }

    async function showCardCvv(encodedCardNumber, cardId) {
      let cardNumber = decodeURIComponent(encodedCardNumber || "");
      if (!cardNumber || cardNumber.includes("*")) {
        const typed = prompt("请输入完整卡号，用于临时获取 CVV", cardNumber.replace(/\*/g, ""));
        if (!typed) return;
        cardNumber = typed.trim();
      }
      const slot = $(`cvv-slot-${cardId}`);
      if (slot) slot.innerHTML = `<span class="muted">获取中...</span>`;
      try {
        const data = await postJson("/api/yika/card-cvv", {card_number: cardNumber});
        const cvv = data.cvv || "";
        if (slot) {
          slot.innerHTML = `
            <span class="pill processing">CVV ${esc(cvv)}</span>
            <button class="small-btn" onclick="copyText('${encodeURIComponent(cvv)}')">复制</button>
          `;
          setTimeout(() => {
            const current = $(`cvv-slot-${cardId}`);
            if (current) {
              current.innerHTML = `<button class="small-btn" onclick="showCardCvv('${encodeURIComponent(cardNumber)}', ${Number(cardId)})">获取CVV</button>`;
            }
          }, Number(data.expires_in || 30) * 1000);
        }
        showMsg("CVV 已临时获取，30 秒后自动隐藏");
      } catch (err) {
        if (slot) {
          slot.innerHTML = `<button class="small-btn" onclick="showCardCvv('${encodeURIComponent(cardNumber)}', ${Number(cardId)})">重试CVV</button>`;
        }
        showMsg(err.message, "err");
      }
    }

    async function writeClipboardText(text) {
      try {
        await navigator.clipboard.writeText(text);
        return;
      } catch (err) {
        const area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.focus();
        area.select();
        const copied = document.execCommand("copy");
        area.remove();
        if (!copied) throw err;
      }
    }

    async function copyText(encodedText) {
      const text = decodeURIComponent(encodedText || "");
      try {
        await writeClipboardText(text);
        showMsg("已复制");
      } catch (err) {
        showMsg("复制失败，请手动选中复制", "err");
      }
    }

    function editCardById(id) {
      const card = (window.cardsById || {})[id];
      if (card) editCard(card);
    }

    function clearCardForm() {
      for (const id of ["cardId","cardLabel","cardholderName","cardNumber","cardExpiry","addressLine1","addressLine2","city","state","postalCode","country","providerName","providerCardId","providerMeta","cardNote"]) $(id).value = "";
      $("cardEnabled").value = "1";
      $("cardMaxUse").value = "0";
      $("cardFailureLimit").value = "0";
      $("sourceType").value = "manual";
      $("needsRuntimeCvv").value = "1";
    }

    function editCard(c) {
      $("cardId").value = c.id || "";
      $("cardLabel").value = c.label || "";
      $("cardEnabled").value = c.enabled ? "1" : "0";
      $("cardMaxUse").value = c.max_use || 0;
      $("cardFailureLimit").value = c.failure_limit || 0;
      $("cardholderName").value = c.cardholder_name || "";
      $("cardNumber").value = c.card_number || "";
      $("cardExpiry").value = c.expiry || "";
      $("addressLine1").value = c.address_line1 || "";
      $("addressLine2").value = c.address_line2 || "";
      $("city").value = c.city || "";
      $("state").value = c.state || "";
      $("postalCode").value = c.postal_code || "";
      $("country").value = c.country || "";
      $("sourceType").value = c.source_type || "manual";
      $("providerName").value = c.provider_name || "";
      $("providerCardId").value = c.provider_card_id || "";
      $("providerMeta").value = c.provider_meta || "";
      $("needsRuntimeCvv").value = c.needs_runtime_cvv ? "1" : "0";
      $("cardNote").value = c.note || "";
    }

    async function saveCard(event) {
      event.preventDefault();
      try {
        await postJson("/api/cards/save", {
          id: $("cardId").value,
          label: $("cardLabel").value,
          enabled: $("cardEnabled").value === "1",
          max_use: $("cardMaxUse").value,
          failure_limit: $("cardFailureLimit").value,
          cardholder_name: $("cardholderName").value,
          card_number: $("cardNumber").value,
          expiry: $("cardExpiry").value,
          address_line1: $("addressLine1").value,
          address_line2: $("addressLine2").value,
          city: $("city").value,
          state: $("state").value,
          postal_code: $("postalCode").value,
          country: $("country").value,
          source_type: $("sourceType").value,
          provider_name: $("providerName").value,
          provider_card_id: $("providerCardId").value,
          provider_meta: $("providerMeta").value,
          needs_runtime_cvv: $("needsRuntimeCvv").value === "1",
          note: $("cardNote").value
        });
        showMsg("卡资料已保存");
        clearCardForm();
        if (cardsLiveActive) {
          refreshLiveCardsAfterTransaction("card_saved");
        } else {
          loadCards();
        }
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function toggleCard(id, enabled) {
      try {
        await postJson("/api/cards/toggle", {id, enabled});
        if (cardsLiveActive) {
          refreshLiveCardsAfterTransaction("card_toggled");
        } else {
          loadCards();
        }
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function markUsage(cardId, status) {
      try {
        const code = prompt("关联 CDK，可留空") || "";
        const email = prompt("关联邮箱，可留空") || "";
        await postJson("/api/cards/usage", {card_id: cardId, status, code, email, message: "手动记录"});
        showMsg("已记录使用");
        if (cardsLiveActive) {
          refreshLiveCardsAfterTransaction("usage");
        } else {
          loadCards();
        }
        loadLogs();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function loadProvider() {
      try {
        const data = await getJson("/api/provider");
        const p = data.provider || {};
        $("providerEnabled").value = p.enabled ? "1" : "0";
        $("providerMode").value = p.mode || "not_configured";
        $("providerConfigName").value = p.provider_name || "";
        $("providerApiBaseUrl").value = p.api_base_url || "";
        $("providerAuthMode").value = p.auth_mode || "";
        $("providerAccount").value = p.account || "";
        $("providerPassword").value = "";
        $("providerPublicConfig").value = p.public_config || "";
        $("providerNotes").value = p.notes || "";
        renderYikaResult(`YiKa Token：${p.token_saved ? "已保存" : "未登录"}${p.token_updated_at ? " ｜ 更新时间：" + esc(p.token_updated_at) : ""}`);
        stopLiveCards(false);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function saveProvider(event) {
      event.preventDefault();
      try {
        await postJson("/api/provider/save", {
          enabled: $("providerEnabled").value === "1",
          mode: $("providerMode").value,
          provider_name: $("providerConfigName").value,
          api_base_url: $("providerApiBaseUrl").value,
          auth_mode: $("providerAuthMode").value,
          account: $("providerAccount").value,
          public_config: $("providerPublicConfig").value,
          notes: $("providerNotes").value
        });
        showMsg("虚拟卡 API 预留配置已保存");
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function renderYikaResult(html) {
      const el = $("yikaResult");
      el.style.display = "block";
      el.innerHTML = html;
    }

    function renderResultTo(targetId, html) {
      if (!targetId || targetId === "yikaResult") {
        renderYikaResult(html);
        return;
      }
      const el = $(targetId);
      if (!el) {
        renderYikaResult(html);
        return;
      }
      el.style.display = "block";
      el.innerHTML = html;
      el.scrollIntoView({behavior: "smooth", block: "nearest"});
    }

    async function yikaLogin() {
      try {
        renderYikaResult("<p class='muted'>正在登录 YiKa...</p>");
        const data = await postJson("/api/yika/login", {
          account: $("providerAccount").value,
          password: $("providerPassword").value,
          api_base_url: $("providerApiBaseUrl").value || "https://www.yikahk.com"
        });
        showMsg(data.message || "YiKa 登录成功");
        await loadProvider();
      } catch (err) {
        const detail = err.detail ? `<details style="margin-top:10px"><summary class="muted">查看错误详情</summary><pre class="mono">${esc(JSON.stringify(err.detail, null, 2))}</pre></details>` : "";
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>${detail}`);
        showMsg(err.message, "err");
      } finally {
        $("providerPassword").value = "";
      }
    }

    async function yikaBalance() {
      try {
        renderYikaResult("<p class='muted'>正在查询钱包余额...</p>");
        const data = await postJson("/api/yika/balance", {});
        const balance = data.result?.data || {};
        renderYikaResult(`
          <h3>钱包余额</h3>
          <p class="muted">钱包查询完成；YiKa 定时卡库刷新仍保持关闭。</p>
          <table><tbody>
            <tr><th>可用余额</th><td>${esc(balance.balance ?? "-")}</td></tr>
            <tr><th>冻结余额</th><td>${esc(balance.freezeBalance ?? "-")}</td></tr>
          </tbody></table>
        `);
      } catch (err) {
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>`);
        showMsg(err.message, "err");
      }
    }

    async function yikaOpenContext() {
      try {
        renderYikaResult("<p class='muted'>正在读取开卡 BIN...</p>");
        const data = await postJson("/api/yika/open-context", {});
        const rows = (data.card_bins || []).map(b => `<tr>
          <td class="mono">${esc(b.cardBinCode || "-")}</td>
          <td>${esc(b.cardBinName || "-")}</td>
          <td>${esc(b.brandName || "-")}</td>
          <td>${esc(b.currency || "-")}</td>
          <td>${esc(b.minRechargeAmount ?? "-")}</td>
          <td>${esc(b.openCardFee ?? "-")}</td>
          <td>${esc(b.payScenarios || "-")}</td>
        </tr>`);
        renderYikaResult(`<h3>开卡 BIN</h3>${table(["BIN", "名称", "品牌", "币种", "最低充值", "开卡费", "场景"], rows)}`);
      } catch (err) {
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>`);
        showMsg(err.message, "err");
      }
    }

    async function yikaLiveCards() {
      try {
        renderYikaResult("<p class='muted'>正在从 YiKa 实时读取卡片列表...</p>");
        const data = await postJson("/api/yika/live-cards", {});
        const cards = data.cards || [];
        const rows = cards.map(c => {
          const cardNumber = c.card_number || c.card_number_masked || "";
          return `<tr>
            <td class="mono">${esc(cardNumber || "-")}</td>
            <td>${esc(c.alias || "-")}</td>
            <td>${esc(c.balance ?? "-")}</td>
            <td>${esc(c.currency || "-")}</td>
            <td>${esc(c.expiry || "-")}</td>
            <td>${pill(String(c.status || ""), c.status_label || c.status || "-")}</td>
            <td>${esc(c.group_name || "-")}</td>
            <td><button class="small-btn" onclick="yikaLiveCardProfile('${encodeURIComponent(cardNumber)}')">实时账单</button></td>
          </tr>`;
        });
        const countRaw = JSON.stringify(data.count_result?.data || data.count_result || {}, null, 2);
        renderYikaResult(`
          <h3>YiKa 实时卡库</h3>
          <p class="muted">本次直接从 YiKa 读取，不依赖本地缓存。接口总数：${esc(data.total ?? cards.length)}，本页读取：${esc(data.fetched ?? cards.length)}。</p>
          <div class="toolbar">
            <button class="small-btn" onclick="yikaLiveCards()">刷新实时卡库</button>
            <button class="small-btn" onclick="yikaSyncCards()">同步一份到本地卡库</button>
          </div>
          ${table(["卡号", "别名", "余额", "币种", "有效期", "状态", "分组", "操作"], rows)}
          <details style="margin-top:10px"><summary class="muted">查看接口统计原文</summary><pre class="mono">${esc(countRaw)}</pre></details>
        `);
      } catch (err) {
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>`);
        showMsg(err.message, "err");
      }
    }

    async function yikaLiveCardProfile(encodedCardNumber, targetId = "yikaResult") {
      let cardNumber = decodeURIComponent(encodedCardNumber || "");
      if (!cardNumber || cardNumber.includes("*")) {
        const typed = prompt("请输入完整卡号，用于实时查询这张卡的详情和账单", cardNumber.replace(/\*/g, ""));
        if (!typed) return;
        cardNumber = typed.trim();
      }
      try {
        renderYikaResult(`<p class='muted'>正在实时读取卡 ${esc(cardNumber)} 的详情和账单...</p>`);
        if (targetId !== "yikaResult") {
          renderResultTo(targetId, `<p class='muted'>正在实时读取卡 ${esc(cardNumber)} 的详情和账单...</p>`);
        }
        const data = await postJson("/api/yika/live-card-profile", {card_number: cardNumber});
        const card = data.card || {};
        const bills = data.bills || [];
        const billRows = bills.map(b => `<tr>
          <td>${esc(b.time || "-")}</td>
          <td>${esc(b.type_label || b.type || "-")}</td>
          <td>${esc(b.amount ?? "-")}</td>
          <td>${esc(b.currency || "-")}</td>
          <td>${esc(b.merchant || "-")}</td>
          <td class="mono">${esc(b.order_no || "-")}</td>
          <td>${esc(b.status || b.success || "-")}</td>
        </tr>`);
        renderYikaResult(`
          <h3>实时卡详情</h3>
          <div class="toolbar">
            <button class="small-btn" onclick="yikaLiveCards()">返回实时卡库</button>
            <button class="small-btn" onclick="yikaLiveCardProfile('${encodeURIComponent(cardNumber)}', '${esc(targetId)}')">刷新这张卡</button>
          </div>
          <table><tbody>
            <tr><th>卡号</th><td class="mono">${esc(card.card_number || card.card_number_masked || cardNumber)}</td></tr>
            <tr><th>余额</th><td>${esc(card.balance ?? "-")} ${esc(card.currency || "")}</td></tr>
            <tr><th>有效期</th><td>${esc(card.expiry || "-")}</td></tr>
            <tr><th>品牌 / BIN</th><td>${esc(card.brand || "-")} / ${esc(card.bin || "-")}</td></tr>
            <tr><th>状态</th><td>${pill(String(card.status || ""), card.status_label || card.status || "-")}</td></tr>
            <tr><th>支付次数</th><td>${esc(card.payment_count ?? 0)}</td></tr>
            <tr><th>失败次数</th><td>${esc(card.payment_failed_count ?? 0)}</td></tr>
            <tr><th>拒付次数</th><td>${esc(card.chargeback_count ?? 0)}</td></tr>
            <tr><th>账单记录</th><td>${esc(data.bill_total ?? bills.length)} 条</td></tr>
          </tbody></table>
          <h3 style="margin-top:14px">实时账单</h3>
          ${table(["时间", "类型", "金额", "币种", "商户", "订单号", "状态"], billRows)}
        `);
        if (targetId !== "yikaResult") renderResultTo(targetId, $("yikaResult").innerHTML);
      } catch (err) {
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>`);
        if (targetId !== "yikaResult") renderResultTo(targetId, `<p class="message err show">${esc(err.message)}</p>`);
        showMsg(err.message, "err");
      }
    }

    async function yikaSyncCards() {
      try {
        renderYikaResult("<p class='muted'>正在同步 YiKa 卡片到本地卡库...</p>");
        const data = await postJson("/api/yika/sync-cards", {});
        renderYikaResult(`
          <h3>同步结果</h3>
          <table><tbody>
            <tr><th>读取卡片</th><td>${esc(data.fetched ?? "-")}</td></tr>
            <tr><th>新增</th><td>${esc(data.created ?? 0)}</td></tr>
            <tr><th>更新</th><td>${esc(data.updated ?? 0)}</td></tr>
            <tr><th>跳过</th><td>${esc(data.skipped ?? 0)}</td></tr>
          </tbody></table>
          <p class="message ok show">${esc(data.message || "同步完成")}</p>
        `);
        showMsg(data.message || "YiKa 卡片同步完成");
        loadCards();
      } catch (err) {
        renderYikaResult(`<p class="message err show">${esc(err.message)}</p>`);
        showMsg(err.message, "err");
      }
    }

    async function loadLogs() {
      try {
        const data = await getJson("/api/usage-logs");
        const rows = (data.logs || []).map(l => `<tr>
          <td><input type="checkbox" class="log-check" value="${Number(l.id)}"></td>
          <td>${esc(l.created_at)}</td>
          <td>${esc(l.label || l.card_id)}</td>
          <td>${esc(l.card_number_masked || "-")}</td>
          <td>${esc(l.code || "-")}</td>
          <td>${esc(l.email || "-")}</td>
          <td>${pill(l.status, l.status)}</td>
          <td>${esc(l.message || "-")}</td>
        </tr>`);
        $("logsTable").innerHTML = table(["选择", "时间", "卡", "卡号", "CDK", "邮箱", "状态", "说明"], rows);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function selectedLogIds() {
      return Array.from(document.querySelectorAll(".log-check:checked"))
        .map(cb => Number(cb.value))
        .filter(id => Number.isInteger(id) && id > 0);
    }

    function selectAllLogs() {
      let count = 0;
      document.querySelectorAll(".log-check").forEach(cb => {
        cb.checked = true;
        count += 1;
      });
      showMsg(`已选中本页 ${count} 条使用记录`);
    }

    function clearLogSelection() {
      document.querySelectorAll(".log-check").forEach(cb => { cb.checked = false; });
      showMsg("已取消选择");
    }

    async function exportAllLogs() {
      try {
        const data = await postJson("/api/usage-logs/export", {});
        showMsg(data.message || `已导出 ${data.exported || 0} 条使用记录`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportAllLogsXlsx() {
      try {
        const data = await postJson("/api/usage-logs/export", {format: "xlsx"});
        showMsg(data.message || `已导出 ${data.exported || 0} 条使用记录 Excel`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportSelectedLogs() {
      const ids = selectedLogIds();
      if (!ids.length) {
        showMsg("请选择要导出的使用记录", "err");
        return;
      }
      try {
        const data = await postJson("/api/usage-logs/export", {ids});
        showMsg(data.message || `已导出 ${data.exported || 0} 条使用记录`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function exportSelectedLogsXlsx() {
      const ids = selectedLogIds();
      if (!ids.length) {
        showMsg("请选择要导出的使用记录", "err");
        return;
      }
      try {
        const data = await postJson("/api/usage-logs/export", {format: "xlsx", ids});
        showMsg(data.message || `已导出 ${data.exported || 0} 条使用记录 Excel`);
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function archiveLogs() {
      const startDate = $("logArchiveStart").value;
      const endDate = $("logArchiveEnd").value;
      if (!startDate || !endDate) {
        showMsg("请填写使用记录归档开始和结束日期", "err");
        return;
      }
      if (!confirm(`确定归档 ${startDate} 到 ${endDate} 的使用记录吗？\n归档会先导出 Excel，成功后删除本地对应记录。`)) {
        return;
      }
      try {
        const data = await postJson("/api/usage-logs/archive", {start_date: startDate, end_date: endDate});
        showMsg(data.message || `已归档 ${data.archived || 0} 条使用记录`);
        loadLogs();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    async function deleteSelectedLogs() {
      const ids = selectedLogIds();
      if (!ids.length) {
        showMsg("请选择要删除的使用记录", "err");
        return;
      }
      if (!confirm(`确定删除选中的 ${ids.length} 条使用记录吗？\n建议先导出再删除。`)) {
        return;
      }
      try {
        const data = await postJson("/api/usage-logs/delete", {ids});
        showMsg(data.message || `已删除 ${data.deleted || 0} 条使用记录`);
        loadLogs();
      } catch (err) {
        showMsg(err.message, "err");
      }
    }

    function dateInputValue(date) {
      const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
      return local.toISOString().slice(0, 10);
    }

    function initArchiveDates() {
      const end = new Date();
      const start = new Date();
      start.setDate(start.getDate() - 30);
      const startValue = dateInputValue(start);
      const endValue = dateInputValue(end);
      for (const id of ["orderArchiveStart", "logArchiveStart"]) {
        if ($(id) && !$(id).value) $(id).value = startValue;
      }
      for (const id of ["orderArchiveEnd", "logArchiveEnd"]) {
        if ($(id) && !$(id).value) $(id).value = endValue;
      }
    }

    document.querySelectorAll("nav button").forEach(btn => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("nav button").forEach(b => b.classList.remove("active"));
        document.querySelectorAll("main section").forEach(s => s.classList.remove("active"));
        btn.classList.add("active");
        $(btn.dataset.tab).classList.add("active");
        if (btn.dataset.tab === "orders") {
          startOrdersLiveTimer();
          loadOrders({force: true});
        } else {
          stopOrdersLiveTimer();
        }
        if (btn.dataset.tab === "dashboard") {
          loadStats();
          loadAutomation();
          loadWorkers();
          loadSubmissions();
        }
        if (btn.dataset.tab === "cdks") loadCdks();
        if (btn.dataset.tab === "cards") {
          if (cardsLiveActive) loadLiveCards(false, "tab");
          else loadCards();
        }
        if (btn.dataset.tab === "provider") loadProvider();
        if (btn.dataset.tab === "logs") loadLogs();
      });
    });

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState !== "visible") return;
      if (!$("orders")?.classList.contains("active")) return;
      startOrdersLiveTimer();
      loadOrders({silent: true, force: true});
    });

    loadConfig();
    loadStats();
    loadAutomation(false);
    loadWorkers(false);
    loadSubmissions(false);
    loadProvider();
    initArchiveDates();
    setInterval(() => {
      if (document.visibilityState !== "visible") return;
      loadAutomation(true);
      loadWorkers(true);
      loadSubmissions(true);
    }, 3000);
  </script>
</body>
</html>
"""


def main():
    conn().close()
    host = os.environ.get("LOCAL_CONSOLE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise RuntimeError(
            "中控台禁止直接监听公网地址；请绑定 127.0.0.1，并通过 HTTPS 反向代理"
            "仅开放 /api/remote-worker/"
        )
    port = int(os.environ.get("LOCAL_CONSOLE_PORT", "8787"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    automation_stop = threading.Event()
    automation_thread = threading.Thread(
        target=automation_loop,
        args=(automation_stop,),
        name="auto-intake-monitor",
        daemon=True,
    )
    remote_liveness_thread = threading.Thread(
        target=remote_liveness_loop,
        args=(automation_stop,),
        name="remote-worker-liveness",
        daemon=True,
    )
    automation_thread.start()
    remote_liveness_thread.start()
    print(f"本地中控台已启动：http://{host}:{port}")
    print(
        "旧 V2 自动接单监控已启动；默认状态由中控台开关控制。"
        if ALLOW_LEGACY_V2_AUTOMATION
        else "香港中控模式：旧 V2 自动接单已由服务配置禁用。"
    )
    print("自动选卡余额下限每 2 小时按 V2 预期结账金额和 ECB 参考汇率更新，结果固定加 0.10 USD。")
    print("按 Ctrl+C 停止。")
    try:
        httpd.serve_forever()
    finally:
        automation_stop.set()
        _AUTOMATION_WAKE.set()
        automation_thread.join(timeout=3)
        remote_liveness_thread.join(timeout=3)
        try:
            if ALLOW_LEGACY_V2_AUTOMATION:
                send_cloud_heartbeat("offline", force=True)
        except Exception:
            pass
        httpd.server_close()


if __name__ == "__main__":
    main()
