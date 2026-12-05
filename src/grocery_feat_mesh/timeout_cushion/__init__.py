"""Timeout and missing-feature circuit breaker with static hot-selling fallback catalog."""

from grocery_feat_mesh.timeout_cushion.contracts import (
    CIRCUIT_PHASES,
    SERVING_MODES,
    CushionConflictError,
    CushionPolicy,
    CushionState,
    FallbackDecision,
    FeatureFetchTelemetry,
    StaticFallbackSku,
    build_region_switch_key,
)
from grocery_feat_mesh.timeout_cushion.service import ServingPlan, TimeoutCushionService

__all__ = [
    "CIRCUIT_PHASES",
    "SERVING_MODES",
    "CushionConflictError",
    "CushionPolicy",
    "CushionState",
    "FallbackDecision",
    "FeatureFetchTelemetry",
    "ServingPlan",
    "StaticFallbackSku",
    "TimeoutCushionService",
    "build_region_switch_key",
]
