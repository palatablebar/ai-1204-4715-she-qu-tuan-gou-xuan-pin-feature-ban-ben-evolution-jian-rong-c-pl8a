"""Unit tests for M2 window_extractor (TRAP-23 half-open [start, end), TRAP-42 PIT anti-leakage)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.window_extractor import OrderEvent, WindowExtractorService, WindowSliceSpec


class TestWindowExtractor(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = WindowExtractorService(self.vault)
        self.as_of = "2026-03-20T00:00:00Z"

    def tearDown(self) -> None:
        self.vault.close()

    def test_half_open_boundary_exact_inclusion_and_exclusion_trap_23(self) -> None:
        """TRAP-23: [start, end) includes exact start (as_of - 7d) and excludes exact end (as_of)."""
        orders = [
            # Exactly at start of 7d window (2026-03-13T00:00:00Z) -> MUST be included in 7d
            OrderEvent("O-START", "CAP-1", "B1", "SKU-1", "2026-03-13T00:00:00Z", 1000, True),
            # 1 second before start of 7d window -> excluded from 7d, included in 14d
            OrderEvent("O-BEFORE", "CAP-1", "B1", "SKU-1", "2026-03-12T23:59:59Z", 2000, True),
            # Exactly at end boundary (as_of) -> MUST be excluded from all windows
            OrderEvent("O-END", "CAP-1", "B2", "SKU-1", "2026-03-20T00:00:00Z", 9000, True),
        ]
        self.service.ingest_order_logs(orders)
        res = self.service.extract_captain_features("CAP-1", self.as_of, ["SKU-1"])
        row = res.rows[0]
        self.assertEqual(row.order_count_7d, 1)
        self.assertEqual(row.order_count_14d, 2)
        self.assertEqual(row.gmv_sum_30d, 3000.0)
        self.assertEqual(res.excluded_future_count, 1)

    def test_mutating_future_orders_never_changes_current_features_trap_42(self) -> None:
        """TRAP-42: Point-in-Time extraction is strictly invariant to adding/modifying future orders."""
        baseline = [
            OrderEvent("O-1", "CAP-1", "B1", "SKU-EGG", "2026-03-14T10:00:00Z", 2500, True),
            OrderEvent("O-2", "CAP-1", "B1", "SKU-EGG", "2026-03-18T11:00:00Z", 2500, True),
            OrderEvent("O-3", "CAP-1", "B2", "SKU-EGG", "2026-03-19T09:00:00Z", 2500, False),
        ]
        self.service.ingest_order_logs(baseline)
        before = self.service.extract_captain_features("CAP-1", self.as_of, ["SKU-EGG"]).rows[0]

        # Inject massive future orders at and after as_of
        future = [
            OrderEvent("O-FUT-1", "CAP-1", "B2", "SKU-EGG", "2026-03-20T00:00:00Z", 500000, True),
            OrderEvent("O-FUT-2", "CAP-1", "B3", "SKU-EGG", "2026-03-25T15:30:00Z", 800000, True),
            OrderEvent("O-FUT-3", "CAP-1", "B3", "SKU-EGG", "2026-03-26T15:30:00Z", 800000, True),
        ]
        self.service.ingest_order_logs(future)
        after_batch = self.service.extract_captain_features("CAP-1", self.as_of, ["SKU-EGG"])
        after = after_batch.rows[0]

        self.assertEqual(before.repurchase_rate_7d, after.repurchase_rate_7d)
        self.assertEqual(before.repurchase_rate_14d, after.repurchase_rate_14d)
        self.assertEqual(before.repurchase_rate_30d, after.repurchase_rate_30d)
        self.assertEqual(before.redemption_rate_14d, after.redemption_rate_14d)
        self.assertEqual(before.gmv_sum_30d, after.gmv_sum_30d)
        self.assertEqual(after_batch.excluded_future_count, 3)

    def test_repurchase_and_redemption_rate_calculation(self) -> None:
        orders = [
            OrderEvent("O-1", "CAP-1", "B1", "SKU-MILK", "2026-03-15T08:00:00Z", 3000, True),
            OrderEvent("O-2", "CAP-1", "B1", "SKU-MILK", "2026-03-17T08:00:00Z", 3000, True),
            OrderEvent("O-3", "CAP-1", "B2", "SKU-MILK", "2026-03-18T08:00:00Z", 3000, False),
            OrderEvent("O-4", "CAP-1", "B3", "SKU-MILK", "2026-03-19T08:00:00Z", 3000, True),
        ]
        self.service.ingest_order_logs(orders)
        row = self.service.extract_captain_features("CAP-1", self.as_of, ["SKU-MILK"]).rows[0]
        # 1 repeat buyer (B1) out of 3 unique buyers -> 1/3
        self.assertAlmostEqual(row.repurchase_rate_7d, 1 / 3, places=5)
        # 3 redeemed out of 4 orders -> 0.75
        self.assertAlmostEqual(row.redemption_rate_14d, 0.75, places=5)
        self.assertEqual(row.unique_buyers_30d, 3)

    def test_orders_older_than_30d_are_excluded(self) -> None:
        orders = [
            OrderEvent("O-OLD", "CAP-1", "B1", "SKU-RICE", "2026-02-17T23:59:59Z", 5000, True),
            OrderEvent("O-IN", "CAP-1", "B1", "SKU-RICE", "2026-02-18T00:00:00Z", 4000, True),
        ]
        self.service.ingest_order_logs(orders)
        res = self.service.extract_captain_features("CAP-1", self.as_of, ["SKU-RICE"])
        self.assertEqual(res.excluded_out_of_range_count, 1)
        self.assertEqual(res.rows[0].order_count_30d, 1)
        self.assertEqual(res.rows[0].gmv_sum_30d, 4000.0)

    def test_batch_extraction_isolates_captains(self) -> None:
        orders = [
            OrderEvent("O-A", "CAP-A", "B1", "SKU-1", "2026-03-18T09:00:00Z", 1500, True),
            OrderEvent("O-B", "CAP-B", "B2", "SKU-1", "2026-03-18T09:00:00Z", 9500, True),
        ]
        self.service.ingest_order_logs(orders)
        results = self.service.extract_batch_features(
            [("CAP-A", self.as_of, ["SKU-1"]), ("CAP-B", self.as_of, ["SKU-1"])]
        )
        self.assertEqual(results[0].rows[0].gmv_sum_30d, 1500.0)
        self.assertEqual(results[1].rows[0].gmv_sum_30d, 9500.0)

    def test_describe_window_bounds_and_invalid_spec(self) -> None:
        bounds = self.service.describe_window_bounds(self.as_of, 7)
        self.assertEqual(bounds["start"], "2026-03-13T00:00:00Z")
        self.assertEqual(bounds["end"], "2026-03-20T00:00:00Z")
        with self.assertRaises(ValueError):
            self.service.extract_captain_features(
                "CAP-1", self.as_of, ["SKU-1"], spec=WindowSliceSpec(windows_days=(0,))
            )


if __name__ == "__main__":
    unittest.main()
