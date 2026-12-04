"""Unit tests for M6 timeout_cushion (TRAP-26 optimistic lock switch, TRAP-43 empty fallback safety)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.repurchase_rank import RankingOutcome, ScoredSkuItem
from grocery_feat_mesh.timeout_cushion import (
    CushionConflictError,
    CushionPolicy,
    FeatureFetchTelemetry,
    StaticFallbackSku,
    TimeoutCushionService,
)


class TestTimeoutCushion(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = TimeoutCushionService(
            self.vault,
            policy=CushionPolicy(
                timeout_budget_ms=150.0,
                max_missing_ratio=0.30,
                consecutive_failures_to_open=2,
                default_top_k=3,
            ),
        )
        self.service.register_static_fallback(
            [
                StaticFallbackSku("SKU-HOT-1", "散养鸡蛋", "east_china", "all", 0.96, 2590),
                StaticFallbackSku("SKU-HOT-2", "冷鲜五花肉", "east_china", "all", 0.91, 1990),
                StaticFallbackSku("SKU-HOT-3", "花生油", "southwest", "all", 0.88, 9900),
            ]
        )
        self.healthy_outcome = RankingOutcome(
            captain_id="CAP-1",
            schema_version="v2",
            status_code="OK",
            items=(
                ScoredSkuItem(1, "SKU-ONLINE-1", "线上精排商品1", 0.84, 1.6, "v2"),
                ScoredSkuItem(2, "SKU-ONLINE-2", "线上精排商品2", 0.72, 0.9, "v2"),
            ),
            candidate_count=2,
            top_k=3,
        )

    def tearDown(self) -> None:
        self.vault.close()

    def test_healthy_request_serves_online_ranking(self) -> None:
        tel = FeatureFetchTelemetry(fetch_latency_ms=42.0, missing_feature_ratio=0.05, region="east_china")
        decision = self.service.evaluate_and_serve("CAP-1", tel, self.healthy_outcome, top_k=2)
        self.assertFalse(decision.degraded)
        self.assertEqual(decision.serving_mode, "online_ranked")
        self.assertEqual(decision.top_sku_ids(), ["SKU-ONLINE-1", "SKU-ONLINE-2"])

    def test_timeout_triggers_static_fallback_and_trips_circuit_breaker(self) -> None:
        slow_tel = FeatureFetchTelemetry(fetch_latency_ms=320.0, missing_feature_ratio=0.05, region="east_china")
        first = self.service.evaluate_and_serve("CAP-1", slow_tel, self.healthy_outcome, top_k=2)
        self.assertTrue(first.degraded)
        self.assertEqual(first.status_code, "DEGRADED_STATIC_FALLBACK")
        self.assertEqual(first.switch_mode, "normal")
        self.assertEqual(first.top_sku_ids(), ["SKU-HOT-1", "SKU-HOT-2"])

        # Second consecutive failure trips circuit_open and persists it in SQLite
        second = self.service.evaluate_and_serve("CAP-1", slow_tel, self.healthy_outcome, top_k=2)
        self.assertEqual(second.switch_mode, "circuit_open")
        persisted = self.service.get_cushion_state()
        self.assertEqual(persisted.mode, "circuit_open")
        self.assertEqual(persisted.consecutive_failures, 2)

    def test_missing_feature_ratio_exceeded_triggers_fallback(self) -> None:
        missing_tel = FeatureFetchTelemetry(fetch_latency_ms=35.0, missing_feature_ratio=0.55, region="east_china")
        decision = self.service.evaluate_and_serve("CAP-1", missing_tel, self.healthy_outcome, top_k=2)
        self.assertTrue(decision.degraded)
        self.assertIn("missing_feature_ratio_exceeded", decision.reason)
        self.assertEqual(decision.items[0].source, "static_hot_fallback")

    def test_switch_update_optimistic_lock_rejects_stale_commit_trap_26(self) -> None:
        """TRAP-26: stale lock_version update to timeout fallback switch is rejected."""
        initial = self.service.get_cushion_state()
        updated = self.service.update_switch_state(
            expected_lock_version=initial.lock_version,
            mode="forced_fallback",
            reason="peak_flash_sale_drill",
        )
        self.assertEqual(updated.mode, "forced_fallback")
        self.assertEqual(updated.lock_version, initial.lock_version + 1)

        with self.assertRaises(CushionConflictError):
            self.service.update_switch_state(
                expected_lock_version=initial.lock_version,
                mode="normal",
                reason="stale_overwrite_attempt",
            )

    def test_forced_fallback_mode_bypasses_online_even_when_healthy(self) -> None:
        state = self.service.get_cushion_state()
        self.service.update_switch_state(
            expected_lock_version=state.lock_version,
            mode="forced_fallback",
            reason="manual_protection",
        )
        fast_tel = FeatureFetchTelemetry(fetch_latency_ms=12.0, missing_feature_ratio=0.0, region="east_china")
        decision = self.service.evaluate_and_serve("CAP-1", fast_tel, self.healthy_outcome, top_k=2)
        self.assertTrue(decision.degraded)
        self.assertIn("switch_forced_fallback", decision.reason)

    def test_empty_region_fallback_returns_explicit_empty_code_trap_43(self) -> None:
        """TRAP-43: degraded region with zero matching static fallback SKUs returns explicit status."""
        tel = FeatureFetchTelemetry(fetch_latency_ms=500.0, missing_feature_ratio=0.9, region="arctic_zone")
        decision = self.service.evaluate_and_serve("CAP-EMPTY", tel, None, top_k=3)
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.status_code, "DEGRADED_EMPTY_FALLBACK")
        self.assertEqual(decision.items, ())


if __name__ == "__main__":
    unittest.main()
