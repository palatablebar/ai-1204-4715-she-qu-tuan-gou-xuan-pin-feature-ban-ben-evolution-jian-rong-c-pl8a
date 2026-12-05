"""Public contracts for feature lineage vouchers and cross-module reconciliation reports."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class LineageVoucher:
    voucher_id: str
    captain_id: str
    contract_id: str
    schema_version: str
    schema_fingerprint: str
    transform_digest: str
    cache_status: str
    serving_mode: str
    fallback_reason: str
    top_skus: tuple[str, ...]
    voucher_digest: str
    created_at: str
    stale_age_seconds: float = 0.0
    circuit_phase: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "captain_id": self.captain_id,
            "contract_id": self.contract_id,
            "schema_version": self.schema_version,
            "schema_fingerprint": self.schema_fingerprint,
            "transform_digest": self.transform_digest,
            "cache_status": self.cache_status,
            "serving_mode": self.serving_mode,
            "fallback_reason": self.fallback_reason,
            "top_skus": list(self.top_skus),
            "voucher_digest": self.voucher_digest,
            "created_at": self.created_at,
            "stale_age_seconds": self.stale_age_seconds,
            "circuit_phase": self.circuit_phase,
        }

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> LineageVoucher:
        return cls(
            voucher_id=str(rec["voucher_id"]),
            captain_id=str(rec["captain_id"]),
            contract_id=str(rec["contract_id"]),
            schema_version=str(rec["schema_version"]),
            schema_fingerprint=str(rec["schema_fingerprint"]),
            transform_digest=str(rec["transform_digest"]),
            cache_status=str(rec["cache_status"]),
            serving_mode=str(rec["serving_mode"]),
            fallback_reason=str(rec.get("fallback_reason", "")),
            top_skus=tuple(str(x) for x in rec.get("top_skus", ())),
            voucher_digest=str(rec["voucher_digest"]),
            created_at=str(rec.get("created_at", "")),
            stale_age_seconds=float(rec.get("stale_age_seconds", 0.0) or 0.0),
            circuit_phase=str(rec.get("circuit_phase", "")),
        )


@dataclass(frozen=True)
class ReconciliationAnomaly:
    code: str
    severity: str
    subject_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReconciliationReport:
    contract_id: str
    active_schema_version: str
    active_schema_fingerprint: str
    cushion_mode: str
    total_vouchers_checked: int
    total_cache_entries_checked: int
    consistent: bool
    degraded_voucher_count: int
    version_distribution: dict[str, int] = field(default_factory=dict)
    anomalies: tuple[ReconciliationAnomaly, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "active_schema_version": self.active_schema_version,
            "active_schema_fingerprint": self.active_schema_fingerprint,
            "cushion_mode": self.cushion_mode,
            "total_vouchers_checked": self.total_vouchers_checked,
            "total_cache_entries_checked": self.total_cache_entries_checked,
            "consistent": self.consistent,
            "degraded_voucher_count": self.degraded_voucher_count,
            "version_distribution": dict(self.version_distribution),
            "anomalies": [a.to_dict() for a in self.anomalies],
        }
