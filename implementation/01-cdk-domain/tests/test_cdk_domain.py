import inspect
import queue
import sqlite3
import tempfile
import threading
import unittest
from collections import Counter
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cdk_domain import (
    SCHEMA_VERSIONS,
    CdkDomain,
    CdkNotFound,
    DuplicateCode,
    IdempotencyConflict,
    InvalidCategory,
    InvalidState,
    LockNotExpired,
    OutOfStock,
    SchemaConflict,
)


VALID_CATEGORIES = ("plus", "pro_5x", "pro_20x")
BASE_NOW = datetime(2026, 8, 8, 0, 0, 0, tzinfo=timezone.utc)
PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_TMP_ROOT = PROJECT_ROOT / ".test-tmp"


def _later(seconds, base=BASE_NOW):
    return base + timedelta(seconds=seconds)


def _mapping(value):
    if isinstance(value, dict):
        return value
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "_asdict"):
        return value._asdict()
    if hasattr(value, "__dict__"):
        return {
            key: item
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    return None


def _field(value, *names):
    mapped = _mapping(value)
    if mapped is not None:
        for name in names:
            if name in mapped:
                return mapped[name]
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    raise AssertionError(f"DTO is missing required field; expected one of {names!r}")


def _page_items(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)

    mapped = _mapping(value)
    if mapped is not None:
        for name in ("items", "rows", "results", "data"):
            if name in mapped:
                nested = mapped[name]
                if isinstance(nested, (list, tuple)):
                    return list(nested)
        if "status" in mapped and "category" in mapped:
            return [value]

    for name in ("items", "rows", "results", "data"):
        if hasattr(value, name):
            nested = getattr(value, name)
            if isinstance(nested, (list, tuple)):
                return list(nested)
    raise AssertionError("Page DTO must be a sequence or expose items/rows/results/data")


def _assert_no_code_fields(testcase, value):
    banned = {"code", "cdk", "cdk_code", "raw_cdk", "issued_code"}
    if isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_code_fields(testcase, item)
        return

    mapped = _mapping(value)
    if mapped is None:
        for name in banned:
            testcase.assertFalse(
                hasattr(value, name),
                f"redacted DTO unexpectedly exposes {name!r}",
            )
        return

    for key, item in mapped.items():
        testcase.assertNotIn(
            str(key).casefold(),
            banned,
            f"redacted DTO unexpectedly exposes {key!r}",
        )
        if isinstance(item, (dict, list, tuple)) or is_dataclass(item):
            _assert_no_code_fields(testcase, item)


def _issued_code(value):
    if isinstance(value, str):
        return value
    return _field(value, "code", "issued_code", "cdk")


def _entity_id(value):
    return _field(value, "cdk_id", "id")


def _inventory_total(value, category=None):
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)):
        total = 0
        matched = False
        for item in value:
            mapped = _mapping(item)
            if mapped is None:
                continue
            item_category = mapped.get("category", category)
            if category is not None and item_category != category:
                continue
            for key in ("total", "count", "quantity"):
                if key in mapped:
                    total += int(mapped[key])
                    matched = True
                    break
        if matched:
            return total

    mapped = _mapping(value)
    if mapped is None:
        raise AssertionError("Inventory DTO is not inspectable")

    if category is not None and category in mapped:
        return _inventory_total(mapped[category], category=None)
    for container in ("categories", "items", "rows", "results", "data"):
        if container in mapped:
            return _inventory_total(mapped[container], category=category)
    if category is not None and mapped.get("category") not in (None, category):
        return 0
    for key in ("total", "count", "quantity"):
        if key in mapped:
            return int(mapped[key])

    numeric = [
        int(item)
        for key, item in mapped.items()
        if key not in {"category", "status"}
        and isinstance(item, int)
        and not isinstance(item, bool)
    ]
    if numeric:
        return sum(numeric)
    raise AssertionError("Inventory DTO does not expose an aggregate count")


