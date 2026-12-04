"""Point-in-Time half-open [start, end) window slicing and repurchase/redemption aggregation."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Iterable, Mapping

from grocery_feat_mesh.core.mesh_vault import parse_iso_utc
from grocery_feat_mesh.window_extractor.contracts import (
    CaptainSkuWindowStats,
    ExtractionBatchResult,
    OrderEvent,
    WindowSliceSpec,
)


def compute_half_open_bounds(as_of: str, window_days: int) -> tuple[datetime, datetime]:
    """Return exact half-open UTC interval [end - window_days, end) (TRAP-23)."""
    if window_days <= 0:
        raise ValueError(f"window_days must be positive, got {window_days}")
    end_dt = parse_iso_utc(as_of)
    start_dt = end_dt - timedelta(days=window_days)
    return start_dt, end_dt


def is_in_half_open_window(event_dt: datetime, start_dt: datetime, end_dt: datetime) -> bool:
    """True iff start_dt <= event_dt < end_dt (exact boundary belongs to next window)."""
    return start_dt <= event_dt < end_dt


def compute_repurchase_rate(events: Iterable[OrderEvent]) -> float:
    """Share of buyers within window who placed at least 2 orders for the same SKU."""
    buyer_counts: dict[str, int] = defaultdict(int)
    for ev in events:
        buyer_counts[ev.buyer_id] += 1
    total_buyers = len(buyer_counts)
    if total_buyers == 0:
        return 0.0
    repeat_buyers = sum(1 for count in buyer_counts.values() if count >= 2)
    return round(repeat_buyers / total_buyers, 6)


def compute_redemption_rate(events: Iterable[OrderEvent], default_rate: float = 0.0) -> float:
    """Fraction of orders marked redeemed inside the rolling window."""
    items = list(events)
    if not items:
        return default_rate
    redeemed_count = sum(1 for ev in items if ev.redeemed)
    return round(redeemed_count / len(items), 6)


def extract_pit_window_features(
    captain_id: str,
    as_of: str,
    sku_ids: Iterable[str],
    order_events: Iterable[OrderEvent],
    spec: WindowSliceSpec | None = None,
    sku_attributes: Mapping[str, Mapping[str, float]] | None = None,
) -> ExtractionBatchResult:
    """Strictly Point-in-Time rolling feature extraction (TRAP-23, TRAP-42).

    Every event with event_ts >= as_of is discarded before aggregation, guaranteeing
    that mutating or appending future order logs never alters the resulting features.
    """
    active_spec = spec or WindowSliceSpec()
    active_spec.validate()

    as_of_dt = parse_iso_utc(as_of)
    bound_7d = as_of_dt - timedelta(days=7)
    bound_14d = as_of_dt - timedelta(days=14)
    bound_30d = as_of_dt - timedelta(days=30)
    redemption_bound = as_of_dt - timedelta(days=active_spec.redemption_window_days)
    gmv_bound = as_of_dt - timedelta(days=active_spec.gmv_window_days)
    earliest_bound = min(bound_7d, bound_14d, bound_30d, redemption_bound, gmv_bound)

    sku_list = list(dict.fromkeys(str(s) for s in sku_ids))
    sku_set = set(sku_list)

    events_by_sku: dict[str, list[tuple[datetime, OrderEvent]]] = defaultdict(list)
    total_scanned = 0
    excluded_future = 0
    excluded_old = 0

    for ev in order_events:
        if ev.captain_id != captain_id:
            continue
        total_scanned += 1
        ev_dt = parse_iso_utc(ev.event_ts)
        if ev_dt >= as_of_dt:
            excluded_future += 1
            continue
        if ev_dt < earliest_bound:
            excluded_old += 1
            continue
        if sku_set and ev.sku_id not in sku_set:
            continue
        events_by_sku[ev.sku_id].append((ev_dt, ev))

    if not sku_list:
        sku_list = sorted(events_by_sku.keys())

    rows: list[CaptainSkuWindowStats] = []
    attrs_lookup = sku_attributes or {}

    for sku_id in sku_list:
        sku_timed = events_by_sku.get(sku_id, [])
        ev_7d = [ev for dt, ev in sku_timed if is_in_half_open_window(dt, bound_7d, as_of_dt)]
        ev_14d = [ev for dt, ev in sku_timed if is_in_half_open_window(dt, bound_14d, as_of_dt)]
        ev_30d = [ev for dt, ev in sku_timed if is_in_half_open_window(dt, bound_30d, as_of_dt)]
        ev_redeem = [
            ev for dt, ev in sku_timed if is_in_half_open_window(dt, redemption_bound, as_of_dt)
        ]
        ev_gmv = [ev for dt, ev in sku_timed if is_in_half_open_window(dt, gmv_bound, as_of_dt)]

        unique_buyers_30d = len({ev.buyer_id for ev in ev_30d})
        gmv_sum = float(sum(ev.gmv_fen for ev in ev_gmv))
        extra = {
            str(k): float(v)
            for k, v in attrs_lookup.get(sku_id, {}).items()
            if isinstance(v, (int, float))
        }

        rows.append(
            CaptainSkuWindowStats(
                captain_id=captain_id,
                sku_id=sku_id,
                as_of=as_of,
                repurchase_rate_7d=compute_repurchase_rate(ev_7d),
                repurchase_rate_14d=compute_repurchase_rate(ev_14d),
                repurchase_rate_30d=compute_repurchase_rate(ev_30d),
                redemption_rate_14d=compute_redemption_rate(ev_redeem, default_rate=0.0),
                gmv_sum_30d=round(gmv_sum, 4),
                order_count_7d=len(ev_7d),
                order_count_14d=len(ev_14d),
                order_count_30d=len(ev_30d),
                unique_buyers_30d=unique_buyers_30d,
                excluded_future_orders=excluded_future,
                extra_attributes=extra,
            )
        )

    return ExtractionBatchResult(
        captain_id=captain_id,
        as_of=as_of,
        rows=tuple(rows),
        total_events_scanned=total_scanned,
        excluded_future_count=excluded_future,
        excluded_out_of_range_count=excluded_old,
    )
