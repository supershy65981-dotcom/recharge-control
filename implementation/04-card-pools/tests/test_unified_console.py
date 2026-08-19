from __future__ import annotations

import html
import json
import re
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from urllib.parse import urlencode

from minimal_admin import CatCredentialTestError, ManualCatResult
from unified_console import (
    CAT_TEST_FAILURE_MESSAGES,
    MANUAL_CAT_FAILURE_MESSAGES,
    MANUAL_CAT_PLANS,
    PLAN_LABELS,
    UnifiedConsoleController,
)


UPDATED_AT = "2026-08-10T00:00:00Z"


@dataclass(frozen=True, slots=True, repr=False)
class FakeOrderSessionJson:
    processing_order_ref: str
    session_json: str


def cdk_item(
    item_id: int,
    status: str,
    *,
    issued: bool = False,
    reserved: bool = False,
    processing_order_ref: str | None = None,
):
    return SimpleNamespace(
        id=item_id,
        category="plus",
        status=status,
        issued_at=UPDATED_AT if issued else None,
        reserved_until=UPDATED_AT if reserved else None,
        processing_order_ref=processing_order_ref,
        updated_at=UPDATED_AT,
        code="CDK-PLAINTEXT-MUST-NOT-APPEAR",
    )


class FakeCardDomain:
    def list_pools(self):
        return tuple(
            SimpleNamespace(
                pool_name=name,
                minimum_balance_minor=0,
                total_count=0,
                eligible_count=0,
            )
            for name in ("public", "plus", "pro_5x", "pro_20x")
        )

    def list_cards(self, _pool_name):
        return []

    def list_yika_operations(self, _status=None):
        return []


class FakeCdkDomain:
    def __init__(self) -> None:
        self.items = [cdk_item(1, "unused")]
        self.inventory_rows = (
            SimpleNamespace(category="plus", stock=7, total=11),
            SimpleNamespace(category="pro_5x", stock=5, total=8),
            SimpleNamespace(category="pro_20x", stock=2, total=4),
        )
        self.generated: list[tuple[str, int]] = []
        self.acquired: list[tuple[object, ...]] = []
        self.deleted: list[tuple[int, dict[str, object]]] = []
        self.destroy_lookups: list[str] = []
        self.destroy_plan_status = "unused"

    def list_codes(self, *, limit: int, offset: int):
        if (limit, offset) != (50, 0):
            raise ValueError("unexpected page")
        return SimpleNamespace(items=tuple(self.items), total=len(self.items))

    def inventory(self):
        return self.inventory_rows

    def generate_codes(self, category: str, count: int):
        self.generated.append((category, count))
        return SimpleNamespace(category=category, quantity=count)

    def acquire_manual_batch(
        self,
        batch_ref: str,
        category: str,
        count: int,
        issued_to: str,
        issue_note: str | None = None,
    ):
        self.acquired.append(
            (batch_ref, category, count, issued_to, issue_note)
        )
        return SimpleNamespace(
            category=category,
            codes=tuple(
                SimpleNamespace(
                    id=100 + item_no,
                    item_no=item_no,
                    code=f"ONE-TIME-CDK-{item_no}",
                )
                for item_no in range(1, count + 1)
            ),
        )

    def prepare_delete(self, cdk_id: int):
        if cdk_id == 1:
            return SimpleNamespace(
                cdk_id=1,
                confirmation_level="normal",
                expected_updated_at=UPDATED_AT,
                processing_order_ref=None,
            )
        if cdk_id == 2:
            return SimpleNamespace(
                cdk_id=2,
                confirmation_level="second",
                expected_updated_at=UPDATED_AT,
                processing_order_ref="processing-order-used",
            )
        raise RuntimeError("not deletable")

    def prepare_delete_by_code(self, raw_code: str):
        self.destroy_lookups.append(raw_code)
        if raw_code != "SSDESTROYME1234567890":
            raise RuntimeError("not found")
        return SimpleNamespace(
            cdk_id=1,
            status=self.destroy_plan_status,
            confirmation_level=(
                "normal" if self.destroy_plan_status == "unused" else "second"
            ),
            expected_updated_at=UPDATED_AT,
            processing_order_ref=(
                None
                if self.destroy_plan_status == "unused"
                else "processing-order-used"
            ),
            requires_processing_order_delete=(
                self.destroy_plan_status != "unused"
            ),
        )

    def delete_code(self, cdk_id: int, **kwargs):
        self.deleted.append((cdk_id, dict(kwargs)))


