"""Cache key derivation and strict staleness detection for contract and transform evolution."""

from __future__ import annotations

import hashlib
from typing import Any

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.staleness_guard.contracts import CachePolicy, SnapshotFreshnessResult


def build_slot_cache_key(captain_id: str, contract_id: str, as_of: str) -> str:
    """Deterministic logical slot key so newer versions explicitly detect and replace stale rows."""
    raw = f"{captain_id}|{contract_id}|{as_of}".encode("utf-8")
    return "slot_" + hashlib.sha256(raw).hexdigest()[:24]


def build_versioned_signature(
    contract: FeatureContractVersion,
    transform_digest: str,
) -> str:
    raw = f"{contract.contract_id}|{contract.schema_version}|{contract.schema_fingerprint}|{transform_digest}".encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()[:24]


def evaluate_snapshot_freshness(
    cache_key: str,
    cached_entry: dict[str, Any] | None,
    expected_contract: FeatureContractVersion,
    expected_transform_digest: str,
    now_epoch: float,
    policy: CachePolicy,
) -> SnapshotFreshnessResult:
    """Validate TTL, invalidation flag, contract version/fingerprint, and transform digest (TRAP-54)."""
    policy.validate()
    if cached_entry is None:
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code="CACHE_MISS",
            reason="no_cached_snapshot",
            age_seconds=0.0,
            expected_schema_version=expected_contract.schema_version,
            expected_transform_digest=expected_transform_digest,
        )

    age = max(0.0, round(now_epoch - float(cached_entry["created_epoch"]), 3))
    stored_version = str(cached_entry.get("schema_version", ""))
    stored_fp = str(cached_entry.get("schema_fingerprint", ""))
    stored_td = str(cached_entry.get("transform_digest", ""))

    if cached_entry.get("invalidated"):
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code="INVALIDATED",
            reason="explicitly_invalidated",
            age_seconds=age,
            stored_schema_version=stored_version,
            expected_schema_version=expected_contract.schema_version,
            stored_transform_digest=stored_td,
            expected_transform_digest=expected_transform_digest,
        )

    if policy.reject_on_contract_change:
        if stored_version != expected_contract.schema_version:
            return SnapshotFreshnessResult(
                cache_key=cache_key,
                is_fresh=False,
                status_code="STALE_CONTRACT_VERSION",
                reason=f"contract_version_mismatch:{stored_version}!={expected_contract.schema_version}",
                age_seconds=age,
                stored_schema_version=stored_version,
                expected_schema_version=expected_contract.schema_version,
                stored_transform_digest=stored_td,
                expected_transform_digest=expected_transform_digest,
            )
        if stored_fp != expected_contract.schema_fingerprint:
            return SnapshotFreshnessResult(
                cache_key=cache_key,
                is_fresh=False,
                status_code="STALE_SCHEMA_FINGERPRINT",
                reason="schema_fingerprint_mismatch",
                age_seconds=age,
                stored_schema_version=stored_version,
                expected_schema_version=expected_contract.schema_version,
                stored_transform_digest=stored_td,
                expected_transform_digest=expected_transform_digest,
            )

    if policy.reject_on_transform_change and stored_td != expected_transform_digest:
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code="STALE_TRANSFORM_DIGEST",
            reason=f"transform_digest_mismatch:{stored_td}!={expected_transform_digest}",
            age_seconds=age,
            stored_schema_version=stored_version,
            expected_schema_version=expected_contract.schema_version,
            stored_transform_digest=stored_td,
            expected_transform_digest=expected_transform_digest,
        )

    effective_ttl = min(policy.ttl_seconds, int(cached_entry.get("ttl_seconds", policy.ttl_seconds)))
    if age > effective_ttl:
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code="TTL_EXPIRED",
            reason=f"age_{age}s_exceeds_ttl_{effective_ttl}s",
            age_seconds=age,
            stored_schema_version=stored_version,
            expected_schema_version=expected_contract.schema_version,
            stored_transform_digest=stored_td,
            expected_transform_digest=expected_transform_digest,
        )

    return SnapshotFreshnessResult(
        cache_key=cache_key,
        is_fresh=True,
        status_code="FRESH_HIT",
        reason="matched_contract_transform_and_ttl",
        age_seconds=age,
        stored_schema_version=stored_version,
        expected_schema_version=expected_contract.schema_version,
        stored_transform_digest=stored_td,
        expected_transform_digest=expected_transform_digest,
    )
