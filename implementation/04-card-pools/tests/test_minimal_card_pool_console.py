from __future__ import annotations

import json
import unittest
from urllib.parse import urlencode

from minimal_card_pool import MinimalCardPool
from minimal_card_pool_console import MinimalCardPoolConsole
from minimal_integrations import (
    DisabledYikaCardProvider,
    DirectCardMaterial,
    FakeCardProvider,
    ProviderAccountBalance,
    ProviderCardLimits,
    ProviderLedgerEntry,
    ProviderOperationResult,
)
from minimal_yika import (
    MinimalYikaCoordinator,
    YikaOperationRequest,
    YikaProtocolError,
)


REQUIRED_SENSITIVE_SHAPES = (
    "4111 1111 1111 1111",
    "1 2 3",
    "session=synthetic",
    "Bearer synthetic",
    "sk-proj-synthetic",
    "AKIASYNTHETICONLY0000",
    "ghp_synthetic",
    "xoxb-synthetic",
    "AIzaSyntheticOnly000000000000",
    "api_key:synthetic",
    "client_secret:synthetic",
    "access_token:synthetic",
)


class MinimalCardPoolConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = MinimalCardPool.open(
            now=lambda: "2026-08-09T00:00:00Z"
        )
        self.domain.register_card("card_public-001")
        self.domain.register_card(
            "card_plus-001", pool_name="plus", balance_minor=500
        )
        self.provider = FakeCardProvider(
            readings={
                "card_plus-001": (500, "USD"),
                "card_synced-001": (324, "USD"),
            },
            card_materials={
                "card_plus-001": DirectCardMaterial(
                    "4242424242424242", 12, 2030, "123"
                )
            },
            account_balance=ProviderAccountBalance(
                324, 0, 324, "USD", "2026-08-09T00:00:00Z"
            ),
            limits={
                "card_plus-001": ProviderCardLimits(
                    "card_plus-001", 1000, 5000, 20000
                )
            },
            ledger=(
                ProviderLedgerEntry(
                    400, 76, 324, "USD", "2026-08-08T00:00:00Z"
                ),
            ),
        )
        self.yika = MinimalYikaCoordinator(self.domain, self.provider)
        self.host_context = {"authorized": True, "csrf": True}
        self.console = self._console(self.yika)

    def tearDown(self) -> None:
        self.domain.close()

    def _console(
        self, yika: MinimalYikaCoordinator
    ) -> MinimalCardPoolConsole:
        return MinimalCardPoolConsole(
            self.domain,
            yika=yika,
            authorize=lambda context: bool(
                isinstance(context, dict) and context.get("authorized") is True
            ),
            verify_csrf=lambda context: bool(
                isinstance(context, dict) and context.get("csrf") is True
            ),
        )

    def get(self, path: str):
        return self.console.handle(
            "GET", path, host_context=self.host_context
        )

    def post(self, path: str, fields: dict[str, str] | str, *, context=None):
        body = urlencode(fields) if isinstance(fields, dict) else fields
        return self.console.handle(
            "POST",
            path,
            body,
            host_context=self.host_context if context is None else context,
        )

    def test_host_authorization_csrf_and_no_store_fail_closed(self) -> None:
        closed = MinimalCardPoolConsole(self.domain)
        denied_get = closed.handle("GET", "/console/cards")
        self.assertEqual(403, denied_get.status)
        self.assertNotIn("card_plus-001", denied_get.text)
        denied_post = self.post(
            "/console/cards/card_plus-001/enabled",
            {"enabled": "false"},
            context={"authorized": True, "csrf": False},
        )
        self.assertEqual(403, denied_post.status)
        self.assertTrue(self.domain.get_card("card_plus-001").enabled)
        page = self.get("/console/cards")
        self.assertIn(("Cache-Control", "no-store"), page.headers)

    def test_six_area_navigation_compact_tables_and_responsive_boundaries(self) -> None:
        card_page = self.get("/console/cards?pool=plus")
        operation_page = self.get("/console/yika/operations")
        account_page = self.get("/console/yika/account")
        canonical_yika_page = self.get("/console/yika")
        self.assertEqual((200, 200, 200), (
            card_page.status,
            operation_page.status,
            account_page.status,
        ))
        self.assertEqual(303, canonical_yika_page.status)
        navigation = (
            "/console/overview",
            "/console/orders",
            "/console/cdks",
            "/console/cards",
            "/console/yika/account",
            "/console/yika/operations",
            "/console/integrations",
            "/console/cat/manual",
        )
        for path in navigation:
            self.assertIn(f'href="{path}"', card_page.text)
        card_header = card_page.text.split("<thead>", 1)[1].split("</thead>", 1)[0]
        operation_header = operation_page.text.split("<thead>", 1)[1].split("</thead>", 1)[0]
        self.assertEqual(9, card_header.count("<th"))
        self.assertEqual(8, operation_header.count("<th"))
        for page in (card_page.text, operation_page.text, account_page.text):
            self.assertNotIn("data-auto-refresh", page)
            self.assertNotIn("location.reload", page)
            self.assertNotIn("setInterval", page)
        self.assertIn("html, body { margin: 0; max-width: 100%; overflow-x: hidden; }", card_page.text)
        self.assertIn(".table-scroll { max-width: 100%; overflow-x: auto;", card_page.text)
        self.assertIn(".optional-mobile { display: none; }", card_page.text)
        self.assertNotIn("{{", card_page.text)

    def test_legacy_auto_refresh_argument_is_accepted_but_never_reloads(self) -> None:
        page = self.console._render_shell(
            "兼容测试", "cards", "<h1>兼容测试</h1>", "", auto_refresh=True
        )

        self.assertEqual(200, page.status)
        self.assertNotIn("data-auto-refresh", page.text)
        self.assertNotIn("setInterval", page.text)
        self.assertNotIn("location.reload", page.text)

    def test_card_page_keeps_stale_value_and_last_successful_time(self) -> None:
        self.yika.refresh_balance("card_plus-001")
        self.domain.mark_balance_stale("card_plus-001")
        page = self.get("/console/cards?pool=plus").text
        self.assertIn("$5.00", page)
        self.assertIn("数据已过期", page)
        self.assertIn("最近成功数据：2026-08-08T00:00:00.000000Z", page)
        self.assertFalse(self.domain.get_card("card_plus-001").eligible)

    def test_card_table_shows_manual_available_balance_refresh_and_freshness(self) -> None:
        self.yika.refresh_balance("card_plus-001")
        page = self.get("/console/cards?pool=plus").text
        self.assertIn("availableBalance", page)
        self.assertIn("余额新鲜度", page)
        self.assertIn("按需同步一次卡列表", page)
        self.assertIn("非 ACTIVE 卡不请求余额", page)
        self.assertIn("$5.00", page)
        self.assertIn("新鲜", page)
        self.assertIn('action="/console/yika/cards/refresh"', page)

    def test_card_pool_lists_only_active_cards_and_rejects_status_override(self) -> None:
        self.domain.register_card(
            "card_frozen-001", pool_name="plus", balance_minor=500
        )
        self.domain.sync_yika_card(
            "card_frozen-001", yika_status="FROZEN", currency="USD"
        )

        page = self.get("/console/cards?pool=plus")

        self.assertEqual(200, page.status)
        self.assertIn("card_plus-001", page.text)
        self.assertNotIn("card_frozen-001", page.text)
        self.assertNotIn('name="yika_status"', page.text)
        self.assertEqual("FROZEN", self.domain.get_card("card_frozen-001").yika_status)
        overridden = self.get("/console/cards?pool=plus&yika_status=FROZEN")
        self.assertEqual(400, overridden.status)
        self.assertNotIn("card_frozen-001", overridden.text)

    def test_card_pool_uses_fixed_twenty_item_pages_and_preserves_page_in_detail(self) -> None:
        for index in range(20):
            self.domain.register_card(
                f"card_page-{index:03d}", pool_name="plus", balance_minor=500
            )

        first = self.get("/console/cards?pool=plus&page=1")
        second = self.get("/console/cards?pool=plus&page=2")

        self.assertEqual((200, 200), (first.status, second.status))
        self.assertEqual(20, first.text.count('name="card_ids"'))
        self.assertEqual(1, second.text.count('name="card_ids"'))
        self.assertIn("第 1 / 2 页，共 21 张 ACTIVE 卡", first.text)
        self.assertIn("第 2 / 2 页，共 21 张 ACTIVE 卡", second.text)
        self.assertIn(
            'href="/console/cards?pool=plus&amp;page=2">下一页</a>',
            first.text,
        )
        self.assertIn(
            'href="/console/cards?pool=plus&amp;page=1">上一页</a>',
            second.text,
        )
        self.assertNotIn("card_plus-001", first.text)
        self.assertIn("card_plus-001", second.text)
        self.assertIn(
            "pool=plus&amp;page=2&amp;detail=card_plus-001",
            second.text,
        )

        detail = self.get(
            "/console/cards?pool=plus&page=2&detail=card_plus-001"
        )
        self.assertEqual(200, detail.status)
        self.assertIn(
            'href="/console/cards?pool=plus&amp;page=2" aria-label="关闭卡片详情"',
            detail.text,
        )
        self.assertEqual(400, self.get("/console/cards?pool=plus&page=3").status)

    def test_sensitive_card_material_is_read_only_for_explicit_admin_detail(self) -> None:
        list_page = self.get("/console/cards?pool=plus")
        self.assertEqual(200, list_page.status)
        self.assertNotIn("4242424242424242", list_page.text)
        self.assertNotIn(">123<", list_page.text)
        self.assertNotIn('value="123"', list_page.text)
        self.assertNotIn(("card_material", "card_plus-001"), self.provider.calls)

        detail = self.get(
            "/console/cards?pool=plus&page=1&detail=card_plus-001"
        )

        self.assertEqual(200, detail.status)
        self.assertIn(("Cache-Control", "no-store"), detail.headers)
        self.assertIn("完整卡号", detail.text)
        self.assertIn("4242424242424242", detail.text)
        self.assertIn("12/30", detail.text)
        self.assertNotIn(">123<", detail.text)
        self.assertNotIn('value="123"', detail.text)
        self.assertNotIn("CVV", detail.text.upper())
        self.assertIn(("card_material", "card_plus-001"), self.provider.calls)
        database_dump = "\n".join(self.domain.connection.iterdump())
        self.assertNotIn("4242424242424242", database_dump)
        self.assertNotIn("'123'", database_dump)

    def test_bulk_move_is_atomic_keeps_enabled_state_and_stays_on_ssr_failure(self) -> None:
        self.domain.register_card(
            "card_plus-002", pool_name="plus", balance_minor=500
        )
        self.domain.set_enabled("card_plus-002", False)
        page = self.get("/console/cards?pool=plus")
        self.assertIn('action="/console/cards/bulk-move"', page.text)
        self.assertEqual(2, page.text.count('name="card_ids"'))
        self.assertIn("全选本页", page.text)
        self.assertIn("订单可用/可分类空闲卡", page.text)
        self.assertIn('<option value="" selected>请选择</option>', page.text)
        self.assertIn('data-bulk-move-submit disabled', page.text)
        self.assertIn("submit.disabled = selected === 0 || !target || target.value === ''", page.text)
        self.assertIn("单次全成全退", page.text)

        moved = self.post(
            "/console/cards/bulk-move",
            urlencode(
                (
                    ("expected_pool", "plus"),
                    ("target_pool", "pro_5x"),
                    ("card_ids", "card_plus-001"),
                    ("card_ids", "card_plus-002"),
                )
            ),
        )
        self.assertEqual(303, moved.status)
        notice = self.get(dict(moved.headers)["Location"])
        self.assertIn("2 张卡已移动到Pro 5x", notice.text)
        self.assertEqual("pro_5x", self.domain.get_card("card_plus-001").pool_name)
        second = self.domain.get_card("card_plus-002")
        self.assertEqual("pro_5x", second.pool_name)
        self.assertFalse(second.enabled)

        self.domain.register_card(
            "card_plus-003", pool_name="plus", balance_minor=500
        )
        self.domain.register_card(
            "card_plus-004", pool_name="plus", balance_minor=500
        )
        lock = self.domain.obtain_card("order_atomic", "plus")
        self.assertIsNotNone(lock)
        assert lock is not None
        other_card_id = (
            "card_plus-004" if lock.card_id == "card_plus-003" else "card_plus-003"
        )
        before = {
            card_id: self.domain.get_card(card_id).pool_name
            for card_id in (lock.card_id, other_card_id)
        }
        failed = self.post(
            "/console/cards/bulk-move",
            urlencode(
                (
                    ("expected_pool", "plus"),
                    ("target_pool", "pro_20x"),
                    ("card_ids", lock.card_id),
                    ("card_ids", other_card_id),
                )
            ),
        )
        self.assertEqual(409, failed.status)
        self.assertIn("<h1>卡池</h1>", failed.text)
        self.assertIn("已全部保持原分类", failed.text)
        self.assertEqual(
            before,
            {
                card_id: self.domain.get_card(card_id).pool_name
                for card_id in before
            },
        )

    def test_bulk_move_requires_selection_and_nonempty_target(self) -> None:
        cases = (
            {"expected_pool": "plus", "target_pool": ""},
            {
                "expected_pool": "plus",
                "target_pool": "",
                "card_ids": "card_plus-001",
            },
            {"expected_pool": "plus", "target_pool": "pro_5x"},
        )
        for fields in cases:
            with self.subTest(fields=fields):
                response = self.post("/console/cards/bulk-move", fields)
                self.assertEqual(400, response.status)
        self.assertEqual("plus", self.domain.get_card("card_plus-001").pool_name)

        drawer = self.get("/console/cards?pool=plus&detail=card_plus-001")
        self.assertIn("data-card-move-form", drawer.text)
        self.assertIn('<option value="" selected>请选择</option>', drawer.text)
        self.assertIn('<button type="submit" disabled>移动</button>', drawer.text)

    def test_bulk_move_from_public_does_not_enable_new_card(self) -> None:
        card = self.domain.get_card("card_public-001")
        self.assertFalse(card.enabled)
        response = self.post(
            "/console/cards/bulk-move",
            urlencode(
                (
                    ("expected_pool", "public"),
                    ("target_pool", "plus"),
                    ("card_ids", "card_public-001"),
                )
            ),
        )
        self.assertEqual(303, response.status)
        moved = self.domain.get_card("card_public-001")
        self.assertEqual("plus", moved.pool_name)
        self.assertFalse(moved.enabled)

    def test_view_detail_refreshes_status_and_balance_then_opens_drawer(self) -> None:
        page = self.get(
            "/console/cards?pool=plus&detail=card_plus-001"
        )
        self.assertEqual(200, page.status)
        self.assertIn('class="side-drawer"', page.text)
        self.assertIn('role="dialog"', page.text)
        self.assertIn('class="drawer-backdrop"', page.text)
        self.assertIn('data-drawer-open', page.text)
        self.assertNotIn("<details open>", page.text)
        self.assertIn("$5.00", page.text)
        self.assertIn("YIKA 单笔限额", page.text)
        self.assertIn("$10.00", page.text)
        self.assertIn("$50.00", page.text)
        self.assertIn("$200.00", page.text)
        self.assertIn(
            ("card_status", "card_plus-001"), self.provider.calls
        )
        self.assertIn(
            ("card_balance", "card_plus-001"), self.provider.calls
        )
        self.assertIn(
            ("card_limits", "card_plus-001"), self.provider.calls
        )
        self.assertTrue(self.domain.get_card("card_plus-001").balance_fresh)

    def test_view_detail_failure_keeps_old_value_marks_stale_and_hides_material(self) -> None:
        provider = FakeCardProvider(
            readings={"card_plus-001": (999, "USD")},
            card_materials={
                "card_plus-001": DirectCardMaterial(
                    "5555555555554444", 11, 2031, "987"
                )
            },
            error_card_ids=("card_plus-001",),
        )
        console = self._console(MinimalYikaCoordinator(self.domain, provider))
        response = console.handle(
            "GET",
            "/console/cards?pool=plus&detail=card_plus-001",
            host_context=self.host_context,
        )
        self.assertEqual(200, response.status)
        self.assertIn("刷新失败，显示最近一次成功数据并标记过期", response.text)
        self.assertIn("$5.00", response.text)
        self.assertIn("数据已过期", response.text)
        self.assertNotIn("5555555555554444", response.text)
        self.assertNotIn(">987<", response.text)
        self.assertEqual(
            2,
            sum(
                len(self.domain.list_cards(pool))
                for pool in ("public", "plus", "pro_5x", "pro_20x")
            ),
        )

    def test_refresh_syncs_new_card_to_public_disabled_without_deleting_old(self) -> None:
        response = self.post("/console/yika/cards/refresh", {})
        self.assertEqual(303, response.status)
        location = dict(response.headers)["Location"]
        self.assertIn("YIKA+%E5%8D%A1%E7%89%87%E5%88%B7%E6%96%B0%E5%AE%8C%E6%88%90", location)
        page = self.get(location)
        self.assertIn("ACTIVE 余额成功 2 张", page.text)
        synced = self.domain.get_card("card_synced-001")
        self.assertEqual(("public", False, "ACTIVE"), (
            synced.pool_name,
            synced.enabled,
            synced.yika_status,
        ))
        self.assertEqual("card_public-001", self.domain.get_card("card_public-001").card_id)
        self.assertIn(("list_cards", "account"), self.provider.calls)
        self.assertIn(("card_balance", "card_plus-001"), self.provider.calls)
        self.assertIn(("card_balance", "card_synced-001"), self.provider.calls)

    def test_manual_refresh_reports_partial_balance_failure(self) -> None:
        provider = FakeCardProvider(
            readings={"card_plus-001": (500, "USD")},
            card_statuses={"card_failed-001": "ACTIVE"},
        )
        console = self._console(MinimalYikaCoordinator(self.domain, provider))

        response = console.handle(
            "POST",
            "/console/yika/cards/refresh",
            urlencode({"pool": "plus"}),
            host_context=self.host_context,
        )

        self.assertEqual(303, response.status)
        page = self.get(dict(response.headers)["Location"])
        self.assertIn("YIKA 卡片刷新部分完成", page.text)
        self.assertIn("ACTIVE 余额成功 1 张、失败 1 张", page.text)
        self.assertIn("失败卡已保留最近一次成功数据并标记过期", page.text)
        self.assertFalse(self.domain.get_card("card_failed-001").balance_fresh)

    def test_manual_refresh_requests_balances_only_for_active_cards(self) -> None:
        self.domain.sync_yika_card(
            "card_public-001", yika_status="CANCELED", currency="USD"
        )

        response = self.post("/console/yika/cards/refresh", {"pool": "plus"})

        self.assertEqual(303, response.status)
        page = self.get(dict(response.headers)["Location"])
        self.assertIn("YIKA 卡片刷新完成", page.text)
        self.assertIn("ACTIVE 余额成功 2 张", page.text)
        self.assertNotIn(("card_balance", "card_public-001"), self.provider.calls)

    def test_manual_refresh_all_balance_failures_stays_on_ssr_page(self) -> None:
        class AllBalanceFailingProvider(FakeCardProvider):
            def read_balance(self, card_id):
                return super().read_balance("missing-card")

        provider = AllBalanceFailingProvider(
            readings={"card_plus-001": (500, "USD")}
        )
        console = self._console(MinimalYikaCoordinator(self.domain, provider))

        response = console.handle(
            "POST",
            "/console/yika/cards/refresh",
            urlencode({"pool": "plus"}),
            host_context=self.host_context,
        )

        self.assertEqual(503, response.status)
        self.assertIn("<h1>卡池</h1>", response.text)
        self.assertIn("ACTIVE 余额刷新全部失败", response.text)
        self.assertIn("已保留最近一次成功数据并标记过期", response.text)

    def test_refresh_failure_stays_on_ssr_page_keeps_values_and_marks_stale(self) -> None:
        class FailingListProvider(FakeCardProvider):
            def list_cards(self):
                raise YikaProtocolError("synthetic-upstream-secret")

        console = self._console(
            MinimalYikaCoordinator(self.domain, FailingListProvider())
        )
        response = console.handle(
            "POST",
            "/console/yika/cards/refresh",
            urlencode({"pool": "plus"}),
            host_context=self.host_context,
        )
        self.assertEqual(503, response.status)
        self.assertIn("<h1>卡池</h1>", response.text)
        self.assertIn("YIKA 刷新失败", response.text)
        self.assertIn("已保留最近一次成功数据并标记过期", response.text)
        self.assertIn("$5.00", response.text)
        self.assertIn("数据已过期", response.text)
        self.assertNotIn("synthetic-upstream-secret", response.text)

    def test_refresh_without_credentials_explains_configuration_and_keeps_page(self) -> None:
        console = self._console(
            MinimalYikaCoordinator(self.domain, DisabledYikaCardProvider())
        )
        response = console.handle(
            "POST",
            "/console/yika/cards/refresh",
            urlencode({"pool": "plus"}),
            host_context=self.host_context,
        )
        self.assertEqual(503, response.status)
        self.assertIn("<h1>卡池</h1>", response.text)
        self.assertIn("YIKA 凭据未配置或未启用", response.text)
        self.assertIn("请先到集成配置保存并启用", response.text)
        self.assertIn("$5.00", response.text)
        self.assertIn("数据已过期", response.text)

    def test_pool_floor_local_limits_enable_and_move_controls(self) -> None:
        floor = self.post(
            "/console/pools/plus/minimum-balance",
            {"minimum_balance_usd": "6.00"},
        )
        self.assertEqual(303, floor.status)
        pool = next(item for item in self.domain.list_pools() if item.pool_name == "plus")
        self.assertEqual(600, pool.minimum_balance_minor)
        self.assertFalse(self.domain.get_card("card_plus-001").eligible)
        self.post(
            "/console/cards/card_plus-001/limits",
            {"use_limit": "0", "failure_limit": ""},
        )
        self.post(
            "/console/cards/card_plus-001/enabled", {"enabled": "false"}
        )
        moved = self.post(
            "/console/cards/card_plus-001/move",
            {"expected_pool": "plus", "target_pool": "pro_5x"},
        )
        self.assertEqual(303, moved.status)
        self.assertTrue(dict(moved.headers)["Location"].startswith("/console/cards?"))
        card = self.domain.get_card("card_plus-001")
        self.assertEqual(("pro_5x", False, 0), (
            card.pool_name,
            card.enabled,
            card.use_limit,
        ))

    def test_occupied_card_exposes_only_view_and_refresh(self) -> None:
        lock = self.domain.obtain_card("order_route", "plus")
        self.assertIsNotNone(lock)
        assert lock is not None
        page = self.get(
            f"/console/cards?pool=plus&detail={lock.card_id}"
        ).text
        prefix = f"/console/yika/cards/{lock.card_id}"
        self.assertIn(f'action="{prefix}/refresh"', page)
        for action in (
            "recharge",
            "refund",
            "freeze",
            "unfreeze",
            "limit-update",
        ):
            self.assertNotIn(f'action="{prefix}/{action}"', page)
        self.assertNotIn(
            f'action="/console/cards/{lock.card_id}/enabled"', page
        )
        self.assertNotIn(
            f'action="/console/cards/{lock.card_id}/move"', page
        )
        blocked = self.post(
            f"{prefix}/recharge",
            {
                "idempotency_key": self.yika.new_idempotency_key(),
                "amount_usd": "1.00",
            },
        )
        self.assertEqual(409, blocked.status)

    def test_card_write_failure_stays_on_card_ssr_page_without_key_echo(self) -> None:
        disabled = MinimalYikaCoordinator(
            self.domain, DisabledYikaCardProvider()
        )
        console = self._console(disabled)
        key = disabled.new_idempotency_key()
        response = console.handle(
            "POST",
            "/console/yika/cards/card_plus-001/freeze",
            urlencode({"idempotency_key": key}),
            host_context=self.host_context,
        )
        self.assertEqual(503, response.status)
        self.assertIn("<h1>卡池</h1>", response.text)
        self.assertIn("页面不会人工改写供应方结果", response.text)
        self.assertNotIn(key, response.text)
        self.assertEqual([], self.domain.list_yika_operations())

    def test_usd_inputs_are_strict_and_convert_to_internal_minor_units(self) -> None:
        invalid_values = ("-1", "NaN", "1.001", "1e2", "+1", ".25")
        for value in invalid_values:
            with self.subTest(value=value):
                response = self.post(
                    "/console/yika/cards/card_plus-001/recharge",
                    {
                        "idempotency_key": self.yika.new_idempotency_key(),
                        "amount_usd": value,
                    },
                )
                self.assertEqual(400, response.status)
        self.assertEqual([], self.domain.list_yika_operations())

        self.domain.register_card("card_money-002", pool_name="plus", balance_minor=500)
        self.domain.register_card("card_money-003", pool_name="plus", balance_minor=500)
        recharge = self.post(
            "/console/yika/cards/card_plus-001/recharge",
            {
                "idempotency_key": self.yika.new_idempotency_key(),
                "amount_usd": "12.34",
            },
        )
        refund = self.post(
            "/console/yika/cards/card_money-002/refund",
            {
                "idempotency_key": self.yika.new_idempotency_key(),
                "amount_usd": "123456789.99",
            },
        )
        limits = self.post(
            "/console/yika/cards/card_money-003/limit-update",
            {
                "idempotency_key": self.yika.new_idempotency_key(),
                "per_transaction_limit_usd": "1",
                "daily_limit_usd": "2.50",
                "monthly_limit_usd": "300.00",
            },
        )
        opened = self.post(
            "/console/yika/operations/open",
            {
                "quantity": "1",
                "card_bin_code": "991004",
                "amount_usd": "3.24",
                "card_alias": "Managed card",
                "cardholder_first_name": "",
                "cardholder_last_name": "",
            },
        )
        self.assertEqual((303, 303, 303, 303), (
            recharge.status,
            refund.status,
            limits.status,
            opened.status,
        ))
        by_type = {
            item.operation_type: item
            for item in self.domain.list_yika_operations()
        }
        self.assertEqual(1234, by_type["RECHARGE"].amount_minor)
        self.assertEqual(12_345_678_999, by_type["REFUND"].amount_minor)
        self.assertEqual(324, by_type["OPEN_CARD"].amount_minor)
        limit = by_type["LIMIT_UPDATE"]
        self.assertEqual((100, 250, 30_000), (
            limit.per_transaction_limit_minor,
            limit.daily_limit_minor,
            limit.monthly_limit_minor,
        ))

    def test_fee_quote_uses_usd_contract_and_never_exposes_minor_field(self) -> None:
        response = self.post(
            "/console/yika/fee-quote",
            {
                "operation_type": "OPEN_CARD",
                "card_bin_code": "991004",
                "amount_usd": "3.24",
            },
        )
        self.assertEqual(200, response.status)
        payload = json.loads(response.text)
        self.assertEqual(
            {
                "ok": True,
                "total_fee_usd": "0.00",
                "account_fee_usd": "0.00",
                "card_fee_usd": "0.00",
            },
            payload,
        )
        account = self.get("/console/yika/account").text
        card = self.get("/console/cards?pool=plus").text
        self.assertIn("$3.24", account)
        self.assertIn("$4.00", account)
        self.assertIn("2026-08-08T00:00:00Z", account)
        self.assertIn('name="amount_usd"', account)
        self.assertIn('step="0.01"', account)
        self.assertNotIn("美分", account + card)
        self.assertNotIn('name="amount_minor"', account + card)

    def test_account_ledger_remains_visible_when_balance_read_fails(self) -> None:
        class BalanceFailingProvider(FakeCardProvider):
            def read_account_balance(self):
                raise YikaProtocolError("synthetic-account-secret")

        provider = BalanceFailingProvider(
            ledger=(
                ProviderLedgerEntry(
                    700, 100, 600, "USD", "2026-08-09T01:02:03Z"
                ),
            )
        )
        console = self._console(MinimalYikaCoordinator(self.domain, provider))
        page = console.handle(
            "GET", "/console/yika/account", host_context=self.host_context
        )
        self.assertEqual(200, page.status)
        self.assertIn("YIKA 账户余额当前不可用", page.text)
        self.assertIn("$7.00", page.text)
        self.assertIn("$1.00", page.text)
        self.assertIn("$6.00", page.text)
        self.assertIn("2026-08-09T01:02:03Z", page.text)
        self.assertNotIn("synthetic-account-secret", page.text)

    def test_batch_open_queues_one_to_one_hundred_without_provider_write(self) -> None:
        before_calls = tuple(self.provider.calls)
        response = self.post(
            "/console/yika/operations/open",
            {
                "quantity": "3",
                "card_bin_code": "991004",
                "amount_usd": "3.24",
                "card_alias": "Managed card",
                "cardholder_first_name": "",
                "cardholder_last_name": "",
            },
        )
        self.assertEqual(303, response.status)
        location = dict(response.headers)["Location"]
        self.assertIn("queued=3", location)
        operations = [
            item
            for item in self.domain.list_yika_operations()
            if item.operation_type == "OPEN_CARD"
        ]
        self.assertEqual(3, len(operations))
        self.assertEqual({"QUEUED"}, {item.status for item in operations})
        self.assertEqual(3, len({item.idempotency_key for item in operations}))
        self.assertEqual(before_calls, tuple(self.provider.calls))
        page = self.get(location)
        self.assertIn("已加入开卡队列 3 项", page.text)
        for item in operations:
            self.assertNotIn(item.idempotency_key, page.text)

        for quantity in ("0", "101"):
            with self.subTest(quantity=quantity):
                invalid = self.post(
                    "/console/yika/operations/open",
                    {
                        "quantity": quantity,
                        "card_bin_code": "991004",
                        "amount_usd": "",
                        "card_alias": "Managed card",
                        "cardholder_first_name": "",
                        "cardholder_last_name": "",
                    },
                )
                self.assertEqual(400, invalid.status)
                self.assertIn("<h1>YIKA</h1>", invalid.text)
                self.assertIn("开卡数量必须为 1–100", invalid.text)
        self.assertEqual(3, len(self.domain.list_yika_operations()))

    def test_batch_open_when_real_writes_closed_stays_inline_and_queues_nothing(self) -> None:
        disabled = MinimalYikaCoordinator(
            self.domain, DisabledYikaCardProvider()
        )
        console = self._console(disabled)
        response = console.handle(
            "POST",
            "/console/yika/operations/open",
            urlencode(
                {
                    "quantity": "2",
                    "card_bin_code": "991004",
                    "amount_usd": "",
                    "card_alias": "Managed card",
                    "cardholder_first_name": "",
                    "cardholder_last_name": "",
                }
            ),
            host_context=self.host_context,
        )
        self.assertEqual(503, response.status)
        self.assertIn("<h1>YIKA</h1>", response.text)
        self.assertIn("真实操作当前关闭", response.text)
        self.assertIn("未加入队列", response.text)
        self.assertNotIn("yik_", response.text)
        self.assertEqual([], self.domain.list_yika_operations())

    def test_open_card_accepts_blank_optional_initial_amount(self) -> None:
        opened = self.post(
            "/console/yika/operations/open",
            {
                "quantity": "1",
                "card_bin_code": "991004",
                "amount_usd": "",
                "card_alias": "Managed card",
                "cardholder_first_name": "",
                "cardholder_last_name": "",
            },
        )
        self.assertEqual(303, opened.status)
        operation = next(
            item
            for item in self.domain.list_yika_operations()
            if item.operation_type == "OPEN_CARD"
        )
        self.assertIsNone(operation.amount_minor)
        account = self.get("/console/yika/account").text
        self.assertIn("初始金额（USD，可选）", account)

    def test_manual_review_only_offers_query_and_hides_idempotency_key(self) -> None:
        result = ProviderOperationResult(
            "MANUAL_REVIEW",
            "provider_order_manual",
            "provider_request_manual",
            "2026-08-09T00:00:00Z",
        )
        provider = FakeCardProvider(operation_script=(result,))
        yika = MinimalYikaCoordinator(self.domain, provider)
        key = yika.new_idempotency_key()
        operation = yika.submit(
            YikaOperationRequest("FREEZE", key, card_id="card_plus-001")
        )
        console = self._console(yika)
        page = console.handle(
            "GET", "/console/yika/operations", host_context=self.host_context
        ).text
        self.assertIn(
            f'/console/yika/operations/{operation.operation_id}/query', page
        )
        self.assertIn("查询最新状态", page)
        self.assertNotIn(key, page)
        self.assertNotIn("人工改为成功", page)
        self.assertNotIn("人工改为失败", page)

    def test_operation_filters_cover_type_status_and_operation_or_card_id(self) -> None:
        queued = self.yika.queue_open_batch(
            (
                YikaOperationRequest(
                    "OPEN_CARD",
                    self.yika.new_idempotency_key(),
                    card_bin_code="991004",
                ),
            )
        )[0]
        freeze = self.domain.create_yika_operation(
            "FREEZE",
            self.yika.new_idempotency_key(),
            card_id="card_plus-001",
        ).operation

        by_type = self.get(
            "/console/yika/operations?" + urlencode({"operation_type": "OPEN_CARD"})
        )
        self.assertEqual(200, by_type.status)
        self.assertIn(queued.operation_id, by_type.text)
        self.assertNotIn(freeze.operation_id, by_type.text)
        self.assertIn("开卡", by_type.text)
        self.assertIn("排队中", by_type.text)

        by_status = self.get(
            "/console/yika/operations?" + urlencode({"status": "UNCERTAIN"})
        )
        self.assertIn(freeze.operation_id, by_status.text)
        self.assertNotIn(queued.operation_id, by_status.text)
        self.assertIn("查询最新状态", by_status.text)

        by_card = self.get(
            "/console/yika/operations?" + urlencode({"q": "card_plus-001"})
        )
        self.assertIn(freeze.operation_id, by_card.text)
        self.assertNotIn(queued.operation_id, by_card.text)
        self.assertIn('name="operation_type"', by_card.text)
        self.assertIn('name="status"', by_card.text)

    def test_manual_query_failure_stays_inline_and_does_not_rewrite_result(self) -> None:
        operation = self.domain.create_yika_operation(
            "FREEZE",
            self.yika.new_idempotency_key(),
            card_id="card_plus-001",
        ).operation

        class QueryFailingCoordinator:
            def __init__(self, delegate):
                self._delegate = delegate

            def __getattr__(self, name):
                return getattr(self._delegate, name)

            def query_latest(self, operation_id):
                raise YikaProtocolError("synthetic-query-secret")

        console = self._console(QueryFailingCoordinator(self.yika))
        response = console.handle(
            "POST",
            f"/console/yika/operations/{operation.operation_id}/query",
            "",
            host_context=self.host_context,
        )
        self.assertEqual(503, response.status)
        self.assertIn("<h1>YIKA</h1>", response.text)
        self.assertIn("页面不会人工改写结果", response.text)
        self.assertNotIn("synthetic-query-secret", response.text)
        unchanged = self.domain.get_yika_operation(operation.operation_id)
        self.assertEqual(operation.status, unchanged.status)
        self.assertEqual(operation.attempt_count, unchanged.attempt_count)

    def test_sensitive_identifiers_fail_closed_without_rendering(self) -> None:
        valid_page = self.get("/console/cards?pool=plus")
        self.assertEqual(200, valid_page.status)
        self.assertNotIn("setInterval", valid_page.text)
        self.assertNotIn("location.reload", valid_page.text)
        self.assertNotIn("20000", valid_page.text)

        sensitive_values = (
            "4111111111111111",
            *REQUIRED_SENSITIVE_SHAPES,
            "api_key:synthetic",
            "api-key:synthetic",
            "apikey:synthetic",
            "secret:synthetic",
            "credential:synthetic",
            "password:synthetic",
            "passwd:synthetic",
            "client_secret:synthetic",
            "client-secret:synthetic",
            "sk_live_synthetic",
            "ghp_synthetic",
            "github_pat_synthetic",
        )
        for value in sensitive_values:
            for path in (
                "/console/cards?" + urlencode({"pool": "plus", "q": value}),
                "/console/cards?" + urlencode({"pool": "plus", "detail": value}),
            ):
                with self.subTest(path=path):
                    response = self.get(path)
                    self.assertEqual(400, response.status)
                    self.assertNotIn(value, response.text)

        creation = self.domain.create_yika_operation(
            "FREEZE",
            "yik_" + "f" * 48,
            card_id="card_plus-001",
        )
        secret = "session:synthetic-secret"
        self.domain.connection.execute(
            "UPDATE yika_card_operations SET provider_order_id = ? "
            "WHERE operation_id = ?",
            (secret, creation.operation.operation_id),
        )
        response = self.get("/console/yika/operations")
        self.assertEqual(400, response.status)
        self.assertNotIn(secret, response.text)
        self.domain.connection.execute(
            "UPDATE yika_card_operations SET provider_order_id = NULL "
            "WHERE operation_id = ?",
            (creation.operation.operation_id,),
        )
        bin_creation = self.domain.create_yika_operation(
            "OPEN_CARD",
            "yik_" + "e" * 48,
            card_bin_code="991004",
        )

        for value in REQUIRED_SENSITIVE_SHAPES:
            with self.subTest(rendered_field="card_id", value=value):
                self.domain.connection.execute(
                    "UPDATE cards SET card_id = ? WHERE card_id = 'card_public-001'",
                    (value,),
                )
                response = self.get("/console/cards?pool=public")
                self.assertEqual(400, response.status)
                self.assertNotIn(value, response.text)
                self.domain.connection.execute(
                    "UPDATE cards SET card_id = 'card_public-001' WHERE card_id = ?",
                    (value,),
                )

            with self.subTest(rendered_field="provider_order_id", value=value):
                self.domain.connection.execute(
                    "UPDATE yika_card_operations SET provider_order_id = ? "
                    "WHERE operation_id = ?",
                    (value, creation.operation.operation_id),
                )
                response = self.get("/console/yika/operations")
                self.assertEqual(400, response.status)
                self.assertNotIn(value, response.text)
                self.domain.connection.execute(
                    "UPDATE yika_card_operations SET provider_order_id = NULL "
                    "WHERE operation_id = ?",
                    (creation.operation.operation_id,),
                )

            with self.subTest(rendered_field="card_bin_code", value=value):
                self.domain.connection.execute(
                    "UPDATE yika_card_operations SET card_bin_code = ? "
                    "WHERE operation_id = ?",
                    (value, bin_creation.operation.operation_id),
                )
                response = self.get("/console/yika/operations")
                self.assertEqual(400, response.status)
                self.assertNotIn(value, response.text)
                self.domain.connection.execute(
                    "UPDATE yika_card_operations SET card_bin_code = '991004' "
                    "WHERE operation_id = ?",
                    (bin_creation.operation.operation_id,),
                )

    def test_malformed_forms_and_removed_execution_routes_fail(self) -> None:
        extra = self.post(
            "/console/cards/card_plus-001/enabled",
            "enabled=false&unexpected=value",
        )
        duplicate = self.post(
            "/console/cards/card_plus-001/enabled",
            "enabled=false&enabled=true",
        )
        self.assertEqual((400, 400), (extra.status, duplicate.status))
        for path in (
            "/console/cards/card_plus-001/occupied",
            "/console/cards/card_plus-001/result",
            "/console/cards/card_plus-001/manual-release",
            "/console/cards/card_plus-001/balance",
        ):
            self.assertEqual(404, self.post(path, {}).status)
        page = self.get("/console/cards?pool=plus").text
        self.assertNotIn("processing_order_ref", page)
        self.assertNotIn("card_lock_ref", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)


if __name__ == "__main__":
    unittest.main()
