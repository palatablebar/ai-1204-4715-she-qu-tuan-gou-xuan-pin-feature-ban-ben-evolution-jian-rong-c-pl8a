"""Feature snapshot freshness guard and contract/transform-hash-keyed cache invalidation."""

from grocery_feat_mesh.staleness_guard.contracts import (
    SALVAGEABLE_STALE_STATUSES,
    CachePolicy,
    GuardedMatrixEnvelope,
    SnapshotFreshnessResult,
    StaleCacheAdjudication,
    StaleCachePolicy,
)
from grocery_feat_mesh.staleness_guard.service import StalenessGuardService

__all__ = [
    "SALVAGEABLE_STALE_STATUSES",
    "CachePolicy",
    "GuardedMatrixEnvelope",
    "SnapshotFreshnessResult",
    "StaleCacheAdjudication",
    "StaleCachePolicy",
    "StalenessGuardService",
]
