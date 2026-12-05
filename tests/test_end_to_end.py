"""End-to-end integration tests: CLI, HTTP dispatch, dirty degradation, version propagation, and anti-naive counterexamples."""

from __future__ import annotations

import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from grocery_feat_mesh.cli import FeatureMeshRuntime, main as cli_main
from grocery_feat_mesh.server import dispatch_request
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestEndToEndMesh(unittest.TestCase):
    def test_cli_demo_and_degraded_subcommands_return_zero(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["--db", ":memory:", "demo"])
        self.assertEqual(rc_demo, 0)
        demo_data = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_data["v1_initial"]["contract"]["schema_version"], "v1")
        self.assertEqual(demo_data["v1_cached_hit"]["cache"]["cache_status"], "CACHE_HIT")
        self.assertEqual(demo_data["v2_recomputed"]["contract"]["schema_version"], "v2")
        self.assertTrue(demo_data["v2_recomputed"]["cache"]["recomputed"])
        self.assertTrue(demo_data["audit"]["reconciliation"]["consistent"])

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["--db", ":memory:", "degraded"])
        self.assertEqual(rc_deg, 0)
        deg_data = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_data["pit_future_blocked"]["excluded_future_count"], 2)
        self.assertTrue(deg_data["timeout_fallback"]["decision"]["degraded"])
        self.assertTrue(deg_data["high_missing_fallback"]["decision"]["degraded"])
        self.assertEqual(
            deg_data["empty_candidate_degraded"]["online_ranking"]["status_code"],
            "EMPTY_CANDIDATES",
        )
        self.assertEqual(
            deg_data["offline_eval_with_zero_positives"]["status_code"],
            "PARTIAL_NO_POSITIVES",
        )

    def test_sqlite_wal_cross_module_version_and_cushion_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "mesh_test.sqlite3"
            rt1 = FeatureMeshRuntime(db_path=db_file)
            try:
                self.assertEqual(rt1.vault.journal_mode(), "wal")
                rt1.bootstrap_baseline()
                v1_res = rt1.recommend_captain("CAP-HZ-001", region="east_china", top_k=4)
                self.assertEqual(v1_res["contract"]["schema_version"], "v1")
                mig = rt1.migrate_to_v2_sample()
                self.assertEqual(mig["invalidated_cache_entries"], 1)
                state = rt1.cushion.get_cushion_state(region="east_china")
                rt1.cushion.update_switch_state(
                    expected_lock_version=state.lock_version,
                    mode="forced_fallback",
                    reason="e2e_persistence_check",
                    region="east_china",
                )
            finally:
                rt1.close()

            # Re-open SQLite WAL in a fresh runtime instance to prove cross-module persistence
            rt2 = FeatureMeshRuntime(db_path=db_file)
            try:
                rt2.bootstrap_baseline()
                # The forced-fallback region short-circuits extraction: no recompute, static list.
                fb_res = rt2.recommend_captain("CAP-HZ-001", region="east_china", top_k=4)
                self.assertEqual(fb_res["contract"]["schema_version"], "v2")
                self.assertFalse(fb_res["cache"]["recomputed"])
                self.assertFalse(fb_res["circuit"]["should_attempt_online"])
                self.assertTrue(fb_res["decision"]["degraded"])
                self.assertEqual(fb_res["decision"]["serving_mode"], "static_fallback")
                self.assertEqual(fb_res["decision"]["switch_mode"], "forced_fallback")

                # An independent region is unaffected by the east_china kill switch and must
                # recompute the v2 matrix from the invalidated v1 snapshot (TRAP-54).
                v2_res = rt2.recommend_captain("CAP-CD-003", region="southwest", top_k=4)
                self.assertEqual(v2_res["contract"]["schema_version"], "v2")
                self.assertTrue(v2_res["cache"]["recomputed"])
                self.assertFalse(v2_res["decision"]["degraded"])

                audit = rt2.run_audit()
                self.assertTrue(audit["reconciliation"]["consistent"])
            finally:
                rt2.close()

    def test_http_dispatch_routes_recommend_batch_migrate_and_cushion(self) -> None:
        runtime = FeatureMeshRuntime(db_path=":memory:")
        try:
            runtime.bootstrap_baseline()
            status, health = dispatch_request(runtime, "GET", "/healthz")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")

            status, routes = dispatch_request(runtime, "GET", "/routes")
            self.assertEqual(status, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            # Single vs batch HTTP recommend must be bit-for-bit identical (TRAP-53)
            single_body = json.dumps({"captain_id": "CAP-HZ-001", "region": "east_china", "top_k": 3}).encode()
            st_s, res_s = dispatch_request(runtime, "POST", "/api/recommend", single_body)
            self.assertEqual(st_s, 200)

            batch_body = json.dumps(
                {
                    "requests": [
                        {"captain_id": "CAP-HZ-001", "region": "east_china", "top_k": 3},
                        {"captain_id": "CAP-HZ-002", "region": "east_china", "top_k": 3},
                    ]
                }
            ).encode()
            st_b, res_b = dispatch_request(runtime, "POST", "/api/recommend/batch", batch_body)
            self.assertEqual(st_b, 200)
            self.assertEqual(res_s["online_ranking"], res_b["results"][0]["online_ranking"])

            # Migrate contract via HTTP, then stale lock attempt must return 409 CONFLICT (TRAP-26)
            mig_body = json.dumps({"use_sample_v2": True, "expected_lock_version": 1}).encode()
            st_m1, _ = dispatch_request(runtime, "POST", "/api/contracts/migrate", mig_body)
            self.assertEqual(st_m1, 200)
            st_m2, _ = dispatch_request(runtime, "POST", "/api/contracts/migrate", mig_body)
            self.assertEqual(st_m2, 409)

            # Regional cushion update + stale lock conflict via HTTP (CAS, TRAP-26)
            east_state = runtime.cushion.get_cushion_state(region="east_china")
            cush_ok = json.dumps(
                {
                    "expected_lock_version": east_state.lock_version,
                    "mode": "forced_fallback",
                    "reason": "drill",
                    "region": "east_china",
                }
            ).encode()
            st_c1, _ = dispatch_request(runtime, "POST", "/api/cushion", cush_ok)
            self.assertEqual(st_c1, 200)
            st_c2, _ = dispatch_request(runtime, "POST", "/api/cushion", cush_ok)
            self.assertEqual(st_c2, 409)

            # Health check can surface a specific region's independent breaker phase.
            st_h, health = dispatch_request(runtime, "GET", "/healthz?region=east_china")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["cushion_mode"], "forced_fallback")
            self.assertEqual(health["region"], "east_china")

            st_v, vouchers = dispatch_request(runtime, "GET", "/api/vouchers?limit=10")
            self.assertEqual(st_v, 200)
            self.assertGreaterEqual(vouchers["count"], 3)

            st_a, audit = dispatch_request(runtime, "GET", "/api/audit")
            self.assertEqual(st_a, 200)
            self.assertTrue(audit["reconciliation"]["consistent"])
        finally:
            runtime.close()

    def test_anti_naive_counterexample_welford_vs_naive_sum_of_squares_trap_32(self) -> None:
        """Counterexample for TRAP-32: naive E[X^2] - E[X]^2 collapses to 0 on 1e9+delta while Welford stays exact."""
        vals = [1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0]
        # Naive formula loses all variance precision in IEEE-754 float64
        naive_mean = sum(vals) / len(vals)
        naive_var = (sum(x * x for x in vals) / len(vals)) - (naive_mean * naive_mean)
        self.assertGreater(abs(naive_var - 2.0 / 3.0), 0.1)

        migrator = TransformMigratorService()
        stats = migrator.fit_reference_stats(
            [{"gmv_sum_30d": v} for v in vals], ["gmv_sum_30d"]
        )["gmv_sum_30d"]
        self.assertLess(abs(stats.variance - 2.0 / 3.0), 1e-6)

    def test_anti_naive_counterexample_stale_cache_on_transform_drift_trap_54(self) -> None:
        """Counterexample for TRAP-54: changing transform clip_zscore must trigger recomputation, not stale hit."""
        runtime = FeatureMeshRuntime(db_path=":memory:")
        try:
            runtime.bootstrap_baseline()
            cfg_a = TransformConfig(source_version="v1", target_version="v1", clip_zscore=6.0)
            cfg_b = TransformConfig(source_version="v1", target_version="v1", clip_zscore=2.5)
            r1 = runtime.recommend_captain("CAP-HZ-001", transform_config=cfg_a, now_epoch=5000.0)
            r2 = runtime.recommend_captain("CAP-HZ-001", transform_config=cfg_a, now_epoch=5010.0)
            r3 = runtime.recommend_captain("CAP-HZ-001", transform_config=cfg_b, now_epoch=5020.0)

            self.assertEqual(r1["cache"]["cache_status"], "CACHE_MISS_RECOMPUTED")
            self.assertEqual(r2["cache"]["cache_status"], "CACHE_HIT")
            self.assertTrue(r3["cache"]["recomputed"])
            self.assertEqual(r3["cache"]["cache_status"], "STALE_RECOMPUTED:STALE_TRANSFORM_DIGEST")
            self.assertNotEqual(r2["cache"]["transform_digest"], r3["cache"]["transform_digest"])
        finally:
            runtime.close()

    def test_http_eval_endpoint_zero_positive_safety_trap_43(self) -> None:
        runtime = FeatureMeshRuntime(db_path=":memory:")
        try:
            runtime.bootstrap_baseline()
            body = json.dumps(
                {
                    "k": 3,
                    "queries": [
                        {"query_id": "Q-ZERO", "ranked_skus": ["SKU-EGG-30"], "relevant_skus": []}
                    ],
                }
            ).encode()
            status, payload = dispatch_request(runtime, "POST", "/api/eval", body)
            self.assertEqual(status, 200)
            self.assertEqual(payload["status_code"], "NO_POSITIVES")
            self.assertIsNone(payload["ndcg_at_k"])
            self.assertFalse(math.isnan(payload["evaluated_queries"]))
        finally:
            runtime.close()


if __name__ == "__main__":
    unittest.main()
