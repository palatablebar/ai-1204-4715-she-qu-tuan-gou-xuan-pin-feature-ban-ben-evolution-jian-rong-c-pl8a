"""Timeout and missing-feature circuit breaker with static hot-selling fallback catalog."""

from grocery_feat_mesh.timeout_cushion.contracts import (
    CushionConflictError,
    CushionPolicy,
    CushionState,
    FallbackDecision,
    FeatureFetchTelemetry,
    StaticFallbackSku,
)
from grocery_feat_mesh.timeout_cushion.service import TimeoutCushionService

__all__ = [
    "CushionConflictError",
    "CushionPolicy",
    "CushionState",
    "FallbackDecision",
    "FeatureFetchTelemetry",
    "StaticFallbackSku",
    "TimeoutCushionService",
]
