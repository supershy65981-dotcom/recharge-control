from __future__ import annotations

import inspect
import unittest
from unittest.mock import patch

from minimal_card_pool import ConflictError, MinimalCardPool, ValidationError
from minimal_group03_port import (
    CardMaterialUnavailable,
    CardPortDisabled,
    DirectCard,
    MinimalGroup03CardPort,
)
from minimal_integrations import DirectCardMaterial, FakeCardProvider


class MinimalGroup03CardPortTests(unittest.TestCase):
    def setUp(self) -> None:
        self.domain = MinimalCardPool.open(now=lambda: "2026-08-08T00:00:00Z")
        card_ids = (
            "card_port",
            "card_retry",
            "card_manual",
            "card_conflict",
            "card_success",
            "card_failure-card",
            "card_failure-session",
            "card_failure-provider",
            "card_failure-unknown",
            "card_failure-default",
        )
        self.material = DirectCardMaterial(
            card_number="4242424242424242",
            exp_month=12,
            exp_year=2030,
            cvv="123",
        )
        self.provider = FakeCardProvider(
            card_materials={card_id: self.material for card_id in card_ids}
        )
        self.port = MinimalGroup03CardPort(self.domain, self.provider)

    def tearDown(self) -> None:
        self.domain.close()

    def test_port_surface_and_contract_are_minimal(self) -> None:
        public_methods = {
            name for name in dir(self.port) if not name.startswith("_")
        }
        self.assertEqual({"obtain_card", "record_outcome"}, public_methods)
        self.assertEqual(
            ("self", "processing_order_ref", "category", "current_lock_ref"),
            tuple(inspect.signature(MinimalGroup03CardPort.obtain_card).parameters),
        )
        self.assertEqual(
            (
                "self",
                "processing_order_ref",
                "card_lock_ref",
                "succeeded",
                "failure_category",
            ),
            tuple(inspect.signature(MinimalGroup03CardPort.record_outcome).parameters),
        )
        self.assertEqual(
            ("lock_ref", "card_number", "exp_month", "exp_year", "cvv"),
            tuple(DirectCard.__dataclass_fields__),
        )

    def test_obtain_and_same_order_replay_return_same_lock(self) -> None:
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=500
        )
        first = self.port.obtain_card("order_port", "plus", None)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(
            first,
            self.port.obtain_card("order_port", "plus", first.lock_ref),
        )
        self.assertIsNone(self.port.obtain_card("order_other", "plus", None))
        self.assertNotIn("4242424242424242", repr(first))
        self.assertNotIn("123", repr(first))

    def test_claim_before_order_lock_persistence_recovers_same_card(self) -> None:
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=500
        )
        claimed = self.domain.claim_candidate(
            "order_claim-gap", "plus", "card_port"
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None

        recovered = self.port.obtain_card(
            "order_claim-gap", "plus", None
        )

        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(claimed.card_lock_ref, recovered.lock_ref)
        self.assertEqual(
            [("card_material", "card_port")],
            list(self.provider.calls),
        )

    def test_disabled_provider_fails_before_claim(self) -> None:
        self.domain.register_card(
            "card_disabled-provider", pool_name="plus", balance_minor=500
        )
        port = MinimalGroup03CardPort(self.domain)
        with self.assertRaises(CardPortDisabled):
            port.obtain_card("order_disabled", "plus", None)
        self.assertFalse(self.domain.get_card("card_disabled-provider").occupied)

    def test_saved_balance_below_floor_makes_no_provider_request(self) -> None:
        self.domain.set_minimum_balance("plus", 600)
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=500
        )

        self.assertIsNone(
            self.port.obtain_card("order_below-floor", "plus", None)
        )
        self.assertEqual((), self.provider.calls)
        self.assertFalse(self.domain.get_card("card_port").occupied)

    def test_live_balance_below_floor_tries_next_saved_candidate(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=900
        )
        self.domain.register_card(
            "card_retry", pool_name="plus", balance_minor=800
        )
        provider = FakeCardProvider(
            readings={"card_port": (50, "USD"), "card_retry": (700, "USD")},
            card_materials={
                "card_port": self.material,
                "card_retry": self.material,
            },
        )
        port = MinimalGroup03CardPort(self.domain, provider)

        selected = port.obtain_card("order_live-floor", "plus", None)

        self.assertIsNotNone(selected)
        assert selected is not None
        selected_card = next(
            card
            for card in self.domain.list_cards("plus")
            if card.card_lock_ref == selected.lock_ref
        )
        self.assertEqual("card_retry", selected_card.card_id)
        self.assertEqual(50, self.domain.get_card("card_port").available_balance_minor)
        self.assertFalse(self.domain.get_card("card_port").occupied)
        self.assertNotIn(("card_material", "card_port"), provider.calls)
        self.assertEqual(
            [
                ("card_balance", "card_port"),
                ("card_balance", "card_retry"),
                ("card_material", "card_retry"),
            ],
            list(provider.calls),
        )

    def test_provider_error_marks_candidate_stale_and_continues(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=900
        )
        self.domain.register_card(
            "card_retry", pool_name="plus", balance_minor=800
        )
        provider = FakeCardProvider(
            readings={"card_retry": (700, "USD")},
            card_materials={
                "card_port": self.material,
                "card_retry": self.material,
            },
            error_card_ids=("card_port",),
        )
        port = MinimalGroup03CardPort(self.domain, provider)

        selected = port.obtain_card("order_provider-next", "plus", None)

        self.assertIsNotNone(selected)
        self.assertFalse(self.domain.get_card("card_port").balance_fresh)
        self.assertFalse(self.domain.get_card("card_port").occupied)
        self.assertTrue(self.domain.get_card("card_retry").occupied)

    def test_material_failure_marks_stale_and_tries_next_before_claim(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=900
        )
        self.domain.register_card(
            "card_retry", pool_name="plus", balance_minor=800
        )
        provider = FakeCardProvider(
            readings={
                "card_port": (700, "USD"),
                "card_retry": (600, "USD"),
            },
            card_materials={"card_retry": self.material},
        )
        port = MinimalGroup03CardPort(self.domain, provider)

        selected = port.obtain_card("order_material-failure", "plus", None)

        self.assertIsNotNone(selected)
        failed = self.domain.get_card("card_port")
        selected_card = self.domain.get_card("card_retry")
        self.assertFalse(failed.occupied)
        self.assertFalse(failed.balance_fresh)
        self.assertIsNone(failed.processing_order_ref)
        self.assertIsNone(failed.card_lock_ref)
        self.assertTrue(selected_card.occupied)
        self.assertEqual(
            "order_material-failure", selected_card.processing_order_ref
        )
        self.assertEqual(
            [
                ("card_balance", "card_port"),
                ("card_material", "card_port"),
                ("card_balance", "card_retry"),
                ("card_material", "card_retry"),
            ],
            list(provider.calls),
        )

    def test_claim_conflict_never_bypasses_live_balance_for_next_card(self) -> None:
        self.domain.set_minimum_balance("plus", 100)
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=900
        )
        self.domain.register_card(
            "card_retry", pool_name="plus", balance_minor=800
        )
        provider = FakeCardProvider(
            readings={
                "card_port": (700, "USD"),
                "card_retry": (50, "USD"),
            },
            card_materials={
                "card_port": self.material,
                "card_retry": self.material,
            },
        )
        port = MinimalGroup03CardPort(self.domain, provider)
        original_claim = self.domain.claim_candidate
        first_call = True

        def competing_claim(order_ref, category, card_id, current_lock_ref=None):
            nonlocal first_call
            if first_call and card_id == "card_port":
                first_call = False
                claimed = original_claim("other_order", category, card_id, None)
                self.assertIsNotNone(claimed)
            return original_claim(order_ref, category, card_id, current_lock_ref)

        with patch.object(self.domain, "claim_candidate", side_effect=competing_claim):
            selected = port.obtain_card("order_conflict-live", "plus", None)

        self.assertIsNone(selected)
        self.assertEqual(
            [
                ("card_balance", "card_port"),
                ("card_material", "card_port"),
                ("card_balance", "card_retry"),
            ],
            list(provider.calls),
        )
        self.assertEqual(
            "other_order", self.domain.get_card("card_port").processing_order_ref
        )
        self.assertFalse(self.domain.get_card("card_retry").occupied)
        self.assertEqual(
            50, self.domain.get_card("card_retry").available_balance_minor
        )

    def test_provider_material_failure_is_normalized_after_existing_claim(self) -> None:
        self.domain.register_card(
            "card_port", pool_name="plus", balance_minor=500
        )
        lock = self.port.obtain_card("order_material", "plus", None)
        assert lock is not None
        unavailable = MinimalGroup03CardPort(
            self.domain,
            FakeCardProvider(
                card_materials={"card_port": self.material},
                error_card_ids=("card_port",),
            ),
        )
        with self.assertRaises(CardMaterialUnavailable):
            unavailable.obtain_card("order_material", "plus", lock.lock_ref)

    def test_group03_writeback_failure_retry_does_not_recount(self) -> None:
        self.domain.register_card(
            "card_retry", pool_name="plus", balance_minor=500
        )
        lock = self.port.obtain_card("order_retry", "plus", None)
        assert lock is not None
        first = self.port.record_outcome(
            "order_retry", lock.lock_ref, True, None
        )
        # Group 03 may fail before marking this receipt reported locally.
        second = self.port.record_outcome(
            "order_retry", lock.lock_ref, True, None
        )
        self.assertIsNone(first)
        self.assertIsNone(second)
        card = self.domain.get_card("card_retry")
        self.assertEqual((1, 0, 1, False), (
            card.success_count,
            card.failure_count,
            card.total_use_count,
            card.occupied,
        ))

    def test_manual_stage_makes_no_outcome_call_and_stays_occupied(self) -> None:
        self.domain.register_card(
            "card_manual", pool_name="pro_5x", balance_minor=500
        )
        lock = self.port.obtain_card("order_manual", "pro_5x", None)
        assert lock is not None
        card = self.domain.get_card("card_manual")
        self.assertEqual((0, 0, 0, True), (
            card.success_count,
            card.failure_count,
            card.total_use_count,
            card.occupied,
        ))

    def test_success_and_failure_mapping_release_with_exact_counts(self) -> None:
        cases = (
            ("card_success", "order_success", True, None, "success", (1, 0, 1)),
            (
                "card_failure-card",
                "order_card",
                False,
                "card",
                "card_failure",
                (0, 1, 1),
            ),
            (
                "card_failure-session",
                "order_session",
                False,
                "session",
                "session_failure",
                (0, 0, 0),
            ),
            (
                "card_failure-provider",
                "order_provider",
                False,
                "provider",
                "provider_failure",
                (0, 0, 0),
            ),
            (
                "card_failure-unknown",
                "order_unknown",
                False,
                "unknown",
                "unknown",
                (0, 0, 0),
            ),
            (
                "card_failure-default",
                "order_default",
                False,
                None,
                "unknown",
                (0, 0, 0),
            ),
        )
        for (
            card_id,
            order_ref,
            succeeded,
            failure_category,
            expected_outcome,
            counts,
        ) in cases:
            with self.subTest(failure_category=failure_category):
                with MinimalCardPool.open(
                    now=lambda: "2026-08-08T00:00:00Z"
                ) as domain:
                    domain.register_card(
                        card_id,
                        pool_name="plus",
                        balance_minor=500,
                    )
                    provider = FakeCardProvider(
                        card_materials={card_id: self.material}
                    )
                    port = MinimalGroup03CardPort(domain, provider)
                    lock = port.obtain_card(order_ref, "plus", None)
                    assert lock is not None
                    self.assertIsNone(
                        port.record_outcome(
                            order_ref,
                            lock.lock_ref,
                            succeeded,
                            failure_category,
                        )
                    )
                    card = domain.get_card(card_id)
                    self.assertEqual((*counts, False), (
                        card.success_count,
                        card.failure_count,
                        card.total_use_count,
                        card.occupied,
                    ))
                    self.assertEqual(expected_outcome, card.result_outcome)

    def test_non_card_outcome_replay_is_idempotent_and_conflict_is_rejected(self) -> None:
        self.domain.register_card(
            "card_failure-session", pool_name="plus", balance_minor=500
        )
        lock = self.port.obtain_card("order_session-retry", "plus", None)
        assert lock is not None
        self.assertIsNone(
            self.port.record_outcome(
                "order_session-retry", lock.lock_ref, False, "session"
            )
        )
        self.assertIsNone(
            self.port.record_outcome(
                "order_session-retry", lock.lock_ref, False, "session"
            )
        )
        card = self.domain.get_card("card_failure-session")
        self.assertEqual((0, 0, 0, False, "session_failure"), (
            card.success_count,
            card.failure_count,
            card.total_use_count,
            card.occupied,
            card.result_outcome,
        ))
        with self.assertRaises(ConflictError):
            self.port.record_outcome(
                "order_session-retry", lock.lock_ref, False, "provider"
            )

    def test_stale_lock_and_invalid_category_fail_closed(self) -> None:
        self.domain.register_card(
            "card_conflict", pool_name="plus", balance_minor=500
        )
        lock = self.port.obtain_card("order_conflict", "plus", None)
        assert lock is not None
        with self.assertRaises(ConflictError):
            self.port.record_outcome("order_conflict", "lock_stale", True, None)
        with self.assertRaises(ConflictError):
            self.port.obtain_card("order_conflict", "pro_5x", lock.lock_ref)
        with self.assertRaises(ConflictError):
            self.port.obtain_card("order_conflict", "plus", "lock_stale")
        with self.assertRaises(ValidationError):
            self.port.obtain_card("order_public", "public", None)
        with self.assertRaises(ValidationError):
            self.port.record_outcome("order_conflict", lock.lock_ref, True, "card")


if __name__ == "__main__":
    unittest.main()
