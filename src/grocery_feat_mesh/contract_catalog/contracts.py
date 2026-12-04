"""Public data contracts and errors for the feature contract catalog."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


class WindowOverlapError(ValueError):
    """Raised when two active feature contract effective windows intersect."""


class OptimisticLockError(RuntimeError):
    """Raised when a contract upgrade presents an outdated lock_version."""


@dataclass(frozen=True)
class FeatureFieldSpec:
    name: str
    dtype: str
    required: bool = True
    default_value: float = 0.0
    source_alias: str = ""

    def effective_alias(self) -> str:
        return self.source_alias or self.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "dtype": self.dtype,
            "required": self.required,
            "default_value": float(self.default_value),
            "source_alias": self.effective_alias(),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FeatureFieldSpec:
        return cls(
            name=str(raw["name"]),
            dtype=str(raw.get("dtype", "float")),
            required=bool(raw.get("required", True)),
            default_value=float(raw.get("default_value", 0.0)),
            source_alias=str(raw.get("source_alias", raw["name"])),
        )


@dataclass(frozen=True)
class FeatureContractVersion:
    contract_id: str
    schema_version: str
    effective_from: str
    effective_to: str
    fields: tuple[FeatureFieldSpec, ...]
    schema_fingerprint: str
    description: str = ""
    status: str = "active"
    lock_version: int = 1
    updated_at: str = ""

    def field_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.fields)

    def required_field_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.fields if item.required)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "schema_version": self.schema_version,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "fields": [item.to_dict() for item in self.fields],
            "schema_fingerprint": self.schema_fingerprint,
            "description": self.description,
            "status": self.status,
            "lock_version": self.lock_version,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> FeatureContractVersion:
        return cls(
            contract_id=str(rec["contract_id"]),
            schema_version=str(rec["schema_version"]),
            effective_from=str(rec["effective_from"]),
            effective_to=str(rec["effective_to"]),
            fields=tuple(FeatureFieldSpec.from_dict(f) for f in rec["fields"]),
            schema_fingerprint=str(rec["schema_fingerprint"]),
            description=str(rec.get("description", "")),
            status=str(rec.get("status", "active")),
            lock_version=int(rec.get("lock_version", 1)),
            updated_at=str(rec.get("updated_at", "")),
        )


@dataclass(frozen=True)
class WindowConflict:
    contract_id: str
    version_a: str
    version_b: str
    overlap_start: str
    overlap_end: str
    overlap_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WindowConflictReport:
    contract_id: str
    has_conflict: bool
    conflicts: tuple[WindowConflict, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "has_conflict": self.has_conflict,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


@dataclass(frozen=True)
class ContractUpgradeRequest:
    contract_id: str
    from_version: str
    target_version: str
    expected_lock_version: int
    effective_from: str
    effective_to: str
    fields: tuple[FeatureFieldSpec, ...]
    description: str = ""
    retire_previous: bool = True


@dataclass(frozen=True)
class ContractUpgradeResult:
    contract: FeatureContractVersion
    previous_version: str
    added_fields: tuple[str, ...]
    removed_fields: tuple[str, ...]
    breaking_change: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract.to_dict(),
            "previous_version": self.previous_version,
            "added_fields": list(self.added_fields),
            "removed_fields": list(self.removed_fields),
            "breaking_change": self.breaking_change,
        }
