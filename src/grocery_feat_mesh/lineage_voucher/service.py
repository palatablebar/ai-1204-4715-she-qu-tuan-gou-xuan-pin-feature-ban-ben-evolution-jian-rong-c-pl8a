"""Service facade for issuing lineage vouchers and auditing cross-module consistency."""

from __future__ import annotations

import uuid
from typing import Iterable

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.core.mesh_vault import MeshVault, utc_now_iso
from grocery_feat_mesh.lineage_voucher.contracts import (
    LineageVoucher,
    ReconciliationReport,
)
from grocery_feat_mesh.lineage_voucher.voucher_engine import (
    compute_voucher_digest,
    reconcile_mesh_state,
    verify_voucher_integrity,
)
from grocery_feat_mesh.staleness_guard.contracts import GuardedMatrixEnvelope
from grocery_feat_mesh.timeout_cushion.contracts import CushionState, FallbackDecision


class LineageVoucherService:
    """Persists traceable serving receipts and runs cross-module consistency reconciliation."""

    def __init__(self, vault: MeshVault) -> None:
        self._vault = vault

    def issue_voucher(
        self,
        contract: FeatureContractVersion,
        decision: FallbackDecision,
        envelope: GuardedMatrixEnvelope | None = None,
        transform_digest: str = "",
        cache_status: str = "BYPASSED_ON_DEGRADE",
        voucher_id: str | None = None,
    ) -> LineageVoucher:
        resolved_td = envelope.bundle.transform_digest if envelope is not None else transform_digest
        resolved_cache = envelope.cache_status if envelope is not None else cache_status
        top_skus = tuple(decision.top_sku_ids())
        vid = voucher_id or f"VCH-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        digest = compute_voucher_digest(
            captain_id=decision.captain_id,
            contract_id=contract.contract_id,
            schema_version=contract.schema_version,
            schema_fingerprint=contract.schema_fingerprint,
            transform_digest=resolved_td,
            cache_status=resolved_cache,
            serving_mode=decision.serving_mode,
            fallback_reason=decision.reason if decision.degraded else "",
            top_skus=top_skus,
            stale_age_seconds=decision.stale_age_seconds,
            circuit_phase=decision.circuit_phase,
        )
        voucher = LineageVoucher(
            voucher_id=vid,
            captain_id=decision.captain_id,
            contract_id=contract.contract_id,
            schema_version=contract.schema_version,
            schema_fingerprint=contract.schema_fingerprint,
            transform_digest=resolved_td,
            cache_status=resolved_cache,
            serving_mode=decision.serving_mode,
            fallback_reason=decision.reason if decision.degraded else "",
            top_skus=top_skus,
            voucher_digest=digest,
            created_at=created_at,
            stale_age_seconds=decision.stale_age_seconds,
            circuit_phase=decision.circuit_phase,
        )
        self._vault.insert_lineage_voucher(voucher.to_dict())
        return voucher

    def list_vouchers(self, limit: int = 100) -> list[LineageVoucher]:
        return [
            LineageVoucher.from_record(rec)
            for rec in self._vault.fetch_lineage_vouchers(limit=limit)
        ]

    def verify_voucher(self, voucher: LineageVoucher) -> bool:
        return verify_voucher_integrity(voucher)

    def reconcile_consistency(
        self,
        active_contract: FeatureContractVersion,
        cushion_state: CushionState,
        known_contracts: Iterable[FeatureContractVersion] | None = None,
        limit: int = 200,
    ) -> ReconciliationReport:
        vouchers = self.list_vouchers(limit=limit)
        cache_entries = self._vault.list_feature_cache()
        return reconcile_mesh_state(
            active_contract=active_contract,
            cushion_state=cushion_state,
            vouchers=vouchers,
            cache_entries=cache_entries,
            known_contracts=known_contracts,
        )
