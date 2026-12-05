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


# Staleness states that may still be salvaged as a personalized degraded snapshot.
# Only age-driven TTL expiry is salvageable: the contract schema, fingerprint and
# transform digest all still match, so the only drift is elapsed time. Any version,
# fingerprint, transform or explicit-invalidation drift is contract-incompatible and
# must fall through to the static hot list instead of risking a delisted SKU ranking.
SALVAGEABLE_STALE_STATUSES: frozenset[str] = frozenset({"TTL_EXPIRED"})


@dataclass(frozen=True)
class StaleCachePolicy:
    """Bounded grace window for serving a slightly-expired but contract-compatible cache."""

    grace_seconds: float = 300.0

    def validate(self) -> None:
        if self.grace_seconds < 0.0:
            raise ValueError(f"grace_seconds must be non-negative, got {self.grace_seconds}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StaleCacheAdjudication:
    """Decision on whether an expired snapshot may be served as a personalized fallback."""

    cache_key: str
    usable: bool
    status_code: str
    reason: str
    age_seconds: float
    ttl_seconds: int
    grace_seconds: float
    schema_compatible: bool
    bundle: MigrationBundle | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "usable": self.usable,
            "status_code": self.status_code,
            "reason": self.reason,
            "age_seconds": self.age_seconds,
            "ttl_seconds": self.ttl_seconds,
            "grace_seconds": self.grace_seconds,
            "schema_compatible": self.schema_compatible,
            "bundle": self.bundle.to_dict() if self.bundle is not None else None,
        }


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
