"""Public contracts for feature cache freshness checking and staleness invalidation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from grocery_feat_mesh.transform_migrator.contracts import MigrationBundle


@dataclass(frozen=True)
class CachePolicy:
    ttl_seconds: int = 900
    reject_on_contract_change: bool = True
    reject_on_transform_change: bool = True

    def validate(self) -> None:
        if self.ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be positive, got {self.ttl_seconds}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SnapshotFreshnessResult:
    cache_key: str
    is_fresh: bool
    status_code: str
    reason: str
    age_seconds: float
    stored_schema_version: str = ""
    expected_schema_version: str = ""
    stored_transform_digest: str = ""
    expected_transform_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GuardedMatrixEnvelope:
    cache_key: str
    cache_status: str
    recomputed: bool
    stale_reason: str
    bundle: MigrationBundle
    age_seconds: float
    freshness: SnapshotFreshnessResult

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "cache_status": self.cache_status,
            "recomputed": self.recomputed,
            "stale_reason": self.stale_reason,
            "bundle": self.bundle.to_dict(),
            "age_seconds": self.age_seconds,
            "freshness": self.freshness.to_dict(),
        }