class FakeOrderQueue:
    def __init__(self) -> None:
        self.session_reads: list[str] = []
        self.sessions: dict[str, str] = {
            "processing-order-1": '{"accessToken":"synthetic-session-token"}'
        }
        self.items = [
            SimpleNamespace(
                dispatch_seq=1,
                processing_order_ref="processing-order-1",
                category="plus",
                status="ready_to_submit",
                failure_category=None,
                updated_at=UPDATED_AT,
            )
        ]

    def list_public_queue(self):
        return tuple(self.items)

    def get_order_session_json(self, processing_order_ref: str) -> object:
        self.session_reads.append(processing_order_ref)
        return FakeOrderSessionJson(
            processing_order_ref=processing_order_ref,
            session_json=self.sessions[processing_order_ref],
        )


class FakeOrderActions:
    def __init__(self) -> None:
        self.queries: list[str] = []
        self.resolutions: list[tuple[str, str, str | None]] = []
        self.provider_status = "processing"

    def query_cat_once(self, processing_order_ref: str):
        self.queries.append(processing_order_ref)
        return SimpleNamespace(status=self.provider_status)

    def resolve_cat(
        self,
        processing_order_ref: str,
        result: str,
        failure_category: str | None = None,
    ):
        self.resolutions.append(
            (processing_order_ref, result, failure_category)
        )


class FakeAdmin:
    def __init__(self) -> None:
        self.saved: list[tuple[object, ...]] = []
        self.enabled: list[tuple[str, bool]] = []
        self.manual_requests = []
        self.refreshes = 0
        self.cat_failure: Exception | None = None
        self.manual_failure: Exception | None = None

    def credential_status(self, kind: str):
        return SimpleNamespace(kind=kind, configured=True, enabled=False)

    def cat_points(self):
        return SimpleNamespace(
            configured=True,
            enabled=False,
            points=321,
            stale=False,
            checked_at=UPDATED_AT,
        )

    def test_and_save_yika(self, key_id: str, secret: str):
        self.saved.append(("yika", key_id, secret))

    def test_and_save_cat(self, api_key: str):
        if self.cat_failure is not None:
            raise self.cat_failure
        self.saved.append(("cat", api_key))

    def test_and_save_wecom(self, *values):
        self.saved.append(("wecom", *values))

    def set_enabled(self, kind: str, enabled: bool):
        self.enabled.append((kind, enabled))

    def refresh_cat_points(self):
        self.refreshes += 1
        return self.cat_points()

    def submit_manual_cat(self, request):
        self.manual_requests.append(request)
        if self.manual_failure is not None:
            raise self.manual_failure
        return ManualCatResult("submitted", "provider-order-manual-1")


class FakeSubmissionChannel:
    def __init__(self) -> None:
        self.enabled = True
        self.fail = False
        self.updates: list[bool] = []

    def is_enabled(self) -> bool:
        return self.enabled

    def set_enabled(self, enabled: bool) -> bool:
        self.updates.append(enabled)
        if self.fail:
            self.enabled = False
            raise RuntimeError("synthetic channel storage failure")
        self.enabled = enabled
        return enabled


class UnifiedConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cards = FakeCardDomain()
        self.cdks = FakeCdkDomain()
        self.orders = FakeOrderQueue()
        self.order_actions = FakeOrderActions()
        self.admin = FakeAdmin()
        self.submission_channel = FakeSubmissionChannel()
        self.console = UnifiedConsoleController(
            self.cards,
            cdk_domain=self.cdks,
            order_queue=self.orders,
            order_actions=self.order_actions,
            admin=self.admin,
            submission_channel=self.submission_channel,
            authorize=lambda _context: True,
            verify_csrf=lambda _context: True,
        )

    def get(self, path: str):
        return self.console.handle("GET", path, host_context={})

    def post(self, path: str, fields: dict[str, str]):
        return self.console.handle(
            "POST", path, urlencode(fields), host_context={}
        )

    def test_all_operations_pages_are_server_rendered_in_one_navigation(self) -> None:
        pages = {
            "/console/overview": "当前运营摘要",
            "/console/orders": "公共队列与人工核对入口",
            "/console/cdks": "不展示 CDK 明文",
            "/console/cards": "按需同步一次卡列表",
            "/console/yika/account": "单一 USD 账户",
            "/console/yika/operations": "供应方结果不可人工改写",
            "/console/integrations": "凭据仅显示配置和启用状态",
            "/console/cat/manual": "管理员无记录单次提交",
        }
        for path, marker in pages.items():
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(200, response.status)
                self.assertIn(marker, response.text)
                self.assertNotIn("{{ACTIVE_", response.text)
                if path == "/console/cards":
                    self.assertNotIn("每 20 秒自动同步", response.text)

        navigation = self.get("/console/overview").text
        for path in pages:
            self.assertIn(f'href="{path}"', navigation)

    def test_yika_operation_filters_and_batch_notice_survive_unified_query_gate(self) -> None:
        filtered = self.get(
            "/console/yika/operations?"
            + urlencode(
                {
                    "q": "yop_synthetic",
                    "operation_type": "OPEN_CARD",
                    "status": "QUEUED",
                }
            )
        )
        self.assertEqual(200, filtered.status)
        self.assertIn('name="q"', filtered.text)
        self.assertIn('name="operation_type"', filtered.text)
        self.assertIn('name="status"', filtered.text)

        notice = self.get(
            "/console/yika/operations?"
            + urlencode({"notice": "已加入开卡队列", "queued": "3"})
        )
        self.assertEqual(200, notice.status)
        self.assertIn("已加入开卡队列 3 项", notice.text)

    def test_manual_review_order_has_three_host_coordinated_actions(self) -> None:
        self.orders.items.append(
            SimpleNamespace(
                dispatch_seq=2,
                processing_order_ref="processing-order-manual",
                category="pro_5x",
                status="manual_review",
                failure_category=None,
                updated_at=UPDATED_AT,
            )
        )
        page = self.get("/console/orders").text
        self.assertEqual(1, page.count("查询供应方状态一次"))
        self.assertEqual(1, page.count("人工判成功"))
        self.assertEqual(1, page.count("人工判失败"))
        for category in ("card", "session", "provider", "unknown"):
            self.assertIn(f'<option value="{category}">', page)

        query = self.post(
            "/console/orders/provider-query",
            {"processing_order_ref": "processing-order-manual"},
        )
        self.assertEqual(303, query.status)
        self.assertEqual(
            ["processing-order-manual"], self.order_actions.queries
        )

        succeeded = self.post(
            "/console/orders/resolve",
            {
                "processing_order_ref": "processing-order-manual",
                "result": "succeeded",
                "failure_category": "",
            },
        )
        failed = self.post(
            "/console/orders/resolve",
            {
                "processing_order_ref": "processing-order-manual",
                "result": "failed",
                "failure_category": "provider",
            },
        )
        failed_without_category = self.post(
            "/console/orders/resolve",
            {
                "processing_order_ref": "processing-order-manual",
                "result": "failed",
                "failure_category": "",
            },
        )
        self.assertEqual(303, succeeded.status)
        self.assertEqual(303, failed.status)
        self.assertEqual(303, failed_without_category.status)
        self.assertEqual(
            [
                ("processing-order-manual", "succeeded", None),
                ("processing-order-manual", "failed", "provider"),
                ("processing-order-manual", "failed", None),
            ],
            self.order_actions.resolutions,
        )

    def test_manual_resolution_is_shown_and_allowed_only_for_explicit_statuses(self) -> None:
        statuses = (
            "waiting_resource",
            "ready_to_submit",
            "submitting",
            "provider_processing",
            "manual_review",
            "succeeded",
            "failed",
        )
        self.orders.items = [
            SimpleNamespace(
                dispatch_seq=index,
                processing_order_ref=f"processing-order-{status}",
                category="plus",
                status=status,
                failure_category=("provider" if status == "failed" else None),
                updated_at=UPDATED_AT,
            )
            for index, status in enumerate(statuses, 1)
        ]
        page = self.get("/console/orders").text
        self.assertEqual(3, page.count("人工判成功"))
        self.assertEqual(3, page.count("人工判失败"))
        self.assertEqual(1, page.count("查询供应方状态一次"))
        self.assertEqual(len(statuses), page.count("查看 Session"))

        for status in statuses:
            response = self.post(
                "/console/orders/resolve",
                {
                    "processing_order_ref": f"processing-order-{status}",
                    "result": "succeeded",
                    "failure_category": "",
                },
            )
            expected = 303 if status in (
                "waiting_resource", "manual_review", "failed"
            ) else 400
            self.assertEqual(expected, response.status, status)
        self.assertEqual(
            [
                ("processing-order-waiting_resource", "succeeded", None),
                ("processing-order-manual_review", "succeeded", None),
                ("processing-order-failed", "succeeded", None),
            ],
            self.order_actions.resolutions,
        )

    def test_session_detail_requires_post_and_is_one_response_only_and_escaped(self) -> None:
        marker = '</textarea><script>synthetic-session-secret</script>&"'
        self.orders.sessions["processing-order-1"] = marker

        listing = self.get("/console/orders")
        self.assertEqual(200, listing.status)
        self.assertNotIn(marker, listing.text)
        self.assertNotIn("synthetic-session-secret", listing.text)
        self.assertIn('action="/console/orders/session"', listing.text)

        shown = self.post(
            "/console/orders/session",
            {"processing_order_ref": "processing-order-1"},
        )
        self.assertEqual(200, shown.status)
        self.assertIn("Session JSON（只读）", shown.text)
        self.assertIn("data-session-plaintext", shown.text)
        self.assertIn("data-copy-session", shown.text)
        self.assertIn(html.escape(marker), shown.text)
        self.assertNotIn(marker, shown.text)
        self.assertEqual(
            ["processing-order-1"], self.orders.session_reads
        )

        get_attempt = self.get(
            "/console/orders/session?processing_order_ref=processing-order-1"
        )
        self.assertEqual(404, get_attempt.status)
        refreshed = self.get("/console/orders")
        self.assertNotIn("synthetic-session-secret", refreshed.text)
        self.assertEqual(
            ["processing-order-1"], self.orders.session_reads
        )

    def test_session_detail_rejects_bad_shape_and_csrf_before_read(self) -> None:
        extra = self.post(
            "/console/orders/session",
            {
                "processing_order_ref": "processing-order-1",
                "session_json": "must-not-be-accepted",
            },
        )
        self.assertEqual(400, extra.status)
        self.assertEqual([], self.orders.session_reads)

        console = UnifiedConsoleController(
            self.cards,
            cdk_domain=self.cdks,
            order_queue=self.orders,
            order_actions=self.order_actions,
            admin=self.admin,
            authorize=lambda _context: True,
            verify_csrf=lambda _context: False,
        )
        rejected = console.handle(
            "POST",
            "/console/orders/session",
            urlencode({"processing_order_ref": "processing-order-1"}),
            host_context={},
        )
        self.assertEqual(403, rejected.status)
        self.assertEqual([], self.orders.session_reads)

    def test_order_actions_reject_non_manual_and_invalid_failure(self) -> None:
        query = self.post(
            "/console/orders/provider-query",
            {"processing_order_ref": "processing-order-1"},
        )
        invalid_failure = self.post(
            "/console/orders/resolve",
            {
                "processing_order_ref": "processing-order-1",
                "result": "failed",
                "failure_category": "not-supported",
            },
        )
        self.assertEqual(400, query.status)
        self.assertEqual(400, invalid_failure.status)
        self.assertEqual([], self.order_actions.queries)
        self.assertEqual([], self.order_actions.resolutions)

    def test_cdk_list_never_renders_plaintext_and_generation_uses_three_plans(self) -> None:
        page = self.get("/console/cdks").text
        self.assertNotIn("CDK-PLAINTEXT-MUST-NOT-APPEAR", page)
        self.assertIn('action="/console/cdks/destroy-preview"', page)
        self.assertIn('name="code" type="password"', page)
        for category in MANUAL_CAT_PLANS:
            self.assertIn(f'value="{category}"', page)
            self.assertIn(PLAN_LABELS[category], page)

        response = self.post(
            "/console/cdks/generate",
            {"category": "pro_20x", "quantity": "3"},
        )
        self.assertEqual(303, response.status)
        self.assertEqual([("pro_20x", 3)], self.cdks.generated)

    def test_cdk_page_shows_authoritative_remaining_and_total_for_three_plans(self) -> None:
        page = self.get("/console/cdks")
        self.assertEqual(200, page.status)
        for category, stock, total in (
            ("plus", 7, 11),
            ("pro_5x", 5, 8),
            ("pro_20x", 2, 4),
        ):
            with self.subTest(category=category):
                self.assertIn(PLAN_LABELS[category], page.text)
                self.assertIn(f"剩余 {stock}", page.text)
                self.assertIn(f"总数 {total}", page.text)

        self.assertNotIn("CDK-PLAINTEXT-MUST-NOT-APPEAR", page.text)

    def test_manual_cdk_acquisition_is_one_atomic_one_time_reveal(self) -> None:
        page = self.get("/console/cdks").text
        token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', page
        ).group(1)
        fields = {
            "attempt_token": token,
            "batch_ref": "manual-" + token,
            "category": "pro_5x",
            "quantity": "2",
            "issued_to": "operator-one",
            "issue_note": "manual pickup",
        }
        response = self.post("/console/cdks/acquire", fields)
        self.assertEqual(200, response.status)
        self.assertIn("ONE-TIME-CDK-1", response.text)
        self.assertIn("ONE-TIME-CDK-2", response.text)
        self.assertIn("data-copy-cdks", response.text)
        plaintext = re.findall(
            r'<input readonly data-cdk-plaintext aria-label="CDK 明文" value="([^"]+)">',
            response.text,
        )
        self.assertEqual(["ONE-TIME-CDK-1", "ONE-TIME-CDK-2"], plaintext)
        self.assertIn("const plaintext = values.join('\\n');", response.text)
        self.assertIn("navigator.clipboard.writeText(plaintext)", response.text)
        self.assertIn("document.execCommand('copy')", response.text)
        self.assertEqual(1, len(self.cdks.acquired))

        replay = self.post("/console/cdks/acquire", fields)
        self.assertEqual(409, replay.status)
        self.assertEqual(1, len(self.cdks.acquired))
        self.assertNotIn("ONE-TIME-CDK-1", self.get("/console/cdks").text)

    def test_cdk_rows_have_no_id_based_destroy_action(self) -> None:
        blocked = (
            cdk_item(2, "unused", reserved=True),
            cdk_item(3, "submitted", issued=True),
            cdk_item(4, "processing", issued=True),
            cdk_item(5, "manual_required", issued=True),
        )
        for item in blocked:
            with self.subTest(status=item.status, reserved=item.reserved_until):
                row = self.console._cdk_row(item)
                self.assertNotIn("destroy-preview", row)

        unused = self.console._cdk_row(cdk_item(7, "unused"))
        used = self.console._cdk_row(
            cdk_item(
                8,
                "success",
                issued=True,
                processing_order_ref="processing-order-used",
            )
        )
        self.assertNotIn("destroy-preview", unused)
        self.assertNotIn("destroy-preview", used)
        failed = self.console._cdk_row(
            cdk_item(
                9,
                "failed",
                issued=True,
                processing_order_ref="processing-order-failed",
            )
        )
        self.assertNotIn("destroy-preview", failed)

    def test_complete_code_preview_then_second_confirmation_destroys_unused(self) -> None:
        code = "SSDESTROYME1234567890"
        preview = self.post("/console/cdks/destroy-preview", {"code": code})
        self.assertEqual(200, preview.status)
        self.assertEqual([code], self.cdks.destroy_lookups)
        self.assertIn("二次确认销毁", preview.text)
        self.assertIn('name="confirmation_level" value="normal"', preview.text)
        self.assertNotIn(code, preview.text)
        token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', preview.text
        ).group(1)

        destroyed = self.post(
            "/console/cdks/1/destroy",
            {
                "attempt_token": token,
                "expected_updated_at": UPDATED_AT,
                "confirmation_level": "normal",
            },
        )
        self.assertEqual(303, destroyed.status)
        self.assertEqual(
            "/console/cdks?result=destroyed", dict(destroyed.headers)["Location"]
        )
        self.assertEqual(
            [
                (
                    1,
                    {
                        "expected_updated_at": UPDATED_AT,
                        "confirmation_level": "normal",
                    },
                )
            ],
            self.cdks.deleted,
        )

        replay = self.post(
            "/console/cdks/1/destroy",
            {
                "attempt_token": token,
                "expected_updated_at": UPDATED_AT,
                "confirmation_level": "normal",
            },
        )
        self.assertEqual(409, replay.status)
        self.assertEqual(1, len(self.cdks.deleted))

    def test_destroy_rejects_non_unused_unknown_and_sensitive_echo(self) -> None:
        code = "SSDESTROYME1234567890"
        self.cdks.destroy_plan_status = "success"
        blocked = self.post("/console/cdks/destroy-preview", {"code": code})
        missing_code = "SSUNKNOWN123456789012"
        missing = self.post(
            "/console/cdks/destroy-preview", {"code": missing_code}
        )
        self.assertEqual(409, blocked.status)
        self.assertEqual(409, missing.status)
        for response in (blocked, missing):
            self.assertNotIn(code, response.text)
            self.assertNotIn(missing_code, response.text)
        self.assertEqual([], self.cdks.deleted)

        invalid = self.post("/console/cdks/destroy-preview", {"code": "   "})
        self.assertEqual(400, invalid.status)

    def test_destroy_post_still_requires_csrf(self) -> None:
        console = UnifiedConsoleController(
            self.cards,
            cdk_domain=self.cdks,
            authorize=lambda _context: True,
            verify_csrf=lambda _context: False,
        )
        response = console.handle(
            "POST",
            "/console/cdks/destroy-preview",
            urlencode({"code": "SSDESTROYME1234567890"}),
            host_context={},
        )
        self.assertEqual(403, response.status)
        self.assertEqual([], self.cdks.destroy_lookups)

    def test_integrations_show_points_and_never_echo_submitted_credentials(self) -> None:
        page = self.get("/console/integrations")
        self.assertEqual(200, page.status)
        self.assertIn("积分：321", page.text)
        self.assertIn("刷新积分", page.text)
        for label in ("Key ID", "API Key", "Corp ID", "Agent ID", "接收人"):
            self.assertIn(label, page.text)

        fields = {"key_id": "synthetic-key-id", "secret": "synthetic-secret"}
        response = self.post("/console/integrations/yika/save", fields)
        self.assertEqual(303, response.status)
        self.assertEqual(
            [("yika", "synthetic-key-id", "synthetic-secret")],
            self.admin.saved,
        )

        self.assertNotIn("synthetic-key-id", response.text)
        self.assertNotIn("synthetic-secret", response.text)

        cat = self.post(
            "/console/integrations/cat/save",
            {"api_key": "synthetic-cat-api-key"},
        )
        self.assertEqual(303, cat.status)
        self.assertNotIn("synthetic-cat-api-key", cat.text)

        wecom_fields = {
            "corp_id": "wwSyntheticCorp",
            "agent_id": "1000002",
            "secret": "synthetic-wecom-secret",
            "recipient": "operator.synthetic",
            "proxy_host": "",
            "proxy_port": "",
        }
        wecom = self.post("/console/integrations/wecom/save", wecom_fields)
        self.assertEqual(303, wecom.status)
        self.assertNotIn("synthetic-wecom-secret", wecom.text)
        self.assertEqual(
            [
                ("yika", "synthetic-key-id", "synthetic-secret"),
                ("cat", "synthetic-cat-api-key"),
                (
                    "wecom",
                    "wwSyntheticCorp",
                    "1000002",
                    "synthetic-wecom-secret",
                    "operator.synthetic",
                    "",
                    0,
                ),
            ],
            self.admin.saved,
        )

        refreshed = self.post("/console/integrations/cat/refresh", {})
        self.assertEqual(303, refreshed.status)
        self.assertEqual(1, self.admin.refreshes)

        enabled = self.post(
            "/console/integrations/yika/enabled", {"enabled": "true"}
        )
        self.assertEqual(303, enabled.status)
        self.assertEqual([("yika", True)], self.admin.enabled)

    def test_cat_failures_stay_on_integrations_page_and_never_echo_key(self) -> None:
        for reason, message in CAT_TEST_FAILURE_MESSAGES.items():
            with self.subTest(reason=reason):
                self.admin.cat_failure = CatCredentialTestError(reason)
                response = self.post(
                    "/console/integrations/cat/save",
                    {"api_key": "synthetic-cat-secret-must-not-appear"},
                )
                self.assertEqual(503, response.status)
                self.assertIn("集成配置", response.text)
                self.assertIn('action="/console/integrations/cat/save"', response.text)
                self.assertIn('role="alert"', response.text)
                self.assertIn(message, response.text)
                self.assertNotIn("synthetic-cat-secret-must-not-appear", response.text)
                self.assertEqual([], self.admin.saved)
        self.admin.cat_failure = None

    def test_customer_submission_channel_toggle_is_persistent_port_and_full_ssr_on_failure(self) -> None:
        page = self.get("/console/integrations")
        self.assertEqual(200, page.status)
        self.assertIn("客户 CDK 提交通道（已开启）", page.text)
        self.assertIn(
            'action="/console/integrations/submission/enabled"', page.text
        )

        closed = self.post(
            "/console/integrations/submission/enabled", {"enabled": "false"}
        )
        self.assertEqual(303, closed.status)
        self.assertEqual([False], self.submission_channel.updates)
        self.assertFalse(self.submission_channel.enabled)
        notice = self.get("/console/integrations?result=submission_disabled")
        self.assertIn("客户 CDK 提交通道已关闭", notice.text)

        self.submission_channel.fail = True
        failed = self.post(
            "/console/integrations/submission/enabled", {"enabled": "true"}
        )
        self.assertEqual(503, failed.status)
        self.assertIn("<h1>集成配置</h1>", failed.text)
        self.assertIn('role="alert"', failed.text)
        self.assertIn("为了安全已按关闭状态处理", failed.text)
        self.assertIn("客户 CDK 提交通道（已关闭）", failed.text)

    def test_manual_cat_has_three_plans_submits_once_and_does_not_echo_inputs(self) -> None:
        page = self.get("/console/cat/manual").text
        for plan in MANUAL_CAT_PLANS:
            self.assertIn(f'value="{plan}"', page)
        self.assertIn("有效期月（MM）", page)
        self.assertIn("有效期年（YYYY）", page)
        self.assertIn('name="pan" inputmode="numeric" autocomplete="off" minlength="12" maxlength="19" pattern="[0-9]{12,19}"', page)
        self.assertIn('name="exp_month" type="number" min="1" max="12" maxlength="2"', page)
        self.assertIn('name="exp_year" type="number" min="2000" max="9999" maxlength="4" pattern="[0-9]{4}"', page)
        self.assertIn('name="cvv" type="password" inputmode="numeric" autocomplete="new-password" minlength="3" maxlength="4" pattern="[0-9]{3,4}"', page)
        token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', page
        ).group(1)
        session_json = json.dumps(
            {
                "user": {"email": "manual@example.test"},
                "account": {"id": "account-manual"},
                "accessToken": "synthetic.session.token",
            },
            separators=(",", ":"),
        )
        fields = {
            "attempt_token": token,
            "session_json": session_json,
            "pan": "4242424242424242",
            "exp_month": "12",
            "exp_year": "2030",
            "cvv": "123",
            "plan": "pro_20x",
        }
        response = self.post("/console/cat/manual", fields)
        self.assertEqual(200, response.status)
        self.assertIn("provider-order-manual-1", response.text)
        self.assertEqual(1, len(self.admin.manual_requests))
        self.assertEqual("pro_20x", self.admin.manual_requests[0].plan)
        for sensitive in (
            session_json,
            "synthetic.session.token",
            "4242424242424242",
            "123",
        ):
            self.assertNotIn(sensitive, response.text)

        replay = self.post("/console/cat/manual", fields)
        self.assertEqual(409, replay.status)
        self.assertEqual(1, len(self.admin.manual_requests))
        self.assertIn("<h1>手动 CAT</h1>", replay.text)
        self.assertIn('role="alert"', replay.text)
        self.assertIn(
            MANUAL_CAT_FAILURE_MESSAGES["attempt_expired"], replay.text
        )
        replay_token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', replay.text
        ).group(1)
        self.assertNotEqual(token, replay_token)
        for sensitive in (
            session_json,
            "synthetic.session.token",
            "4242424242424242",
            "123",
        ):
            self.assertNotIn(sensitive, replay.text)

    def test_manual_cat_failure_stays_in_full_ssr_and_never_echoes_inputs(self) -> None:
        page = self.get("/console/cat/manual").text
        token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', page
        ).group(1)
        session_json = json.dumps(
            {
                "user": {"email": "manual-sensitive@example.test"},
                "account": {"id": "account-sensitive-marker"},
                "accessToken": "manual-sensitive-session-token",
            },
            separators=(",", ":"),
        )
        fields = {
            "attempt_token": token,
            "session_json": session_json,
            "pan": "4111111111111111",
            "exp_month": "12",
            "exp_year": "2030",
            "cvv": "739",
            "plan": "plus",
        }
        self.admin.manual_failure = RuntimeError(
            "upstream-secret-marker-must-not-render"
        )
        response = self.post("/console/cat/manual", fields)
        self.assertEqual(503, response.status)
        self.assertIn("<h1>手动 CAT</h1>", response.text)
        self.assertIn('action="/console/cat/manual"', response.text)
        self.assertIn('role="alert"', response.text)
        self.assertIn(MANUAL_CAT_FAILURE_MESSAGES["unavailable"], response.text)
        new_token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', response.text
        ).group(1)
        self.assertNotEqual(token, new_token)
        for sensitive in (
            session_json,
            "manual-sensitive-session-token",
            "4111111111111111",
            "739",
            "upstream-secret-marker-must-not-render",
        ):
            self.assertNotIn(sensitive, response.text)

    def test_manual_cat_field_and_form_shape_failures_stay_in_full_ssr(self) -> None:
        page = self.get("/console/cat/manual").text
        token = re.search(
            r'name="attempt_token" value="([A-Za-z0-9_-]+)"', page
        ).group(1)
        session_json = json.dumps(
            {
                "user": {"email": "shape-failure@example.test"},
                "account": {"id": "shape-failure-account-marker"},
                "accessToken": "shape-failure-session-marker",
            },
            separators=(",", ":"),
        )
        valid = {
            "attempt_token": token,
            "session_json": session_json,
            "pan": "9876543210987654",
            "exp_month": "12",
            "exp_year": "2030",
            "cvv": "864",
            "plan": "plus",
        }
        missing = dict(valid)
        missing.pop("cvv")
        extra = {**valid, "unexpected": "unexpected-field-sensitive-marker"}
        cases = {
            "missing": urlencode(missing),
            "extra": urlencode(extra),
            "duplicate": urlencode(valid) + "&attempt_token=" + token,
        }

        for name, body in cases.items():
            with self.subTest(name=name):
                response = self.console.handle(
                    "POST", "/console/cat/manual", body, host_context={}
                )
                self.assertEqual(400, response.status)
                self.assertIn("<h1>手动 CAT</h1>", response.text)
                self.assertIn('action="/console/cat/manual"', response.text)
                self.assertIn('role="alert"', response.text)
                self.assertIn(
                    MANUAL_CAT_FAILURE_MESSAGES["invalid"], response.text
                )
                new_token = re.search(
                    r'name="attempt_token" value="([A-Za-z0-9_-]+)"',
                    response.text,
                ).group(1)
                self.assertNotEqual(token, new_token)
                for sensitive in (
                    session_json,
                    "shape-failure-session-marker",
                    "9876543210987654",
                    "unexpected-field-sensitive-marker",
                ):
                    self.assertNotIn(sensitive, response.text)
        self.assertEqual([], self.admin.manual_requests)

    def test_manual_cat_field_errors_are_enumerated_without_provider_or_echo(self) -> None:
        valid_session = json.dumps(
            {
                "user": {"email": "field-errors@example.test"},
                "account": {"id": "field-errors-account"},
                "accessToken": "field-errors-sensitive-token",
            },
            separators=(",", ":"),
        )
        cases = (
            ("session_required", "session_json", '{"user":{}}'),
            ("pan_invalid", "pan", "PAN-SENSITIVE-INVALID"),
            ("month_invalid", "exp_month", "13"),
            ("year_invalid", "exp_year", "30"),
            ("cvv_invalid", "cvv", "CVV-SENSITIVE"),
        )
        for reason, field, invalid_value in cases:
            with self.subTest(reason=reason):
                page = self.get("/console/cat/manual").text
                token = re.search(
                    r'name="attempt_token" value="([A-Za-z0-9_-]+)"', page
                ).group(1)
                fields = {
                    "attempt_token": token,
                    "session_json": valid_session,
                    "pan": "4242424242424242",
                    "exp_month": "12",
                    "exp_year": "2030",
                    "cvv": "123",
                    "plan": "plus",
                }
                fields[field] = invalid_value
                response = self.post("/console/cat/manual", fields)
                self.assertEqual(400, response.status)
                self.assertIn(MANUAL_CAT_FAILURE_MESSAGES[reason], response.text)
                for sensitive in (
                    valid_session,
                    "field-errors-sensitive-token",
                    "4242424242424242",
                ):
                    self.assertNotIn(sensitive, response.text)
                self.assertNotIn(
                    f'value="{html.escape(invalid_value, quote=True)}"',
                    response.text,
                )
        self.assertEqual([], self.admin.manual_requests)


if __name__ == "__main__":
    unittest.main()