class CdkDomainTests(unittest.TestCase):
    def setUp(self):
        TEST_TMP_ROOT.mkdir(exist_ok=True)
        self.temp_dir = tempfile.TemporaryDirectory(dir=TEST_TMP_ROOT)
        self.db_path = str(Path(self.temp_dir.name) / "cdk-domain.sqlite3")
        self.domain = CdkDomain(self.db_path)
        self.domain.initialize()

    def tearDown(self):
        self.domain.close()
        self.temp_dir.cleanup()
        try:
            TEST_TMP_ROOT.rmdir()
        except OSError:
            pass

    def _rows(self, category=None, status=None, limit=50, offset=0):
        if category is None:
            result = self.domain.all_page(
                category=None,
                status=status,
                limit=limit,
                offset=offset,
            )
        else:
            result = self.domain.category_page(
                category,
                status=status,
                limit=limit,
                offset=offset,
            )
        rows = _page_items(result)
        _assert_no_code_fields(self, result)
        return rows

    def _single_row(self, category):
        rows = self._rows(category=category)
        self.assertEqual(1, len(rows))
        return rows[0]

    def _status_counts(self, category):
        return Counter(_field(row, "status", "state") for row in self._rows(category))

    def _create_and_issue(self, category, code, suffix, now=BASE_NOW):
        self.domain.create_codes(category, [code], now=now)
        self.domain.lock_for_store_order(
            f"store-{suffix}",
            category,
            _later(60, now),
            f"lock-{suffix}",
            now=now,
        )
        issued = self.domain.issue_for_paid_order(
            f"store-{suffix}",
            f"issue-{suffix}",
            now=_later(1, now),
        )
        return _issued_code(issued)

    def test_fixed_categories_and_no_uncategorized_pool(self):
        for index, category in enumerate(VALID_CATEGORIES):
            self.domain.create_codes(
                category,
                [f"FIXED-CATEGORY-{index}"],
                now=BASE_NOW,
            )

        for category in VALID_CATEGORIES:
            self.assertEqual(1, _inventory_total(self.domain.inventory(category), category))

        for invalid in (None, "", "PLUS", "basic", "pro_10x"):
            with self.subTest(category=invalid):
                with self.assertRaises(InvalidCategory):
                    self.domain.create_codes(
                        invalid,
                        [f"INVALID-CATEGORY-{invalid!s}"],
                        now=BASE_NOW,
                    )

    def test_codes_are_trimmed_and_globally_unique_case_insensitively(self):
        self.domain.create_codes(
            "plus",
            ["  ABC-FIXTURE-001  "],
            now=BASE_NOW,
        )

        with self.assertRaises(DuplicateCode):
            self.domain.create_codes(
                "pro_5x",
                ["ABC-FIXTURE-001"],
                now=BASE_NOW,
            )
        with self.assertRaises(DuplicateCode):
            self.domain.create_codes(
                "pro_20x",
                ["abc-fixture-001"],
                now=BASE_NOW,
            )

        issued = self._issue_existing("plus", "trimmed")
        self.assertEqual("ABC-FIXTURE-001", issued)

    def _issue_existing(self, category, suffix, now=BASE_NOW):
        self.domain.lock_for_store_order(
            f"store-{suffix}",
            category,
            _later(60, now),
            f"lock-{suffix}",
            now=now,
        )
        result = self.domain.issue_for_paid_order(
            f"store-{suffix}",
            f"issue-{suffix}",
            now=_later(1, now),
        )
        return _issued_code(result)

    def test_duplicate_inside_batch_rolls_back_whole_batch(self):
        with self.assertRaises(DuplicateCode):
            self.domain.create_codes(
                "plus",
                ["BATCH-ATOMIC-001", "batch-atomic-001"],
                now=BASE_NOW,
            )
        self.assertEqual(0, _inventory_total(self.domain.inventory("plus"), "plus"))

    def test_legacy_disabled_import_is_idempotent_and_never_reusable(self):
        records = [("legacy-ref-001", " LEGACY-DISABLED-001 ", "plus")]
        self.domain.import_legacy_disabled(records, now=BASE_NOW)
        first_status = _field(self._single_row("plus"), "status", "state")

        self.domain.import_legacy_disabled(records, now=_later(1))
        self.assertEqual(1, len(self._rows(category="plus")))
        self.assertEqual(
            first_status,
            _field(self._single_row("plus"), "status", "state"),
        )

        for duplicate in ("LEGACY-DISABLED-001", "legacy-disabled-001"):
            with self.subTest(code=duplicate):
                with self.assertRaises(DuplicateCode):
                    self.domain.create_codes("pro_5x", [duplicate], now=_later(2))

        with self.assertRaises(IdempotencyConflict):
            self.domain.import_legacy_disabled(
                [("legacy-ref-001", "LEGACY-DISABLED-CHANGED", "plus")],
                now=_later(2),
            )
        with self.assertRaises(OutOfStock):
            self.domain.lock_for_store_order(
                "store-legacy-disabled",
                "plus",
                _later(60),
                "lock-legacy-disabled",
                now=_later(3),
            )

    def test_lock_and_issue_allocate_one_code_and_replay_same_issue(self):
        self.domain.create_codes(
            "plus",
            ["ONE-ORDER-001", "ONE-ORDER-002"],
            now=BASE_NOW,
        )
        initial_status = _field(self._rows(category="plus")[0], "status", "state")

        self.domain.lock_for_store_order(
            "store-order-one",
            "plus",
            _later(60),
            "lock-one",
            now=BASE_NOW,
        )
        self.domain.lock_for_store_order(
            "store-order-one",
            "plus",
            _later(60),
            "lock-one",
            now=_later(1),
        )

        after_lock = self._status_counts("plus")
        self.assertEqual(1, after_lock[initial_status])
        locked_statuses = [status for status, count in after_lock.items() if count == 1]
        self.assertEqual(2, len(locked_statuses))
        locked_status = next(status for status in locked_statuses if status != initial_status)

        first_issue = self.domain.issue_for_paid_order(
            "store-order-one",
            "issue-one",
            now=_later(2),
        )
        replay_issue = self.domain.issue_for_paid_order(
            "store-order-one",
            "issue-one",
            now=_later(3),
        )
        self.assertEqual(_issued_code(first_issue), _issued_code(replay_issue))
        self.assertEqual(2, len(self._rows(category="plus")))
        after_issue = self._status_counts("plus")
        self.assertEqual(1, after_issue[initial_status])
        issued_status = next(status for status in after_issue if status != initial_status)
        self.assertNotEqual(locked_status, issued_status)

    def test_issue_replay_uses_snapshot_after_submit_and_disable(self):
        code = "ISSUE-SNAPSHOT-001"
        self.domain.create_codes("pro_5x", [code], now=BASE_NOW)
        self.domain.lock_for_store_order(
            "store-issue-snapshot",
            "pro_5x",
            _later(60),
            "lock-issue-snapshot",
            now=BASE_NOW,
        )
        first = self.domain.issue_for_paid_order(
            "store-issue-snapshot",
            "issue-snapshot",
            now=_later(1),
        )
        self.domain.submit(
            code,
            "processing-issue-snapshot",
            "submit-issue-snapshot",
            now=_later(2),
        )
        self.domain.disable(
            _entity_id(first),
            "snapshot-disable",
            "disable-issue-snapshot",
            now=_later(3),
        )

        replay = self.domain.issue_for_paid_order(
            "store-issue-snapshot",
            "issue-snapshot",
            now=_later(4),
        )
        self.assertEqual(first, replay)
        self.assertEqual("issued", _field(replay, "status"))

    def test_release_replay_uses_snapshot_after_code_is_reused(self):
        self.domain.create_codes("plus", ["RELEASE-SNAPSHOT-001"], now=BASE_NOW)
        self.domain.lock_for_store_order(
            "store-release-snapshot",
            "plus",
            _later(60),
            "lock-release-snapshot",
            now=BASE_NOW,
        )
        first = self.domain.release_for_unpaid_timeout(
            "store-release-snapshot",
            "release-snapshot",
            now=_later(60),
        )

        self.domain.lock_for_store_order(
            "store-after-release-snapshot",
            "plus",
            _later(120),
            "lock-after-release-snapshot",
            now=_later(61),
        )
        self.domain.issue_for_paid_order(
            "store-after-release-snapshot",
            "issue-after-release-snapshot",
            now=_later(62),
        )

        replay = self.domain.release_for_unpaid_timeout(
            "store-release-snapshot",
            "release-snapshot",
            now=_later(63),
        )
        self.assertEqual(first, replay)
        self.assertEqual("available", _field(replay, "cdk_status", "status"))

    def test_initialize_backfills_missing_operation_result_table(self):
        self.domain.create_codes(
            "plus",
            ["BACKFILL-ISSUE-001", "BACKFILL-RELEASE-001"],
            now=BASE_NOW,
        )
        self.domain.lock_for_store_order(
            "store-backfill-issue",
            "plus",
            _later(60),
            "lock-backfill-issue",
            now=BASE_NOW,
        )
        issued = self.domain.issue_for_paid_order(
            "store-backfill-issue",
            "issue-backfill",
            now=_later(1),
        )
        self.domain.lock_for_store_order(
            "store-backfill-release",
            "plus",
            _later(60),
            "lock-backfill-release",
            now=BASE_NOW,
        )
        released = self.domain.release_for_unpaid_timeout(
            "store-backfill-release",
            "release-backfill",
            now=_later(60),
        )
        self.domain.close()

        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute("DROP TABLE store_order_operation_results")
            connection.commit()
        finally:
            connection.close()

        self.domain = CdkDomain(self.db_path)
        self.domain.initialize()
        self.assertEqual(
            issued,
            self.domain.issue_for_paid_order(
                "store-backfill-issue",
                "issue-backfill",
                now=_later(100),
            ),
        )
        self.assertEqual(
            released,
            self.domain.release_for_unpaid_timeout(
                "store-backfill-release",
                "release-backfill",
                now=_later(100),
            ),
        )

    def test_idempotency_key_cannot_be_reused_for_different_lock(self):
        self.domain.create_codes(
            "plus",
            ["IDEMPOTENCY-001", "IDEMPOTENCY-002"],
            now=BASE_NOW,
        )
        self.domain.lock_for_store_order(
            "store-idem-one",
            "plus",
            _later(60),
            "shared-lock-key",
            now=BASE_NOW,
        )
        with self.assertRaises(IdempotencyConflict):
            self.domain.lock_for_store_order(
                "store-idem-two",
                "plus",
                _later(60),
                "shared-lock-key",
                now=BASE_NOW,
            )

    def test_unpaid_release_requires_expiry_then_returns_code_to_inventory(self):
        self.domain.create_codes("plus", ["TIMEOUT-001"], now=BASE_NOW)
        initial_status = _field(self._single_row("plus"), "status", "state")
        self.domain.lock_for_store_order(
            "store-timeout",
            "plus",
            _later(60),
            "lock-timeout",
            now=BASE_NOW,
        )

        with self.assertRaises(LockNotExpired):
            self.domain.release_for_unpaid_timeout(
                "store-timeout",
                "release-too-early",
                now=_later(59),
            )

        self.domain.release_for_unpaid_timeout(
            "store-timeout",
            "release-timeout",
            now=_later(60),
        )
        self.domain.release_for_unpaid_timeout(
            "store-timeout",
            "release-timeout",
            now=_later(61),
        )
        self.assertEqual(initial_status, _field(self._single_row("plus"), "status", "state"))

        issued = self._issue_existing("plus", "after-timeout", now=_later(62))
        self.assertEqual("TIMEOUT-001", issued)

    def test_issued_code_does_not_auto_expire(self):
        issued = self._create_and_issue(
            "pro_5x",
            "ISSUED-NO-EXPIRY-001",
            "no-expiry",
        )
        issued_status = _field(self._single_row("pro_5x"), "status", "state")

        with self.assertRaises(InvalidState):
            self.domain.release_for_unpaid_timeout(
                "store-no-expiry",
                "late-release",
                now=_later(10_000),
            )
        self.assertEqual(issued_status, _field(self._single_row("pro_5x"), "status", "state"))

        result = self.domain.submit(
            issued,
            "processing-no-expiry",
            "submit-no-expiry",
            now=_later(10_001),
        )
        self.assertEqual("pro_5x", _field(result, "category"))

    def test_submit_has_no_expected_category_trims_and_binds_once(self):
        signature = inspect.signature(self.domain.submit)
        self.assertNotIn("expected_category", signature.parameters)

        issued = self._create_and_issue(
            "pro_20x",
            "Case-Sensitive-CDK-001",
            "submit",
        )
        with self.assertRaises(CdkNotFound):
            self.domain.submit(
                issued.lower(),
                "processing-wrong-case",
                "submit-wrong-case",
                now=_later(2),
            )

        first = self.domain.submit(
            f"  {issued}\t",
            "processing-submit",
            "submit-once",
            now=_later(3),
        )
        self.assertEqual("pro_20x", _field(first, "category"))
        replay = self.domain.submit(
            issued,
            "processing-submit",
            "submit-once",
            now=_later(4),
        )
        self.assertEqual("pro_20x", _field(replay, "category"))

        with self.assertRaises(InvalidState):
            self.domain.submit(
                issued,
                "processing-other",
                "submit-other",
                now=_later(5),
            )
        with self.assertRaises(TypeError):
            self.domain.submit(
                issued,
                "processing-submit",
                "unexpected-category-argument",
                expected_category="pro_20x",
            )

    def test_submit_rejects_unissued_code(self):
        self.domain.create_codes("plus", ["NOT-ISSUED-001"], now=BASE_NOW)
        with self.assertRaises(InvalidState):
            self.domain.submit(
                "NOT-ISSUED-001",
                "processing-not-issued",
                "submit-not-issued",
                now=_later(1),
            )

    def test_redeem_requires_submitted_code_and_is_idempotent(self):
        issued = self._create_and_issue(
            "plus",
            "REDEEM-001",
            "redeem",
        )
        self.domain.submit(
            issued,
            "processing-redeem",
            "submit-redeem",
            now=_later(2),
        )
        submitted_status = _field(self._single_row("plus"), "status", "state")

        self.domain.redeem(
            "processing-redeem",
            "success-fact-001",
            "redeem-once",
            now=_later(3),
        )
        self.domain.redeem(
            "processing-redeem",
            "success-fact-001",
            "redeem-once",
            now=_later(4),
        )
        redeemed_status = _field(self._single_row("plus"), "status", "state")
        self.assertNotEqual(submitted_status, redeemed_status)

        with self.assertRaises(IdempotencyConflict):
            self.domain.redeem(
                "processing-redeem",
                "success-fact-changed",
                "redeem-once",
                now=_later(5),
            )

    def test_disable_is_terminal_idempotent_and_not_available(self):
        self.domain.create_codes("plus", ["DISABLE-001"], now=BASE_NOW)
        row = self._single_row("plus")
        cdk_id = _entity_id(row)
        before_status = _field(row, "status", "state")

        self.domain.disable(
            cdk_id,
            "fixture-disabled",
            "disable-once",
            now=_later(1),
        )
        self.domain.disable(
            cdk_id,
            "fixture-disabled",
            "disable-once",
            now=_later(2),
        )
        self.assertNotEqual(
            before_status,
            _field(self._single_row("plus"), "status", "state"),
        )

        with self.assertRaises(OutOfStock):
            self.domain.lock_for_store_order(
                "store-disabled",
                "plus",
                _later(100),
                "lock-disabled",
                now=_later(3),
            )
        with self.assertRaises(IdempotencyConflict):
            self.domain.disable(
                cdk_id,
                "changed-reason",
                "disable-once",
                now=_later(3),
            )
        with self.assertRaises(CdkNotFound):
            self.domain.disable(
                999_999_999,
                "fixture-missing",
                "disable-missing",
                now=_later(3),
            )

    def test_inventory_and_pages_filter_paginate_and_never_expose_codes(self):
        fixtures = {
            "plus": ["PAGE-PLUS-001", "PAGE-PLUS-002", "PAGE-PLUS-003"],
            "pro_5x": ["PAGE-PRO5-001", "PAGE-PRO5-002"],
            "pro_20x": ["PAGE-PRO20-001"],
        }
        for category, codes in fixtures.items():
            self.domain.create_codes(category, codes, now=BASE_NOW)

        inventory = self.domain.inventory()
        _assert_no_code_fields(self, inventory)
        self.assertEqual(
            ["plus", "pro_5x", "pro_20x"],
            [_field(row, "category") for row in inventory],
        )
        for category, codes in fixtures.items():
            self.assertEqual(len(codes), _inventory_total(inventory, category))
            filtered = self.domain.inventory(category)
            _assert_no_code_fields(self, filtered)
            self.assertEqual(len(codes), _inventory_total(filtered, category))

        plus_first = self._rows(category="plus", limit=2, offset=0)
        plus_second = self._rows(category="plus", limit=2, offset=2)
        self.assertEqual(2, len(plus_first))
        self.assertEqual(1, len(plus_second))
        self.assertTrue(all(_field(row, "category") == "plus" for row in plus_first + plus_second))

        all_first = self._rows(limit=3, offset=0)
        all_second = self._rows(limit=3, offset=3)
        self.assertEqual(3, len(all_first))
        self.assertEqual(3, len(all_second))
        self.assertTrue(
            {_entity_id(row) for row in all_first}.isdisjoint(
                {_entity_id(row) for row in all_second}
            )
        )

        initial_status = _field(plus_first[0], "status", "state")
        filtered_status_rows = self._rows(category="plus", status=initial_status)
        self.assertEqual(3, len(filtered_status_rows))
        self.assertTrue(
            all(_field(row, "status", "state") == initial_status for row in filtered_status_rows)
        )

        with self.assertRaises(InvalidCategory):
            self.domain.inventory("unknown")
        with self.assertRaises(InvalidCategory):
            self.domain.category_page("unknown")
        with self.assertRaises(InvalidCategory):
            self.domain.all_page(category="unknown")

    def test_page_total_and_items_use_one_sqlite_snapshot(self):
        self.domain.create_codes(
            "plus",
            ["PAGE-SNAPSHOT-001", "PAGE-SNAPSHOT-002"],
            now=BASE_NOW,
        )
        statements = []
        self.domain._connection.set_trace_callback(statements.append)
        try:
            page = self.domain.category_page("plus", limit=1, offset=1)
        finally:
            self.domain._connection.set_trace_callback(None)

        self.assertEqual(2, _field(page, "total"))
        self.assertEqual(1, len(_page_items(page)))
        page_statements = [
            statement
            for statement in statements
            if "WITH filtered AS" in statement
        ]
        self.assertEqual(1, len(page_statements), statements)
        self.assertFalse(
            any("SELECT COUNT(*) FROM cdk_codes" in statement for statement in statements)
        )

    def test_schema_and_documented_interface_are_aligned(self):
        self.domain.initialize()
        self.assertEqual(
            1,
            self.domain._connection.execute("PRAGMA recursive_triggers").fetchone()[0],
        )

        expected_signatures = {
            "create_codes": ("category", "codes", "now"),
            "import_legacy_disabled": ("records", "now"),
            "lock_for_store_order": (
                "store_order_ref",
                "category",
                "lock_deadline",
                "idempotency_key",
                "now",
            ),
            "issue_for_paid_order": ("store_order_ref", "idempotency_key", "now"),
            "release_for_unpaid_timeout": (
                "store_order_ref",
                "idempotency_key",
                "now",
            ),
            "submit": ("raw_cdk", "processing_order_ref", "idempotency_key", "now"),
            "redeem": (
                "processing_order_ref",
                "success_fact_ref",
                "idempotency_key",
                "now",
            ),
            "disable": ("cdk_id", "reason", "idempotency_key", "now"),
            "inventory": ("category",),
            "category_page": ("category", "status", "limit", "offset"),
            "all_page": ("category", "status", "limit", "offset"),
        }
        for method_name, parameter_names in expected_signatures.items():
            with self.subTest(method=method_name):
                signature = inspect.signature(getattr(self.domain, method_name))
                self.assertEqual(parameter_names, tuple(signature.parameters))

        expected_columns = {
            "cdk_categories": {"category", "ordinal"},
            "cdk_codes": {
                "id",
                "code",
                "code_casefold",
                "category",
                "status",
                "origin",
                "legacy_ref",
                "created_at",
                "updated_at",
                "version",
            },
            "store_order_locks": {
                "store_order_ref",
                "cdk_id",
                "category",
                "lock_state",
                "lock_deadline",
                "lock_idempotency_key",
                "issue_idempotency_key",
                "release_idempotency_key",
                "created_at",
                "updated_at",
                "issued_at",
                "released_at",
            },
            "store_order_operation_results": {
                "operation",
                "store_order_ref",
                "idempotency_key",
                "cdk_id",
                "category",
                "lock_state",
                "cdk_status",
                "lock_deadline",
                "code",
                "completed_at",
            },
            "processing_submissions": {
                "processing_order_ref",
                "cdk_id",
                "submit_idempotency_key",
                "submitted_at",
                "success_fact_ref",
                "redeem_idempotency_key",
                "redeemed_at",
            },
            "cdk_disables": {"cdk_id", "reason", "idempotency_key", "disabled_at"},
            "cdk_events": {
                "id",
                "cdk_id",
                "event_type",
                "from_status",
                "to_status",
                "store_order_ref",
                "processing_order_ref",
                "reference",
                "created_at",
            },
        }

        connection = sqlite3.connect(self.db_path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
            self.assertTrue(expected_columns.keys() <= tables)
            self.assertIn("schema_migrations", tables)

            versions = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
            )
            self.assertEqual(tuple(sorted(SCHEMA_VERSIONS)), versions)

            table_info = {}
            for table, columns in expected_columns.items():
                rows = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                table_info[table] = {row[1]: row for row in rows}
                self.assertEqual(columns, set(table_info[table]), table)

            self.assertEqual("'available'", table_info["cdk_codes"]["status"][4])
            self.assertEqual("'generated'", table_info["cdk_codes"]["origin"][4])
            self.assertEqual("0", table_info["cdk_codes"]["version"][4])
            self.assertEqual("'locked'", table_info["store_order_locks"]["lock_state"][4])
            self.assertEqual(1, table_info["store_order_locks"]["lock_deadline"][3])

            trigger_names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'trigger'"
                )
            }
            required_collision_guards = {
                "schema_migrations_insert_collision_guard",
                "cdk_categories_insert_collision_guard",
                "cdk_codes_insert_collision_guard",
                "store_order_locks_insert_collision_guard",
                "store_order_operation_results_insert_collision_guard",
                "processing_submissions_insert_collision_guard",
                "cdk_disables_insert_collision_guard",
                "cdk_events_insert_collision_guard",
            }
            self.assertTrue(required_collision_guards <= trigger_names)

            categories = tuple(
                row[0]
                for row in connection.execute(
                    "SELECT category FROM cdk_categories ORDER BY ordinal"
                )
            )
            self.assertEqual(VALID_CATEGORIES, categories)

            cdk_sql = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'cdk_codes'"
            ).fetchone()[0]
            for category in VALID_CATEGORIES:
                self.assertIn(f"'{category}'", cdk_sql)
            for status in ("available", "locked", "issued", "submitted", "redeemed", "disabled"):
                self.assertIn(f"'{status}'", cdk_sql)
            self.assertGreaterEqual(cdk_sql.upper().count("COLLATE BINARY"), 3)

            unique_column_sets = set()
            for index_row in connection.execute("PRAGMA index_list('cdk_codes')"):
                if index_row[2] != 1:
                    continue
                columns = tuple(
                    row[2]
                    for row in connection.execute(
                        f'PRAGMA index_info("{index_row[1]}")'
                    )
                )
                unique_column_sets.add(columns)
            self.assertIn(("code",), unique_column_sets)
            self.assertIn(("code_casefold",), unique_column_sets)

            inventory_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info('cdk_inventory')")
            }
            self.assertEqual(
                {
                    "category",
                    "available",
                    "locked",
                    "issued",
                    "submitted",
                    "redeemed",
                    "disabled",
                    "total",
                },
                inventory_columns,
            )
        finally:
            connection.close()

        contract = (PROJECT_ROOT / "API_CONTRACT.md").read_text(encoding="utf-8")
        required_contract_signatures = (
            "`create_codes(category, codes, now=None)`",
            "`lock_for_store_order(store_order_ref, category, lock_deadline, idempotency_key, now=None)`",
            "`submit(raw_cdk, processing_order_ref, idempotency_key, now=None)`",
            "`all_page(category=None, status=None, limit=50, offset=0)`",
        )
        for documented_signature in required_contract_signatures:
            self.assertIn(documented_signature, contract)
        self.assertNotIn("create_codes(category, count", contract)
        self.assertNotIn("submit(raw_cdk, expected_category", contract)

    def test_database_rejects_code_category_mutation_and_delete(self):
        code = "DB-IMMUTABLE-001"
        self.domain.create_codes("plus", [code], now=BASE_NOW)
        table = self._find_cdk_table()
        quoted = self._quote_identifier(table)

        statements = (
            (f'UPDATE {quoted} SET "category" = ? WHERE "code" = ?', ("pro_5x", code)),
            (f'UPDATE {quoted} SET "code" = ? WHERE "code" = ?', ("DB-IMMUTABLE-CHANGED", code)),
            (f'DELETE FROM {quoted} WHERE "code" = ?', (code,)),
            (
                f"""
                INSERT OR REPLACE INTO {quoted} (
                    id, code, code_casefold, category, status, origin,
                    legacy_ref, created_at, updated_at, version
                )
                SELECT
                    id, ?, ?, ?, 'available', 'generated', NULL,
                    created_at, updated_at, 0
                FROM {quoted}
                WHERE code = ?
                """,
                (
                    "DB-IMMUTABLE-REPLACED",
                    "db-immutable-replaced",
                    "pro_5x",
                    code,
                ),
            ),
        )
        for statement, parameters in statements:
            with self.subTest(statement=statement):
                connection = sqlite3.connect(self.db_path)
                try:
                    connection.execute("PRAGMA recursive_triggers = OFF")
                    self.assertEqual(
                        0,
                        connection.execute("PRAGMA recursive_triggers").fetchone()[0],
                    )
                    with self.assertRaises(sqlite3.DatabaseError):
                        connection.execute(statement, parameters)
                        connection.commit()
                    connection.rollback()
                finally:
                    connection.close()

        self.assertEqual("plus", _field(self._single_row("plus"), "category"))
        self.assertEqual(code, self._issue_existing("plus", "db-immutable"))

    def test_initialize_rejects_incompatible_table_without_writing_marker(self):
        path = str(Path(self.temp_dir.name) / "incompatible.sqlite3")
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                """
                CREATE TABLE cdk_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL,
                    code_casefold TEXT NOT NULL,
                    category TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'available',
                    origin TEXT NOT NULL DEFAULT 'generated',
                    legacy_ref TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.commit()
        finally:
            connection.close()

        domain = CdkDomain(path)
        try:
            with self.assertRaises(SchemaConflict):
                domain.initialize()
            self.assertFalse(domain._connection.in_transaction)
        finally:
            domain.close()

        connection = sqlite3.connect(path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
            self.assertNotIn("schema_migrations", tables)
            connection.execute(
                """
                INSERT INTO cdk_codes (
                    code, code_casefold, category, status, origin,
                    created_at, updated_at, version
                ) VALUES ('probe', 'probe', 'plus', 'available', 'generated',
                          'now', 'now', 0)
                """
            )
            connection.commit()
        finally:
            connection.close()

    def test_initialize_rejects_stale_trigger_definition_without_marker(self):
        path = str(Path(self.temp_dir.name) / "stale-trigger.sqlite3")
        migration = (PROJECT_ROOT / "migration.sql").read_text(encoding="utf-8")
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            connection.executescript(migration)
            connection.commit()
            connection.execute("DROP TRIGGER cdk_codes_no_delete")
            connection.execute(
                """
                CREATE TRIGGER cdk_codes_no_delete
                BEFORE DELETE ON cdk_codes
                BEGIN
                    SELECT 1;
                END
                """
            )
        finally:
            connection.close()

        domain = CdkDomain(path)
        try:
            with self.assertRaises(SchemaConflict):
                domain.initialize()
            self.assertFalse(domain._connection.in_transaction)
        finally:
            domain.close()

        connection = sqlite3.connect(path)
        try:
            versions = connection.execute(
                "SELECT version FROM schema_migrations"
            ).fetchall()
            self.assertEqual([], versions)
        finally:
            connection.close()

    def test_migration_execution_failure_rolls_back_open_transaction(self):
        path = str(Path(self.temp_dir.name) / "migration-failure.sqlite3")
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "CREATE VIEW schema_migrations AS SELECT 'blocked' AS version"
            )
            connection.commit()
        finally:
            connection.close()

        domain = CdkDomain(path)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                domain.initialize()
            self.assertFalse(domain._connection.in_transaction)
        finally:
            domain.close()

        connection = sqlite3.connect(path)
        try:
            self.assertIsNone(
                connection.execute(
                    "SELECT name FROM sqlite_schema WHERE name = 'cdk_categories'"
                ).fetchone()
            )
            connection.execute("BEGIN IMMEDIATE")
            connection.rollback()
        finally:
            connection.close()

    def test_commit_time_busy_failure_rolls_back_writer_connection(self):
        reader = sqlite3.connect(self.db_path, isolation_level=None)
        writer = CdkDomain(self.db_path, timeout_seconds=0.05)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM cdk_codes").fetchone()

            with self.assertRaises(sqlite3.OperationalError):
                writer.create_codes("plus", ["COMMIT-BUSY-001"], now=BASE_NOW)
            self.assertFalse(writer._connection.in_transaction)

            reader.rollback()
            writer.create_codes("plus", ["COMMIT-BUSY-001"], now=BASE_NOW)
            self.assertEqual(1, _inventory_total(writer.inventory("plus"), "plus"))
        finally:
            if reader.in_transaction:
                reader.rollback()
            reader.close()
            writer.close()

    def _find_cdk_table(self):
        connection = sqlite3.connect(self.db_path)
        try:
            names = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            ]
            for name in names:
                quoted = self._quote_identifier(name)
                columns = {
                    row[1]
                    for row in connection.execute(f"PRAGMA table_info({quoted})")
                }
                if {"code", "category"}.issubset(columns):
                    return name
        finally:
            connection.close()
        self.fail("No CDK table with code and category columns was found")

    @staticmethod
    def _quote_identifier(identifier):
        return '"' + identifier.replace('"', '""') + '"'

    def test_two_threads_compete_for_one_code_atomically(self):
        self.domain.create_codes("plus", ["CONCURRENT-001"], now=BASE_NOW)
        barrier = threading.Barrier(2)
        outcomes = queue.Queue()

        def compete(index):
            domain = CdkDomain(self.db_path)
            try:
                domain.initialize()
                barrier.wait(timeout=5)
                domain.lock_for_store_order(
                    f"store-concurrent-{index}",
                    "plus",
                    _later(60),
                    f"lock-concurrent-{index}",
                    now=BASE_NOW,
                )
                outcomes.put(("success", None))
            except Exception as exc:  # The assertion below validates the exact loser.
                outcomes.put(("error", exc))
            finally:
                domain.close()

        threads = [threading.Thread(target=compete, args=(index,), daemon=True) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "concurrent lock test did not finish")

        results = [outcomes.get_nowait() for _ in range(2)]
        successes = [value for kind, value in results if kind == "success"]
        errors = [value for kind, value in results if kind == "error"]
        self.assertEqual(1, len(successes), results)
        self.assertEqual(1, len(errors), results)
        self.assertIsInstance(errors[0], OutOfStock)
        self.assertEqual(1, len(self._rows(category="plus")))


if __name__ == "__main__":
    unittest.main()
