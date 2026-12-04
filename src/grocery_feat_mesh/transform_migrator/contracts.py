"""Public contracts for cross-version feature column migration and Welford standardization."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class TransformConfig:
    source_version: str = "v1"
    target_version: str = "v1"
    column_mapping: dict[str, str] = field(default_factory=dict)
    scale_mode: str = "welford_zscore"
    clip_zscore: float = 6.0
    zero_variance_eps: float = 1e-12
    backfill_overrides: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "target_version": self.target_version,
            "column_mapping": dict(sorted(self.column_mapping.items())),
            "scale_mode": self.scale_mode,
            "clip_zscore": float(self.clip_zscore),
            "zero_variance_eps": float(self.zero_variance_eps),
            "backfill_overrides": dict(sorted(self.backfill_overrides.items())),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TransformConfig:
        return cls(
            source_version=str(raw.get("source_version", "v1")),
            target_version=str(raw.get("target_version", "v1")),
            column_mapping={str(k): str(v) for k, v in (raw.get("column_mapping") or {}).items()},
            scale_mode=str(raw.get("scale_mode", "welford_zscore")),
            clip_zscore=float(raw.get("clip_zscore", 6.0)),
            zero_variance_eps=float(raw.get("zero_variance_eps", 1e-12)),
            backfill_overrides={
                str(k): float(v) for k, v in (raw.get("backfill_overrides") or {}).items()
            },
        )


@dataclass(frozen=True)
class WelfordStats:
    field_name: str
    count: int
    mean: float
    variance: float
    std: float
    zero_variance_guarded: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MigratedFeatureRow:
    captain_id: str
    sku_id: str
    schema_version: str
    raw_features: dict[str, float]
    scaled_features: dict[str, float]
    backfilled_fields: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "sku_id": self.sku_id,
            "schema_version": self.schema_version,
            "raw_features": dict(self.raw_features),
            "scaled_features": dict(self.scaled_features),
            "backfilled_fields": list(self.backfilled_fields),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MigratedFeatureRow:
        return cls(
            captain_id=str(raw["captain_id"]),
            sku_id=str(raw["sku_id"]),
            schema_version=str(raw["schema_version"]),
            raw_features={str(k): float(v) for k, v in raw["raw_features"].items()},
            scaled_features={str(k): float(v) for k, v in raw["scaled_features"].items()},
            backfilled_fields=tuple(str(x) for x in raw.get("backfilled_fields", ())),
        )


@dataclass(frozen=True)
class MigrationBundle:
    captain_id: str
    contract_id: str
    schema_version: str
    schema_fingerprint: str
    transform_digest: str
    rows: tuple[MigratedFeatureRow, ...]
    stats_by_field: dict[str, WelfordStats]
    missing_field_ratio: float
    total_backfilled_cells: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "contract_id": self.contract_id,
            "schema_version": self.schema_version,
            "schema_fingerprint": self.schema_fingerprint,
            "transform_digest": self.transform_digest,
            "rows": [row.to_dict() for row in self.rows],
            "stats_by_field": {k: v.to_dict() for k, v in self.stats_by_field.items()},
            "missing_field_ratio": self.missing_field_ratio,
            "total_backfilled_cells": self.total_backfilled_cells,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MigrationBundle:
        stats = {
            str(k): WelfordStats(
                field_name=str(v["field_name"]),
                count=int(v["count"]),
                mean=float(v["mean"]),
                variance=float(v["variance"]),
                std=float(v["std"]),
                zero_variance_guarded=bool(v["zero_variance_guarded"]),
            )
            for k, v in (raw.get("stats_by_field") or {}).items()
        }
        return cls(
            captain_id=str(raw["captain_id"]),
            contract_id=str(raw["contract_id"]),
            schema_version=str(raw["schema_version"]),
            schema_fingerprint=str(raw["schema_fingerprint"]),
            transform_digest=str(raw["transform_digest"]),
            rows=tuple(MigratedFeatureRow.from_dict(r) for r in raw["rows"]),
            stats_by_field=stats,
            missing_field_ratio=float(raw.get("missing_field_ratio", 0.0)),
            total_backfilled_cells=int(raw.get("total_backfilled_cells", 0)),
        )
