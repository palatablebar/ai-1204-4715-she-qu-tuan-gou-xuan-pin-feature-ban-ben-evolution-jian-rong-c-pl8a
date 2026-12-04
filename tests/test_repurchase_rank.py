"""Unit tests for M5 repurchase_rank (TRAP-43 empty-state/zero-positive safety, TRAP-53 Batch Invariance)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.repurchase_rank import (
    CandidateSkuMeta,
    EvalQueryRecord,
    RepurchaseRankService,
)
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestRepurchaseRank(unittest.TestCase):
    def setUp(self) -> None:
        self.migrator = TransformMigratorService()
        self.ranker = RepurchaseRankService()
        self.contract_v2 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(
                FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
                FeatureFieldSpec("repurchase_rate_14d", "float", True, 0.0),
                FeatureFieldSpec("repurchase_rate_30d", "float", True, 0.0),
                FeatureFieldSpec("redemption_rate_14d", "float", True, 0.85),
                FeatureFieldSpec("gmv_sum_30d", "float", True, 0.0),
                FeatureFieldSpec("freshness_margin", "float", False, 0.12),
                FeatureFieldSpec("commission_rate", "float", False, 0.10),
            ),
            schema_fingerprint="fp_v2_rank",
        )
        self.metas = {
            "SKU-A": CandidateSkuMeta("SKU-A", "鲜鸡蛋", base_popularity=0.90),
            "SKU-B": CandidateSkuMeta("SKU-B", "低温奶", base_popularity=0.80),
            "SKU-C": CandidateSkuMeta("SKU-C", "五花肉", base_popularity=0.85),
        }

    def _bundle_for(self, captain_id: str, bias: float = 0.0):
        rows = [
            (
                "SKU-A",
                {
                    "repurchase_rate_7d": 0.65 + bias,
                    "repurchase_rate_14d": 0.55,
                    "repurchase_rate_30d": 0.50,
                    "redemption_rate_14d": 0.95,
                    "gmv_sum_30d": 12000.0,
                    "freshness_margin": 0.18,
                    "commission_rate": 0.12,
                },
            ),
            (
                "SKU-B",
                {
                    "repurchase_rate_7d": 0.25,
                    "repurchase_rate_14d": 0.30,
                    "repurchase_rate_30d": 0.35,
                    "redemption_rate_14d": 0.82,
                    "gmv_sum_30d": 6500.0,
                    "freshness_margin": 0.14,
                    "commission_rate": 0.10,
                },
            ),
            (
                "SKU-C",
                {
                    "repurchase_rate_7d": 0.45,
                    "repurchase_rate_14d": 0.42,
                    "repurchase_rate_30d": 0.40,
                    "redemption_rate_14d": 0.90,
                    "gmv_sum_30d": 9100.0,
                    "freshness_margin": 0.20,
                    "commission_rate": 0.13,
                },
            ),
        ]
        return self.migrator.migrate_raw_mappings(
            captain_id,
            rows,
            self.contract_v2,
            config=TransformConfig(source_version="v1", target_version="v2"),
        )

    def test_single_vs_batch_inference_strict_batch_invariance_trap_53(self) -> None:
        """TRAP-53: single request and batched inference produce identical scores and ranks."""
        bundle_1 = self._bundle_for("CAP-1", bias=0.0)
        bundle_2 = self._bundle_for("CAP-2", bias=0.15)
        bundle_3 = self._bundle_for("CAP-3", bias=-0.20)

        single_1 = self.ranker.score_single(bundle_1, candidate_metas=self.metas, top_k=3)
        single_2 = self.ranker.score_single(bundle_2, candidate_metas=self.metas, top_k=3)
        batch_out = self.ranker.score_batch(
            [bundle_1, bundle_2, bundle_3], candidate_metas=self.metas, top_k=3
        )
        batch_reversed = self.ranker.score_batch(
            [bundle_3, bundle_2, bundle_1], candidate_metas=self.metas, top_k=3
        )

        self.assertEqual(single_1.to_dict(), batch_out[0].to_dict())
        self.assertEqual(single_2.to_dict(), batch_out[1].to_dict())
        self.assertEqual(single_1.to_dict(), batch_reversed[2].to_dict())

    def test_empty_candidate_list_returns_explicit_status_trap_43(self) -> None:
        """TRAP-43: empty candidate cohort returns EMPTY_CANDIDATES without raising."""
        empty_bundle = self.migrator.migrate_raw_mappings("CAP-EMPTY", [], self.contract_v2)
        outcome = self.ranker.score_single(empty_bundle, top_k=5)
        self.assertEqual(outcome.status_code, "EMPTY_CANDIDATES")
        self.assertEqual(outcome.candidate_count, 0)
        self.assertEqual(outcome.items, ())

    def test_offline_eval_zero_positives_no_division_by_zero_trap_43(self) -> None:
        """TRAP-43: offline evaluation with zero positive labels returns NO_POSITIVES safely."""
        queries = [
            EvalQueryRecord("Q1", ("SKU-A", "SKU-B"), ()),
            EvalQueryRecord("Q2", ("SKU-C",), ()),
        ]
        report = self.ranker.evaluate_rankings(queries, k=3)
        self.assertEqual(report.status_code, "NO_POSITIVES")
        self.assertEqual(report.evaluated_queries, 0)
        self.assertEqual(report.empty_positive_queries, 2)
        self.assertIsNone(report.ndcg_at_k)
        self.assertIsNone(report.recall_at_k)
        self.assertEqual(report.per_query_status["Q1"], "NO_POSITIVES")

    def test_offline_eval_mixed_positive_and_zero_positive_queries_trap_43(self) -> None:
        """TRAP-43: mixed queries compute metrics on valid queries and flag PARTIAL_NO_POSITIVES."""
        queries = [
            EvalQueryRecord("Q-HIT", ("SKU-A", "SKU-B", "SKU-C"), ("SKU-A", "SKU-C")),
            EvalQueryRecord("Q-EMPTY", ("SKU-A", "SKU-B"), ()),
        ]
        report = self.ranker.evaluate_rankings(queries, k=3)
        self.assertEqual(report.status_code, "PARTIAL_NO_POSITIVES")
        self.assertEqual(report.evaluated_queries, 1)
        self.assertEqual(report.empty_positive_queries, 1)
        self.assertEqual(report.recall_at_k, 1.0)
        self.assertEqual(report.mrr, 1.0)
        self.assertGreater(report.ndcg_at_k or 0.0, 0.85)

    def test_offline_eval_empty_query_set_safe(self) -> None:
        report = self.ranker.evaluate_rankings([], k=5)
        self.assertEqual(report.status_code, "EMPTY_QUERY_SET")
        self.assertIsNone(report.mrr)

    def test_deterministic_tie_breaking_orders_by_sku_id(self) -> None:
        rows = [
            ("SKU-Z", {"repurchase_rate_7d": 0.4, "gmv_sum_30d": 1000.0}),
            ("SKU-A", {"repurchase_rate_7d": 0.4, "gmv_sum_30d": 1000.0}),
            ("SKU-M", {"repurchase_rate_7d": 0.4, "gmv_sum_30d": 1000.0}),
        ]
        bundle = self.migrator.migrate_raw_mappings("CAP-TIE", rows, self.contract_v2)
        outcome = self.ranker.score_single(bundle, top_k=3)
        self.assertEqual(outcome.top_sku_ids(), ["SKU-A", "SKU-M", "SKU-Z"])


if __name__ == "__main__":
    unittest.main()
