"""Feature contract catalog subsystem: versioning, effective window overlap guard, and CAS upgrades."""

from grocery_feat_mesh.contract_catalog.contracts import (
    ContractUpgradeRequest,
    ContractUpgradeResult,
    FeatureContractVersion,
    FeatureFieldSpec,
    OptimisticLockError,
    WindowConflict,
    WindowConflictReport,
    WindowOverlapError,
)
from grocery_feat_mesh.contract_catalog.service import ContractCatalogService

__all__ = [
    "ContractCatalogService",
    "ContractUpgradeRequest",
    "ContractUpgradeResult",
    "FeatureContractVersion",
    "FeatureFieldSpec",
    "OptimisticLockError",
    "WindowConflict",
    "WindowConflictReport",
    "WindowOverlapError",
]
