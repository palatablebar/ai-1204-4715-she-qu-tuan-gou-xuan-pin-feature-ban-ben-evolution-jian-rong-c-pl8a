"""Unit tests for M4 staleness_guard (TRAP-54 stale cache rejection on contract/transform hash drift)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.staleness_guard import CachePolicy, StalenessGuardService
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestStalenessGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.guard = StalenessGuardService(self.vault, CachePolicy(ttl_seconds=300))
        self.migrator = TransformMigratorService()
        self.contract_v1 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v1_aaa",
        )
        self.contract_v2 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(
                FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
                FeatureFieldSpec("freshness_margin", "float", False, 0.12),
            ),
            schema_fingerprint="fp_v2_bbb",
        )
        self.as_of = "2026-03-20T00:00:00Z"

    def tearDown(self) -> None:
        self.vault.close()

    def _make_bundle(self, contract: FeatureContractVersion, cfg: TransformConfig):
        return self.migrator.migrate_raw_mappings(
            "CAP-1",
            [("SKU-1", {"repurchase_rate_7d": 0.4, "freshness_margin": 0.15})],
            contract,
            config=cfg,
        )

    def test_cache_miss_then_fresh_hit(self) -> None:
        cfg = TransformConfig(source_version="v1", target_version="v1")
        td = self.migrator.compute_config_digest(cfg)
        calls = 0

        def _recompute():
            nonlocal calls
            calls += 1
            return self._make_bundle(self.contract_v1, cfg)

        first = self.guard.get_or_recompute_matrix("CAP-1", self.contract_v1, td, self.as_of, _recompute, now_epoch=1000.0)
        second = self.guard.get_or_recompute_matrix("CAP-1", self.contract_v1, td, self.as_of, _recompute, now_epoch=1120.0)

        self.assertTrue(first.recomputed)
        self.assertEqual(first.cache_status, "CACHE_MISS_RECOMPUTED")
        self.assertFalse(second.recomputed)
        self.assertEqual(second.cache_status, "CACHE_HIT")
        self.assertEqual(calls, 1)

    def test_contract_version_change_rejects_stale_cache_and_recomputes_trap_54(self) -> None:
        """TRAP-54: upgrading contract v1 -> v2 automatically rejects stale v1 cache and recomputes."""
        cfg_v1 = TransformConfig(source_version="v1", target_version="v1")
        td_v1 = self.migrator.compute_config_digest(cfg_v1)
        self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td_v1,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg_v1),
            now_epoch=1000.0,
        )

        # Immediately query with v2 within TTL -> MUST reject stale cache
        cfg_v2 = TransformConfig(source_version="v1", target_version="v2")
        td_v2 = self.migrator.compute_config_digest(cfg_v2)
        res = self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v2,
            td_v2,
            self.as_of,
            lambda: self._make_bundle(self.contract_v2, cfg_v2),
            now_epoch=1010.0,
        )
        self.assertTrue(res.recomputed)
        self.assertEqual(res.freshness.status_code, "STALE_CONTRACT_VERSION")
        self.assertEqual(res.bundle.schema_version, "v2")

    def test_transform_parameter_hash_change_rejects_stale_cache_trap_54(self) -> None:
        """TRAP-54: mutating transform clip_zscore hash automatically rejects cached matrix."""
        cfg_a = TransformConfig(source_version="v1", target_version="v1", clip_zscore=6.0)
        cfg_b = TransformConfig(source_version="v1", target_version="v1", clip_zscore=3.5)
        td_a = self.migrator.compute_config_digest(cfg_a)
        td_b = self.migrator.compute_config_digest(cfg_b)

        self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td_a,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg_a),
            now_epoch=2000.0,
        )
        res = self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td_b,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg_b),
            now_epoch=2020.0,
        )
        self.assertTrue(res.recomputed)
        self.assertEqual(res.freshness.status_code, "STALE_TRANSFORM_DIGEST")
        self.assertEqual(res.bundle.transform_digest, td_b)

    def test_ttl_expiry_triggers_recompute(self) -> None:
        cfg = TransformConfig(source_version="v1", target_version="v1")
        td = self.migrator.compute_config_digest(cfg)
        self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg),
            now_epoch=1000.0,
        )
        expired = self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg),
            now_epoch=1401.0,
        )
        self.assertTrue(expired.recomputed)
        self.assertEqual(expired.freshness.status_code, "TTL_EXPIRED")

    def test_explicit_invalidation_marks_old_entries(self) -> None:
        cfg_v1 = TransformConfig(source_version="v1", target_version="v1")
        td_v1 = self.migrator.compute_config_digest(cfg_v1)
        self.guard.get_or_recompute_matrix(
            "CAP-1",
            self.contract_v1,
            td_v1,
            self.as_of,
            lambda: self._make_bundle(self.contract_v1, cfg_v1),
            now_epoch=1000.0,
        )
        cfg_v2 = TransformConfig(source_version="v1", target_version="v2")
        td_v2 = self.migrator.compute_config_digest(cfg_v2)
        invalidated_count = self.guard.invalidate_stale_entries(self.contract_v2, td_v2)
        self.assertEqual(invalidated_count, 1)
        inspection = self.guard.inspect_snapshot_freshness("CAP-1", self.contract_v1, td_v1, self.as_of, now_epoch=1005.0)
        self.assertFalse(inspection.is_fresh)
        self.assertEqual(inspection.status_code, "INVALIDATED")

    def test_mismatched_recompute_callback_is_rejected(self) -> None:
        cfg_v1 = TransformConfig(source_version="v1", target_version="v1")
        td_v1 = self.migrator.compute_config_digest(cfg_v1)
        with self.assertRaises(ValueError):
            self.guard.get_or_recompute_matrix(
                "CAP-1",
                self.contract_v2,
                td_v1,
                self.as_of,
                lambda: self._make_bundle(self.contract_v1, cfg_v1),
                now_epoch=1000.0,
            )


if __name__ == "__main__":
    unittest.main()
