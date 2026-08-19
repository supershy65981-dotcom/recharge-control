"""Server-rendered Chinese console fragments for card pools and YIKA."""

from __future__ import annotations

import html
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Mapping, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from minimal_card_pool import (
    POOL_NAMES,
    POOL_PUBLIC,
    YIKA_OPERATION_STATUSES,
    YIKA_OPERATION_TYPES,
    CardRecord,
    ConflictError,
    MinimalCardPool,
    NotFoundError,
    ValidationError,
    YikaOperationRecord,
    identifier_has_sensitive_shape,
)


YIKA_OPERATION_LABELS = {
    "OPEN_CARD": "开卡",
    "RECHARGE": "充值",
    "REFUND": "退款",
    "FREEZE": "冻结",
    "UNFREEZE": "解冻",
    "LIMIT_UPDATE": "调整限额",
}
YIKA_STATUS_LABELS = {
    "QUEUED": "排队中",
    "PENDING": "处理中",
    "UNCERTAIN": "结果待确认",
    "MANUAL_REVIEW": "人工核对",
    "SUCCEEDED": "成功",
    "FAILED": "失败",
}
from minimal_integrations import DirectCardMaterial, DisabledYikaCardProvider
from minimal_yika import (
    MinimalYikaCoordinator,
    YikaError,
    YikaOperationRequest,
    YikaProviderDisabled,
)


TEMPLATE_PATH = (
    Path(__file__).resolve().parent
    / "templates"
    / "minimal_card_pool_console.html"
)
CARD_PAGE_SIZE = 20


@dataclass(frozen=True, slots=True)
class ConsoleResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")


