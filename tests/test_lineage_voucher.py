"""Unit tests for M7 lineage_voucher: digest integrity and cross-module consistency reconciliation."""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.lineage_voucher import LineageVoucher, LineageVoucherService
from grocery_feat_mesh.repurchase_rank import ScoredSkuItem
from grocery_feat_mesh.timeout_cushion import CushionState, FallbackDecision


class TestLineageVoucher(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.service = LineageVoucherService(self.vault)
        self.contract_v1 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v1_111",
        )
        self.contract_v2 = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v2",
            effective_from="2026-06-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v2_222",
        )
        self.cushion_normal = CushionState(
            switch_key="global_selection_cushion",
            mode="normal",
            timeout_budget_ms=180.0,
            max_missing_ratio=0.35,
            consecutive_failures=0,
            reason="ok",
            lock_version=1,
            updated_at="2026-03-20T00:00:00Z",
        )

    def tearDown(self) -> None:
        self.vault.close()

    def _decision(self, degraded: bool = False, reason: str = "online_healthy") -> FallbackDecision:
        return FallbackDecision(
            captain_id="CAP-1",
            serving_mode="static_fallback" if degraded else "online_ranked",
            status_code="DEGRADED_STATIC_FALLBACK" if degraded else "OK",
            degraded=degraded,
            reason=reason,
            items=(ScoredSkuItem(1, "SKU-EGG-30", "鸡蛋", 0.9, 2.0, "v2"),),
            switch_mode="normal",
            switch_lock_version=1,
            fetch_latency_ms=30.0,
            missing_feature_ratio=0.0,
        )

    def test_issue_and_verify_voucher_digest(self) -> None:
        v = self.service.issue_voucher(
            contract=self.contract_v2,
            decision=self._decision(degraded=False),
            transform_digest="td_abc",
            cache_status="CACHE_HIT",
        )
        self.assertTrue(self.service.verify_voucher(v))
        listed = self.service.list_vouchers(limit=10)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].voucher_digest, v.voucher_digest)

    def test_detects_tampered_voucher_digest(self) -> None:
        v = self.service.issue_voucher(
            contract=self.contract_v2,
            decision=self._decision(degraded=False),
            transform_digest="td_abc",
            cache_status="CACHE_HIT",
        )
        tampered = LineageVoucher(
            voucher_id=v.voucher_id,
            captain_id=v.captain_id,
            contract_id=v.contract_id,
            schema_version=v.schema_version,
            schema_fingerprint=v.schema_fingerprint,
            transform_digest=v.transform_digest,
            cache_status=v.cache_status,
            serving_mode=v.serving_mode,
            fallback_reason=v.fallback_reason,
            top_skus=("SKU-FORGED",),
            voucher_digest=v.voucher_digest,
            created_at=v.created_at,
        )
        self.assertFalse(self.service.verify_voucher(tampered))
        self.vault.insert_lineage_voucher(tampered.to_dict())
        report = self.service.reconcile_consistency(self.contract_v2, self.cushion_normal)
        self.assertFalse(report.consistent)
        self.assertTrue(any(a.code == "DIGEST_TAMPERED" for a in report.anomalies))

    def test_reconcile_flags_stale_active_cache_entry_after_contract_upgrade(self) -> None:
        self.vault.put_feature_cache(
            {
                "cache_key": "slot_stale_1",
                "captain_id": "CAP-1",
                "contract_id": "captain_core",
                "schema_version": "v1",
                "schema_fingerprint": "fp_v1_111",
                "transform_digest": "td_v1",
                "as_of": "2026-03-20T00:00:00Z",
                "payload": {},
                "created_epoch": 1000.0,
                "ttl_seconds": 900,
                "invalidated": 0,
            }
        )
        report = self.service.reconcile_consistency(
            active_contract=self.contract_v2,
            cushion_state=self.cushion_normal,
            known_contracts=[self.contract_v1, self.contract_v2],
        )
        self.assertFalse(report.consistent)
        self.assertTrue(any(a.code == "STALE_ACTIVE_CACHE_ENTRY" for a in report.anomalies))

    def test_reconcile_passes_when_historical_v1_and_active_v2_are_consistent(self) -> None:
        self.service.issue_voucher(
            contract=self.contract_v1,
            decision=self._decision(degraded=False),
            transform_digest="td_v1",
            cache_status="CACHE_MISS_RECOMPUTED",
        )
        self.service.issue_voucher(
            contract=self.contract_v2,
            decision=self._decision(degraded=True, reason="feature_fetch_timeout:300ms>180ms"),
            transform_digest="td_v2",
            cache_status="STALE_RECOMPUTED:STALE_CONTRACT_VERSION",
        )
        report = self.service.reconcile_consistency(
            active_contract=self.contract_v2,
            cushion_state=self.cushion_normal,
            known_contracts=[self.contract_v1, self.contract_v2],
        )
        self.assertTrue(report.consistent)
        self.assertEqual(report.degraded_voucher_count, 1)
        self.assertEqual(report.version_distribution, {"v1": 1, "v2": 1})

    def test_reconcile_flags_unregistered_schema_version(self) -> None:
        ghost = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v99",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-12-31T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_ghost",
        )
        self.service.issue_voucher(
            contract=ghost,
            decision=self._decision(degraded=False),
            transform_digest="td_ghost",
            cache_status="CACHE_HIT",
        )
        report = self.service.reconcile_consistency(
            active_contract=self.contract_v2,
            cushion_state=self.cushion_normal,
            known_contracts=[self.contract_v1, self.contract_v2],
        )
        self.assertFalse(report.consistent)
        self.assertTrue(any(a.code == "UNKNOWN_SCHEMA_VERSION" for a in report.anomalies))

    def test_reconcile_flags_unexplained_fallback_reason(self) -> None:
        self.service.issue_voucher(
            contract=self.contract_v2,
            decision=self._decision(degraded=True, reason=""),
            transform_digest="td_v2",
            cache_status="BYPASSED",
        )
        report = self.service.reconcile_consistency(
            active_contract=self.contract_v2,
            cushion_state=self.cushion_normal,
            known_contracts=[self.contract_v2],
        )
        self.assertFalse(report.consistent)
        self.assertTrue(any(a.code == "UNEXPLAINED_FALLBACK" for a in report.anomalies))


if __name__ == "__main__":
    unittest.main()
