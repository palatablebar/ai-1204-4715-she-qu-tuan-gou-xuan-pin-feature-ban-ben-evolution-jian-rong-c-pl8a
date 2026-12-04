"""Application service for registering, validating, resolving, and upgrading feature contracts."""

from __future__ import annotations

from typing import Iterable

from grocery_feat_mesh.contract_catalog.catalog_engine import (
    compute_schema_fingerprint,
    detect_window_conflicts,
    diff_contract_schemas,
    select_effective_contract,
    validate_effective_window,
    validate_field_specs,
)
from grocery_feat_mesh.contract_catalog.contracts import (
    ContractUpgradeRequest,
    ContractUpgradeResult,
    FeatureContractVersion,
    FeatureFieldSpec,
    OptimisticLockError,
    WindowConflictReport,
    WindowOverlapError,
)
from grocery_feat_mesh.core.mesh_vault import MeshVault, VaultConflictError, utc_now_iso


class ContractCatalogService:
    """Manages feature schema lifecycle with window conflict guard and optimistic locking."""

    def __init__(self, vault: MeshVault) -> None:
        self._vault = vault

    def register_contract(
        self,
        contract_id: str,
        schema_version: str,
        effective_from: str,
        effective_to: str,
        fields: Iterable[FeatureFieldSpec],
        description: str = "",
        allow_overlap: bool = False,
    ) -> FeatureContractVersion:
        validated_fields = validate_field_specs(fields)
        validate_effective_window(effective_from, effective_to)
        fingerprint = compute_schema_fingerprint(contract_id, schema_version, validated_fields)

        candidate = FeatureContractVersion(
            contract_id=contract_id,
            schema_version=schema_version,
            effective_from=effective_from,
            effective_to=effective_to,
            fields=validated_fields,
            schema_fingerprint=fingerprint,
            description=description,
            status="active",
            lock_version=1,
            updated_at=utc_now_iso(),
        )

        existing = self.list_contracts(contract_id)
        if any(ver.schema_version == schema_version for ver in existing):
            raise ValueError(f"Contract version already exists: {contract_id}@{schema_version}")

        if not allow_overlap:
            report = detect_window_conflicts(contract_id, [*existing, candidate], ignore_superseded=True)
            if report.has_conflict:
                first = report.conflicts[0]
                raise WindowOverlapError(
                    f"Effective window overlap for {contract_id}: "
                    f"{first.version_a} vs {first.version_b} "
                    f"[{first.overlap_start}, {first.overlap_end})"
                )

        self._vault.insert_contract(candidate.to_dict())
        stored = self._vault.fetch_contract(contract_id, schema_version)
        assert stored is not None
        return FeatureContractVersion.from_record(stored)

    def upgrade_contract(
        self,
        request: ContractUpgradeRequest,
        allow_overlap: bool = False,
    ) -> ContractUpgradeResult:
        current_rec = self._vault.fetch_contract(request.contract_id, request.from_version)
        if current_rec is None:
            raise KeyError(f"Source contract not found: {request.contract_id}@{request.from_version}")
        current = FeatureContractVersion.from_record(current_rec)
        if current.lock_version != request.expected_lock_version:
            raise OptimisticLockError(
                f"Stale lock_version for {request.contract_id}@{request.from_version}: "
                f"expected={request.expected_lock_version}, actual={current.lock_version}"
            )

        validated_fields = validate_field_specs(request.fields)
        validate_effective_window(request.effective_from, request.effective_to)
        fingerprint = compute_schema_fingerprint(
            request.contract_id, request.target_version, validated_fields
        )
        candidate = FeatureContractVersion(
            contract_id=request.contract_id,
            schema_version=request.target_version,
            effective_from=request.effective_from,
            effective_to=request.effective_to,
            fields=validated_fields,
            schema_fingerprint=fingerprint,
            description=request.description,
            status="active",
            lock_version=current.lock_version + 1,
            updated_at=utc_now_iso(),
        )

        if not allow_overlap:
            existing = self.list_contracts(request.contract_id)
            simulated = [
                ver for ver in existing
                if not (request.retire_previous and ver.schema_version == request.from_version)
                and ver.schema_version != request.target_version
            ]
            report = detect_window_conflicts(
                request.contract_id, [*simulated, candidate], ignore_superseded=True
            )
            if report.has_conflict:
                first = report.conflicts[0]
                raise WindowOverlapError(
                    f"Upgraded window overlaps existing active contract: "
                    f"{first.version_a} vs {first.version_b}"
                )

        try:
            updated_rec = self._vault.upgrade_contract_cas(
                contract_id=request.contract_id,
                from_version=request.from_version,
                expected_lock_version=request.expected_lock_version,
                new_record=candidate.to_dict(),
                retire_previous=request.retire_previous,
            )
        except VaultConflictError as exc:
            raise OptimisticLockError(str(exc)) from exc

        upgraded = FeatureContractVersion.from_record(updated_rec)
        added, removed, breaking = diff_contract_schemas(current.fields, upgraded.fields)
        return ContractUpgradeResult(
            contract=upgraded,
            previous_version=current.schema_version,
            added_fields=added,
            removed_fields=removed,
            breaking_change=breaking,
        )

    def get_contract(self, contract_id: str, schema_version: str) -> FeatureContractVersion | None:
        rec = self._vault.fetch_contract(contract_id, schema_version)
        return FeatureContractVersion.from_record(rec) if rec else None

    def list_contracts(self, contract_id: str | None = None) -> list[FeatureContractVersion]:
        return [
            FeatureContractVersion.from_record(rec)
            for rec in self._vault.fetch_contracts(contract_id)
        ]

    def resolve_active_contract(self, contract_id: str, as_of: str) -> FeatureContractVersion:
        versions = self.list_contracts(contract_id)
        selected = select_effective_contract(versions, as_of)
        if selected is None:
            raise KeyError(f"No active contract found for '{contract_id}' at {as_of}")
        return selected

    def check_window_overlaps(
        self, contract_id: str, ignore_superseded: bool = False
    ) -> WindowConflictReport:
        versions = self.list_contracts(contract_id)
        return detect_window_conflicts(
            contract_id, versions, ignore_superseded=ignore_superseded
        )
