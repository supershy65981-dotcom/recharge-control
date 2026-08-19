"""Single SSR controller for the operations console."""

from __future__ import annotations

import html
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Mapping, Protocol
from urllib.parse import urlencode, urlsplit

from minimal_admin import (
    CatCredentialTestError,
    IntegrationAdminService,
    ManualCatRequest,
    ManualCatResult,
    YikaCredentialTestError,
)
from minimal_card_pool import ValidationError, identifier_has_sensitive_shape
from minimal_card_pool_console import ConsoleResponse, MinimalCardPoolConsole


PLAN_LABELS = {
    "plus": "ChatGPT Plus",
    "pro_5x": "ChatGPT Pro 5x",
    "pro_20x": "ChatGPT Pro 20x",
}
ORDER_STATUS_LABELS = {
    "waiting_resource": "等待资源",
    "ready_to_submit": "待提交",
    "submitting": "提交中",
    "provider_processing": "供应方处理中",
    "manual_review": "人工核对",
    "succeeded": "成功",
    "failed": "失败",
}
CDK_STATUS_LABELS = {
    "unused": "未使用",
    "submitted": "已提交",
    "processing": "处理中",
    "manual_required": "需人工处理",
    "success": "成功",
    "failed": "失败",
}
SAFE_NOTICES = frozenset(
    {
        "余额下限已更新",
        "本地上限已更新",
        "本地状态已更新",
        "卡片分类已更新",
        "YIKA 卡片已刷新",
        "卡片数据已刷新",
        "开卡请求已提交",
        "已查询供应方最新状态",
        "YIKA 操作已提交",
        "批量分类已完成；分类不会自动启用",
        "已加入开卡队列",
    }
)
INTEGRATION_RESULTS = {
    "yika_saved": "YIKA 凭据测试通过并已保存，启用状态未改变",
    "cat_saved": "CAT 凭据测试通过并已保存，启用状态未改变",
    "wecom_saved": "企业微信测试发送成功并已保存，启用状态未改变",
    "yika_enabled": "YIKA 已启用",
    "yika_disabled": "YIKA 已关闭",
    "cat_enabled": "CAT 已启用",
    "cat_disabled": "CAT 已关闭",
    "wecom_enabled": "企业微信已启用",
    "wecom_disabled": "企业微信已关闭",
    "submission_enabled": "客户 CDK 提交通道已开启",
    "submission_disabled": "客户 CDK 提交通道已关闭",
    "cat_refreshed": "CAT 积分状态已刷新",
}
YIKA_TEST_FAILURE_MESSAGES = {
    "authentication": (
        "YIKA 拒绝了 Key ID 或 Secret；未保存。请核对凭据后重试。"
    ),
    "permission": (
        "YIKA 凭据没有所需的只读权限；未保存。请检查应用状态和权限。"
    ),
    "network": (
        "无法通过已批准的美国固定出口连接 YIKA；未保存。"
        "请稍后重试或检查固定出口状态。"
    ),
    "protocol": (
        "YIKA 返回了无法验证的响应；未保存。请稍后重试或联系 YIKA。"
    ),
    "provider": (
        "YIKA 拒绝了本次只读验证；未保存。请核对应用状态和只读权限。"
    ),
    "storage_failed": (
        "测试已通过，但凭据存储暂不可用；保存未完成。请稍后重试。"
    ),
    "storage_uncertain": (
        "测试已通过，但保存结果无法确认，请重新打开页面检查配置状态"
    ),
    "unavailable": (
        "YIKA 凭据验证暂不可用；未保存。请稍后重试。"
    ),
    "invalid": "YIKA 凭据字段格式无效；未保存。",
}
CAT_TEST_FAILURE_MESSAGES = {
    "authentication": "CAT 拒绝了 API Key；未保存。请核对凭据后重试。",
    "rejected": "CAT 拒绝了本次账户验证；未保存。请检查账户状态。",
    "network": "无法从香港控制台连接 CAT；未保存。请稍后重试。",
    "protocol": "CAT 返回了无法验证的账户响应；未保存。请联系 CAT。",
    "storage_failed": (
        "测试已通过，但凭据存储暂不可用；保存未完成。请稍后重试。"
    ),
    "storage_uncertain": (
        "测试已通过，但保存结果无法确认，请重新打开页面检查配置状态。"
    ),
    "unavailable": "CAT 凭据验证暂不可用；未保存。请稍后重试。",
}
MANUAL_CAT_RESULTS = {
    "submitted": "已提交一次，请到 CAT 核对结果",
    "rejected": "CAT 已拒绝本次提交",
    "uncertain": "结果不确定，请到 CAT 核对；系统不会自动重试",
}
MANUAL_CAT_FAILURE_MESSAGES = {
    "attempt_expired": "本次提交页面已过期，请重新填写后提交。",
    "invalid": "手动 CAT 表单无效，本次未提交。",
    "session_required": "Session JSON：格式无效或缺少必要字段。",
    "pan_invalid": "PAN：必须为 12 至 19 位数字。",
    "month_invalid": "有效期月（MM）：必须为 1 至 12。",
    "year_invalid": "有效期年（YYYY）：必须为四位年份。",
    "cvv_invalid": "CVV：必须为 3 或 4 位数字。",
    "unavailable": "手动 CAT 暂不可用，本次未提交。",
}
MANUAL_CAT_PLANS = tuple(PLAN_LABELS)
CDK_RESULTS = {
    "generated": "CDK 已批量生成",
    "destroyed": "CDK 已销毁",
}
ORDER_FAILURE_CATEGORIES = ("card", "session", "provider", "unknown")
MANUAL_RESOLUTION_STATUSES = frozenset(
    {"waiting_resource", "manual_review", "failed"}
)
ORDER_RESULTS = frozenset(
    {
        "订单状态已人工更新",
        "供应方当前状态：处理中；本次查询未修改本地订单",
        "供应方当前状态：成功；本次查询未修改本地订单",
        "供应方当前状态：失败；本次查询未修改本地订单",
        "供应方当前状态：未知；本次查询未修改本地订单",
    }
)


class OrderReadPort(Protocol):
    def list_public_queue(self) -> object: ...

    def get_order_session_json(self, processing_order_ref: str) -> object: ...


class OrderActionPort(Protocol):
    def query_cat_once(self, processing_order_ref: str) -> object: ...

    def resolve_cat(
        self,
        processing_order_ref: str,
        result: str,
        failure_category: str | None = None,
    ) -> object: ...


class CdkReadPort(Protocol):
    def list_codes(self, *, limit: int, offset: int) -> object: ...

    def inventory(self) -> object: ...

    def generate_codes(self, category: str, count: int) -> object: ...

    def acquire_manual_batch(
        self,
        batch_ref: str,
        category: str,
        count: int,
        issued_to: str,
        issue_note: str | None = None,
    ) -> object: ...

    def prepare_delete(self, cdk_id: int) -> object: ...

    def prepare_delete_by_code(self, raw_code: str) -> object: ...

    def delete_code(
        self,
        cdk_id: int,
        *,
        expected_updated_at: str,
        confirmation_level: str,
    ) -> object: ...


class SubmissionChannelAdminPort(Protocol):
    def is_enabled(self) -> bool: ...

    def set_enabled(self, enabled: bool) -> bool: ...


