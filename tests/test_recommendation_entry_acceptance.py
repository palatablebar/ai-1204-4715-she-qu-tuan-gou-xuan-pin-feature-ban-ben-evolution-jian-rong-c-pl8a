"""Recommendation-entry acceptance tests: timeout degrade, regional breaker self-healing,
stale-cache personalization, and lineage voucher service-mode/staleness evidence."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.cli import FeatureMeshRuntime


class TestRecommendationEntryAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = FeatureMeshRuntime(db_path=":memory:")
        self.runtime.bootstrap_baseline()
        # Deterministic injected clock: TTL 900s, grace 300s from the policy config.
        self.base_now = 1_000_000.0

    def tearDown(self) -> None:
        self.runtime.close()

    def _healthy(self, captain: str = "CAP-HZ-001", region: str = "east_china", now: float | None = None):
        return self.runtime.recommend_captain(
            captain_id=captain,
            region=region,
            tier="gold",
            fetch_latency_ms=40.0,
            top_k=4,
            now_epoch=self.base_now if now is None else now,
        )

    def test_timeout_degrades_then_breaker_opens_and_short_circuits_extraction(self) -> None:
        # Build a warm personalized cache first.
        warm = self._healthy()
        self.assertEqual(warm["decision"]["serving_mode"], "online_ranked")
        self.assertFalse(warm["decision"]["degraded"])

        policy = self.runtime.cushion.policy
        # Two consecutive timeouts trip the regional breaker (threshold = 2).
        for i in range(policy.consecutive_failures_to_open):
            res = self.runtime.recommend_captain(
                captain_id="CAP-HZ-001",
                region="east_china",
                fetch_latency_ms=900.0,
                top_k=4,
                now_epoch=self.base_now + 10 + i,
            )
            self.assertTrue(res["decision"]["degraded"])

        state = self.runtime.cushion.get_cushion_state(region="east_china")
        self.assertEqual(state.mode, "circuit_open")

        # While open, the entry gate forbids extraction entirely and serves the static list.
        gated = self.runtime.recommend_captain(
            captain_id="CAP-HZ-001",
            region="east_china",
            fetch_latency_ms=10.0,  # even a fast request cannot reach extraction
            top_k=4,
            now_epoch=self.base_now + 30,
        )
        self.assertFalse(gated["circuit"]["should_attempt_online"])
        self.assertEqual(gated["decision"]["serving_mode"], "static_fallback")
        self.assertEqual(gated["cache"]["cache_status"], "BYPASSED_ON_DEGRADE")
        self.assertIn("circuit_short_circuit", gated["decision"]["reason"])

        # Voucher records the static service mode and breaker phase.
        self.assertEqual(gated["voucher"]["serving_mode"], "static_fallback")
        self.assertEqual(gated["voucher"]["circuit_phase"], "circuit_open")
        latest = self.runtime.vouchers.list_vouchers(limit=1)[0]
        self.assertTrue(self.runtime.vouchers.verify_voucher(latest))

    def test_cooldown_single_probe_success_recovers_region(self) -> None:
        for i in range(self.runtime.cushion.policy.consecutive_failures_to_open):
            self.runtime.recommend_captain(
                captain_id="CAP-HZ-001",
                region="east_china",
                fetch_latency_ms=900.0,
                top_k=4,
                now_epoch=self.base_now + i,
            )
        self.assertEqual(
            self.runtime.cushion.get_cushion_state(region="east_china").mode, "circuit_open"
        )

        cooldown = self.runtime.cushion.policy.cooldown_seconds
        recovered = self.runtime.recommend_captain(
            captain_id="CAP-HZ-001",
            region="east_china",
            fetch_latency_ms=35.0,
            top_k=4,
            now_epoch=self.base_now + cooldown + 5,
        )
        self.assertTrue(recovered["circuit"]["is_probe"])
        self.assertEqual(recovered["circuit"]["phase"], "half_open")
        self.assertFalse(recovered["decision"]["degraded"])
        self.assertEqual(recovered["decision"]["serving_mode"], "online_ranked")
        self.assertEqual(
            self.runtime.cushion.get_cushion_state(region="east_china").mode, "normal"
        )

    def test_slightly_expired_compatible_cache_preserves_personalization_on_timeout(self) -> None:
        warm = self._healthy()
        personalized_ids = [it["sku_id"] for it in warm["online_ranking"]["items"]]

        ttl = self.runtime.staleness.policy.ttl_seconds
        grace = self.runtime.staleness.stale_policy.grace_seconds
        # Age the snapshot past TTL but within the grace window.
        stale_now = self.base_now + ttl + 60
        self.assertLess(stale_now - self.base_now, ttl + grace)

        res = self.runtime.recommend_captain(
            captain_id="CAP-HZ-001",
            region="east_china",
            fetch_latency_ms=900.0,  # online path times out
            top_k=4,
            now_epoch=stale_now,
        )
        self.assertEqual(res["decision"]["serving_mode"], "stale_cache_ranked")
        self.assertEqual(res["decision"]["status_code"], "DEGRADED_STALE_CACHE")
        self.assertTrue(res["decision"]["degraded"])
        self.assertGreater(res["decision"]["stale_age_seconds"], ttl)
        # Personalization is retained from the salvaged snapshot.
        self.assertEqual(
            [it["sku_id"] for it in res["decision"]["items"]], personalized_ids
        )
        adjudication = res["cache"]["stale_adjudication"]
        self.assertEqual(adjudication["status_code"], "STALE_CACHE_SALVAGED")
        self.assertTrue(adjudication["schema_compatible"])

        voucher = res["voucher"]
        self.assertEqual(voucher["serving_mode"], "stale_cache_ranked")
        self.assertGreater(voucher["stale_age_seconds"], ttl)
        self.assertTrue(voucher["fallback_reason"])
        # Digest covers the new evidence fields and still verifies.
        self.assertTrue(self.runtime.vouchers.verify_voucher(
            self.runtime.vouchers.list_vouchers(limit=1)[0]
        ))

    def test_cache_past_grace_drops_to_static_list(self) -> None:
        self._healthy()
        ttl = self.runtime.staleness.policy.ttl_seconds
        grace = self.runtime.staleness.stale_policy.grace_seconds
        beyond_now = self.base_now + ttl + grace + 10

        res = self.runtime.recommend_captain(
            captain_id="CAP-HZ-001",
            region="east_china",
            fetch_latency_ms=900.0,
            top_k=4,
            now_epoch=beyond_now,
        )
        self.assertEqual(res["decision"]["serving_mode"], "static_fallback")
        self.assertEqual(res["cache"]["stale_adjudication"]["status_code"], "STALE_REJECTED_BEYOND_GRACE")

    def test_breaker_state_is_independent_across_regions(self) -> None:
        # Trip east_china only.
        for i in range(self.runtime.cushion.policy.consecutive_failures_to_open):
            self.runtime.recommend_captain(
                captain_id="CAP-HZ-001",
                region="east_china",
                fetch_latency_ms=900.0,
                top_k=4,
                now_epoch=self.base_now + i,
            )
        self.assertEqual(
            self.runtime.cushion.get_cushion_state(region="east_china").mode, "circuit_open"
        )
        # Southwest stays healthy and still serves online.
        sw = self._healthy(captain="CAP-CD-003", region="southwest", now=self.base_now + 5)
        self.assertEqual(sw["decision"]["serving_mode"], "online_ranked")
        self.assertEqual(
            self.runtime.cushion.get_cushion_state(region="southwest").mode, "normal"
        )
        keys = {s.switch_key for s in self.runtime.cushion.list_region_states()}
        self.assertIn("regional_selection_cushion:east_china", keys)
        self.assertIn("regional_selection_cushion:southwest", keys)


if __name__ == "__main__":
    unittest.main()
