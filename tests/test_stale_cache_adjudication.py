"""Stale-but-compatible cache adjudication tests (staleness depth + contract compatibility)."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.staleness_guard import (
    CachePolicy,
    StaleCachePolicy,
    StalenessGuardService,
)
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestStaleCacheAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        # TTL 100s, grace 50s -> salvage window is age within (100, 150].
        self.guard = StalenessGuardService(
            self.vault,
            policy=CachePolicy(ttl_seconds=100),
            stale_policy=StaleCachePolicy(grace_seconds=50.0),
        )
        self.migrator = TransformMigratorService()
        self.contract = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v1_aaa",
        )
        self.as_of = "2026-03-20T00:00:00Z"
        self.cfg = TransformConfig(source_version="v1", target_version="v1")
        self.td = self.migrator.compute_config_digest(self.cfg)

    def tearDown(self) -> None:
        self.vault.close()

    def _seed(self, now: float = 1000.0) -> str:
        def _recompute():
            return self.migrator.migrate_raw_mappings(
                "CAP-1",
                [("SKU-1", {"repurchase_rate_7d": 0.4})],
                self.contract,
                config=self.cfg,
            )

        env = self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of, _recompute, now_epoch=now
        )
        return env.cache_key

    def test_slightly_expired_compatible_cache_is_salvaged_within_grace(self) -> None:
        self._seed()
        # age 130 -> TTL (100) exceeded but inside ttl+grace (150).
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1130.0
        )
        self.assertTrue(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_CACHE_SALVAGED")
        self.assertTrue(verdict.schema_compatible)
        self.assertEqual(verdict.age_seconds, 130.0)
        self.assertIsNotNone(verdict.bundle)

    def test_cache_beyond_grace_window_is_rejected(self) -> None:
        self._seed()
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1200.0
        )
        self.assertFalse(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_REJECTED_BEYOND_GRACE")
        self.assertTrue(verdict.schema_compatible)
        self.assertIsNone(verdict.bundle)

    def test_fresh_cache_is_not_offered_as_stale_salvage(self) -> None:
        self._seed()
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1040.0
        )
        # A FRESH_HIT snapshot is not a TTL_EXPIRED salvage case.
        self.assertFalse(verdict.usable)
        self.assertTrue(verdict.status_code.startswith("STALE_REJECTED"))

    def test_contract_version_drift_rejects_salvage(self) -> None:
        self._seed()
        contract_v2 = FeatureContractVersion(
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
        cfg_v2 = TransformConfig(source_version="v1", target_version="v2")
        td_v2 = self.migrator.compute_config_digest(cfg_v2)
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-1", contract_v2, td_v2, self.as_of, now_epoch=1130.0
        )
        self.assertFalse(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_REJECTED:STALE_CONTRACT_VERSION")
        self.assertFalse(verdict.schema_compatible)

    def test_explicitly_invalidated_snapshot_is_never_salvaged(self) -> None:
        self._seed()
        cfg_v2 = TransformConfig(source_version="v1", target_version="v2")
        td_v2 = self.migrator.compute_config_digest(cfg_v2)
        contract_v2 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v1_aaa",
        )
        self.guard.invalidate_stale_entries(contract_v2, td_v2)
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1130.0
        )
        self.assertFalse(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_REJECTED_INVALIDATED")

    def test_missing_snapshot_is_rejected(self) -> None:
        verdict = self.guard.adjudicate_stale_snapshot(
            "CAP-GHOST", self.contract, self.td, self.as_of, now_epoch=1130.0
        )
        self.assertFalse(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_REJECTED_NO_CACHE")

    def test_zero_grace_policy_never_salvages_expired_cache(self) -> None:
        strict = StalenessGuardService(
            self.vault,
            policy=CachePolicy(ttl_seconds=100),
            stale_policy=StaleCachePolicy(grace_seconds=0.0),
        )
        strict.get_or_recompute_matrix(
            "CAP-1",
            self.contract,
            self.td,
            self.as_of,
            lambda: self.migrator.migrate_raw_mappings(
                "CAP-1", [("SKU-1", {"repurchase_rate_7d": 0.4})], self.contract, config=self.cfg
            ),
            now_epoch=2000.0,
        )
        verdict = strict.adjudicate_stale_snapshot(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=2101.0
        )
        self.assertFalse(verdict.usable)
        self.assertEqual(verdict.status_code, "STALE_REJECTED_BEYOND_GRACE")


if __name__ == "__main__":
    unittest.main()
