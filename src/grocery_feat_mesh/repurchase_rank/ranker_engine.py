"""Deterministic batch invariant repurchase scorer and zero-positive safe offline evaluator."""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from grocery_feat_mesh.repurchase_rank.contracts import (
    CandidateSkuMeta,
    EvalMetricsReport,
    EvalQueryRecord,
    RankingOutcome,
    ScoredSkuItem,
)
from grocery_feat_mesh.transform_migrator.contracts import MigratedFeatureRow, MigrationBundle

DEFAULT_VERSION_WEIGHTS: dict[str, dict[str, float]] = {
    "v1": {
        "repurchase_rate_7d": 0.34,
        "repurchase_rate_30d": 0.22,
        "redemption_rate_14d": 0.18,
        "gmv_sum_30d": 0.14,
        "commission_rate": 0.12,
    },
    "v2": {
        "repurchase_rate_7d": 0.30,
        "repurchase_rate_14d": 0.16,
        "repurchase_rate_30d": 0.14,
        "redemption_rate_14d": 0.16,
        "gmv_sum_30d": 0.10,
        "freshness_margin": 0.08,
        "commission_rate": 0.06,
    },
}


def stable_sigmoid(logit: float) -> float:
    if logit >= 0.0:
        z = math.exp(-min(logit, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(logit, -60.0))
    return z / (1.0 + z)


def score_single_row(
    row: MigratedFeatureRow,
    weights: Mapping[str, float],
    meta: CandidateSkuMeta | None = None,
) -> tuple[float, float, dict[str, float]]:
    """Compute deterministic per-item propensity score using fixed sorted-key summation (TRAP-53).

    Because evaluation depends solely on this row's own feature vector and static weights,
    batching multiple captain requests together produces bit-for-bit identical outputs.
    """
    sorted_keys = sorted(weights.keys())
    contributions: dict[str, float] = {}
    terms: list[float] = []

    for key in sorted_keys:
        w = float(weights[key])
        scaled_val = float(row.scaled_features.get(key, 0.0))
        raw_val = float(row.raw_features.get(key, 0.0))
        blended = 0.65 * scaled_val + 0.35 * math.tanh(raw_val)
        contrib = w * blended
        contributions[key] = round(contrib, 8)
        terms.append(contrib)

    # Fixed interaction term between 7d repurchase and 14d redemption
    r7 = float(row.raw_features.get("repurchase_rate_7d", 0.0))
    red14 = float(row.raw_features.get("redemption_rate_14d", 0.0))
    interaction = 0.18 * (r7 * red14)
    contributions["repurchase_redemption_cross"] = round(interaction, 8)
    terms.append(interaction)

    if meta is not None:
        prior = 0.12 * (float(meta.base_popularity) - 0.5)
        contributions["catalog_popularity_prior"] = round(prior, 8)
        terms.append(prior)

    # math.fsum avoids order-dependent floating-point drift
    raw_logit = math.fsum(terms)
    propensity = stable_sigmoid(raw_logit)
    return round(propensity, 8), round(raw_logit, 8), contributions


def score_captain_matrix(
    bundle: MigrationBundle,
    candidate_metas: Mapping[str, CandidateSkuMeta] | None = None,
    version_weights: Mapping[str, Mapping[str, float]] | None = None,
    top_k: int = 5,
) -> RankingOutcome:
    """Rank candidate SKUs for one captain request with explicit empty-state handling (TRAP-43, TRAP-53)."""
    if top_k <= 0:
        raise ValueError(f"top_k must be positive, got {top_k}")
    if not bundle.rows:
        return RankingOutcome(
            captain_id=bundle.captain_id,
            schema_version=bundle.schema_version,
            status_code="EMPTY_CANDIDATES",
            items=(),
            candidate_count=0,
            top_k=top_k,
        )

    weights_catalog = version_weights or DEFAULT_VERSION_WEIGHTS
    active_weights = weights_catalog.get(bundle.schema_version)
    if not active_weights:
        active_weights = weights_catalog.get("v1", DEFAULT_VERSION_WEIGHTS["v1"])

    meta_lookup = candidate_metas or {}
    scored_draft: list[tuple[float, float, str, str, dict[str, float]]] = []

    for row in bundle.rows:
        meta = meta_lookup.get(row.sku_id)
        score, logit, contribs = score_single_row(row, active_weights, meta=meta)
        title = meta.title if meta else row.sku_id
        scored_draft.append((score, logit, row.sku_id, title, contribs))

    # Deterministic tie-breaker: descending score, descending logit, ascending sku_id
    scored_draft.sort(key=lambda item: (-item[0], -item[1], item[2]))

    items = tuple(
        ScoredSkuItem(
            rank=idx,
            sku_id=sku_id,
            title=title,
            propensity_score=score,
            raw_logit=logit,
            schema_version=bundle.schema_version,
            source="online_ranker",
            feature_contributions=contribs,
        )
        for idx, (score, logit, sku_id, title, contribs) in enumerate(scored_draft[:top_k], start=1)
    )
    return RankingOutcome(
        captain_id=bundle.captain_id,
        schema_version=bundle.schema_version,
        status_code="OK",
        items=items,
        candidate_count=len(bundle.rows),
        top_k=top_k,
    )


def evaluate_offline_queries(
    queries: Iterable[EvalQueryRecord],
    k: int = 5,
) -> EvalMetricsReport:
    """Compute NDCG@K, Recall@K, MRR, and HitRate@K safely when positives or queries are empty (TRAP-43)."""
    if k <= 0:
        raise ValueError(f"k must be positive, got {k}")
    query_list = list(queries)
    if not query_list:
        return EvalMetricsReport(
            status_code="EMPTY_QUERY_SET",
            k=k,
            total_queries=0,
            evaluated_queries=0,
            empty_positive_queries=0,
            ndcg_at_k=None,
            recall_at_k=None,
            mrr=None,
            hit_rate_at_k=None,
            per_query_status={},
        )

    ndcgs: list[float] = []
    recalls: list[float] = []
    mrrs: list[float] = []
    hits: list[float] = []
    empty_pos = 0
    per_status: dict[str, str] = {}

    for rec in query_list:
        rel_set = set(rec.relevant_skus)
        if not rel_set:
            empty_pos += 1
            per_status[rec.query_id] = "NO_POSITIVES"
            continue

        top_ranked = list(rec.ranked_skus[:k])
        dcg = 0.0
        matched = 0
        first_rank = 0
        for rank_idx, sku_id in enumerate(top_ranked, start=1):
            if sku_id in rel_set:
                matched += 1
                if first_rank == 0:
                    first_rank = rank_idx
                dcg += 1.0 / math.log2(rank_idx + 1)

        ideal_hits = min(len(rel_set), k)
        idcg = math.fsum(1.0 / math.log2(pos + 1) for pos in range(1, ideal_hits + 1))
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
        recall = matched / len(rel_set)
        rr = (1.0 / first_rank) if first_rank > 0 else 0.0
        hit = 1.0 if matched > 0 else 0.0

        ndcgs.append(ndcg)
        recalls.append(recall)
        mrrs.append(rr)
        hits.append(hit)
        per_status[rec.query_id] = "EVALUATED" if top_ranked else "EMPTY_RANKED_LIST"

    evaluated = len(ndcgs)
    if evaluated == 0:
        return EvalMetricsReport(
            status_code="NO_POSITIVES",
            k=k,
            total_queries=len(query_list),
            evaluated_queries=0,
            empty_positive_queries=empty_pos,
            ndcg_at_k=None,
            recall_at_k=None,
            mrr=None,
            hit_rate_at_k=None,
            per_query_status=per_status,
        )

    overall_status = "PARTIAL_NO_POSITIVES" if empty_pos > 0 else "OK"
    return EvalMetricsReport(
        status_code=overall_status,
        k=k,
        total_queries=len(query_list),
        evaluated_queries=evaluated,
        empty_positive_queries=empty_pos,
        ndcg_at_k=round(math.fsum(ndcgs) / evaluated, 6),
        recall_at_k=round(math.fsum(recalls) / evaluated, 6),
        mrr=round(math.fsum(mrrs) / evaluated, 6),
        hit_rate_at_k=round(math.fsum(hits) / evaluated, 6),
        per_query_status=per_status,
    )