class MinimalCardPoolConsole:
    """Pure management controller behind injected host security hooks."""

    def __init__(
        self,
        domain: MinimalCardPool,
        *,
        yika: MinimalYikaCoordinator | None = None,
        authorize: Callable[[object], bool] | None = None,
        verify_csrf: Callable[[object], bool] | None = None,
    ) -> None:
        self._domain = domain
        self._yika = yika or MinimalYikaCoordinator(
            domain, DisabledYikaCardProvider()
        )
        self._authorize = authorize
        self._verify_csrf = verify_csrf

    def handle(
        self,
        method: str,
        path: str,
        body: bytes | str = b"",
        *,
        host_context: object = None,
    ) -> ConsoleResponse:
        if type(method) is not str or type(path) is not str:
            return self._error(400, "请求无效")
        method = method.upper()
        if method not in ("GET", "POST"):
            return self._error(404, "页面不存在")
        if not self._host_authorized(host_context):
            return self._error(403, "需要控制台授权")
        if method == "POST" and not self._host_csrf_valid(host_context):
            return self._error(403, "CSRF 校验失败")
        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc or parsed.fragment:
            return self._error(404, "页面不存在")
        segments = parsed.path.split("/")

        if method == "GET":
            try:
                query = self._parse_query(parsed.query)
                return self._get(parsed.path, segments, query)
            except ValidationError as exc:
                return self._error(400, str(exc))
            except (YikaError, RuntimeError):
                return self._error(503, "YIKA 暂不可用")

        try:
            if parsed.path == "/console/cards/bulk-move":
                return self._post_bulk_move(body)
            fields = self._parse_form(body)
            return self._post(parsed.path, segments, fields)
        except ValidationError as exc:
            return self._error(400, str(exc))
        except NotFoundError as exc:
            return self._error(404, str(exc))
        except ConflictError as exc:
            return self._error(409, str(exc))
        except (YikaError, RuntimeError):
            return self._error(503, "YIKA 暂不可用")

    def _get(
        self,
        path: str,
        segments: list[str],
        query: Mapping[str, str],
    ) -> ConsoleResponse:
        if path == "/console":
            return self._redirect("/console/cards")
        if (
            len(segments) == 3
            and segments[:2] == ["", "console"]
            and segments[2] in POOL_NAMES
        ):
            return self._redirect(
                "/console/cards?" + urlencode({"pool": segments[2]})
            )
        if path == "/console/cards":
            return self._render_cards(query)
        if path == "/console/yika":
            return self._redirect("/console/yika/account")
        if path == "/console/yika/account":
            return self._render_account(query)
        if path == "/console/yika/operations":
            return self._render_operations(query)
        return self._error(404, "页面不存在")

    def _post(
        self,
        path: str,
        segments: list[str],
        fields: Mapping[str, str],
    ) -> ConsoleResponse:
        if (
            len(segments) == 5
            and segments[:3] == ["", "console", "pools"]
            and segments[4] == "minimum-balance"
        ):
            self._exact_fields(fields, {"minimum_balance_usd"})
            value = self._usd_minor(fields["minimum_balance_usd"], "余额下限")
            self._domain.set_minimum_balance(segments[3], value)
            return self._cards_redirect(segments[3], "余额下限已更新")

        if len(segments) == 5 and segments[:3] == ["", "console", "cards"]:
            card_id, action = segments[3], segments[4]
            if action == "limits":
                self._exact_fields(fields, {"use_limit", "failure_limit"})
                card = self._domain.set_limits(
                    card_id,
                    use_limit=self._optional_integer(fields["use_limit"], "使用上限"),
                    failure_limit=self._optional_integer(
                        fields["failure_limit"], "失败上限"
                    ),
                )
                return self._cards_redirect(card.pool_name, "本地上限已更新")
            if action == "enabled":
                self._exact_fields(fields, {"enabled"})
                card = self._domain.set_enabled(
                    card_id, self._form_boolean(fields["enabled"], "本地状态")
                )
                return self._cards_redirect(card.pool_name, "本地状态已更新")
            if action == "move":
                self._exact_fields(fields, {"expected_pool", "target_pool"})
                card = self._domain.move_card(
                    card_id,
                    fields["target_pool"],
                    expected_pool=fields["expected_pool"],
                )
                return self._cards_redirect(card.pool_name, "卡片分类已更新")

        if path == "/console/yika/cards/refresh":
            if fields:
                self._exact_fields(fields, {"pool"})
            pool_name = fields.get("pool", POOL_PUBLIC)
            if pool_name not in POOL_NAMES:
                raise ValidationError("卡池无效")
            try:
                synced = tuple(self._yika.sync_cards())
                balances = tuple(self._yika.refresh_all_active_balances())
            except YikaProviderDisabled:
                self._mark_all_balances_stale()
                return self._cards_failure(
                    pool_name,
                    "YIKA 凭据未配置或未启用，请先到集成配置保存并启用；"
                    "已保留旧数据并标记过期。",
                )
            except Exception:
                self._mark_all_balances_stale()
                return self._cards_failure(
                    pool_name,
                    "YIKA 刷新失败，已保留最近一次成功数据并标记过期。",
                )
            refreshed_count = sum(
                getattr(result, "status", None) == "OK" for result in balances
            )
            failed_count = len(balances) - refreshed_count
            if failed_count and not refreshed_count:
                return self._cards_failure(
                    pool_name,
                    f"YIKA 卡列表已同步 {len(synced)} 张，但 ACTIVE 余额刷新全部失败；"
                    "已保留最近一次成功数据并标记过期。",
                )
            if failed_count:
                return self._cards_redirect(
                    pool_name,
                    f"YIKA 卡片刷新部分完成：同步 {len(synced)} 张，"
                    f"ACTIVE 余额成功 {refreshed_count} 张、失败 {failed_count} 张；"
                    "失败卡已保留最近一次成功数据并标记过期。",
                )
            return self._cards_redirect(
                pool_name,
                f"YIKA 卡片刷新完成：同步 {len(synced)} 张，"
                f"ACTIVE 余额成功 {refreshed_count} 张。",
            )

        if (
            len(segments) == 6
            and segments[:3] == ["", "console", "yika"]
            and segments[3] == "cards"
            and segments[5] == "refresh"
        ):
            self._exact_fields(fields, set())
            card = self._domain.get_card(segments[4])
            try:
                self._yika.refresh_card_detail(card.card_id)
            except YikaProviderDisabled:
                self._mark_balance_stale(card.card_id)
                return self._cards_failure(
                    card.pool_name,
                    "YIKA 凭据未配置或未启用，请先到集成配置保存并启用；"
                    "已保留旧数据并标记过期。",
                )
            except Exception:
                self._mark_balance_stale(card.card_id)
                return self._cards_failure(
                    card.pool_name,
                    "YIKA 刷新失败，已保留最近一次成功数据并标记过期。",
                )
            return self._cards_redirect(card.pool_name, "卡片数据已刷新")

        if path == "/console/yika/operations/open":
            self._exact_fields(
                fields,
                {
                    "quantity",
                    "card_bin_code",
                    "amount_usd",
                    "card_alias",
                    "cardholder_first_name",
                    "cardholder_last_name",
                },
            )
            try:
                quantity = self._positive_integer(fields["quantity"], "开卡数量")
                amount_minor = self._optional_usd_minor(
                    fields["amount_usd"], "初始金额"
                )
                if quantity > 100:
                    raise ValidationError("开卡数量过大")
                requests = tuple(
                    YikaOperationRequest(
                        "OPEN_CARD",
                        self._yika.new_idempotency_key(),
                        amount_minor=amount_minor,
                        card_bin_code=fields["card_bin_code"],
                        card_alias=fields["card_alias"],
                        cardholder_first_name=fields["cardholder_first_name"],
                        cardholder_last_name=fields["cardholder_last_name"],
                    )
                    for _index in range(quantity)
                )
            except ValidationError:
                return self._account_failure(
                    "批量开卡未提交：请检查字段，开卡数量必须为 1–100。",
                    status=400,
                )
            try:
                operations = self._yika.queue_open_batch(requests)
            except YikaProviderDisabled:
                return self._account_failure(
                    "YIKA 真实操作当前关闭；本次开卡请求未加入队列。",
                    status=503,
                )
            except (ValidationError, ConflictError):
                return self._account_failure(
                    "批量开卡未加入队列；请检查表单或刷新后重试。",
                    status=409,
                )
            except Exception:
                return self._account_failure(
                    "批量开卡入队结果无法确认；请打开操作记录核对，不要重复提交。",
                    status=503,
                )
            if len(operations) != quantity:
                return self._account_failure(
                    "批量开卡入队结果无法确认，请到操作记录核对。",
                    status=503,
                )
            return self._redirect(
                "/console/yika/operations?"
                + urlencode(
                    {
                        "notice": "已加入开卡队列",
                        "queued": str(quantity),
                    }
                )
            )

        if (
            len(segments) == 6
            and segments[:3] == ["", "console", "yika"]
            and segments[3] == "cards"
        ):
            try:
                return self._post_card_operation(segments[4], segments[5], fields)
            except (ValidationError, NotFoundError, ConflictError):
                raise
            except (YikaError, RuntimeError):
                try:
                    pool_name = self._domain.get_card(segments[4]).pool_name
                except Exception:
                    pool_name = POOL_PUBLIC
                return self._cards_failure(
                    pool_name,
                    "YIKA 操作暂不可用；请到操作记录核对，页面不会人工改写供应方结果。",
                    status=503,
                )

        if (
            len(segments) == 6
            and segments[:4] == ["", "console", "yika", "operations"]
            and segments[5] == "query"
        ):
            self._exact_fields(fields, set())
            try:
                operation = self._yika.query_latest(segments[4])
            except (YikaError, RuntimeError):
                return self._operations_failure(
                    "暂时无法查询供应方最新状态；请刷新核对，页面不会人工改写结果。"
                )
            return self._operation_redirect(operation, "已查询供应方最新状态")

        if path == "/console/yika/fee-quote":
            return self._fee_quote(fields)
        raise NotFoundError("页面不存在")

    def _post_bulk_move(self, body: bytes | str) -> ConsoleResponse:
        fields, card_ids = self._parse_bulk_move_form(body)
        expected_pool = fields["expected_pool"]
        target_pool = fields["target_pool"]
        if expected_pool not in POOL_NAMES or target_pool not in POOL_NAMES:
            raise ValidationError("卡池无效")
        if expected_pool == target_pool:
            return self._cards_failure(
                expected_pool,
                "批量分类未执行：目标分类不能与当前分类相同。",
                status=400,
            )
        if not card_ids:
            return self._cards_failure(
                expected_pool,
                "批量分类未执行：请至少选择一张空闲卡。",
                status=400,
            )
        try:
            moved = self._domain.move_cards(
                card_ids,
                target_pool,
                expected_pool=expected_pool,
            )
        except (ValidationError, NotFoundError, ConflictError):
            return self._cards_failure(
                expected_pool,
                "批量分类未执行；所选卡片已全部保持原分类，请刷新后重试。",
                status=409,
            )
        except Exception:
            return self._cards_failure(
                expected_pool,
                "批量分类结果暂无法确认；请刷新页面核对。",
                status=503,
            )
        if len(moved) != len(card_ids):
            return self._cards_failure(
                expected_pool,
                "批量分类结果无法确认，请刷新页面核对。",
                status=503,
            )
        return self._cards_redirect(
            target_pool,
            f"批量分类已完成：{len(moved)} 张卡已移动到"
            f"{self._pool_label(target_pool)}；分类不会自动启用",
        )

    def _post_card_operation(
        self,
        card_id: str,
        action: str,
        fields: Mapping[str, str],
    ) -> ConsoleResponse:
        try:
            card = self._domain.get_card(card_id)
        except NotFoundError as exc:
            if identifier_has_sensitive_shape(card_id):
                raise ValidationError("card identifier is invalid") from exc
            raise
        if card.occupied:
            raise ConflictError("占用中的卡只允许查看和刷新")
        common = {"idempotency_key"}
        if action in ("recharge", "refund"):
            self._exact_fields(fields, common | {"amount_usd"})
            operation_type = "RECHARGE" if action == "recharge" else "REFUND"
            request = YikaOperationRequest(
                operation_type,
                fields["idempotency_key"],
                card_id=card_id,
                amount_minor=self._usd_minor(fields["amount_usd"], "金额"),
            )
        elif action in ("freeze", "unfreeze"):
            self._exact_fields(fields, common)
            request = YikaOperationRequest(
                "FREEZE" if action == "freeze" else "UNFREEZE",
                fields["idempotency_key"],
                card_id=card_id,
            )
        elif action == "limit-update":
            self._exact_fields(
                fields,
                common
                | {
                    "per_transaction_limit_usd",
                    "daily_limit_usd",
                    "monthly_limit_usd",
                },
            )
            request = YikaOperationRequest(
                "LIMIT_UPDATE",
                fields["idempotency_key"],
                card_id=card_id,
                per_transaction_limit_minor=self._usd_minor(
                    fields["per_transaction_limit_usd"], "单笔限额"
                ),
                daily_limit_minor=self._usd_minor(
                    fields["daily_limit_usd"], "每日限额"
                ),
                monthly_limit_minor=self._usd_minor(
                    fields["monthly_limit_usd"], "每月限额"
                ),
            )
        else:
            raise NotFoundError("页面不存在")
        return self._operation_redirect(self._yika.submit(request), "YIKA 操作已提交")

    def _fee_quote(self, fields: Mapping[str, str]) -> ConsoleResponse:
        operation_type = fields.get("operation_type")
        if operation_type == "OPEN_CARD":
            self._exact_fields(
                fields, {"operation_type", "card_bin_code", "amount_usd"}
            )
            quote_result = self._yika.quote_fee(
                operation_type,
                fields["card_bin_code"],
                self._usd_minor(fields["amount_usd"], "金额"),
            )
        elif operation_type in ("RECHARGE", "REFUND"):
            self._exact_fields(fields, {"operation_type", "card_id", "amount_usd"})
            quote_result = self._yika.quote_card_fee(
                operation_type,
                fields["card_id"],
                self._usd_minor(fields["amount_usd"], "金额"),
            )
        else:
            raise ValidationError("费用类型无效")
        payload = json.dumps(
            {
                "ok": True,
                "total_fee_usd": self._usd_text(quote_result.total_fee_minor),
                "account_fee_usd": self._usd_text(quote_result.account_fee_minor),
                "card_fee_usd": self._usd_text(quote_result.card_fee_minor),
            },
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return self._response(200, "application/json; charset=utf-8", payload)

    def _render_cards(self, query: Mapping[str, str]) -> ConsoleResponse:
        pool_name = query.get("pool", POOL_PUBLIC)
        if pool_name not in POOL_NAMES:
            raise ValidationError("卡池无效")
        page_number = self._positive_integer(query.get("page", "1"), "页码")
        detail_card_id = query.get("detail", "")
        detail_card: CardRecord | None = None
        detail_material: DirectCardMaterial | None = None
        detail_notice = ""
        if detail_card_id:
            try:
                detail_card = self._domain.get_card(detail_card_id)
            except NotFoundError as exc:
                raise ValidationError("详情卡片不存在") from exc
            if detail_card.pool_name != pool_name:
                raise ValidationError("详情卡片不属于当前卡池")
            if detail_card.yika_status != "ACTIVE":
                raise ValidationError("仅可查看 ACTIVE 卡片")
            try:
                self._yika.refresh_card_detail(detail_card.card_id)
            except YikaProviderDisabled:
                self._mark_balance_stale(detail_card.card_id)
                detail_notice = (
                    '<p class="state-warning">YIKA 凭据未配置或未启用；'
                    '显示最近一次成功数据并标记过期</p>'
                )
            except Exception:
                self._mark_balance_stale(detail_card.card_id)
                detail_notice = (
                    '<p class="state-warning">刷新失败，显示最近一次成功数据并标记过期</p>'
                )
            detail_card = self._domain.get_card(detail_card_id)
            if detail_card.yika_status != "ACTIVE":
                detail_notice += (
                    '<p class="state-warning">卡片已不再是 ACTIVE 状态，已停止展示</p>'
                )
                detail_card = None
            else:
                try:
                    detail_material = self._yika.card_material(detail_card.card_id)
                except Exception:
                    detail_notice += (
                        '<p class="state-warning">完整卡号资料当前不可用</p>'
                    )

        filtered_cards = self._filtered_cards(pool_name, query)
        active_count = sum(
            card.yika_status == "ACTIVE"
            for card in self._domain.list_cards(pool_name)
        )
        page_count = max(
            1, (len(filtered_cards) + CARD_PAGE_SIZE - 1) // CARD_PAGE_SIZE
        )
        if page_number > page_count:
            raise ValidationError("页码超出范围")
        page_start = (page_number - 1) * CARD_PAGE_SIZE
        cards = filtered_cards[page_start : page_start + CARD_PAGE_SIZE]
        pool = next(item for item in self._domain.list_pools() if item.pool_name == pool_name)
        bulk_targets = '<option value="" selected>请选择</option>' + "".join(
            f'<option value="{name}">{html.escape(self._pool_label(name))}</option>'
            for name in POOL_NAMES
            if name != pool_name
        )
        has_movable_cards = any(not card.occupied for card in cards)
        floor = '<span class="muted">公共池不设余额下限</span>'
        if pool_name != POOL_PUBLIC:
            floor = (
                f'<form method="post" action="/console/pools/{pool_name}/minimum-balance" '
                'class="inline-form">'
                f'<label>余额下限（USD）<input name="minimum_balance_usd" type="number" '
                f'min="0" step="0.01" required value="{self._usd_text(pool.minimum_balance_minor)}"></label>'
                '<button type="submit">保存下限</button></form>'
            )
        content = f"""
<section class="page-head">
  <div><h1>卡池</h1><p>ACTIVE 共 {active_count} 张，当前筛选 {len(filtered_cards)} 张，订单可用/可分类空闲卡 {pool.eligible_count} 张</p></div>
  <form method="post" action="/console/yika/cards/refresh" class="inline-form">
    <input type="hidden" name="pool" value="{html.escape(pool_name, quote=True)}">
    <button type="submit">刷新 YIKA 卡片</button>
    <span class="refresh-note">按需同步一次卡列表，并刷新全部 ACTIVE 卡的 availableBalance；非 ACTIVE 卡不请求余额。</span>
  </form>
</section>
{detail_notice}
<nav class="tabs" aria-label="卡池分类">{self._pool_tabs(pool_name)}</nav>
<section class="toolbar">
  <form method="get" action="/console/cards" class="filter-grid">
    <input type="hidden" name="pool" value="{html.escape(pool_name, quote=True)}">
    <label>卡 ID<input name="q" value="{html.escape(query.get('q', ''), quote=True)}"></label>
    {self._select('enabled', query.get('enabled', ''), ('', 'true', 'false'), ('全部本地状态', '已启用', '已禁用'))}
    {self._select('occupied', query.get('occupied', ''), ('', 'true', 'false'), ('全部占用状态', '占用中', '空闲'))}
    {self._select('freshness', query.get('freshness', ''), ('', 'fresh', 'stale'), ('全部余额状态', '新鲜', '过期'))}
    <button type="submit">筛选</button>
  </form>
  <div>{floor}</div>
</section>
<form method="post" action="/console/cards/bulk-move" data-bulk-card-form>
  <input type="hidden" name="expected_pool" value="{html.escape(pool_name, quote=True)}">
  <section class="bulk-actions" aria-label="批量分类">
    <label class="check-label"><input type="checkbox" data-select-all-cards{' disabled' if not has_movable_cards else ''}>全选本页</label>
    <label>批量分类到<select name="target_pool" required>{bulk_targets}</select></label>
    <button type="submit" data-bulk-move-submit disabled>移动已选卡片</button>
    <span class="muted">单次全成全退；分类不会自动启用。</span>
  </section>
  <div class="table-scroll"><table><thead><tr>
    <th class="select-cell"><span class="sr-only">选择</span></th>
    <th>卡 ID</th><th>YIKA / 本地</th><th>availableBalance</th><th>余额新鲜度</th>
    <th class="optional-mobile">次数</th><th class="optional-mobile">占用</th>
    <th class="optional-mobile">分类</th><th>查看</th>
  </tr></thead><tbody>{self._card_rows(cards, query, page_number)}</tbody></table></div>
</form>
{self._card_pagination(query, page_number, page_count, len(filtered_cards))}
{self._card_detail_drawer(detail_card, detail_material, query, page_number)}
"""
        return self._render_shell("卡池", "cards", content, query.get("notice", ""))

    def _render_account(self, query: Mapping[str, str]) -> ConsoleResponse:
        balance_html = '<p class="state-warning">YIKA 账户余额当前不可用</p>'
        ledger_html = '<p class="state-warning">YIKA 账户流水当前不可用</p>'
        try:
            balance = self._yika.account_balance()
            balance_html = f"""
<dl class="metrics">
  <div><dt>账户余额（USD）</dt><dd>{self._money(balance.balance_minor)}</dd></div>
  <div><dt>可用余额（USD）</dt><dd>{self._money(balance.available_balance_minor)}</dd></div>
  <div><dt>冻结余额（USD）</dt><dd>{self._money(balance.frozen_balance_minor)}</dd></div>
  <div><dt>更新时间</dt><dd>{html.escape(balance.updated_at)}</dd></div>
</dl>"""
        except Exception:
            pass
        try:
            ledger = self._yika.account_ledger()
            ledger_html = self._ledger_rows(ledger)
        except Exception:
            pass
        content = f"""
<section class="page-head"><div><h1>YIKA</h1><p>单一 USD 账户</p></div><a class="button-link" href="/console/yika/account">刷新</a></section>
<nav class="tabs" aria-label="YIKA 视图"><a href="/console/yika/account" class="active" aria-current="page">账户与开卡</a><a href="/console/yika/operations">操作记录</a></nav>
{balance_html}
<section class="split-band">
  <div><h2>账户流水</h2>{ledger_html}</div>
  <details open><summary>批量开卡</summary>
    <form method="post" action="/console/yika/operations/open" class="form-grid fee-form" data-fee-form data-operation="OPEN_CARD">
      <label>开卡数量<input name="quantity" type="number" min="1" max="100" value="1" required></label>
      <label>BIN 编码<input name="card_bin_code" maxlength="32" required></label>
      <label>初始金额（USD，可选）<input name="amount_usd" type="number" min="0" step="0.01"></label>
      <output class="fee-output" data-fee-output>--</output>
      <label>卡片别名<input name="card_alias" maxlength="128" value="Managed card" required></label>
      <label>持卡人名<input name="cardholder_first_name" maxlength="128"></label>
      <label>持卡人姓<input name="cardholder_last_name" maxlength="128"></label>
      <button type="submit">提交批量开卡</button>
      <p class="muted form-note">每次 1–100 张；请求只进入现有单执行循环，页面不会同步调用供应方。</p>
    </form>
  </details>
</section>"""
        return self._render_shell(
            "YIKA", "yika-account", content, query.get("notice", "")
        )

    def _render_operations(self, query: Mapping[str, str]) -> ConsoleResponse:
        notice = query.get("notice", "")
        queued = query.get("queued", "")
        if queued:
            if notice != "已加入开卡队列":
                raise ValidationError("操作提示无效")
            queued_count = self._positive_integer(queued, "入队数量")
            if queued_count > 100:
                raise ValidationError("操作提示无效")
            notice = f"已加入开卡队列 {queued_count} 项"
        status = query.get("status", "")
        if status and status not in YIKA_OPERATION_STATUSES:
            raise ValidationError("操作状态无效")
        operation_type = query.get("operation_type", "")
        if operation_type and operation_type not in YIKA_OPERATION_TYPES:
            raise ValidationError("操作类型无效")
        needle = query.get("q", "")
        if identifier_has_sensitive_shape(needle):
            raise ValidationError("操作查询无效")
        operations = self._domain.list_yika_operations(status or None)
        operations = [
            operation
            for operation in operations
            if (not operation_type or operation.operation_type == operation_type)
            and (
                not needle
                or needle in operation.operation_id
                or (operation.card_id is not None and needle in operation.card_id)
            )
        ]
        content = f"""
<section class="page-head"><div><h1>YIKA</h1><p>供应方结果不可人工改写</p></div></section>
<nav class="tabs" aria-label="YIKA 视图"><a href="/console/yika/account">账户与开卡</a><a href="/console/yika/operations" class="active" aria-current="page">操作记录</a></nav>
<form method="get" action="/console/yika/operations" class="toolbar compact-filter">
  <label>操作号 / 卡 ID<input name="q" value="{html.escape(needle, quote=True)}"></label>
  {self._select('operation_type', operation_type, ('', *YIKA_OPERATION_TYPES), ('全部类型', *(YIKA_OPERATION_LABELS[item] for item in YIKA_OPERATION_TYPES)))}
  {self._select('status', status, ('', *YIKA_OPERATION_STATUSES), ('全部状态', *(YIKA_STATUS_LABELS[item] for item in YIKA_OPERATION_STATUSES)))}
  <button type="submit">筛选</button>
</form>
<div class="table-scroll"><table><thead><tr>
  <th>操作号</th><th>卡片</th><th>类型</th><th>金额</th><th>状态</th>
  <th class="optional-mobile">尝试</th><th class="optional-mobile">时间</th><th>查看</th>
</tr></thead><tbody>{self._operation_rows(operations)}</tbody></table></div>
"""
        return self._render_shell("YIKA", "yika-operations", content, notice)

    def _filtered_cards(
        self, pool_name: str, query: Mapping[str, str]
    ) -> list[CardRecord]:
        cards = self._domain.list_cards(pool_name)
        needle = query.get("q", "")
        if identifier_has_sensitive_shape(needle):
            raise ValidationError("card search is invalid")
        enabled = query.get("enabled", "")
        occupied = query.get("occupied", "")
        freshness = query.get("freshness", "")
        if enabled not in ("", "true", "false"):
            raise ValidationError("本地状态筛选无效")
        if "yika_status" in query:
            raise ValidationError("卡池仅显示 ACTIVE 卡片")
        if occupied not in ("", "true", "false"):
            raise ValidationError("占用筛选无效")
        if freshness not in ("", "fresh", "stale"):
            raise ValidationError("余额状态筛选无效")
        return [
            card
            for card in cards
            if card.yika_status == "ACTIVE"
            and (not needle or needle in card.card_id)
            and (not enabled or card.enabled is (enabled == "true"))
            and (not occupied or card.occupied is (occupied == "true"))
            and (
                not freshness
                or card.balance_fresh is (freshness == "fresh")
            )
        ]

    def _card_rows(
        self,
        cards: list[CardRecord],
        query: Mapping[str, str],
        page_number: int,
    ) -> str:
        if not cards:
            return '<tr><td colspan="9" class="empty">没有符合条件的卡片</td></tr>'
        return "\n".join(
            self._card_row(card, query, page_number) for card in cards
        )

    def _card_row(
        self,
        card: CardRecord,
        query: Mapping[str, str],
        page_number: int,
    ) -> str:
        card_id = html.escape(card.card_id, quote=True)
        stale = "新鲜" if card.balance_fresh else "数据已过期"
        last_success = (
            card.balance_checked_at
            or card.ledger_updated_at
            or "从未成功刷新"
        )
        balance = (
            "--"
            if card.available_balance_minor is None
            else self._money(card.available_balance_minor)
        )
        detail_url = self._cards_url(
            query,
            page_number=page_number,
            detail_card_id=card.card_id,
        )
        return f"""
<tr>
  <td class="select-cell"><input type="checkbox" name="card_ids" value="{card_id}" data-card-select aria-label="选择卡片 {card_id}"{' disabled' if card.occupied else ''}></td>
  <td><code>{card_id}</code></td>
  <td><span class="tag">{html.escape(card.yika_status)}</span><br><span class="tag {'ok' if card.enabled else 'neutral'}">{'本地启用' if card.enabled else '本地禁用'}</span></td>
  <td>{balance}</td>
  <td><span class="tag {'ok' if card.balance_fresh else 'warn'}">{stale}</span><small>最近成功数据：{html.escape(last_success)}</small></td>
  <td class="optional-mobile">{card.success_count} / {card.failure_count} / {card.total_use_count}</td>
  <td class="optional-mobile">{'占用中' if card.occupied else '空闲'}</td>
  <td class="optional-mobile">{html.escape(card.pool_name)}</td>
  <td><a href="{html.escape(detail_url, quote=True)}">查看详情</a></td>
</tr>"""

    @staticmethod
    def _cards_url(
        query: Mapping[str, str],
        *,
        page_number: int,
        detail_card_id: str = "",
    ) -> str:
        parameters = {"pool": query.get("pool", POOL_PUBLIC)}
        for name in ("q", "enabled", "occupied", "freshness"):
            value = query.get(name, "")
            if value:
                parameters[name] = value
        parameters["page"] = str(page_number)
        if detail_card_id:
            parameters["detail"] = detail_card_id
        return "/console/cards?" + urlencode(parameters)

    def _card_pagination(
        self,
        query: Mapping[str, str],
        page_number: int,
        page_count: int,
        total_count: int,
    ) -> str:
        previous = (
            '<span class="button-link disabled" aria-disabled="true">上一页</span>'
            if page_number == 1
            else '<a class="button-link" href="{}">上一页</a>'.format(
                html.escape(
                    self._cards_url(query, page_number=page_number - 1),
                    quote=True,
                )
            )
        )
        following = (
            '<span class="button-link disabled" aria-disabled="true">下一页</span>'
            if page_number == page_count
            else '<a class="button-link" href="{}">下一页</a>'.format(
                html.escape(
                    self._cards_url(query, page_number=page_number + 1),
                    quote=True,
                )
            )
        )
        return (
            '<nav class="pagination" aria-label="卡片分页">'
            + previous
            + f"<span>第 {page_number} / {page_count} 页，共 {total_count} 张 ACTIVE 卡</span>"
            + following
            + "</nav>"
        )

    def _card_detail_drawer(
        self,
        card: CardRecord | None,
        material: DirectCardMaterial | None,
        query: Mapping[str, str],
        page_number: int,
    ) -> str:
        if card is None:
            return ""
        card_id = html.escape(card.card_id, quote=True)
        close_url = self._cards_url(query, page_number=page_number)
        sensitive_html = '<p class="muted">完整卡号资料暂不可用</p>'
        if material is not None:
            sensitive_html = (
                '<dl class="sensitive-card-material">'
                '<dt>完整卡号</dt><dd><code>'
                + html.escape(material.card_number)
                + "</code></dd><dt>有效期</dt><dd>"
                + f"{material.exp_month:02d}/{material.exp_year % 100:02d}"
                + "</dd></dl>"
            )
        try:
            provider_limits = self._yika.card_limits(card.card_id)
            provider_limits_html = (
                "<dl><dt>YIKA 单笔限额</dt><dd>"
                + self._money(provider_limits.per_transaction_limit_minor)
                + "</dd><dt>YIKA 每日限额</dt><dd>"
                + self._money(provider_limits.daily_limit_minor)
                + "</dd><dt>YIKA 每月限额</dt><dd>"
                + self._money(provider_limits.monthly_limit_minor)
                + "</dd></dl>"
            )
        except Exception:
            provider_limits_html = '<p class="muted">YIKA 限额暂不可用</p>'
        actions = (
            '<p class="muted">占用中，仅可刷新</p>'
            if card.occupied
            else self._card_actions(card)
        )
        return f"""
<a class="drawer-backdrop" href="{html.escape(close_url, quote=True)}" aria-label="关闭卡片详情"></a>
<section class="side-drawer" role="dialog" aria-modal="true" aria-labelledby="card-detail-title" data-drawer-open>
  <header class="drawer-head">
    <div><h2 id="card-detail-title">卡片详情</h2><code>{card_id}</code></div>
    <a class="drawer-close" href="{html.escape(close_url, quote=True)}" aria-label="关闭卡片详情" title="关闭">&times;</a>
  </header>
  <div class="drawer-content">
    {sensitive_html}
    <dl><dt>总余额</dt><dd>{self._money(card.balance_minor)}</dd><dt>冻结余额</dt><dd>{self._money(card.frozen_balance_minor)}</dd><dt>Ledger</dt><dd>{html.escape(card.ledger_updated_at or '--')}</dd></dl>
    {provider_limits_html}
    <form method="post" action="/console/yika/cards/{card_id}/refresh"><button type="submit">刷新详情</button></form>
    {actions}
  </div>
</section>"""

    def _card_actions(self, card: CardRecord) -> str:
        card_id = html.escape(card.card_id, quote=True)
        key = self._yika.new_idempotency_key
        target_options = '<option value="" selected>请选择</option>' + "".join(
            f'<option value="{name}">{self._pool_label(name)}</option>'
            for name in POOL_NAMES
            if name != card.pool_name
        )
        return f"""
<div class="action-stack">
  <form method="post" action="/console/cards/{card_id}/enabled" class="inline-form"><input type="hidden" name="enabled" value="{'false' if card.enabled else 'true'}"><button type="submit">{'本地禁用' if card.enabled else '本地启用'}</button></form>
  <form method="post" action="/console/cards/{card_id}/move" class="inline-form" data-card-move-form><input type="hidden" name="expected_pool" value="{html.escape(card.pool_name, quote=True)}"><select name="target_pool" required>{target_options}</select><button type="submit" disabled>移动</button></form>
  <form method="post" action="/console/cards/{card_id}/limits" class="form-grid"><label>使用上限<input name="use_limit" type="number" min="0" value="{'' if card.use_limit is None else card.use_limit}"></label><label>失败上限<input name="failure_limit" type="number" min="0" value="{'' if card.failure_limit is None else card.failure_limit}"></label><button type="submit">保存本地上限</button></form>
  <form method="post" action="/console/yika/cards/{card_id}/recharge" class="inline-form fee-form" data-fee-form data-operation="RECHARGE" data-card-id="{card_id}"><input type="hidden" name="idempotency_key" value="{key()}"><input name="amount_usd" type="number" min="0" step="0.01" placeholder="充值 USD" aria-label="充值金额（USD）" required><output class="fee-output" data-fee-output>--</output><button type="submit">充值</button></form>
  <form method="post" action="/console/yika/cards/{card_id}/refund" class="inline-form fee-form" data-fee-form data-operation="REFUND" data-card-id="{card_id}"><input type="hidden" name="idempotency_key" value="{key()}"><input name="amount_usd" type="number" min="0" step="0.01" placeholder="退款 USD" aria-label="退款金额（USD）" required><output class="fee-output" data-fee-output>--</output><button type="submit">退款</button></form>
  <form method="post" action="/console/yika/cards/{card_id}/freeze"><input type="hidden" name="idempotency_key" value="{key()}"><button type="submit">冻结</button></form>
  <form method="post" action="/console/yika/cards/{card_id}/unfreeze"><input type="hidden" name="idempotency_key" value="{key()}"><button type="submit">解冻</button></form>
  <form method="post" action="/console/yika/cards/{card_id}/limit-update" class="form-grid"><input type="hidden" name="idempotency_key" value="{key()}"><label>单笔限额（USD）<input name="per_transaction_limit_usd" type="number" min="0" step="0.01" required></label><label>每日限额（USD）<input name="daily_limit_usd" type="number" min="0" step="0.01" required></label><label>每月限额（USD）<input name="monthly_limit_usd" type="number" min="0" step="0.01" required></label><button type="submit">调整 YIKA 限额</button></form>
</div>"""

    def _operation_rows(self, operations: list[YikaOperationRecord]) -> str:
        if not operations:
            return '<tr><td colspan="8" class="empty">暂无操作记录</td></tr>'
        return "\n".join(self._operation_row(item) for item in operations)

    def _operation_row(self, operation: YikaOperationRecord) -> str:
        operation_id = html.escape(operation.operation_id, quote=True)
        query_button = ""
        if operation.status in ("PENDING", "UNCERTAIN", "MANUAL_REVIEW"):
            query_button = f'<form method="post" action="/console/yika/operations/{operation_id}/query"><button type="submit">查询最新状态</button></form>'
        amount = "--" if operation.amount_minor is None else self._money(operation.amount_minor)
        operation_label = YIKA_OPERATION_LABELS[operation.operation_type]
        status_label = YIKA_STATUS_LABELS[operation.status]
        return f"""
<tr><td><code>{operation_id}</code></td><td>{html.escape(operation.card_id or '待生成')}</td>
<td>{html.escape(operation_label)}<small>{html.escape(operation.operation_type)}</small></td><td>{amount}</td><td><span class="tag">{html.escape(status_label)}</span><small>{html.escape(operation.status)}</small></td>
<td class="optional-mobile">{operation.attempt_count}</td><td class="optional-mobile">{html.escape(operation.updated_at)}</td>
<td><details><summary>详情</summary><div class="drawer-body"><dl><dt>供应方订单</dt><dd>{html.escape(operation.provider_order_id or '--')}</dd><dt>供应方请求</dt><dd>{html.escape(operation.provider_request_id or '--')}</dd><dt>受理时间</dt><dd>{html.escape(operation.accepted_at or '--')}</dd></dl>{query_button}</div></details></td></tr>"""

    def _ledger_rows(self, entries: object) -> str:
        if not entries:
            return '<p class="muted">暂无流水</p>'
        rows = "".join(
            f'<tr><td>{html.escape(entry.updated_at)}</td><td>{self._money(entry.balance_minor)}</td><td>{self._money(entry.frozen_balance_minor)}</td><td>{self._money(entry.available_balance_minor)}</td></tr>'
            for entry in entries
        )
        return f'<div class="table-scroll"><table><thead><tr><th>时间</th><th>总余额</th><th>冻结余额</th><th>可用余额</th></tr></thead><tbody>{rows}</tbody></table></div>'

    def _render_shell(
        self,
        title: str,
        active: str,
        content: str,
        notice: str,
        *,
        auto_refresh: bool = False,
    ) -> ConsoleResponse:
        # Kept as a compatibility-only argument for the unified controller.
        # Automatic document reload is intentionally disabled for every page.
        if type(auto_refresh) is not bool:
            raise ValidationError("page refresh setting is invalid")
        if identifier_has_sensitive_shape(notice):
            raise ValidationError("notice is invalid")
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        replacements = {
            "{{PAGE_TITLE}}": html.escape(title),
            "{{CONTENT}}": content,
            "{{NOTICE}}": (
                f'<div class="notice" role="status">{html.escape(notice)}</div>'
                if notice
                else ""
            ),
        }
        for key in (
            "overview",
            "orders",
            "cdk",
            "cards",
            "yika-account",
            "yika-operations",
            "integrations",
            "cat-manual",
        ):
            replacements[f"{{{{ACTIVE_{key.upper().replace('-', '_')}}}}}"] = (
                ' aria-current="page" class="active"' if key == active else ""
            )
        for marker, value in replacements.items():
            template = template.replace(marker, value)
        return self._response(200, "text/html; charset=utf-8", template)

    @staticmethod
    def _pool_tabs(active: str) -> str:
        active_attributes = ' class="active" aria-current="page"'
        return "".join(
            f'<a href="/console/cards?pool={name}"{active_attributes if name == active else ""}>{MinimalCardPoolConsole._pool_label(name)}</a>'
            for name in POOL_NAMES
        )

    @staticmethod
    def _pool_label(pool_name: str) -> str:
        return {
            "public": "公共池",
            "plus": "Plus",
            "pro_5x": "Pro 5x",
            "pro_20x": "Pro 20x",
        }[pool_name]

    @staticmethod
    def _select(
        name: str,
        selected: str,
        values: tuple[str, ...],
        labels: tuple[str, ...],
    ) -> str:
        options = "".join(
            f'<option value="{html.escape(value, quote=True)}"{(" selected" if value == selected else "")}>{html.escape(label)}</option>'
            for value, label in zip(values, labels, strict=True)
        )
        return f'<label><span class="sr-only">{html.escape(name)}</span><select name="{html.escape(name, quote=True)}">{options}</select></label>'

    def _operation_redirect(
        self, operation: YikaOperationRecord, notice: str
    ) -> ConsoleResponse:
        return self._redirect(
            "/console/yika/operations?"
            + urlencode({"notice": notice, "status": operation.status})
        )

    def _cards_redirect(self, pool_name: str, notice: str) -> ConsoleResponse:
        return self._redirect(
            "/console/cards?" + urlencode({"pool": pool_name, "notice": notice})
        )

    def _cards_failure(
        self, pool_name: str, notice: str, *, status: int = 503
    ) -> ConsoleResponse:
        page = self._render_cards({"pool": pool_name, "notice": notice})
        return ConsoleResponse(status, page.headers, page.body)

    def _account_failure(self, notice: str, *, status: int) -> ConsoleResponse:
        page = self._render_account({"notice": notice})
        return ConsoleResponse(status, page.headers, page.body)

    def _operations_failure(self, notice: str, *, status: int = 503) -> ConsoleResponse:
        page = self._render_operations({"notice": notice})
        return ConsoleResponse(status, page.headers, page.body)

    def _mark_all_balances_stale(self) -> None:
        try:
            cards = self._domain.list_all_cards()
        except Exception:
            return
        for card in cards:
            self._mark_balance_stale(card.card_id)

    def _mark_balance_stale(self, card_id: str) -> None:
        try:
            self._domain.mark_balance_stale(card_id)
        except Exception:
            pass

    def _host_authorized(self, host_context: object) -> bool:
        if self._authorize is None:
            return False
        try:
            return self._authorize(host_context) is True
        except Exception:
            return False

    def _host_csrf_valid(self, host_context: object) -> bool:
        if self._verify_csrf is None:
            return False
        try:
            return self._verify_csrf(host_context) is True
        except Exception:
            return False

    @staticmethod
    def _parse_query(value: str) -> dict[str, str]:
        if not value:
            return {}
        try:
            parsed = parse_qs(
                value,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=8,
            )
        except ValueError as exc:
            raise ValidationError("查询参数无效") from exc
        if any(len(items) != 1 for items in parsed.values()):
            raise ValidationError("查询参数不能重复")
        return {key: items[0] for key, items in parsed.items()}

    @staticmethod
    def _parse_form(body: bytes | str) -> dict[str, str]:
        text = MinimalCardPoolConsole._form_text(body)
        if text == "":
            return {}
        try:
            parsed = parse_qs(
                text,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=10,
            )
        except ValueError as exc:
            raise ValidationError("表单无效") from exc
        if any(len(values) != 1 for values in parsed.values()):
            raise ValidationError("表单字段不能重复")
        return {name: values[0] for name, values in parsed.items()}

    @staticmethod
    def _parse_bulk_move_form(
        body: bytes | str,
    ) -> tuple[dict[str, str], tuple[str, ...]]:
        text = MinimalCardPoolConsole._form_text(body)
        try:
            parsed = parse_qs(
                text,
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=502,
            )
        except ValueError as exc:
            raise ValidationError("批量分类表单无效") from exc
        if set(parsed) - {"expected_pool", "target_pool", "card_ids"}:
            raise ValidationError("表单字段与批量分类不匹配")
        if any(
            len(parsed.get(name, ())) != 1
            for name in ("expected_pool", "target_pool")
        ):
            raise ValidationError("表单字段与批量分类不匹配")
        card_ids = tuple(parsed.get("card_ids", ()))
        if len(card_ids) > 500 or len(card_ids) != len(set(card_ids)):
            raise ValidationError("所选卡片无效")
        fields = {
            "expected_pool": parsed["expected_pool"][0],
            "target_pool": parsed["target_pool"][0],
        }
        return fields, card_ids

    @staticmethod
    def _form_text(body: bytes | str) -> str:
        if type(body) is bytes:
            try:
                return body.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ValidationError("表单必须是 UTF-8") from exc
        if type(body) is str:
            return body
        raise ValidationError("表单无效")

    @staticmethod
    def _exact_fields(fields: Mapping[str, str], expected: set[str]) -> None:
        if set(fields) != expected:
            raise ValidationError("表单字段与操作不匹配")

    @staticmethod
    def _integer(value: str, field: str) -> int:
        if not value.isascii() or not value.isdecimal():
            raise ValidationError(f"{field}必须是非负整数")
        return int(value)

    @classmethod
    def _positive_integer(cls, value: str, field: str) -> int:
        parsed = cls._integer(value, field)
        if parsed <= 0:
            raise ValidationError(f"{field}必须大于零")
        return parsed

    @staticmethod
    def _usd_minor(value: str, field: str) -> int:
        if (
            type(value) is not str
            or not value
            or not value.isascii()
            or value != value.strip()
        ):
            raise ValidationError(f"{field}必须是最多两位小数的 USD 金额")
        whole, separator, fraction = value.partition(".")
        if (
            not whole.isdecimal()
            or (separator and (not fraction.isdecimal() or len(fraction) > 2))
            or "." in fraction
        ):
            raise ValidationError(f"{field}必须是最多两位小数的 USD 金额")
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise ValidationError(
                f"{field}必须是最多两位小数的 USD 金额"
            ) from exc
        if not amount.is_finite() or amount < 0:
            raise ValidationError(f"{field}必须是最多两位小数的 USD 金额")
        minor = amount * Decimal(100)
        if minor != minor.to_integral_value():
            raise ValidationError(f"{field}必须是最多两位小数的 USD 金额")
        return int(minor)

    @classmethod
    def _optional_integer(cls, value: str, field: str) -> Optional[int]:
        return None if value == "" else cls._integer(value, field)

    @classmethod
    def _optional_usd_minor(cls, value: str, field: str) -> Optional[int]:
        return None if value == "" else cls._usd_minor(value, field)

    @staticmethod
    def _form_boolean(value: str, field: str) -> bool:
        if value == "true":
            return True
        if value == "false":
            return False
        raise ValidationError(f"{field}无效")

    @staticmethod
    def _money(value: object) -> str:
        if type(value) is not int:
            return "--"
        return f"${MinimalCardPoolConsole._usd_text(value)}"

    @staticmethod
    def _usd_text(value: int) -> str:
        if type(value) is not int:
            raise ValidationError("金额无效")
        return f"{Decimal(value) / Decimal(100):.2f}"

    @classmethod
    def _redirect(cls, path: str) -> ConsoleResponse:
        return cls._response(
            303,
            "text/plain; charset=utf-8",
            "See other",
            extra_headers=(("Location", path),),
        )

    @classmethod
    def _error(cls, status: int, message: str) -> ConsoleResponse:
        page = (
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            f"<title>错误 {status}</title><body><main><h1>错误 {status}</h1>"
            f"<p>{html.escape(message)}</p></main></body></html>"
        )
        return cls._response(status, "text/html; charset=utf-8", page)

    @staticmethod
    def _response(
        status: int,
        content_type: str,
        text: str,
        *,
        extra_headers: tuple[tuple[str, str], ...] = (),
    ) -> ConsoleResponse:
        body = text.encode("utf-8")
        return ConsoleResponse(
            status,
            (
                ("Content-Type", content_type),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                *extra_headers,
            ),
            body,
        )


__all__ = ["ConsoleResponse", "MinimalCardPoolConsole"]
