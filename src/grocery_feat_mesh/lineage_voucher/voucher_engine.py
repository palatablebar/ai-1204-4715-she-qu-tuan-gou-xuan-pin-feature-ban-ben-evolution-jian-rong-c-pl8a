"""Deterministic lineage voucher hashing and cross-module version consistency verification."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any, Iterable

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.lineage_voucher.contracts import (
    LineageVoucher,
    ReconciliationAnomaly,
    ReconciliationReport,
)
from grocery_feat_mesh.timeout_cushion.contracts import CushionState


def compute_voucher_digest(
    captain_id: str,
    contract_id: str,
    schema_version: str,
    schema_fingerprint: str,
    transform_digest: str,
    cache_status: str,
    serving_mode: str,
    fallback_reason: str,
    top_skus: Iterable[str],
    stale_age_seconds: float = 0.0,
    circuit_phase: str = "",
) -> str:
    payload = {
        "captain_id": captain_id,
        "contract_id": contract_id,
        "schema_version": schema_version,
        "schema_fingerprint": schema_fingerprint,
        "transform_digest": transform_digest,
        "cache_status": cache_status,
        "serving_mode": serving_mode,
        "fallback_reason": fallback_reason,
        "stale_age_seconds": round(float(stale_age_seconds), 3),
        "circuit_phase": circuit_phase,
        "top_skus": list(top_skus),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def verify_voucher_integrity(voucher: LineageVoucher) -> bool:
    expected = compute_voucher_digest(
        captain_id=voucher.captain_id,
        contract_id=voucher.contract_id,
        schema_version=voucher.schema_version,
        schema_fingerprint=voucher.schema_fingerprint,
        transform_digest=voucher.transform_digest,
        cache_status=voucher.cache_status,
        serving_mode=voucher.serving_mode,
        fallback_reason=voucher.fallback_reason,
        top_skus=voucher.top_skus,
        stale_age_seconds=voucher.stale_age_seconds,
        circuit_phase=voucher.circuit_phase,
    )
    return expected == voucher.voucher_digest


def reconcile_mesh_state(
    active_contract: FeatureContractVersion,
    cushion_state: CushionState,
    vouchers: Iterable[LineageVoucher],
    cache_entries: Iterable[dict[str, Any]],
    known_contracts: Iterable[FeatureContractVersion] | None = None,
) -> ReconciliationReport:
    """Audit vouchers, active cache entries, and contract versions for cross-module drift."""
    voucher_list = [v for v in vouchers if v.contract_id == active_contract.contract_id]
    cache_list = [c for c in cache_entries if c.get("contract_id") == active_contract.contract_id]

    known_fp_by_ver: dict[str, str] = {
        active_contract.schema_version: active_contract.schema_fingerprint
    }
    for item in known_contracts or ():
        if item.contract_id == active_contract.contract_id:
            known_fp_by_ver[item.schema_version] = item.schema_fingerprint

    anomalies: list[ReconciliationAnomaly] = []
    version_counts: Counter[str] = Counter()
    degraded_count = 0

    for v in voucher_list:
        version_counts[v.schema_version] += 1
        if v.serving_mode in {"static_fallback", "stale_cache_ranked"}:
            degraded_count += 1
            if not v.fallback_reason:
                anomalies.append(
                    ReconciliationAnomaly(
                        code="UNEXPLAINED_FALLBACK",
                        severity="high",
                        subject_id=v.voucher_id,
                        detail=f"Degraded voucher ({v.serving_mode}) missing fallback_reason",
                    )
                )
        if v.serving_mode == "stale_cache_ranked" and v.stale_age_seconds <= 0.0:
            anomalies.append(
                ReconciliationAnomaly(
                    code="STALE_CACHE_WITHOUT_AGE",
                    severity="medium",
                    subject_id=v.voucher_id,
                    detail="stale_cache_ranked voucher must record a positive stale_age_seconds",
                )
            )
        if not verify_voucher_integrity(v):
            anomalies.append(
                ReconciliationAnomaly(
                    code="DIGEST_TAMPERED",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail="Lineage voucher SHA-256 digest mismatch",
                )
            )
        expected_fp = known_fp_by_ver.get(v.schema_version)
        if expected_fp is None:
            anomalies.append(
                ReconciliationAnomaly(
                    code="UNKNOWN_SCHEMA_VERSION",
                    severity="high",
                    subject_id=v.voucher_id,
                    detail=f"Voucher references unregistered schema_version '{v.schema_version}'",
                )
            )
        elif expected_fp != v.schema_fingerprint:
            anomalies.append(
                ReconciliationAnomaly(
                    code="SCHEMA_FINGERPRINT_DRIFT",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail=f"Voucher fingerprint {v.schema_fingerprint} != registered {expected_fp}",
                )
            )

    for entry in cache_list:
        if entry.get("invalidated"):
            continue
        if (
            entry.get("schema_version") != active_contract.schema_version
            or entry.get("schema_fingerprint") != active_contract.schema_fingerprint
        ):
            anomalies.append(
                ReconciliationAnomaly(
                    code="STALE_ACTIVE_CACHE_ENTRY",
                    severity="medium",
                    subject_id=str(entry.get("cache_key", "")),
                    detail=(
                        f"Non-invalidated cache entry holds {entry.get('schema_version')} "
                        f"while active contract is {active_contract.schema_version}"
                    ),
                )
            )

    return ReconciliationReport(
        contract_id=active_contract.contract_id,
        active_schema_version=active_contract.schema_version,
        active_schema_fingerprint=active_contract.schema_fingerprint,
        cushion_mode=cushion_state.mode,
        total_vouchers_checked=len(voucher_list),
        total_cache_entries_checked=len(cache_list),
        consistent=not anomalies,
        degraded_voucher_count=degraded_count,
        version_distribution=dict(sorted(version_counts.items())),
        anomalies=tuple(anomalies),
    )
