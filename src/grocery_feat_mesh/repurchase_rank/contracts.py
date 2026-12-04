"""Public contracts for repurchase ranking and offline ranking metric evaluation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class CandidateSkuMeta:
    sku_id: str
    title: str
    category: str = "general"
    region: str = "all"
    unit_price_fen: int = 1990
    commission_rate: float = 0.10
    freshness_margin: float = 0.12
    base_popularity: float = 0.50

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CandidateSkuMeta:
        return cls(
            sku_id=str(raw["sku_id"]),
            title=str(raw.get("title", raw["sku_id"])),
            category=str(raw.get("category", "general")),
            region=str(raw.get("region", "all")),
            unit_price_fen=int(raw.get("unit_price_fen", 1990)),
            commission_rate=float(raw.get("commission_rate", 0.10)),
            freshness_margin=float(raw.get("freshness_margin", 0.12)),
            base_popularity=float(raw.get("base_popularity", 0.50)),
        )


@dataclass(frozen=True)
class ScoredSkuItem:
    rank: int
    sku_id: str
    title: str
    propensity_score: float
    raw_logit: float
    schema_version: str
    source: str = "online_ranker"
    feature_contributions: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_id": self.sku_id,
            "title": self.title,
            "propensity_score": self.propensity_score,
            "raw_logit": self.raw_logit,
            "schema_version": self.schema_version,
            "source": self.source,
            "feature_contributions": dict(self.feature_contributions),
        }


@dataclass(frozen=True)
class RankingOutcome:
    captain_id: str
    schema_version: str
    status_code: str
    items: tuple[ScoredSkuItem, ...]
    candidate_count: int
    top_k: int
    batch_invariant_tag: str = "per_request_deterministic"

    def top_sku_ids(self) -> list[str]:
        return [item.sku_id for item in self.items]

    def to_dict(self) -> dict[str, Any]:
        return {
            "captain_id": self.captain_id,
            "schema_version": self.schema_version,
            "status_code": self.status_code,
            "items": [item.to_dict() for item in self.items],
            "candidate_count": self.candidate_count,
            "top_k": self.top_k,
            "batch_invariant_tag": self.batch_invariant_tag,
        }


@dataclass(frozen=True)
class EvalQueryRecord:
    query_id: str
    ranked_skus: tuple[str, ...]
    relevant_skus: tuple[str, ...]


@dataclass(frozen=True)
class EvalMetricsReport:
    status_code: str
    k: int
    total_queries: int
    evaluated_queries: int
    empty_positive_queries: int
    ndcg_at_k: float | None
    recall_at_k: float | None
    mrr: float | None
    hit_rate_at_k: float | None
    per_query_status: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
