"""Core algorithms for schema fingerprinting, effective window overlap detection, and schema diffing."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Iterable

from grocery_feat_mesh.contract_catalog.contracts import (
    FeatureContractVersion,
    FeatureFieldSpec,
    WindowConflict,
    WindowConflictReport,
)
from grocery_feat_mesh.core.mesh_vault import parse_iso_utc

SUPPORTED_DTYPES = frozenset({"float", "int", "bool", "str"})


def validate_field_specs(fields: Iterable[FeatureFieldSpec]) -> tuple[FeatureFieldSpec, ...]:
    items = tuple(fields)
    if not items:
        raise ValueError("Feature contract must declare at least one field")
    seen: set[str] = set()
    for spec in items:
        name = spec.name.strip()
        if not name:
            raise ValueError("Feature field name cannot be empty")
        if name in seen:
            raise ValueError(f"Duplicate feature field declared: {name}")
        if spec.dtype not in SUPPORTED_DTYPES:
            raise ValueError(f"Unsupported dtype '{spec.dtype}' for field '{name}'")
        seen.add(name)
    return items


def compute_schema_fingerprint(
    contract_id: str,
    schema_version: str,
    fields: Iterable[FeatureFieldSpec],
) -> str:
    """Compute canonical SHA-256 fingerprint over sorted field declarations."""
    canonical_fields = sorted(
        (spec.to_dict() for spec in fields),
        key=lambda item: item["name"],
    )
    payload = {
        "contract_id": contract_id,
        "schema_version": schema_version,
        "fields": canonical_fields,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def validate_effective_window(effective_from: str, effective_to: str) -> tuple[datetime, datetime]:
    start_dt = parse_iso_utc(effective_from)
    end_dt = parse_iso_utc(effective_to)
    if end_dt <= start_dt:
        raise ValueError(
            f"Effective window must satisfy effective_from < effective_to: "
            f"[{effective_from}, {effective_to})"
        )
    return start_dt, end_dt


def windows_overlap(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> tuple[datetime, datetime] | None:
    """Check half-open interval intersection [start_a, end_a) ∩ [start_b, end_b).

    Adjacent windows where end_a == start_b or end_b == start_a do NOT overlap.
    """
    latest_start = max(start_a, start_b)
    earliest_end = min(end_a, end_b)
    if latest_start < earliest_end:
        return latest_start, earliest_end
    return None


def detect_window_conflicts(
    contract_id: str,
    versions: Iterable[FeatureContractVersion],
    ignore_superseded: bool = False,
) -> WindowConflictReport:
    """Sweep all pairs of contract versions to flag half-open window overlaps (TRAP-25)."""
    candidates = [
        ver for ver in versions
        if ver.contract_id == contract_id and (not ignore_superseded or ver.status == "active")
    ]
    parsed = [
        (ver, parse_iso_utc(ver.effective_from), parse_iso_utc(ver.effective_to))
        for ver in candidates
    ]
    parsed.sort(key=lambda item: (item[1], item[2], item[0].schema_version))

    conflicts: list[WindowConflict] = []
    total = len(parsed)
    for i in range(total):
        ver_a, start_a, end_a = parsed[i]
        for j in range(i + 1, total):
            ver_b, start_b, end_b = parsed[j]
            if start_b >= end_a:
                break
            hit = windows_overlap(start_a, end_a, start_b, end_b)
            if hit is not None:
                ov_start, ov_end = hit
                conflicts.append(
                    WindowConflict(
                        contract_id=contract_id,
                        version_a=ver_a.schema_version,
                        version_b=ver_b.schema_version,
                        overlap_start=ov_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        overlap_end=ov_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        overlap_seconds=(ov_end - ov_start).total_seconds(),
                    )
                )
    return WindowConflictReport(
        contract_id=contract_id,
        has_conflict=bool(conflicts),
        conflicts=tuple(conflicts),
    )


def diff_contract_schemas(
    old_fields: Iterable[FeatureFieldSpec],
    new_fields: Iterable[FeatureFieldSpec],
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    old_map = {item.name: item for item in old_fields}
    new_map = {item.name: item for item in new_fields}
    added = tuple(sorted(set(new_map) - set(old_map)))
    removed = tuple(sorted(set(old_map) - set(new_map)))
    dtype_changed = any(
        old_map[name].dtype != new_map[name].dtype
        for name in (set(old_map) & set(new_map))
    )
    breaking = bool(removed) or dtype_changed
    return added, removed, breaking


def select_effective_contract(
    versions: Iterable[FeatureContractVersion],
    as_of: str,
) -> FeatureContractVersion | None:
    """Resolve the active contract version covering half-open [effective_from, effective_to)."""
    target_dt = parse_iso_utc(as_of)
    matched: list[FeatureContractVersion] = []
    for ver in versions:
        if ver.status != "active":
            continue
        start_dt = parse_iso_utc(ver.effective_from)
        end_dt = parse_iso_utc(ver.effective_to)
        if start_dt <= target_dt < end_dt:
            matched.append(ver)
    if not matched:
        active_all = [ver for ver in versions if ver.status == "active"]
        if not active_all:
            return None
        active_all.sort(key=lambda item: (item.lock_version, item.effective_from, item.schema_version))
        return active_all[-1]
    matched.sort(key=lambda item: (item.lock_version, item.effective_from, item.schema_version))
    return matched[-1]
