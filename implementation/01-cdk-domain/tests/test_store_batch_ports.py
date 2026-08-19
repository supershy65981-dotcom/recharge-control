from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from minimal_cdk_domain import (  # noqa: E402
    CATEGORIES,
    STORE_AUTO_ISSUE_NOTE,
    AcquireAndIssueBatchRequest,
    CdkNotIssued,
    IdempotencyConflict,
    InvalidCategory,
    InvalidState,
    IssueReservedBatchRequest,
    MinimalCdkDomain,
    OutOfStock,
    ReleaseBatchRequest,
    ReservationNotExpired,
    ReservationReleased,
    ReserveBatchRequest,
    RevealIssuedBatchRequest,
)


class StoreBatchPortTests(unittest.TestCase):
    NOW = datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc)

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.db_path = Path(self._temporary_directory.name) / "synthetic.sqlite3"
        self.domain = MinimalCdkDomain(self.db_path)
        self.domain.initialize()

    def tearDown(self) -> None:
        self.domain.close()
        self._temporary_directory.cleanup()

    def generate(self, category: str, *codes: str) -> None:
        values = iter(codes)
        self.domain.generate_codes(
            category,
            len(codes),
            code_factory=lambda: next(values),
            now=self.NOW,
        )

    def reserve(
        self,
        order_id: str,
        category: str,
        quantity: int,
    ):
        return self.domain.reserve_batch(
            ReserveBatchRequest(
                order_id=order_id,
                category=category,
                source_id=category,
                quantity=quantity,
                expires_at=self.NOW + timedelta(seconds=300),
            )
        )

    def issue_request(self, lock, event_id: str = "success-event"):
        return IssueReservedBatchRequest(
            order_id=lock.order_id,
            event_id=event_id,
            batch_ref=lock.batch_ref,
            generation=lock.generation,
            expected_cdk_refs=lock.cdk_refs,
            registration_note=STORE_AUTO_ISSUE_NOTE,
            finalized_at=self.NOW + timedelta(minutes=10),
        )

    def release_request(self, lock, event_id: str = "release-event"):
        return ReleaseBatchRequest(
            order_id=lock.order_id,
            event_id=event_id,
            batch_ref=lock.batch_ref,
            generation=lock.generation,
            expected_cdk_refs=lock.cdk_refs,
            finalized_at=self.NOW + timedelta(seconds=300),
        )

    def test_reserve_batch_is_three_category_300_second_code_free_replay(self):
        raw_codes = []
        for index, category in enumerate(CATEGORIES, start=1):
            code = f"SYNTH-{category}-{index}"
            raw_codes.append(code)
            self.generate(category, code)
            request = ReserveBatchRequest(
                order_id=f"store-{category}",
                category=category,
                source_id=category,
                quantity=1,
                expires_at=self.NOW + timedelta(seconds=300),
            )
            receipt = self.domain.reserve_batch(request)
            self.assertEqual(receipt, self.domain.reserve_batch(request))
            self.assertEqual(1, receipt.generation)
            self.assertEqual(category, receipt.source_id)
            self.assertEqual(1, len(receipt.cdk_refs))
            self.assertNotIn(code, repr(asdict(receipt)))

        rows = self.domain._connection.execute(
            "SELECT reserved_at, reserved_until FROM cdks ORDER BY id"
        ).fetchall()
        for row in rows:
            start = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
            self.assertEqual(300, int((end - start).total_seconds()))
        self.assertNotIn("SYNTH-", repr(self.domain.inventory(now=self.NOW)))

        with self.assertRaises(InvalidCategory):
            self.domain.reserve_batch(
                ReserveBatchRequest(
                    "source-mismatch",
                    "plus",
                    "pro_5x",
                    1,
                    self.NOW + timedelta(seconds=300),
                )
            )
        with self.assertRaises(IdempotencyConflict):
            self.domain.reserve_batch(
                ReserveBatchRequest(
                    "store-plus",
                    "plus",
                    "plus",
                    2,
                    self.NOW + timedelta(seconds=300),
                )
            )

    def test_issue_reserved_uses_exact_utf8_note_and_full_replay_fingerprint(self):
        self.generate("plus", "ISSUE-A", "ISSUE-B")
        lock = self.reserve("issue-order", "plus", 2)
        request = self.issue_request(lock)
        with self.assertRaises(InvalidState):
            self.domain.issue_reserved_batch(
                replace(
                    request,
                    expected_cdk_refs=tuple(reversed(request.expected_cdk_refs)),
                )
            )
        issued = self.domain.issue_reserved_batch(request)
        self.assertEqual(issued, self.domain.issue_reserved_batch(request))
        self.assertEqual(lock.cdk_refs, issued.cdk_refs)
        self.assertEqual(STORE_AUTO_ISSUE_NOTE, issued.registration_note)
        self.assertNotIn("ISSUE-A", repr(asdict(issued)))
        self.assertNotIn("ISSUE-B", repr(asdict(issued)))

        rows = self.domain._connection.execute(
            """
            SELECT issued_to, issue_note, issue_source, store_issue_event_id,
                   store_generation
            FROM cdks ORDER BY issue_item_no
            """
        ).fetchall()
        self.assertEqual(
            [("issue-order", "商城自动发货", "store", "success-event", 1)] * 2,
            [tuple(row) for row in rows],
        )
        with self.assertRaises(ValueError):
            self.domain.issue_reserved_batch(
                replace(request, registration_note="商城自动出货")
            )
        with self.assertRaises(IdempotencyConflict):
            self.domain.issue_reserved_batch(
                replace(request, event_id="changed-success-event")
            )

    def test_release_is_exact_idempotent_and_marks_original_batch_released(self):
        self.generate("pro_5x", "RELEASE-A", "RELEASE-B")
        lock = self.reserve("release-order", "pro_5x", 2)
        with self.assertRaises(InvalidState):
            self.domain.release_batch(
                replace(
                    self.release_request(lock),
                    expected_cdk_refs=tuple(reversed(lock.cdk_refs)),
                )
            )
        premature = replace(
            self.release_request(lock),
            finalized_at=self.NOW + timedelta(seconds=299),
        )
        with self.assertRaises(ReservationNotExpired):
            self.domain.release_batch(premature)

        request = self.release_request(lock)
        released = self.domain.release_batch(request)
        self.assertEqual(released, self.domain.release_batch(request))
        self.assertEqual(lock.cdk_refs, released.cdk_refs)
        with self.assertRaises(IdempotencyConflict):
            self.domain.release_batch(replace(request, event_id="changed-release"))
        with self.assertRaises(ReservationReleased):
            self.domain.issue_reserved_batch(self.issue_request(lock))
        inventory = self.domain.inventory(now=self.NOW + timedelta(minutes=5))[1]
        self.assertEqual(2, inventory.stock)
        self.assertEqual(0, inventory.reserved)

    def test_late_acquire_is_atomic_retryable_generation_two_and_fixed_on_success(self):
        self.generate("pro_20x", "LATE-A", "LATE-B")
        lock = self.reserve("late-order", "pro_20x", 2)
        self.domain.release_batch(self.release_request(lock))
        self.domain.acquire_manual_batch(
            "manual-between",
            "pro_20x",
            1,
            "synthetic-operator",
            now=self.NOW + timedelta(minutes=5),
        )
        request = AcquireAndIssueBatchRequest(
            order_id="late-order",
            event_id="late-success",
            category="pro_20x",
            source_id="pro_20x",
            quantity=2,
            registration_note=STORE_AUTO_ISSUE_NOTE,
            finalized_at=self.NOW + timedelta(minutes=6),
        )
        with self.assertRaises(OutOfStock):
            self.domain.acquire_and_issue_batch(request)
        self.assertEqual(0, len(self.domain._rows_by_store_issue_order("late-order")))

        self.generate("pro_20x", "LATE-C")
        issued = self.domain.acquire_and_issue_batch(request)
        self.assertEqual(issued, self.domain.acquire_and_issue_batch(request))
        self.assertEqual(2, issued.generation)
        self.assertNotEqual(lock.batch_ref, issued.batch_ref)
        self.assertNotEqual(lock.cdk_refs, issued.cdk_refs)
        self.assertEqual("商城自动发货", issued.registration_note)
        with self.assertRaises(IdempotencyConflict):
            self.domain.acquire_and_issue_batch(
                replace(request, event_id="different-late-success")
            )

    def test_durable_02_release_fact_survives_per_cdk_marker_reuse(self):
        self.generate("plus", "REUSED-A", "REUSED-B")
        original = self.reserve("original-order", "plus", 2)
        original_release = self.release_request(original, "original-release")
        self.domain.release_batch(original_release)

        reused = self.reserve("reuse-order", "plus", 1)
        self.domain.release_batch(self.release_request(reused, "reuse-release"))

        self.assertEqual(
            self.domain.release_batch(original_release),
            self.domain.release_batch(original_release),
        )
        with self.assertRaises(ReservationReleased):
            self.domain.issue_reserved_batch(
                self.issue_request(original, "late-original-success")
            )

        issued = self.domain.acquire_and_issue_batch(
            AcquireAndIssueBatchRequest(
                order_id="original-order",
                event_id="late-original-success",
                category="plus",
                source_id="plus",
                quantity=2,
                registration_note=STORE_AUTO_ISSUE_NOTE,
                finalized_at=self.NOW + timedelta(minutes=6),
            )
        )
        self.assertEqual(2, issued.generation)
        self.assertNotEqual(original.batch_ref, issued.batch_ref)
        self.assertEqual("商城自动发货", issued.registration_note)

    def test_concurrent_late_success_replays_one_generation_two_batch(self):
        self.generate(
            "pro_5x",
            "CONCURRENT-LATE-A",
            "CONCURRENT-LATE-B",
            "CONCURRENT-LATE-C",
            "CONCURRENT-LATE-D",
        )
        original = self.reserve("concurrent-late-order", "pro_5x", 2)
        self.domain.release_batch(self.release_request(original))
        request = AcquireAndIssueBatchRequest(
            order_id="concurrent-late-order",
            event_id="concurrent-late-success",
            category="pro_5x",
            source_id="pro_5x",
            quantity=2,
            registration_note=STORE_AUTO_ISSUE_NOTE,
            finalized_at=self.NOW + timedelta(minutes=6),
        )
        barrier = Barrier(2)

        def acquire():
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                return domain.acquire_and_issue_batch(request)
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: acquire(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(2, results[0].generation)
        self.assertEqual(2, len(results[0].cdk_refs))
        inventory = self.domain.inventory(now=self.NOW + timedelta(minutes=6))[1]
        self.assertEqual(2, inventory.stock)
        self.assertEqual(2, inventory.issued_unused)

    def test_reveal_is_read_only_redacted_and_requires_the_exact_issued_batch(self):
        self.generate("plus", "REVEAL-A", "REVEAL-B", "UNISSUED-C")
        lock = self.reserve("reveal-order", "plus", 2)
        issued = self.domain.issue_reserved_batch(self.issue_request(lock))
        request = RevealIssuedBatchRequest(
            order_id=issued.order_id,
            batch_ref=issued.batch_ref,
            generation=issued.generation,
            cdk_refs=issued.cdk_refs,
        )
        before = self.domain._connection.execute(
            "SELECT * FROM cdks ORDER BY id"
        ).fetchall()
        changes = self.domain._connection.total_changes
        revealed = self.domain.reveal_issued_batch(request)
        after = self.domain._connection.execute(
            "SELECT * FROM cdks ORDER BY id"
        ).fetchall()
        self.assertEqual(before, after)
        self.assertEqual(changes, self.domain._connection.total_changes)
        rendered = repr(asdict(revealed))
        self.assertNotIn("REVEAL-A", rendered)
        self.assertNotIn("REVEAL-B", rendered)
        self.assertIn("[REDACTED-CDK]", rendered)
        self.assertEqual(
            ("REVEAL-A", "REVEAL-B"),
            tuple(item.reveal_for_customer() for item in revealed.cdks),
        )
        with self.assertRaises(InvalidState):
            self.domain.reveal_issued_batch(
                replace(request, cdk_refs=tuple(reversed(request.cdk_refs)))
            )

        unissued = self.reserve("not-issued-order", "plus", 1)
        with self.assertRaises(CdkNotIssued):
            self.domain.reveal_issued_batch(
                RevealIssuedBatchRequest(
                    unissued.order_id,
                    unissued.batch_ref,
                    unissued.generation,
                    unissued.cdk_refs,
                )
            )

    def test_concurrent_reserve_has_one_whole_winner_and_no_overlap(self):
        self.generate("plus", "RACE-A", "RACE-B", "RACE-C")
        barrier = Barrier(2)

        def reserve(order_id: str):
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                return domain.reserve_batch(
                    ReserveBatchRequest(
                        order_id,
                        "plus",
                        "plus",
                        2,
                        self.NOW + timedelta(seconds=300),
                    )
                )
            except OutOfStock:
                return None
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(reserve, ("race-one", "race-two")))
        winners = [result for result in results if result is not None]
        self.assertEqual(1, len(winners))
        self.assertEqual(2, len(winners[0].cdk_refs))
        inventory = self.domain.inventory(now=self.NOW)[0]
        self.assertEqual(2, inventory.reserved)
        self.assertEqual(1, inventory.stock)

    def test_issue_release_race_commits_one_whole_outcome(self):
        self.generate("plus", "FINAL-RACE-A", "FINAL-RACE-B")
        lock = self.reserve("final-race", "plus", 2)
        issue = self.issue_request(lock, "race-success")
        release = self.release_request(lock, "race-release")
        barrier = Barrier(2)

        def issue_call():
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                domain.issue_reserved_batch(issue)
                return "issued"
            except (ReservationReleased, InvalidState):
                return "blocked"
            finally:
                domain.close()

        def release_call():
            domain = MinimalCdkDomain(self.db_path)
            try:
                barrier.wait()
                domain.release_batch(release)
                return "released"
            except InvalidState:
                return "blocked"
            finally:
                domain.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(issue_call), executor.submit(release_call)]
            results = [future.result() for future in futures]
        self.assertEqual(1, sum(item in {"issued", "released"} for item in results))
        self.assertEqual(1, results.count("blocked"))
        issued_count = self.domain.list_codes(issued=True).total
        stock = self.domain.inventory(now=self.NOW + timedelta(minutes=5))[0].stock
        self.assertIn((issued_count, stock), {(2, 0), (0, 2)})

    def test_schema_remains_one_table_with_only_batch_metadata_columns(self):
        connection = sqlite3.connect(self.db_path)
        try:
            tables = connection.execute(
                """
                SELECT name FROM sqlite_schema
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                """
            ).fetchall()
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(cdks)")
            }
        finally:
            connection.close()
        self.assertEqual([("cdks",)], tables)
        self.assertTrue(
            {
                "store_batch_ref",
                "store_generation",
                "store_issue_event_id",
                "store_issue_finalized_at",
                "last_store_release_order_ref",
                "last_store_release_event_id",
                "last_store_released_at",
                "last_store_release_item_no",
            }.issubset(columns)
        )


if __name__ == "__main__":
    unittest.main()
