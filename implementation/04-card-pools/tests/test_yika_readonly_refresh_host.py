from __future__ import annotations

import unittest
from types import SimpleNamespace

from production_host_adapter import YikaReadOnlyRefreshCoordinator


class FakeWholeSweepYika:
    def __init__(self) -> None:
        self.sync_calls = 0
        self.sweep_calls = 0

    def sync_cards(self):
        self.sync_calls += 1
        return ("active-one", "canceled-one", "active-two")

    def refresh_all_active_balances(self):
        self.sweep_calls += 1
        return (
            SimpleNamespace(status="OK", card_id="active-one"),
            SimpleNamespace(status="ERROR", card_id="active-two"),
        )


class YikaReadOnlyRefreshCoordinatorTests(unittest.TestCase):
    def test_requires_the_single_whole_sweep_contract(self) -> None:
        for invalid in (
            object(),
            SimpleNamespace(sync_cards=lambda: ()),
            SimpleNamespace(refresh_all_active_balances=lambda: ()),
        ):
            with self.subTest(invalid=type(invalid).__name__):
                with self.assertRaises(TypeError):
                    YikaReadOnlyRefreshCoordinator(invalid)

    def test_metadata_sync_is_one_direct_read_phase(self) -> None:
        yika = FakeWholeSweepYika()
        port = YikaReadOnlyRefreshCoordinator(yika)

        self.assertEqual(
            ("active-one", "canceled-one", "active-two"),
            port.sync_cards(),
        )
        self.assertEqual((1, 0), (yika.sync_calls, yika.sweep_calls))

    def test_balance_phase_is_one_global_active_sweep_without_cursor_state(self) -> None:
        yika = FakeWholeSweepYika()
        port = YikaReadOnlyRefreshCoordinator(yika)

        results = port.refresh_all_active_balances()

        self.assertEqual(("OK", "ERROR"), tuple(item.status for item in results))
        self.assertEqual((0, 1), (yika.sync_calls, yika.sweep_calls))
        for legacy_name in ("start_round", "step_once", "in_progress"):
            self.assertFalse(hasattr(port, legacy_name))


if __name__ == "__main__":
    unittest.main()
