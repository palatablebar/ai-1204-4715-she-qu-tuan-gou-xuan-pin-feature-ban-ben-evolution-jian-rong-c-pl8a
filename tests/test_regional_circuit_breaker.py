"""Per-region circuit breaker independence and half-open self-healing probe tests."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.repurchase_rank import RankingOutcome, ScoredSkuItem
from grocery_feat_mesh.timeout_cushion import (
    CushionPolicy,
    FeatureFetchTelemetry,
    StaticFallbackSku,
    TimeoutCushionService,
    build_region_switch_key,
)


def _healthy_outcome() -> RankingOutcome:
    return RankingOutcome(
        captain_id="CAP-1",
        schema_version="v2",
        status_code="OK",
        items=(ScoredSkuItem(1, "SKU-ONLINE-1", "线上精排", 0.8, 1.6, "v2"),),
        candidate_count=1,
        top_k=3,
    )


class TestRegionalCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        # Short cooldown so half-open recovery is deterministic on the injected clock.
        self.service = TimeoutCushionService(
            self.vault,
            policy=CushionPolicy(
                timeout_budget_ms=150.0,
                max_missing_ratio=0.30,
                consecutive_failures_to_open=2,
                default_top_k=3,
                cooldown_seconds=60.0,
            ),
        )
        self.service.register_static_fallback(
            [
                StaticFallbackSku("SKU-E-1", "华东鸡蛋", "east_china", "all", 0.96, 2590),
                StaticFallbackSku("SKU-S-1", "西南菜籽油", "southwest", "all", 0.93, 9900),
            ]
        )

    def tearDown(self) -> None:
        self.vault.close()

    def _fail(self, region: str, now: float) -> None:
        plan = self.service.begin_request(region, now_epoch=now)
        tel = FeatureFetchTelemetry(fetch_latency_ms=320.0, missing_feature_ratio=0.05, region=region)
        self.service.evaluate_and_serve(
            "CAP-1", tel, _healthy_outcome(), top_k=2, now_epoch=now, plan=plan
        )

    def test_region_switch_keys_are_independent(self) -> None:
        self.assertNotEqual(
            build_region_switch_key("east_china"),
            build_region_switch_key("southwest"),
        )
        self.assertEqual(build_region_switch_key("East_China"), build_region_switch_key("east_china"))

    def test_tripping_one_region_does_not_open_another(self) -> None:
        self._fail("east_china", 1000.0)
        self._fail("east_china", 1001.0)
        east = self.service.get_cushion_state(region="east_china")
        self.assertEqual(east.mode, "circuit_open")

        southwest = self.service.get_cushion_state(region="southwest")
        self.assertEqual(southwest.mode, "normal")
        self.assertEqual(southwest.consecutive_failures, 0)

    def test_open_region_skips_extraction_and_serves_static_fallback_directly(self) -> None:
        self._fail("east_china", 1000.0)
        self._fail("east_china", 1001.0)

        # During cooldown the gate forbids online work entirely.
        plan = self.service.begin_request("east_china", now_epoch=1010.0)
        self.assertFalse(plan.should_attempt_online)
        self.assertEqual(plan.phase, "circuit_open")

        tel = FeatureFetchTelemetry(fetch_latency_ms=10.0, missing_feature_ratio=0.0, region="east_china")
        decision = self.service.evaluate_and_serve(
            "CAP-1",
            tel,
            None,
            top_k=2,
            now_epoch=1010.0,
            plan=plan,
        )
        self.assertTrue(decision.degraded)
        self.assertEqual(decision.serving_mode, "static_fallback")
        self.assertIn("circuit_short_circuit", decision.reason)
        self.assertEqual(decision.top_sku_ids(), ["SKU-E-1"])
        # A short-circuited request must not accrue another automatic failure.
        self.assertEqual(self.service.get_cushion_state(region="east_china").consecutive_failures, 2)

    def test_cooldown_allows_single_probe_that_recovers_the_breaker(self) -> None:
        self._fail("east_china", 1000.0)
        self._fail("east_china", 1001.0)
        self.assertEqual(self.service.get_cushion_state(region="east_china").mode, "circuit_open")

        # After cooldown, the first request becomes the unique half-open probe.
        probe_plan = self.service.begin_request("east_china", now_epoch=1100.0)
        self.assertTrue(probe_plan.should_attempt_online)
        self.assertTrue(probe_plan.is_probe)
        self.assertEqual(probe_plan.phase, "half_open")
        self.assertEqual(self.service.get_cushion_state(region="east_china").mode, "half_open")

        healthy_tel = FeatureFetchTelemetry(fetch_latency_ms=40.0, missing_feature_ratio=0.02, region="east_china")
        recovered = self.service.evaluate_and_serve(
            "CAP-1",
            healthy_tel,
            _healthy_outcome(),
            top_k=2,
            now_epoch=1100.0,
            plan=probe_plan,
        )
        self.assertFalse(recovered.degraded)
        self.assertEqual(recovered.serving_mode, "online_ranked")
        self.assertTrue(recovered.is_probe)
        closed = self.service.get_cushion_state(region="east_china")
        self.assertEqual(closed.mode, "normal")
        self.assertEqual(closed.consecutive_failures, 0)

    def test_failed_probe_reopens_and_keeps_falling_back(self) -> None:
        self._fail("east_china", 1000.0)
        self._fail("east_china", 1001.0)

        probe_plan = self.service.begin_request("east_china", now_epoch=1100.0)
        slow_tel = FeatureFetchTelemetry(fetch_latency_ms=500.0, missing_feature_ratio=0.05, region="east_china")
        decision = self.service.evaluate_and_serve(
            "CAP-1",
            slow_tel,
            _healthy_outcome(),
            top_k=2,
            now_epoch=1100.0,
            plan=probe_plan,
        )
        self.assertTrue(decision.degraded)
        reopened = self.service.get_cushion_state(region="east_china")
        self.assertEqual(reopened.mode, "circuit_open")
        self.assertIn("probe_failed_reopen", reopened.reason)
        # Fresh cooldown starts at the failed-probe instant.
        self.assertGreaterEqual(reopened.opened_at_epoch, 1100.0)

        # The new cooldown window still blocks extraction.
        next_plan = self.service.begin_request("east_china", now_epoch=1110.0)
        self.assertFalse(next_plan.should_attempt_online)
        self.assertEqual(next_plan.phase, "circuit_open")

    def test_only_one_probe_is_claimed_under_concurrent_cas_race(self) -> None:
        self._fail("east_china", 1000.0)
        self._fail("east_china", 1001.0)

        # First caller claims the probe and persists half_open.
        winner = self.service.begin_request("east_china", now_epoch=1100.0)
        self.assertTrue(winner.is_probe)
        half_open_state = self.service.get_cushion_state(region="east_china")
        self.assertEqual(half_open_state.mode, "half_open")

        # A stale concurrent attempt to claim the same probe with the old lock_version loses.
        from grocery_feat_mesh.timeout_cushion import CushionConflictError

        with self.assertRaises(CushionConflictError):
            self.service.update_switch_state(
                expected_lock_version=winner.state.lock_version - 1,
                mode="half_open",
                reason="duplicate_probe_attempt",
                region="east_china",
            )

        # A second request after the claim sees half_open but the breaker still only admits
        # one in-flight probe path; once it closes, normal traffic resumes deterministically.
        healthy_tel = FeatureFetchTelemetry(fetch_latency_ms=40.0, missing_feature_ratio=0.02, region="east_china")
        decision = self.service.evaluate_and_serve(
            "CAP-1",
            healthy_tel,
            _healthy_outcome(),
            top_k=2,
            now_epoch=1100.0,
            plan=winner,
        )
        self.assertFalse(decision.degraded)
        self.assertEqual(self.service.get_cushion_state(region="east_china").mode, "normal")


if __name__ == "__main__":
    unittest.main()
