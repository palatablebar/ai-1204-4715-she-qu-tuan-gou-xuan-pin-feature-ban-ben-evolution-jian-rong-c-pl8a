"""Service facade for guarding cached feature matrices against version, parameter, and TTL drift."""

from __future__ import annotations

import time
from typing import Callable

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.core.mesh_vault import MeshVault
from grocery_feat_mesh.staleness_guard.cache_guard import (
    adjudicate_stale_cache,
    build_slot_cache_key,
    build_versioned_signature,
    evaluate_snapshot_freshness,
)
from grocery_feat_mesh.staleness_guard.contracts import (
    CachePolicy,
    GuardedMatrixEnvelope,
    SnapshotFreshnessResult,
    StaleCacheAdjudication,
    StaleCachePolicy,
)
from grocery_feat_mesh.transform_migrator.contracts import MigrationBundle


class StalenessGuardService:
    """Enforces TTL and version/transform-hash consistency over SQLite-backed feature snapshots."""

    def __init__(
        self,
        vault: MeshVault,
        policy: CachePolicy | None = None,
        stale_policy: StaleCachePolicy | None = None,
    ) -> None:
        self._vault = vault
        self._policy = policy or CachePolicy()
        self._policy.validate()
        self._stale_policy = stale_policy or StaleCachePolicy()
        self._stale_policy.validate()

    @property
    def policy(self) -> CachePolicy:
        return self._policy

    @property
    def stale_policy(self) -> StaleCachePolicy:
        return self._stale_policy

    def inspect_snapshot_freshness(
        self,
        captain_id: str,
        contract: FeatureContractVersion,
        transform_digest: str,
        as_of: str,
        now_epoch: float | None = None,
    ) -> SnapshotFreshnessResult:
        now = time.time() if now_epoch is None else float(now_epoch)
        cache_key = build_slot_cache_key(captain_id, contract.contract_id, as_of)
        cached = self._vault.get_feature_cache(cache_key)
        return evaluate_snapshot_freshness(
            cache_key=cache_key,
            cached_entry=cached,
            expected_contract=contract,
            expected_transform_digest=transform_digest,
            now_epoch=now,
            policy=self._policy,
        )

    def load_cached_entry(
        self,
        captain_id: str,
        contract: FeatureContractVersion,
        as_of: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Read-only fetch of the raw persisted slot snapshot without recomputing it."""
        cache_key = build_slot_cache_key(captain_id, contract.contract_id, as_of)
        return cache_key, self._vault.get_feature_cache(cache_key)

    def adjudicate_stale_snapshot(
        self,
        captain_id: str,
        contract: FeatureContractVersion,
        transform_digest: str,
        as_of: str,
        now_epoch: float | None = None,
        cached_entry: dict[str, Any] | None = None,
        cache_key: str | None = None,
    ) -> StaleCacheAdjudication:
        """Re-evaluate an expired slot and rule on salvaging it as a personalized fallback.

        A snapshot captured before recomputation may be supplied so the adjudication sees
        the original slightly-stale row even when the online path later overwrites it.
        """
        now = time.time() if now_epoch is None else float(now_epoch)
        resolved_key = cache_key or build_slot_cache_key(captain_id, contract.contract_id, as_of)
        cached = cached_entry if cached_entry is not None else self._vault.get_feature_cache(resolved_key)
        freshness = evaluate_snapshot_freshness(
            cache_key=resolved_key,
            cached_entry=cached,
            expected_contract=contract,
            expected_transform_digest=transform_digest,
            now_epoch=now,
            policy=self._policy,
        )
        return adjudicate_stale_cache(
            cache_key=resolved_key,
            cached_entry=cached,
            freshness=freshness,
            expected_contract=contract,
            expected_transform_digest=transform_digest,
            now_epoch=now,
            policy=self._stale_policy,
        )

    def get_or_recompute_matrix(
        self,
        captain_id: str,
        contract: FeatureContractVersion,
        transform_digest: str,
        as_of: str,
        recompute_fn: Callable[[], MigrationBundle],
        now_epoch: float | None = None,
    ) -> GuardedMatrixEnvelope:
        now = time.time() if now_epoch is None else float(now_epoch)
        cache_key = build_slot_cache_key(captain_id, contract.contract_id, as_of)
        cached = self._vault.get_feature_cache(cache_key)
        freshness = evaluate_snapshot_freshness(
            cache_key=cache_key,
            cached_entry=cached,
            expected_contract=contract,
            expected_transform_digest=transform_digest,
            now_epoch=now,
            policy=self._policy,
        )

        if freshness.is_fresh and cached is not None:
            bundle = MigrationBundle.from_dict(cached["payload"])
            return GuardedMatrixEnvelope(
                cache_key=cache_key,
                cache_status="CACHE_HIT",
                recomputed=False,
                stale_reason="",
                bundle=bundle,
                age_seconds=freshness.age_seconds,
                freshness=freshness,
            )

        fresh_bundle = recompute_fn()
        if fresh_bundle.schema_version != contract.schema_version:
            raise ValueError(
                f"Recomputed bundle schema_version '{fresh_bundle.schema_version}' "
                f"does not match contract '{contract.schema_version}'"
            )
        if fresh_bundle.transform_digest != transform_digest:
            raise ValueError(
                f"Recomputed bundle transform_digest '{fresh_bundle.transform_digest}' "
                f"does not match expected '{transform_digest}'"
            )

        self._vault.put_feature_cache(
            {
                "cache_key": cache_key,
                "captain_id": captain_id,
                "contract_id": contract.contract_id,
                "schema_version": contract.schema_version,
                "schema_fingerprint": contract.schema_fingerprint,
                "transform_digest": transform_digest,
                "as_of": as_of,
                "payload": fresh_bundle.to_dict(),
                "created_epoch": now,
                "ttl_seconds": self._policy.ttl_seconds,
                "invalidated": 0,
            }
        )
        cache_status = (
            "CACHE_MISS_RECOMPUTED"
            if freshness.status_code == "CACHE_MISS"
            else f"STALE_RECOMPUTED:{freshness.status_code}"
        )
        return GuardedMatrixEnvelope(
            cache_key=cache_key,
            cache_status=cache_status,
            recomputed=True,
            stale_reason=freshness.reason,
            bundle=fresh_bundle,
            age_seconds=0.0,
            freshness=freshness,
        )

    def invalidate_stale_entries(
        self,
        contract: FeatureContractVersion,
        active_transform_digest: str,
    ) -> int:
        return self._vault.invalidate_cache_by_contract(
            contract_id=contract.contract_id,
            keep_schema_version=contract.schema_version,
            keep_transform_digest=active_transform_digest,
        )

    def current_signature(
        self, contract: FeatureContractVersion, transform_digest: str
    ) -> str:
        return build_versioned_signature(contract, transform_digest)