class DisabledOrderReadPort:
    def list_public_queue(self) -> object:
        raise RuntimeError("order read port is disabled")

    def get_order_session_json(self, processing_order_ref: str) -> object:
        raise RuntimeError("order read port is disabled")


class DisabledOrderActionPort:
    def query_cat_once(self, processing_order_ref: str) -> object:
        raise RuntimeError("order action port is disabled")

    def resolve_cat(
        self,
        processing_order_ref: str,
        result: str,
        failure_category: str | None = None,
    ) -> object:
        raise RuntimeError("order action port is disabled")


class DisabledCdkReadPort:
    def list_codes(self, *, limit: int, offset: int) -> object:
        raise RuntimeError("CDK read port is disabled")

    def inventory(self) -> object:
        raise RuntimeError("CDK read port is disabled")

    def generate_codes(self, category: str, count: int) -> object:
        raise RuntimeError("CDK admin port is disabled")

    def acquire_manual_batch(self, *args, **kwargs) -> object:
        raise RuntimeError("CDK admin port is disabled")

    def prepare_delete(self, cdk_id: int) -> object:
        raise RuntimeError("CDK admin port is disabled")

    def prepare_delete_by_code(self, raw_code: str) -> object:
        raise RuntimeError("CDK admin port is disabled")

    def delete_code(
        self,
        cdk_id: int,
        *,
        expected_updated_at: str,
        confirmation_level: str,
    ) -> object:
        raise RuntimeError("CDK admin port is disabled")


class _AttemptTokens:
    """Bounded process-local tokens; popping makes concurrent replay lose."""

    def __init__(self, *, capacity: int = 128, ttl_seconds: int = 600) -> None:
        self._capacity = capacity
        self._ttl_seconds = ttl_seconds
        self._tokens: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self, purpose: str) -> str:
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            while len(self._tokens) >= self._capacity:
                self._tokens.popitem(last=False)
            token = secrets.token_urlsafe(24)
            while token in self._tokens:
                token = secrets.token_urlsafe(24)
            self._tokens[token] = (purpose, now + self._ttl_seconds)
            return token

    def consume(self, token: object, purpose: str) -> bool:
        if type(token) is not str or len(token) != 32:
            return False
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            record = self._tokens.pop(token, None)
            return record is not None and record[0] == purpose and record[1] > now

    def _purge(self, now: float) -> None:
        while self._tokens:
            _, (_, deadline) = next(iter(self._tokens.items()))
            if deadline > now:
                return
            self._tokens.popitem(last=False)


