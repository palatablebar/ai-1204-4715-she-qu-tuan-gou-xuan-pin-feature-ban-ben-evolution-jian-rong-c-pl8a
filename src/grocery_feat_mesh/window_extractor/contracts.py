"""Public contracts for Point-in-Time half-open rolling window feature extraction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class OrderEvent:
    order_id: str
    captain_id: str
    buyer_id: str
    sku_id: str
    event_ts: str
    gmv_fen: int
    redeemed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OrderEvent:
        return cls(
            order_id=str(raw["order_id"]),
            captain_id=str(raw["captain_id"]),
            buyer_id=str(raw["buyer_id"]),
            sku_id=str(raw["sku_id"]),
            event_ts=str(raw["event_ts"]),
            gmv_fen=int(raw["gmv_fen"]),
            redeemed=bool(raw.get("redeemed", True)),
        )


@dataclass(frozen=True)
class WindowSliceSpec:
    windows_days: tuple[int, ...] = (7, 14, 30)
    redemption_window_days: int = 14
    gmv_window_days: int = 30

    def validate(self) -> None:
        if not self.windows_days:
            raise ValueError("windows_days must not be empty")
        for days in self.windows_days:
            if days <= 0:
                raise ValueError(f"Window span must be positive, got {days}")
        if self.redemption_window_days <= 0 or self.gmv_window_days <= 0:
            raise ValueError("redemption_window_days and gmv_window_days must be positive")


@dataclass(frozen=True)
class CaptainSkuWindowStats:
    captain_id: str
    sku_id: str
    as_of: str
    repurchase_rate_7d: float
    repurchase_rate_14d: float
    repurchase_rate_30d: float
    redemption_rate_14d: float
    gmv_sum_30d: float
    order_count_7d: int
    order_count_14d: int
    order_count_30d: int
    unique_buyers_30d: int
    excluded_future_orders: int = 0
    extra_attributes: dict[str, float] = field(default_factory=dict)

    def to_raw_feature_map(self) -> dict[str, float]:
        base = {
            "repurchase_rate_7d": self.repurchase_rate_7d,
            "repurchase_rate_14d": self.repurchase_rate_14d,
            "repurchase_rate_30d": self.repurchase_rate_30d,
            "redemption_rate_14d": self.redemption_rate_14d,
            "gmv_sum_30d": self.gmv_sum_30d,
        }
        for key, value in self.extra_attributes.items():
            base[key] = float(value)
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "sku_id": self.sku_id,
            "as_of": self.as_of,
            "repurchase_rate_7d": self.repurchase_rate_7d,
            "repurchase_rate_14d": self.repurchase_rate_14d,
            "repurchase_rate_30d": self.repurchase_rate_30d,
            "redemption_rate_14d": self.redemption_rate_14d,
            "gmv_sum_30d": self.gmv_sum_30d,
            "order_count_7d": self.order_count_7d,
            "order_count_14d": self.order_count_14d,
            "order_count_30d": self.order_count_30d,
            "unique_buyers_30d": self.unique_buyers_30d,
            "excluded_future_orders": self.excluded_future_orders,
            "extra_attributes": dict(self.extra_attributes),
        }


@dataclass(frozen=True)
class ExtractionBatchResult:
    captain_id: str
    as_of: str
    rows: tuple[CaptainSkuWindowStats, ...]
    total_events_scanned: int
    excluded_future_count: int
    excluded_out_of_range_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "as_of": self.as_of,
            "rows": [row.to_dict() for row in self.rows],
            "total_events_scanned": self.total_events_scanned,
            "excluded_future_count": self.excluded_future_count,
            "excluded_out_of_range_count": self.excluded_out_of_range_count,
        }
