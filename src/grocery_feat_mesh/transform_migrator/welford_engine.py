"""Numerically stable Welford online statistics, zero-variance guard, and v1/v2 column mapping."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Iterable, Mapping

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.transform_migrator.contracts import (
    MigratedFeatureRow,
    MigrationBundle,
    TransformConfig,
    WelfordStats,
)


def compute_transform_digest(config: TransformConfig) -> str:
    encoded = json.dumps(config.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def welford_online_stats(
    field_name: str,
    values: Iterable[float],
    zero_variance_eps: float = 1e-12,
) -> WelfordStats:
    """Compute population mean and variance via Welford's one-pass algorithm (TRAP-32).

    Prevents catastrophic cancellation on large-offset values such as 1e9 + delta,
    and explicitly flags zero-variance constant series to guard against 0/0 division.
    """
    count = 0
    mean = 0.0
    m2 = 0.0
    for raw_val in values:
        val = float(raw_val)
        if not math.isfinite(val):
            continue
        count += 1
        delta = val - mean
        mean += delta / count
        delta2 = val - mean
        m2 += delta * delta2

    if count == 0:
        return WelfordStats(
            field_name=field_name,
            count=0,
            mean=0.0,
            variance=0.0,
            std=0.0,
            zero_variance_guarded=True,
        )

    variance = max(0.0, m2 / count)
    if variance <= zero_variance_eps:
        return WelfordStats(
            field_name=field_name,
            count=count,
            mean=mean,
            variance=0.0,
            std=0.0,
            zero_variance_guarded=True,
        )
    return WelfordStats(
        field_name=field_name,
        count=count,
        mean=mean,
        variance=variance,
        std=math.sqrt(variance),
        zero_variance_guarded=False,
    )


def safe_standardize(
    value: float,
    stats: WelfordStats,
    clip_zscore: float = 6.0,
) -> float:
    """Return clipped z-score, or 0.0 whenever variance is guarded (TRAP-32)."""
    if not math.isfinite(value) or stats.zero_variance_guarded or stats.std <= 0.0:
        return 0.0
    z_val = (value - stats.mean) / stats.std
    if not math.isfinite(z_val):
        return 0.0
    if clip_zscore > 0.0:
        z_val = max(-clip_zscore, min(clip_zscore, z_val))
    return round(z_val, 8)


def project_row_to_contract(
    raw_row: Mapping[str, float | None],
    contract: FeatureContractVersion,
    config: TransformConfig,
) -> tuple[dict[str, float], tuple[str, ...]]:
    """Map source columns into target contract fields and backfill missing/non-finite entries."""
    projected: dict[str, float] = {}
    backfilled: list[str] = []

    for spec in contract.fields:
        source_key = config.column_mapping.get(spec.name, spec.effective_alias())
        candidate_val = raw_row.get(source_key)
        if candidate_val is None and source_key != spec.name:
            candidate_val = raw_row.get(spec.name)

        if candidate_val is None or not isinstance(candidate_val, (int, float)) or not math.isfinite(
            float(candidate_val)
        ):
            fallback_val = config.backfill_overrides.get(spec.name, spec.default_value)
            projected[spec.name] = float(fallback_val)
            backfilled.append(spec.name)
        else:
            projected[spec.name] = float(candidate_val)

    return projected, tuple(backfilled)


def migrate_and_standardize_cohort(
    captain_id: str,
    sku_raw_rows: list[tuple[str, Mapping[str, float | None]]],
    contract: FeatureContractVersion,
    config: TransformConfig,
    reference_stats: Mapping[str, WelfordStats] | None = None,
) -> MigrationBundle:
    """Migrate a captain's candidate SKU rows to contract schema and Welford-standardize."""
    digest = compute_transform_digest(config)
    projected_items: list[tuple[str, dict[str, float], tuple[str, ...]]] = []
    total_cells = 0
    total_backfilled = 0

    for sku_id, raw_map in sku_raw_rows:
        projected, backfilled = project_row_to_contract(raw_map, contract, config)
        projected_items.append((sku_id, projected, backfilled))
        total_cells += len(contract.fields)
        total_backfilled += len(backfilled)

    stats_by_field: dict[str, WelfordStats] = {}
    for spec in contract.fields:
        if reference_stats and spec.name in reference_stats:
            stats_by_field[spec.name] = reference_stats[spec.name]
        else:
            col_vals = [proj[spec.name] for _, proj, _ in projected_items]
            stats_by_field[spec.name] = welford_online_stats(
                spec.name,
                col_vals,
                zero_variance_eps=config.zero_variance_eps,
            )

    migrated_rows: list[MigratedFeatureRow] = []
    for sku_id, projected, backfilled in projected_items:
        if config.scale_mode == "identity":
            scaled = {k: round(v, 8) for k, v in projected.items()}
        else:
            scaled = {
                spec.name: safe_standardize(
                    projected[spec.name],
                    stats_by_field[spec.name],
                    clip_zscore=config.clip_zscore,
                )
                for spec in contract.fields
            }
        migrated_rows.append(
            MigratedFeatureRow(
                captain_id=captain_id,
                sku_id=sku_id,
                schema_version=contract.schema_version,
                raw_features=projected,
                scaled_features=scaled,
                backfilled_fields=backfilled,
            )
        )

    missing_ratio = round(total_backfilled / total_cells, 6) if total_cells > 0 else 0.0
    return MigrationBundle(
        captain_id=captain_id,
        contract_id=contract.contract_id,
        schema_version=contract.schema_version,
        schema_fingerprint=contract.schema_fingerprint,
        transform_digest=digest,
        rows=tuple(migrated_rows),
        stats_by_field=stats_by_field,
        missing_field_ratio=missing_ratio,
        total_backfilled_cells=total_backfilled,
    )
