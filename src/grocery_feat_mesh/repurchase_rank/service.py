"""Service facade for single-item and batched repurchase scoring plus offline evaluation."""

from __future__ import annotations

from typing import Iterable, Mapping

from grocery_feat_mesh.repurchase_rank.contracts import (
    CandidateSkuMeta,
    EvalMetricsReport,
    EvalQueryRecord,
    RankingOutcome,
)
from grocery_feat_mesh.repurchase_rank.ranker_engine import (
    DEFAULT_VERSION_WEIGHTS,
    evaluate_offline_queries,
    score_captain_matrix,
)
from grocery_feat_mesh.staleness_guard.contracts import GuardedMatrixEnvelope
from grocery_feat_mesh.transform_migrator.contracts import MigrationBundle


class RepurchaseRankService:
    """Runs batch invariant scoring for captain selection requests and offline evaluations."""

    def __init__(
        self,
        version_weights: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        self._version_weights: dict[str, dict[str, float]] = {
            ver: {k: float(v) for k, v in weights.items()}
            for ver, weights in (version_weights or DEFAULT_VERSION_WEIGHTS).items()
        }

    def score_single(
        self,
        bundle: MigrationBundle,
        candidate_metas: Mapping[str, CandidateSkuMeta] | None = None,
        top_k: int = 5,
    ) -> RankingOutcome:
        return score_captain_matrix(
            bundle=bundle,
            candidate_metas=candidate_metas,
            version_weights=self._version_weights,
            top_k=top_k,
        )

    def score_envelope(
        self,
        envelope: GuardedMatrixEnvelope,
        candidate_metas: Mapping[str, CandidateSkuMeta] | None = None,
        top_k: int = 5,
    ) -> RankingOutcome:
        return self.score_single(
            bundle=envelope.bundle,
            candidate_metas=candidate_metas,
            top_k=top_k,
        )

    def score_batch(
        self,
        bundles: Iterable[MigrationBundle],
        candidate_metas: Mapping[str, CandidateSkuMeta] | None = None,
        top_k: int = 5,
    ) -> list[RankingOutcome]:
        """Batch inference that strictly preserves per-request Batch Invariance (TRAP-53)."""
        return [
            self.score_single(bundle=bundle, candidate_metas=candidate_metas, top_k=top_k)
            for bundle in bundles
        ]

    def evaluate_rankings(
        self,
        queries: Iterable[EvalQueryRecord],
        k: int = 5,
    ) -> EvalMetricsReport:
        return evaluate_offline_queries(queries=queries, k=k)
