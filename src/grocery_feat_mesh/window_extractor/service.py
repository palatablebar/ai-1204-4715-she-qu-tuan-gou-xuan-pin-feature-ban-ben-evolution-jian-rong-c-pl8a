"""Service facade for ingesting order logs and extracting Point-in-Time window features."""

from __future__ import annotations

from typing import Iterable, Mapping

from grocery_feat_mesh.core.mesh_vault import MeshVault
from grocery_feat_mesh.window_extractor.contracts import (
    ExtractionBatchResult,
    OrderEvent,
    WindowSliceSpec,
)
from grocery_feat_mesh.window_extractor.pit_engine import (
    compute_half_open_bounds,
    extract_pit_window_features,
)


class WindowExtractorService:
    """Persists timestamped order logs and executes leakage-free PIT feature lookups."""

    def __init__(self, vault: MeshVault) -> None:
        self._vault = vault

    def ingest_order_logs(self, events: Iterable[OrderEvent]) -> int:
        payload = [ev.to_dict() for ev in events]
        if not payload:
            return 0
        return self._vault.upsert_order_logs(payload)

    def list_captain_orders(self, captain_id: str) -> list[OrderEvent]:
        rows = self._vault.fetch_order_logs(captain_id)
        return [OrderEvent.from_dict(row) for row in rows]

    def extract_captain_features(
        self,
        captain_id: str,
        as_of: str,
        sku_ids: Iterable[str],
        spec: WindowSliceSpec | None = None,
        sku_attributes: Mapping[str, Mapping[str, float]] | None = None,
    ) -> ExtractionBatchResult:
        events = self.list_captain_orders(captain_id)
        return extract_pit_window_features(
            captain_id=captain_id,
            as_of=as_of,
            sku_ids=sku_ids,
            order_events=events,
            spec=spec,
            sku_attributes=sku_attributes,
        )

    def extract_batch_features(
        self,
        requests: Iterable[tuple[str, str, list[str]]],
        spec: WindowSliceSpec | None = None,
        sku_attributes: Mapping[str, Mapping[str, float]] | None = None,
    ) -> list[ExtractionBatchResult]:
        results: list[ExtractionBatchResult] = []
        for captain_id, as_of, sku_ids in requests:
            results.append(
                self.extract_captain_features(
                    captain_id=captain_id,
                    as_of=as_of,
                    sku_ids=sku_ids,
                    spec=spec,
                    sku_attributes=sku_attributes,
                )
            )
        return results

    def describe_window_bounds(self, as_of: str, window_days: int) -> dict[str, str]:
        start_dt, end_dt = compute_half_open_bounds(as_of, window_days)
        return {
            "interval_notation": "[start, end)",
            "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
