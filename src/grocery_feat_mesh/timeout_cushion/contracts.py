"""Public contracts for timeout circuit breaking and static hot-selling fallback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from grocery_feat_mesh.repurchase_rank.contracts import ScoredSkuItem


class CushionConflictError(RuntimeError):
    """Raised when updating cushion switch state with a stale lock_version."""


@dataclass(frozen=True)
class CushionPolicy:
    switch_key: str = "global_selection_cushion"
    timeout_budget_ms: float = 180.0
    max_missing_ratio: float = 0.35
    consecutive_failures_to_open: int = 2
    default_top_k: int = 5

    def validate(self) -> None:
        if self.timeout_budget_ms <= 0.0:
            raise ValueError("timeout_budget_ms must be positive")
        if not (0.0 <= self.max_missing_ratio <= 1.0):
            raise ValueError("max_missing_ratio must be within [0.0, 1.0]")
        if self.consecutive_failures_to_open <= 0:
            raise ValueError("consecutive_failures_to_open must be positive")


@dataclass(frozen=True)
class CushionState:
    switch_key: str
    mode: str
    timeout_budget_ms: float
    max_missing_ratio: float
    consecutive_failures: int
    reason: str
    lock_version: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> CushionState:
        return cls(
            switch_key=str(rec["switch_key"]),
            mode=str(rec["mode"]),
            timeout_budget_ms=float(rec["timeout_budget_ms"]),
            max_missing_ratio=float(rec["max_missing_ratio"]),
            consecutive_failures=int(rec["consecutive_failures"]),
            reason=str(rec["reason"]),
            lock_version=int(rec["lock_version"]),
            updated_at=str(rec["updated_at"]),
        )


@dataclass(frozen=True)
class StaticFallbackSku:
    sku_id: str
    title: str
    region: str
    tier: str = "all"
    hot_score: float = 0.80
    unit_price_fen: int = 1990

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StaticFallbackSku:
        return cls(
            sku_id=str(raw["sku_id"]),
            title=str(raw["title"]),
            region=str(raw.get("region", "all")),
            tier=str(raw.get("tier", "all")),
            hot_score=float(raw.get("hot_score", 0.80)),
            unit_price_fen=int(raw.get("unit_price_fen", 1990)),
        )


@dataclass(frozen=True)
class FeatureFetchTelemetry:
    fetch_latency_ms: float
    missing_feature_ratio: float
    timed_out: bool = False
    region: str = "east_china"
    tier: str = "all"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FallbackDecision:
    captain_id: str
    serving_mode: str
    status_code: str
    degraded: bool
    reason: str
    items: tuple[ScoredSkuItem, ...]
    switch_mode: str
    switch_lock_version: int
    fetch_latency_ms: float
    missing_feature_ratio: float

    def top_sku_ids(self) -> list[str]:
        return [item.sku_id for item in self.items]

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "serving_mode": self.serving_mode,
            "status_code": self.status_code,
            "degraded": self.degraded,
            "reason": self.reason,
            "items": [item.to_dict() for item in self.items],
            "switch_mode": self.switch_mode,
            "switch_lock_version": self.switch_lock_version,
            "fetch_latency_ms": self.fetch_latency_ms,
            "missing_feature_ratio": self.missing_feature_ratio,
        }
