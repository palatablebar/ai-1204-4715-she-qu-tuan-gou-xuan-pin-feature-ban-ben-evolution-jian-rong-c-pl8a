"""Feature snapshot freshness guard and contract/transform-hash-keyed cache invalidation."""

from grocery_feat_mesh.staleness_guard.contracts import (
    CachePolicy,
    GuardedMatrixEnvelope,
    SnapshotFreshnessResult,
)
from grocery_feat_mesh.staleness_guard.service import StalenessGuardService

__all__ = [
    "CachePolicy",
    "GuardedMatrixEnvelope",
    "SnapshotFreshnessResult",
    "StalenessGuardService",
]