class UnifiedConsoleController(MinimalCardPoolConsole):
    """Compose owner services without adding routes, tables, or a frontend."""

    def __init__(
        self,
        card_domain,
        *,
        cdk_domain: CdkReadPort | None = None,
        order_queue: OrderReadPort | None = None,
        order_actions: OrderActionPort | None = None,
        admin: IntegrationAdminService | None = None,
        submission_channel: SubmissionChannelAdminPort | None = None,
        yika=None,
        authorize=None,
        verify_csrf=None,
    ) -> None:
        super().__init__(
            card_domain,
            yika=yika,
            authorize=authorize,
            verify_csrf=verify_csrf,
        )
        self._cdks = cdk_domain or DisabledCdkReadPort()
        self._orders = order_queue or DisabledOrderReadPort()
        self._order_actions = order_actions or DisabledOrderActionPort()
        self._admin = admin
        self._submission_channel = submission_channel
        self._attempts = _AttemptTokens()

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | str = b"",
        *,
        host_context: object = None,
    ) -> ConsoleResponse:
        if type(method) is str and type(path) is str and method.upper() == "POST":
            parsed = urlsplit(path)
            if (
                parsed.path == "/console/cat/manual"
                and not parsed.scheme
                and not parsed.netloc
                and not parsed.fragment
                and self._host_authorized(host_context)
                and self._host_csrf_valid(host_context)
            ):
                try:
                    self._parse_form(body)
                except ValidationError:
                    return self._render_manual_cat(
                        failure="invalid", response_status=400
                    )
        return super().handle(method, path, body, host_context=host_context)

    def _get(
        self,
        path: str,
        segments: list[str],
        query: Mapping[str, str],
    ) -> ConsoleResponse:
        clean_query = dict(query)
        if clean_query.get("notice", "") not in SAFE_NOTICES | ORDER_RESULTS:
            clean_query.pop("notice", None)
        if path == "/console":
            return self._redirect("/console/overview")
        if path == "/console/overview":
            self._exact_query(clean_query, set())
            return self._render_overview()
        if path == "/console/orders":
            self._exact_query(clean_query, {"notice"})
            notice = clean_query.get("notice", "")
            if notice and notice not in ORDER_RESULTS:
                raise ValidationError("订单结果无效")
            return self._render_orders(notice=notice)
        if path == "/console/cdks":
            self._exact_query(clean_query, {"result"})
            result = clean_query.get("result", "")
            if result and result not in CDK_RESULTS:
                raise ValidationError("CDK 结果无效")
            return self._render_cdks(notice=CDK_RESULTS.get(result, ""))
        if path == "/console/cards":
            return self._render_cards(clean_query)
        if path == "/console/yika":
            tab = clean_query.get("tab", "account")
            if tab == "account":
                self._exact_query(clean_query, {"tab", "notice"})
                return self._render_account(clean_query)
            if tab == "operations":
                self._exact_query(
                    clean_query,
                    {
                        "tab",
                        "status",
                        "operation_type",
                        "q",
                        "notice",
                        "queued",
                    },
                )
                return self._render_operations(clean_query)
            raise ValidationError("YIKA 视图无效")
        if path == "/console/yika/account":
            self._exact_query(clean_query, {"notice"})
            return self._render_account(clean_query)
        if path == "/console/yika/operations":
            self._exact_query(
                clean_query,
                {"status", "operation_type", "q", "notice", "queued"},
            )
            return self._render_operations(clean_query)
        if path == "/console/integrations":
            self._exact_query(clean_query, {"result"})
            return self._render_integrations(clean_query)
        if path == "/console/cat/manual":
            self._exact_query(clean_query, set())
            return self._render_manual_cat()
        return self._error(404, "页面不存在")

    def _post(
        self,
        path: str,
        segments: list[str],
        fields: Mapping[str, str],
    ) -> ConsoleResponse:
        if path == "/console/integrations/yika/save":
            return self._save_yika(fields)
        if path == "/console/integrations/cat/save":
            return self._save_cat(fields)
        if path == "/console/integrations/wecom/save":
            return self._save_wecom(fields)
        if path == "/console/integrations/cat/refresh":
            return self._refresh_cat(fields)
        if (
            len(segments) == 5
            and segments[:3] == ["", "console", "integrations"]
            and segments[4] == "enabled"
        ):
            return self._set_integration_enabled(segments[3], fields)
        if path == "/console/cat/manual":
            return self._submit_manual_cat(fields)
        if path == "/console/orders/provider-query":
            return self._query_order_provider(fields)
        if path == "/console/orders/resolve":
            return self._resolve_order(fields)
        if path == "/console/orders/session":
            return self._show_order_session(fields)
        if path == "/console/cdks/generate":
            return self._generate_cdks(fields)
        if path == "/console/cdks/acquire":
            return self._acquire_cdks(fields)
        if path == "/console/cdks/destroy-preview":
            return self._preview_cdk_destroy(fields)
        if (
            len(segments) == 5
            and segments[:3] == ["", "console", "cdks"]
            and segments[4] == "destroy"
        ):
            return self._destroy_cdk(segments[3], fields)
        return super()._post(path, segments, fields)

    def _save_yika(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(fields, {"key_id", "secret"})
        if self._admin is None:
            return self._render_yika_test_failure("unavailable", 503)
        try:
            self._admin.test_and_save_yika(fields["key_id"], fields["secret"])
        except ValueError:
            return self._render_yika_test_failure("invalid", 400)
        except YikaCredentialTestError as exc:
            return self._render_yika_test_failure(exc.reason, 503)
        except Exception:
            return self._render_yika_test_failure("unavailable", 503)
        return self._integration_redirect("yika_saved")

    def _save_cat(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(fields, {"api_key"})
        if self._admin is None:
            return self._render_cat_test_failure("unavailable", 503)
        try:
            self._admin.test_and_save_cat(fields["api_key"])
        except ValueError:
            return self._error(400, "CAT 凭据字段无效")
        except CatCredentialTestError as exc:
            return self._render_cat_test_failure(exc.reason, 503)
        except Exception:
            return self._render_cat_test_failure("unavailable", 503)
        return self._integration_redirect("cat_saved")

    def _save_wecom(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(
            fields,
            {
                "corp_id",
                "agent_id",
                "secret",
                "recipient",
                "proxy_host",
                "proxy_port",
            },
        )
        if self._admin is None:
            return self._error(503, "集成配置暂不可用")
        try:
            proxy_port = (
                0
                if fields["proxy_port"] == ""
                else self._integer(fields["proxy_port"], "代理端口")
            )
            self._admin.test_and_save_wecom(
                fields["corp_id"],
                fields["agent_id"],
                fields["secret"],
                fields["recipient"],
                fields["proxy_host"],
                proxy_port,
            )
        except (ValueError, ValidationError):
            return self._error(400, "企业微信配置字段无效")
        except Exception:
            return self._error(503, "企业微信测试发送失败，未保存")
        return self._integration_redirect("wecom_saved")

    def _set_integration_enabled(
        self, kind: str, fields: Mapping[str, str]
    ) -> ConsoleResponse:
        self._exact_fields(fields, {"enabled"})
        if kind not in ("yika", "cat", "wecom", "submission"):
            return self._error(404, "页面不存在")
        if kind == "submission":
            try:
                enabled = self._form_boolean(fields["enabled"], "启用状态")
            except ValidationError:
                return self._render_integrations(
                    {},
                    submission_failure="客户 CDK 提交通道状态无效。",
                    response_status=400,
                )
            if self._submission_channel is None:
                return self._render_integrations(
                    {},
                    submission_failure="客户 CDK 提交通道暂不可用。",
                    response_status=503,
                )
            try:
                persisted = self._submission_channel.set_enabled(enabled)
                if type(persisted) is not bool or persisted is not enabled:
                    raise RuntimeError("submission channel state was not confirmed")
            except Exception:
                return self._render_integrations(
                    {},
                    submission_failure=(
                        "客户 CDK 提交通道更新失败；"
                        "为了安全已按关闭状态处理。"
                    ),
                    response_status=503,
                )
            return self._integration_redirect(
                "submission_" + ("enabled" if enabled else "disabled")
            )
        if self._admin is None:
            return self._error(503, "集成配置暂不可用")
        try:
            enabled = self._form_boolean(fields["enabled"], "启用状态")
            self._admin.set_enabled(kind, enabled)
        except ValidationError:
            return self._error(400, "启用状态无效")
        except Exception:
            return self._error(503, "启用状态更新失败")
        return self._integration_redirect(
            kind + ("_enabled" if enabled else "_disabled")
        )

    def _refresh_cat(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(fields, set())
        if self._admin is None:
            return self._error(503, "集成配置暂不可用")
        try:
            self._admin.refresh_cat_points()
        except Exception:
            return self._error(503, "CAT 积分暂不可用")
        return self._integration_redirect("cat_refreshed")

    def _query_order_provider(
        self, fields: Mapping[str, str]
    ) -> ConsoleResponse:
        self._exact_fields(fields, {"processing_order_ref"})
        try:
            reference = self._order_reference_for_statuses(
                fields["processing_order_ref"], frozenset({"manual_review"})
            )
        except (ValueError, ValidationError):
            return self._error(400, "人工核对订单参数无效")
        except Exception:
            return self._error(503, "订单状态暂不可用")
        try:
            state = self._order_actions.query_cat_once(reference)
            provider_status = getattr(state, "status")
            if type(provider_status) is not str:
                raise ValueError("invalid provider status")
        except Exception:
            return self._error(503, "供应方状态暂不可用")
        label = {
            "pending": "处理中",
            "processing": "处理中",
            "success": "成功",
            "failed": "失败",
        }.get(provider_status, "未知")
        return self._orders_redirect(
            f"供应方当前状态：{label}；本次查询未修改本地订单"
        )

    def _resolve_order(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(
            fields,
            {"processing_order_ref", "result", "failure_category"},
        )
        result = fields["result"]
        failure = fields["failure_category"].strip() or None
        if (
            result not in ("succeeded", "failed")
            or (result == "succeeded" and failure is not None)
            or (
                result == "failed"
                and failure is not None
                and failure not in ORDER_FAILURE_CATEGORIES
            )
        ):
            return self._error(400, "人工结果无效")
        try:
            reference = self._order_reference_for_statuses(
                fields["processing_order_ref"], MANUAL_RESOLUTION_STATUSES
            )
        except (ValueError, ValidationError):
            return self._error(400, "人工核对订单参数无效")
        except Exception:
            return self._error(503, "订单状态暂不可用")
        try:
            self._order_actions.resolve_cat(reference, result, failure)
        except Exception:
            return self._error(409, "订单当前不能人工修改")
        return self._orders_redirect("订单状态已人工更新")

    def _show_order_session(
        self, fields: Mapping[str, str]
    ) -> ConsoleResponse:
        self._exact_fields(fields, {"processing_order_ref"})
        try:
            reference = self._order_reference_for_statuses(
                fields["processing_order_ref"], frozenset(ORDER_STATUS_LABELS)
            )
        except (ValueError, ValidationError):
            return self._error(400, "订单参数无效")
        except Exception:
            return self._error(503, "订单状态暂不可用")
        try:
            detail = self._orders.get_order_session_json(reference)
            returned_reference = getattr(detail, "processing_order_ref", None)
            session_json = getattr(detail, "session_json", None)
            if returned_reference != reference or type(session_json) is not str or not session_json:
                raise ValueError("invalid stored Session JSON")
        except Exception:
            return self._error(503, "Session JSON 暂不可用")
        return self._render_orders(
            session_detail=(reference, session_json)
        )

    def _order_reference_for_statuses(
        self, value: object, allowed_statuses: frozenset[str]
    ) -> str:
        if not allowed_statuses or not allowed_statuses <= frozenset(
            ORDER_STATUS_LABELS
        ):
            raise ValueError("invalid allowed order statuses")
        if (
            type(value) is not str
            or not value
            or value != value.strip()
            or len(value) > 256
            or any(
                ord(character) < 32 or ord(character) == 127
                for character in value
            )
        ):
            raise ValueError("invalid order reference")
        orders = tuple(self._orders.list_public_queue())
        match = next(
            (
                order
                for order in orders
                if getattr(order, "processing_order_ref", None) == value
            ),
            None,
        )
        if match is None or getattr(match, "status", None) not in allowed_statuses:
            raise ValueError("order status does not permit this action")
        return value

    def _generate_cdks(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(fields, {"category", "quantity"})
        if fields["category"] not in PLAN_LABELS:
            return self._error(400, "CDK 套餐无效")
        try:
            quantity = self._positive_integer(fields["quantity"], "数量")
            self._cdks.generate_codes(fields["category"], quantity)
        except (ValueError, ValidationError):
            return self._error(400, "CDK 生成参数无效")
        except Exception:
            return self._error(409, "CDK 批量生成失败")
        return self._redirect("/console/cdks?result=generated")

    def _acquire_cdks(self, fields: Mapping[str, str]) -> ConsoleResponse:
        self._exact_fields(
            fields,
            {
                "attempt_token",
                "batch_ref",
                "category",
                "quantity",
                "issued_to",
                "issue_note",
            },
        )
        token = fields["attempt_token"]
        if not self._attempts.consume(token, "cdk-acquire"):
            return self._error(409, "本页面领取机会已失效，请刷新后重试")
        if fields["batch_ref"] != "manual-" + token:
            return self._error(400, "人工领取参数无效")
        if fields["category"] not in PLAN_LABELS:
            return self._error(400, "人工领取参数无效")
        try:
            quantity = self._positive_integer(fields["quantity"], "数量")
            batch = self._cdks.acquire_manual_batch(
                fields["batch_ref"],
                fields["category"],
                quantity,
                fields["issued_to"],
                fields["issue_note"] or None,
            )
            one_time = self._manual_cdk_result(batch)
        except (ValueError, ValidationError):
            return self._error(400, "人工领取参数无效")
        except Exception:
            return self._error(409, "CDK 原子领取失败")
        return self._render_cdks(one_time=one_time)

    def _preview_cdk_destroy(
        self, fields: Mapping[str, str]
    ) -> ConsoleResponse:
        self._exact_fields(fields, {"code"})
        try:
            raw_code = self._destroy_code(fields["code"])
        except (ValueError, ValidationError):
            return self._error(400, "CDK 销毁参数无效")
        try:
            plan = self._cdks.prepare_delete_by_code(raw_code)
            preview = self._destroy_preview(plan)
        except Exception:
            return self._error(409, "CDK 不存在或当前不可销毁")
        return self._render_cdks(delete_preview=preview)

    def _destroy_cdk(
        self, cdk_id_text: str, fields: Mapping[str, str]
    ) -> ConsoleResponse:
        self._exact_fields(
            fields,
            {
                "attempt_token",
                "expected_updated_at",
                "confirmation_level",
            },
        )
        try:
            cdk_id = self._positive_integer(cdk_id_text, "CDK ID")
            expected_updated_at = self._destroy_expected_version(
                fields["expected_updated_at"]
            )
            confirmation_level = fields["confirmation_level"]
            if confirmation_level != "normal":
                raise ValidationError("销毁确认级别无效")
            purpose = self._destroy_attempt_purpose(cdk_id, expected_updated_at)
            if not self._attempts.consume(fields["attempt_token"], purpose):
                return self._error(409, "本次销毁确认已失效，请重新查找 CDK")
            self._cdks.delete_code(
                cdk_id,
                expected_updated_at=expected_updated_at,
                confirmation_level=confirmation_level,
            )
        except (ValueError, ValidationError):
            return self._error(400, "销毁确认参数无效")
        except Exception:
            return self._error(409, "CDK 状态已变化，未执行销毁")
        return self._redirect("/console/cdks?result=destroyed")

    def _submit_manual_cat(self, fields: Mapping[str, str]) -> ConsoleResponse:
        try:
            self._exact_fields(
                fields,
                {
                    "attempt_token",
                    "session_json",
                    "pan",
                    "exp_month",
                    "exp_year",
                    "cvv",
                    "plan",
                },
            )
        except ValidationError:
            return self._render_manual_cat(failure="invalid", response_status=400)
        if not self._attempts.consume(fields["attempt_token"], "manual-cat"):
            return self._render_manual_cat(
                failure="attempt_expired", response_status=409
            )
        if self._admin is None:
            return self._render_manual_cat(
                failure="unavailable", response_status=503
            )
        if fields["plan"] not in MANUAL_CAT_PLANS:
            return self._render_manual_cat(failure="invalid", response_status=400)
        if not 1 <= len(fields["session_json"]) <= 32_768:
            return self._render_manual_cat(
                failure="session_required", response_status=400
            )
        try:
            session = json.loads(fields["session_json"])
        except (TypeError, json.JSONDecodeError):
            return self._render_manual_cat(
                failure="session_required", response_status=400
            )
        user = session.get("user") if type(session) is dict else None
        account = session.get("account") if type(session) is dict else None
        email = user.get("email") if type(user) is dict else None
        account_id = account.get("id") if type(account) is dict else None
        access_token = session.get("accessToken") if type(session) is dict else None
        if not all(
            type(value) is str and value and value == value.strip()
            for value in (email, account_id, access_token)
        ):
            return self._render_manual_cat(
                failure="session_required", response_status=400
            )
        if re.fullmatch(r"[0-9]{12,19}", fields["pan"]) is None:
            return self._render_manual_cat(failure="pan_invalid", response_status=400)
        if re.fullmatch(r"(?:0?[1-9]|1[0-2])", fields["exp_month"]) is None:
            return self._render_manual_cat(
                failure="month_invalid", response_status=400
            )
        if re.fullmatch(r"[0-9]{4}", fields["exp_year"]) is None:
            return self._render_manual_cat(
                failure="year_invalid", response_status=400
            )
        if re.fullmatch(r"[0-9]{3,4}", fields["cvv"]) is None:
            return self._render_manual_cat(failure="cvv_invalid", response_status=400)
        try:
            request = ManualCatRequest(
                fields["session_json"],
                fields["pan"],
                self._integer(fields["exp_month"], "有效期月份"),
                self._integer(fields["exp_year"], "有效期年份"),
                fields["cvv"],
                fields["plan"],
            )
        except (ValueError, ValidationError):
            return self._render_manual_cat(failure="invalid", response_status=400)
        try:
            result = self._admin.submit_manual_cat(request)
        except Exception:
            return self._render_manual_cat(
                failure="unavailable", response_status=503
            )
        if not isinstance(result, ManualCatResult) or result.status not in MANUAL_CAT_RESULTS:
            return self._render_manual_cat(
                failure="unavailable", response_status=503
            )
        return self._render_manual_cat(outcome=result)

    def _render_overview(self) -> ConsoleResponse:
        try:
            order_count = len(tuple(self._orders.list_public_queue()))
        except Exception:
            order_count = None
        try:
            cdk_count = self._cdks.list_codes(limit=1, offset=0).total
            if type(cdk_count) is not int or cdk_count < 0:
                cdk_count = None
        except Exception:
            cdk_count = None
        try:
            eligible = sum(pool.eligible_count for pool in self._domain.list_pools())
        except Exception:
            eligible = None
        try:
            pending = sum(
                item.status in ("PENDING", "UNCERTAIN", "MANUAL_REVIEW")
                for item in self._domain.list_yika_operations()
            )
        except Exception:
            pending = None
        value = lambda item: "--" if item is None else str(item)
        content = f"""
<section class="page-head"><div><h1>概览</h1><p>当前运营摘要</p></div></section>
<dl class="metrics">
  <div><dt>订单</dt><dd>{value(order_count)}</dd></div>
  <div><dt>CDK</dt><dd>{value(cdk_count)}</dd></div>
  <div><dt>可选卡片</dt><dd>{value(eligible)}</dd></div>
  <div><dt>待定 YIKA 操作</dt><dd>{value(pending)}</dd></div>
</dl>"""
        return self._render_shell("概览", "overview", content, "")

    def _render_orders(
        self,
        *,
        notice: str = "",
        session_detail: tuple[str, str] | None = None,
    ) -> ConsoleResponse:
        unavailable = False
        try:
            orders = tuple(self._orders.list_public_queue())
            rows = "".join(self._order_row(order) for order in orders)
        except Exception:
            unavailable = True
            rows = ""
        if unavailable:
            table = '<p class="state-warning">订单暂不可用</p>'
        else:
            if not rows:
                rows = '<tr><td colspan="7" class="empty">暂无订单</td></tr>'
            table = f"""
<div class="table-scroll"><table><thead><tr>
  <th>顺序</th><th>订单引用</th><th>套餐</th><th>状态</th>
  <th class="optional-mobile">失败分类</th><th class="optional-mobile">更新时间</th><th>操作</th>
</tr></thead><tbody>{rows}</tbody></table></div>"""
        session_html = ""
        if session_detail is not None:
            reference, session_json = session_detail
            if type(reference) is not str or type(session_json) is not str:
                raise ValueError("invalid Session detail")
            session_html = f"""
<section class="state-warning" aria-labelledby="session-detail-title">
  <h2 id="session-detail-title">Session JSON（只读）</h2>
  <p>订单：<code>{self._safe_text(reference, 256)}</code></p>
  <textarea readonly data-session-plaintext rows="12" spellcheck="false" autocomplete="off" style="width:100%;min-height:240px;resize:vertical">{html.escape(session_json)}</textarea>
  <div class="inline-form"><button type="button" data-copy-session>复制 Session JSON</button><span data-copy-session-status aria-live="polite"></span></div>
  <p class="muted">该内容仅在本次查看响应中显示；离开或刷新页面后不会继续保留在页面中。</p>
</section>"""
        content = f"""
<section class="page-head"><div><h1>订单</h1><p>公共队列与人工核对入口</p></div></section>
{session_html}
{table}
"""
        return self._render_shell("订单", "orders", content, notice)

    def _render_cdks(
        self,
        *,
        notice: str = "",
        one_time: str = "",
        delete_preview: str = "",
    ) -> ConsoleResponse:
        unavailable = False
        total = 0
        try:
            page = self._cdks.list_codes(limit=50, offset=0)
            items = tuple(page.items)
            total = page.total
            if type(total) is not int or total < 0:
                raise ValueError("invalid CDK page")
            rows = "".join(self._cdk_row(item) for item in items)

            inventory_rows = tuple(self._cdks.inventory())
            inventory_by_category: dict[str, tuple[int, int]] = {}
            for row in inventory_rows:
                category = row.category
                stock = row.stock
                category_total = row.total
                if (
                    category not in MANUAL_CAT_PLANS
                    or category in inventory_by_category
                    or type(stock) is not int
                    or type(category_total) is not int
                    or stock < 0
                    or category_total < 0
                    or stock > category_total
                ):
                    raise ValueError("invalid CDK inventory")
                inventory_by_category[category] = (stock, category_total)
            if set(inventory_by_category) != set(MANUAL_CAT_PLANS):
                raise ValueError("invalid CDK inventory")
        except Exception:
            unavailable = True
            rows = ""
        if unavailable:
            table = '<p class="state-warning">CDK 暂不可用</p>'
        else:
            if not rows:
                rows = '<tr><td colspan="7" class="empty">暂无 CDK</td></tr>'
            table = f"""
<div class="table-scroll"><table><thead><tr>
  <th>ID</th><th>套餐</th><th>状态</th><th>登记</th><th>预留</th>
  <th class="optional-mobile">处理订单</th><th class="optional-mobile">更新时间</th>
</tr></thead><tbody>{rows}</tbody></table></div>"""
        summary = "--" if unavailable else str(total)
        if unavailable:
            inventory_summary = (
                '<p class="state-warning">CDK 套餐库存暂不可用</p>'
            )
        else:
            inventory_cards = "".join(
                f"<div><dt>{PLAN_LABELS[category]}</dt>"
                f"<dd>剩余 {inventory_by_category[category][0]}</dd>"
                f"<p>总数 {inventory_by_category[category][1]}</p></div>"
                for category in MANUAL_CAT_PLANS
            )
            inventory_summary = f'<dl class="metrics">{inventory_cards}</dl>'
        acquire_token = self._attempts.issue("cdk-acquire")
        category_options = self._select(
            "category",
            "plus",
            MANUAL_CAT_PLANS,
            tuple(PLAN_LABELS[name] for name in MANUAL_CAT_PLANS),
        )
        content = f"""
<section class="page-head"><div><h1>CDK</h1><p>共 {summary} 条，不展示 CDK 明文</p></div></section>
<section aria-label="固定套餐 CDK 库存">{inventory_summary}</section>
{one_time}{delete_preview}
<section class="split-band">
  <div><h2>批量生成</h2>
    <form method="post" action="/console/cdks/generate" class="form-grid">
      {category_options}<label>数量<input name="quantity" type="number" min="1" required></label>
      <button type="submit">生成</button>
    </form>
  </div>
  <div><h2>人工领取并登记</h2>
    <form method="post" action="/console/cdks/acquire" class="form-grid" autocomplete="off">
      <input type="hidden" name="attempt_token" value="{acquire_token}">
      <input type="hidden" name="batch_ref" value="manual-{acquire_token}">
      {category_options}<label>数量<input name="quantity" type="number" min="1" required></label>
      <label>登记对象<input name="issued_to" required></label>
      <label>备注（可选）<input name="issue_note"></label>
      <button type="submit">原子领取</button>
    </form>
  </div>
</section>
<section><h2>销毁未使用 CDK</h2>
  <p>输入完整 CDK 查找后进行二次确认。仅可销毁未使用 CDK，包含已登记但仍未使用的 CDK。</p>
  <form method="post" action="/console/cdks/destroy-preview" class="form-grid" autocomplete="off">
    <label>完整 CDK<input name="code" type="password" maxlength="256" autocomplete="off" spellcheck="false" required></label>
    <button type="submit">查找并预览销毁</button>
  </form>
</section>
{table}
"""
        return self._render_shell("CDK", "cdk", content, notice)

    def _render_integrations(
        self,
        query: Mapping[str, str],
        *,
        yika_failure: str = "",
        yika_failure_title: str = "YIKA 凭据未保存",
        cat_failure: str = "",
        cat_failure_title: str = "CAT 凭据未保存",
        submission_failure: str = "",
        response_status: int = 200,
    ) -> ConsoleResponse:
        result_code = query.get("result", "")
        if result_code and result_code not in INTEGRATION_RESULTS:
            raise ValidationError("集成配置结果无效")
        notice = INTEGRATION_RESULTS.get(result_code, "")
        statuses: dict[str, object] = {}
        points = None
        if self._admin is not None:
            try:
                statuses = {
                    kind: self._admin.credential_status(kind)
                    for kind in ("yika", "cat", "wecom")
                }
            except Exception:
                statuses = {}
            try:
                points = self._admin.cat_points()
            except Exception:
                points = None
        yika_failure_html = (
            ""
            if not yika_failure
            else (
                '<section class="state-warning" role="alert">'
                "<h2>"
                + html.escape(yika_failure_title)
                + "</h2><p>"
                + html.escape(yika_failure)
                + "</p></section>"
            )
        )
        cat_failure_html = (
            ""
            if not cat_failure
            else (
                '<section class="state-warning" role="alert">'
                "<h2>"
                + html.escape(cat_failure_title)
                + "</h2><p>"
                + html.escape(cat_failure)
                + "</p></section>"
            )
        )
        submission_failure_html = (
            ""
            if not submission_failure
            else (
                '<section class="state-warning" role="alert">'
                "<h2>客户 CDK 提交通道未更新</h2><p>"
                + html.escape(submission_failure)
                + "</p></section>"
            )
        )
        submission_enabled: bool | None = None
        if self._submission_channel is not None:
            try:
                channel_state = self._submission_channel.is_enabled()
                if type(channel_state) is bool:
                    submission_enabled = channel_state
            except Exception:
                submission_enabled = None
        content = f"""
<section class="page-head"><div><h1>集成配置</h1><p>凭据仅显示配置和启用状态</p></div></section>
{yika_failure_html}
{cat_failure_html}
{submission_failure_html}
<section class="split-band">
  <div><h2>YIKA</h2>{self._integration_state("yika", statuses.get("yika"))}
    <form method="post" action="/console/integrations/yika/save" class="form-grid" autocomplete="off">
      <label>Key ID<input name="key_id" type="password" autocomplete="new-password" required></label>
      <label>Secret<input name="secret" type="password" autocomplete="new-password" required></label>
      <button type="submit">测试并保存/替换</button>
    </form>
  </div>
  <div><h2>CAT</h2>{self._integration_state("cat", statuses.get("cat"))}
    {self._cat_points(points, statuses.get("cat"))}
    <form method="post" action="/console/integrations/cat/save" class="form-grid" autocomplete="off">
      <label>API Key<input name="api_key" type="password" autocomplete="new-password" required></label>
      <button type="submit">测试并保存/替换</button>
    </form>
  </div>
</section>
<section class="split-band">
  <div><h2>企业微信自建应用</h2>{self._integration_state("wecom", statuses.get("wecom"))}
    <form method="post" action="/console/integrations/wecom/save" class="form-grid" autocomplete="off">
      <label>Corp ID<input name="corp_id" autocomplete="off" required></label>
      <label>Agent ID<input name="agent_id" inputmode="numeric" autocomplete="off" required></label>
      <label>Secret<input name="secret" type="password" autocomplete="new-password" required></label>
      <label>接收人<input name="recipient" autocomplete="off" required></label>
      <label>代理主机（可选）<input name="proxy_host" autocomplete="off"></label>
      <label>代理端口（可选）<input name="proxy_port" inputmode="numeric"></label>
      <button type="submit">测试发送并保存/替换</button>
    </form>
  </div>
  <div><h2>开关</h2>{self._enable_controls(statuses, submission_enabled)}</div>
</section>
"""
        response = self._render_shell("集成配置", "integrations", content, notice)
        if response_status == response.status:
            return response
        return ConsoleResponse(response_status, response.headers, response.body)

    def _render_yika_test_failure(
        self, reason: str, status: int
    ) -> ConsoleResponse:
        message = YIKA_TEST_FAILURE_MESSAGES.get(
            reason, YIKA_TEST_FAILURE_MESSAGES["unavailable"]
        )
        title = (
            "YIKA 凭据保存结果待确认"
            if reason == "storage_uncertain"
            else "YIKA 凭据未保存"
        )
        return self._render_integrations(
            {},
            yika_failure=message,
            yika_failure_title=title,
            response_status=status,
        )

    def _render_cat_test_failure(
        self, reason: str, status: int
    ) -> ConsoleResponse:
        message = CAT_TEST_FAILURE_MESSAGES.get(
            reason, CAT_TEST_FAILURE_MESSAGES["unavailable"]
        )
        title = (
            "CAT 凭据保存结果待确认"
            if reason == "storage_uncertain"
            else "CAT 凭据未保存"
        )
        return self._render_integrations(
            {},
            cat_failure=message,
            cat_failure_title=title,
            response_status=status,
        )

    def _render_manual_cat(
        self,
        *,
        outcome: ManualCatResult | None = None,
        failure: str | None = None,
        response_status: int = 200,
    ) -> ConsoleResponse:
        if outcome is not None and failure is not None:
            raise ValidationError("手动 CAT 结果状态无效")
        if failure is not None and failure not in MANUAL_CAT_FAILURE_MESSAGES:
            raise ValidationError("手动 CAT 失败状态无效")
        attempt_token = self._attempts.issue("manual-cat")
        result_html = ""
        if outcome is not None:
            if outcome.status not in MANUAL_CAT_RESULTS:
                raise ValidationError("手动 CAT 结果无效")
            provider = ""
            if outcome.status == "submitted":
                provider = (
                    "<p>供应方订单 ID：<code>"
                    + self._safe_text(outcome.provider_order_id, 128)
                    + "</code></p>"
                )
            result_html = (
                '<section class="state-warning" role="status"><h2>本次结果</h2><p>'
                + html.escape(MANUAL_CAT_RESULTS[outcome.status])
                + "</p>"
                + provider
                + "</section>"
            )
        elif failure is not None:
            result_html = (
                '<section class="state-warning" role="alert"><h2>本次未提交</h2><p>'
                + html.escape(MANUAL_CAT_FAILURE_MESSAGES[failure])
                + "</p></section>"
            )
        plan_options = self._select(
            "plan",
            "plus",
            MANUAL_CAT_PLANS,
            tuple(PLAN_LABELS[name] for name in MANUAL_CAT_PLANS),
        )
        content = f"""
<section class="page-head"><div><h1>手动 CAT</h1><p>管理员无记录单次提交</p></div></section>
{result_html}
<form method="post" action="/console/cat/manual" class="form-grid" autocomplete="off">
  <input type="hidden" name="attempt_token" value="{attempt_token}">
  {plan_options}
  <label style="grid-column:1 / -1">Session JSON<textarea name="session_json" rows="7" maxlength="32768" autocomplete="off" style="width:100%;min-height:140px;resize:vertical" required></textarea></label>
  <label>PAN<input name="pan" inputmode="numeric" autocomplete="off" minlength="12" maxlength="19" pattern="[0-9]{{12,19}}" required></label>
  <label>有效期月（MM）<input name="exp_month" type="number" min="1" max="12" maxlength="2" pattern="(?:0?[1-9]|1[0-2])" inputmode="numeric" autocomplete="off" required></label>
  <label>有效期年（YYYY）<input name="exp_year" type="number" min="2000" max="9999" maxlength="4" pattern="[0-9]{{4}}" inputmode="numeric" autocomplete="off" required></label>
  <label>CVV<input name="cvv" type="password" inputmode="numeric" autocomplete="new-password" minlength="3" maxlength="4" pattern="[0-9]{{3,4}}" required></label>
  <button type="submit">提交一次</button>
</form>
"""
        response = self._render_shell("手动 CAT", "cat-manual", content, "")
        if response_status == response.status:
            return response
        return ConsoleResponse(response_status, response.headers, response.body)

    @classmethod
    def _order_row(cls, order: object) -> str:
        sequence = getattr(order, "dispatch_seq")
        category = getattr(order, "category")
        status = getattr(order, "status")
        failure = getattr(order, "failure_category")
        if type(sequence) is not int or sequence < 0:
            raise ValueError("invalid order sequence")
        if category not in PLAN_LABELS or status not in ORDER_STATUS_LABELS:
            raise ValueError("invalid order state")
        if failure is not None and failure not in ("card", "session", "provider", "unknown"):
            raise ValueError("invalid order failure")
        reference = cls._safe_text(getattr(order, "processing_order_ref"), 256)
        updated_at = cls._safe_text(getattr(order, "updated_at"), 64)
        session_action = (
            '<form method="post" action="/console/orders/session">'
            f'<input type="hidden" name="processing_order_ref" value="{reference}">'
            '<button type="submit">查看 Session</button></form>'
        )
        actions = session_action
        if status in MANUAL_RESOLUTION_STATUSES:
            failure_options = '<option value="">未指定（按 unknown）</option>' + "".join(
                f'<option value="{name}">{name}</option>'
                for name in ORDER_FAILURE_CATEGORIES
            )
            provider_action = ""
            if status == "manual_review":
                provider_action = f'<form method="post" action="/console/orders/provider-query"><input type="hidden" name="processing_order_ref" value="{reference}"><button type="submit">查询供应方状态一次</button></form>'
            actions = f"""
{session_action}
<details><summary>人工处理</summary><div class="action-stack">
  {provider_action}
  <form method="post" action="/console/orders/resolve"><input type="hidden" name="processing_order_ref" value="{reference}"><input type="hidden" name="result" value="succeeded"><input type="hidden" name="failure_category" value=""><button type="submit">人工判成功</button></form>
  <form method="post" action="/console/orders/resolve" class="inline-form"><input type="hidden" name="processing_order_ref" value="{reference}"><input type="hidden" name="result" value="failed"><select name="failure_category" aria-label="失败分类">{failure_options}</select><button type="submit">人工判失败</button></form>
</div></details>"""
        return f"""
<tr><td>{sequence}</td><td><code>{reference}</code></td>
<td>{html.escape(PLAN_LABELS[category])}</td><td><span class="tag">{html.escape(ORDER_STATUS_LABELS[status])}</span></td>
<td class="optional-mobile">{html.escape(failure or '--')}</td><td class="optional-mobile">{updated_at}</td><td>{actions}</td></tr>"""

    @classmethod
    def _cdk_row(cls, item: object) -> str:
        item_id = getattr(item, "id")
        category = getattr(item, "category")
        status = getattr(item, "status")
        if type(item_id) is not int or item_id <= 0:
            raise ValueError("invalid CDK id")
        if category not in PLAN_LABELS or status not in CDK_STATUS_LABELS:
            raise ValueError("invalid CDK state")
        issued = "已登记" if getattr(item, "issued_at") is not None else "未登记"
        reserved_until = getattr(item, "reserved_until")
        reserved = "已预留" if reserved_until is not None else "未预留"
        order_ref = getattr(item, "processing_order_ref")
        order_text = "--" if order_ref is None else cls._safe_text(order_ref, 256)
        updated_at = cls._safe_text(getattr(item, "updated_at"), 64)
        return f"""
<tr><td>{item_id}</td><td>{html.escape(PLAN_LABELS[category])}</td>
<td><span class="tag">{html.escape(CDK_STATUS_LABELS[status])}</span></td><td>{issued}</td><td>{reserved}</td>
<td class="optional-mobile">{order_text}</td><td class="optional-mobile">{updated_at}</td></tr>"""

    @classmethod
    def _manual_cdk_result(cls, batch: object) -> str:
        codes = tuple(getattr(batch, "codes"))
        if not codes:
            raise ValueError("empty manual CDK batch")
        category = getattr(batch, "category")
        if category not in PLAN_LABELS:
            raise ValueError("invalid manual CDK batch")
        rows = []
        for secret in codes:
            item_id = getattr(secret, "id")
            item_no = getattr(secret, "item_no")
            code = getattr(secret, "code")
            if type(item_id) is not int or type(item_no) is not int:
                raise ValueError("invalid manual CDK item")
            rows.append(
                f'<tr><td>{item_no}</td><td>{item_id}</td><td><input readonly '
                f'data-cdk-plaintext '
                f'aria-label="CDK 明文" value="{cls._one_time_value(code)}"></td></tr>'
            )
        return (
            '<section class="state-warning" role="status"><h2>本次领取明文</h2>'
            '<div class="inline-form"><button type="button" data-copy-cdks>'
            '复制全部 CDK</button><span data-copy-cdks-status aria-live="polite"></span></div>'
            '<div class="table-scroll"><table><thead><tr><th>序号</th><th>ID</th>'
            '<th>CDK</th></tr></thead><tbody>'
            + "".join(rows)
            + "</tbody></table></div></section>"
        )

    def _destroy_preview(self, plan: object) -> str:
        cdk_id = getattr(plan, "cdk_id")
        status = getattr(plan, "status")
        level = getattr(plan, "confirmation_level")
        expected_raw = self._destroy_expected_version(
            getattr(plan, "expected_updated_at")
        )
        processing_ref = getattr(plan, "processing_order_ref")
        requires_order_delete = getattr(plan, "requires_processing_order_delete")
        if (
            type(cdk_id) is not int
            or cdk_id <= 0
            or status != "unused"
            or level != "normal"
            or processing_ref is not None
            or requires_order_delete is not False
        ):
            raise ValueError("only unused CDKs may be destroyed")
        expected = html.escape(expected_raw, quote=True)
        purpose = self._destroy_attempt_purpose(cdk_id, expected_raw)
        token = self._attempts.issue(purpose)
        return f"""
<section class="state-warning" role="alert"><h2>二次确认销毁</h2>
  <p>已找到未使用 CDK（内部 ID：{cdk_id}）。销毁后无法恢复；如已登记或已交付，请先确认持有人不会再使用。</p>
  <form method="post" action="/console/cdks/{cdk_id}/destroy" class="inline-form">
    <input type="hidden" name="attempt_token" value="{token}">
    <input type="hidden" name="expected_updated_at" value="{expected}">
    <input type="hidden" name="confirmation_level" value="normal">
    <button type="submit">确认销毁</button>
  </form>
</section>"""

    @staticmethod
    def _destroy_code(value: object) -> str:
        if type(value) is not str:
            raise ValidationError("CDK 销毁参数无效")
        code = value.strip()
        if (
            not code
            or len(code) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in code)
        ):
            raise ValidationError("CDK 销毁参数无效")
        return code

    @staticmethod
    def _destroy_expected_version(value: object) -> str:
        if (
            type(value) is not str
            or not value
            or len(value) > 64
            or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValidationError("销毁版本无效")
        return value

    @staticmethod
    def _destroy_attempt_purpose(cdk_id: int, expected_updated_at: str) -> str:
        return f"cdk-destroy:{cdk_id}:{expected_updated_at}"

    def _integration_state(self, kind: str, status: object) -> str:
        if status is None:
            return '<p class="state-warning">状态暂不可用</p>'
        configured = getattr(status, "configured", None) is True
        enabled = getattr(status, "enabled", None) is True
        configured_text = "已配置" if configured else "未配置"
        enabled_text = "已启用" if enabled else "已关闭"
        badge = "ok" if enabled else "neutral"
        return (
            f'<p><span class="tag {badge}">{configured_text} / {enabled_text}</span></p>'
        )

    def _cat_points(self, points: object, cat_status: object) -> str:
        if points is None:
            return '<p>积分：--</p>'
        value = getattr(points, "points", None)
        stale = getattr(points, "stale", None) is True
        checked_at = getattr(points, "checked_at", None)
        if value is not None and (type(value) is not int or value < 0):
            return '<p>积分：--</p>'
        value_text = "--" if value is None else str(value)
        stale_text = '<span class="tag warn">数据已过期</span>' if stale else ""
        checked_text = "--" if checked_at is None else self._safe_text(checked_at, 64)
        refresh = ""
        if cat_status is not None and getattr(cat_status, "configured", None) is True:
            refresh = '<form method="post" action="/console/integrations/cat/refresh"><button type="submit">刷新积分</button></form>'
        return f"<p>积分：{value_text} {stale_text}<small>最近检查：{checked_text}</small></p>{refresh}"

    def _enable_controls(
        self,
        statuses: Mapping[str, object],
        submission_enabled: bool | None,
    ) -> str:
        labels = {"yika": "YIKA", "cat": "CAT", "wecom": "企业微信"}
        controls: list[str] = []
        for kind in ("yika", "cat", "wecom"):
            status = statuses.get(kind)
            configured = status is not None and getattr(status, "configured", None) is True
            enabled = status is not None and getattr(status, "enabled", None) is True
            if not configured:
                controls.append(f'<p>{labels[kind]} <button type="button" disabled>未配置</button></p>')
                continue
            target = "false" if enabled else "true"
            command = "关闭" if enabled else "启用"
            controls.append(
                f'<form method="post" action="/console/integrations/{kind}/enabled" class="inline-form">'
                f'<input type="hidden" name="enabled" value="{target}"><span>{labels[kind]}</span>'
                f'<button type="submit">{command}</button></form>'
            )
        if submission_enabled is None:
            controls.append(
                '<p>客户 CDK 提交通道 '
                '<button type="button" disabled>状态不可用</button></p>'
            )
        else:
            target = "false" if submission_enabled else "true"
            command = "关闭" if submission_enabled else "开启"
            state = "已开启" if submission_enabled else "已关闭"
            controls.append(
                '<form method="post" action="/console/integrations/submission/enabled" '
                'class="inline-form">'
                f'<input type="hidden" name="enabled" value="{target}">'
                f'<span>客户 CDK 提交通道（{state}）</span>'
                f'<button type="submit">{command}</button></form>'
            )
        return '<div class="action-stack">' + "".join(controls) + "</div>"

    @staticmethod
    def _safe_text(value: object, maximum: int) -> str:
        if (
            type(value) is not str
            or not value
            or len(value) > maximum
            or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            or identifier_has_sensitive_shape(value)
        ):
            raise ValueError("unsafe display value")
        return html.escape(value, quote=True)

    @staticmethod
    def _one_time_value(value: object) -> str:
        if (
            type(value) is not str
            or not value
            or len(value) > 256
            or value != value.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise ValueError("invalid one-time value")
        return html.escape(value, quote=True)

    @classmethod
    def _positive_integer(cls, value: str, field: str) -> int:
        parsed = cls._integer(value, field)
        if parsed <= 0:
            raise ValidationError(field + "必须大于零")
        return parsed

    def _render_operations(self, query: Mapping[str, str]) -> ConsoleResponse:
        response = super()._render_operations(query)
        return self._replace_main_navigation(response, "yika-operations")

    def _render_shell(
        self,
        title: str,
        active: str,
        content: str,
        notice: str,
        *,
        auto_refresh: bool = False,
    ) -> ConsoleResponse:
        base_active = "yika" if active in ("yika", "yika-account", "yika-operations") else active
        response = super()._render_shell(
            title,
            base_active,
            content,
            notice,
            auto_refresh=auto_refresh,
        )
        nav_active = "yika-account" if active == "yika" else active
        return self._replace_main_navigation(response, nav_active)

    @classmethod
    def _replace_main_navigation(
        cls, response: ConsoleResponse, active: str
    ) -> ConsoleResponse:
        text = response.text
        start = text.index('<nav class="main-nav"')
        end = text.index("</nav>", start) + len("</nav>")
        links = (
            ("overview", "/console/overview", "概览"),
            ("orders", "/console/orders", "订单"),
            ("cdk", "/console/cdks", "CDK"),
            ("cards", "/console/cards", "卡池"),
            ("yika-account", "/console/yika/account", "YIKA 账户"),
            ("yika-operations", "/console/yika/operations", "YIKA 操作"),
            ("integrations", "/console/integrations", "集成配置"),
            ("cat-manual", "/console/cat/manual", "手动 CAT"),
        )
        anchors = "".join(
            '<a href="{}"{}>{}</a>'.format(
                path,
                ' aria-current="page" class="active"' if key == active else "",
                label,
            )
            for key, path, label in links
        )
        navigation = '<nav class="main-nav" aria-label="主导航">' + anchors + "</nav>"
        return cls._response(
            response.status,
            "text/html; charset=utf-8",
            text[:start] + navigation + text[end:],
        )

    @staticmethod
    def _exact_query(query: Mapping[str, str], allowed: set[str]) -> None:
        if not set(query).issubset(allowed):
            raise ValidationError("查询参数无效")

    @staticmethod
    def _orders_redirect(notice: str) -> ConsoleResponse:
        if notice not in ORDER_RESULTS:
            return MinimalCardPoolConsole._error(500, "订单操作结果无效")
        return MinimalCardPoolConsole._redirect(
            "/console/orders?" + urlencode({"notice": notice})
        )

    @staticmethod
    def _integration_redirect(result: str) -> ConsoleResponse:
        if result not in INTEGRATION_RESULTS:
            return MinimalCardPoolConsole._error(500, "集成配置结果无效")
        return MinimalCardPoolConsole._redirect(
            "/console/integrations?result=" + result
        )


UnifiedConsole = UnifiedConsoleController


__all__ = [
    "CdkReadPort",
    "DisabledCdkReadPort",
    "DisabledOrderActionPort",
    "DisabledOrderReadPort",
    "MANUAL_CAT_PLANS",
    "ORDER_FAILURE_CATEGORIES",
    "ORDER_RESULTS",
    "OrderActionPort",
    "OrderReadPort",
    "PLAN_LABELS",
    "SAFE_NOTICES",
    "UnifiedConsole",
    "UnifiedConsoleController",
]
