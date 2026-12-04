"""Service interface for cross-version feature migration and Welford standardization."""

from __future__ import annotations

from typing import Iterable, Mapping

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.transform_migrator.contracts import (
    MigrationBundle,
    TransformConfig,
    WelfordStats,
)
from grocery_feat_mesh.transform_migrator.welford_engine import (
    compute_transform_digest,
    migrate_and_standardize_cohort,
    welford_online_stats,
)
from grocery_feat_mesh.window_extractor.contracts import CaptainSkuWindowStats


class TransformMigratorService:
    """Converts extracted PIT rows or raw mappings into contract-compliant scaled matrices."""

    def compute_config_digest(self, config: TransformConfig) -> str:
        return compute_transform_digest(config)

    def fit_reference_stats(
        self,
        raw_rows: Iterable[Mapping[str, float | None]],
        field_names: Iterable[str],
        zero_variance_eps: float = 1e-12,
    ) -> dict[str, WelfordStats]:
        buffered = list(raw_rows)
        stats: dict[str, WelfordStats] = {}
        for name in field_names:
            values = [
                float(row[name])
                for row in buffered
                if name in row and row[name] is not None
            ]
            stats[name] = welford_online_stats(name, values, zero_variance_eps=zero_variance_eps)
        return stats

    def migrate_window_rows(
        self,
        captain_id: str,
        window_rows: Iterable[CaptainSkuWindowStats],
        contract: FeatureContractVersion,
        config: TransformConfig | None = None,
        reference_stats: Mapping[str, WelfordStats] | None = None,
    ) -> MigrationBundle:
        active_cfg = config or TransformConfig(
            source_version=contract.schema_version,
            target_version=contract.schema_version,
        )
        sku_raw = [(row.sku_id, row.to_raw_feature_map()) for row in window_rows]
        return migrate_and_standardize_cohort(
            captain_id=captain_id,
            sku_raw_rows=sku_raw,
            contract=contract,
            config=active_cfg,
            reference_stats=reference_stats,
        )

    def migrate_raw_mappings(
        self,
        captain_id: str,
        sku_raw_rows: list[tuple[str, Mapping[str, float | None]]],
        contract: FeatureContractVersion,
        config: TransformConfig | None = None,
        reference_stats: Mapping[str, WelfordStats] | None = None,
    ) -> MigrationBundle:
        active_cfg = config or TransformConfig(
            source_version=contract.schema_version,
            target_version=contract.schema_version,
        )
        return migrate_and_standardize_cohort(
            captain_id=captain_id,
            sku_raw_rows=sku_raw_rows,
            contract=contract,
            config=active_cfg,
            reference_stats=reference_stats,
        )
