"""Unit tests for M3 transform_migrator (TRAP-32 Welford large-offset stability & zero-variance guard)."""

from __future__ import annotations

import math
import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestTransformMigrator(unittest.TestCase):
    def setUp(self) -> None:
        self.migrator = TransformMigratorService()
        self.contract_v2 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(
                FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
                FeatureFieldSpec("gmv_sum_30d", "float", True, 0.0),
                FeatureFieldSpec("unit_price_fen", "float", False, 1990.0),
                FeatureFieldSpec("freshness_margin", "float", False, 0.12, source_alias="fresh_margin_v1"),
            ),
            schema_fingerprint="fp_v2_test",
        )

    def test_welford_handles_large_gmv_offset_without_cancellation_trap_32(self) -> None:
        """TRAP-32: Welford variance stays accurate for 1e9 + delta where naive E[X^2]-E[X]^2 loses precision."""
        offset = 1e9
        rows = [
            ("SKU-1", {"repurchase_rate_7d": 0.1, "gmv_sum_30d": offset + 1.0, "unit_price_fen": 1990.0}),
            ("SKU-2", {"repurchase_rate_7d": 0.2, "gmv_sum_30d": offset + 2.0, "unit_price_fen": 1990.0}),
            ("SKU-3", {"repurchase_rate_7d": 0.3, "gmv_sum_30d": offset + 3.0, "unit_price_fen": 1990.0}),
        ]
        bundle = self.migrator.migrate_raw_mappings("CAP-1", rows, self.contract_v2)
        gmv_stats = bundle.stats_by_field["gmv_sum_30d"]
        # True population variance of {1, 2, 3} is 2/3 ≈ 0.66666667
        self.assertAlmostEqual(gmv_stats.variance, 2.0 / 3.0, places=5)
        self.assertAlmostEqual(gmv_stats.std, math.sqrt(2.0 / 3.0), places=5)
        self.assertFalse(gmv_stats.zero_variance_guarded)
        self.assertAlmostEqual(bundle.rows[0].scaled_features["gmv_sum_30d"], -1.22474487, places=5)
        self.assertAlmostEqual(bundle.rows[1].scaled_features["gmv_sum_30d"], 0.0, places=5)
        self.assertAlmostEqual(bundle.rows[2].scaled_features["gmv_sum_30d"], 1.22474487, places=5)

    def test_constant_price_zero_variance_guard_avoids_nan_trap_32(self) -> None:
        """TRAP-32: constant feature column returns 0.0 instead of 0/0 ZeroDivisionError or NaN."""
        rows = [
            ("SKU-1", {"repurchase_rate_7d": 0.5, "gmv_sum_30d": 1000.0, "unit_price_fen": 1990.0}),
            ("SKU-2", {"repurchase_rate_7d": 0.5, "gmv_sum_30d": 1000.0, "unit_price_fen": 1990.0}),
            ("SKU-3", {"repurchase_rate_7d": 0.5, "gmv_sum_30d": 1000.0, "unit_price_fen": 1990.0}),
        ]
        bundle = self.migrator.migrate_raw_mappings("CAP-1", rows, self.contract_v2)
        price_stats = bundle.stats_by_field["unit_price_fen"]
        self.assertTrue(price_stats.zero_variance_guarded)
        self.assertEqual(price_stats.std, 0.0)
        for row in bundle.rows:
            val = row.scaled_features["unit_price_fen"]
            self.assertEqual(val, 0.0)
            self.assertTrue(math.isfinite(val))

    def test_cross_version_alias_mapping_and_backfill(self) -> None:
        cfg = TransformConfig(
            source_version="v1",
            target_version="v2",
            column_mapping={"freshness_margin": "legacy_margin"},
            backfill_overrides={"unit_price_fen": 2190.0},
        )
        rows = [
            ("SKU-1", {"repurchase_rate_7d": 0.4, "gmv_sum_30d": 3000.0, "legacy_margin": 0.22}),
            ("SKU-2", {"repurchase_rate_7d": None, "gmv_sum_30d": float("nan")}),
        ]
        bundle = self.migrator.migrate_raw_mappings("CAP-1", rows, self.contract_v2, config=cfg)
        self.assertAlmostEqual(bundle.rows[0].raw_features["freshness_margin"], 0.22, places=6)
        self.assertAlmostEqual(bundle.rows[0].raw_features["unit_price_fen"], 2190.0, places=6)
        self.assertIn("unit_price_fen", bundle.rows[0].backfilled_fields)
        self.assertIn("repurchase_rate_7d", bundle.rows[1].backfilled_fields)
        self.assertIn("gmv_sum_30d", bundle.rows[1].backfilled_fields)
        self.assertGreater(bundle.missing_field_ratio, 0.0)

    def test_transform_digest_changes_on_parameter_mutation(self) -> None:
        cfg_a = TransformConfig(source_version="v1", target_version="v2", clip_zscore=6.0)
        cfg_b = TransformConfig(source_version="v1", target_version="v2", clip_zscore=4.5)
        self.assertNotEqual(
            self.migrator.compute_config_digest(cfg_a),
            self.migrator.compute_config_digest(cfg_b),
        )

    def test_reference_stats_reusable_for_consistent_scoring(self) -> None:
        ref = self.migrator.fit_reference_stats(
            [
                {"gmv_sum_30d": 100.0},
                {"gmv_sum_30d": 200.0},
                {"gmv_sum_30d": 300.0},
            ],
            ["gmv_sum_30d"],
        )
        single = self.migrator.migrate_raw_mappings(
            "CAP-1",
            [("SKU-1", {"repurchase_rate_7d": 0.2, "gmv_sum_30d": 300.0})],
            self.contract_v2,
            reference_stats=ref,
        )
        self.assertAlmostEqual(single.rows[0].scaled_features["gmv_sum_30d"], 1.22474487, places=5)

    def test_identity_scale_mode_preserves_raw_values(self) -> None:
        cfg = TransformConfig(scale_mode="identity")
        rows = [("SKU-1", {"repurchase_rate_7d": 0.35, "gmv_sum_30d": 4200.0})]
        bundle = self.migrator.migrate_raw_mappings("CAP-1", rows, self.contract_v2, config=cfg)
        self.assertEqual(bundle.rows[0].scaled_features["repurchase_rate_7d"], 0.35)
        self.assertEqual(bundle.rows[0].scaled_features["gmv_sum_30d"], 4200.0)


if __name__ == "__main__":
    unittest.main()
