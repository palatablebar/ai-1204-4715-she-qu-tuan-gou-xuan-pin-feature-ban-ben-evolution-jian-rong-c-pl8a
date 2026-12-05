"""Circuit breaker decision engine, half-open self-healing, and static hot-selling fallback."""

from __future__ import annotations

import time
from typing import Iterable

from grocery_feat_mesh.repurchase_rank.contracts import RankingOutcome, ScoredSkuItem
from grocery_feat_mesh.timeout_cushion.contracts import (
    CIRCUIT_PHASES,
    CushionPolicy,
    CushionState,
    FeatureFetchTelemetry,
    StaticFallbackSku,
    VALID_SWITCH_MODES,
)


def validate_switch_mode(mode: str) -> str:
    clean = mode.strip().lower()
    if clean not in VALID_SWITCH_MODES:
        raise ValueError(f"Unsupported cushion switch mode '{mode}'; expected one of {sorted(VALID_SWITCH_MODES)}")
    return clean


def resolve_circuit_phase(
    state: CushionState,
    now_epoch: float,
    cooldown_seconds: float,
) -> str:
    """Resolve the logical breaker phase for a request, applying the cooldown window.

    ``circuit_open`` stays open until the cooldown elapses; afterwards the breaker is
    logically ``half_open`` so exactly one probe request may test recovery. The
    persisted mode is flipped to ``half_open`` atomically by the service when the probe
    actually starts, so concurrent requests observe the in-flight marker and skip work.
    """
    if state.mode == "forced_fallback":
        return "forced_fallback"
    if state.mode == "half_open":
        return "half_open"
    if state.mode == "circuit_open":
        if state.opened_at_epoch > 0.0 and (now_epoch - state.opened_at_epoch) >= cooldown_seconds:
            return "half_open"
        return "circuit_open"
    return "normal"


def should_attempt_online(phase: str) -> bool:
    """Whether extraction/ranking must run for this request.

    Open breakers and forced fallback skip extraction entirely (direct fallback);
    only a normal request or the single half-open probe is allowed through.
    """
    if phase not in CIRCUIT_PHASES and phase != "forced_fallback":
        raise ValueError(f"Unknown circuit phase '{phase}'")
    return phase in {"normal", "half_open"}


def evaluate_online_failure(
    state: CushionState,
    telemetry: FeatureFetchTelemetry,
    online_outcome: RankingOutcome | None,
) -> tuple[bool, str]:
    """Decide whether an attempted online serving result counts as a serving failure."""
    if telemetry.timed_out or telemetry.fetch_latency_ms > state.timeout_budget_ms:
        return (
            True,
            f"feature_fetch_timeout:{telemetry.fetch_latency_ms:.1f}ms>{state.timeout_budget_ms:.1f}ms",
        )
    if telemetry.missing_feature_ratio > state.max_missing_ratio:
        return (
            True,
            f"missing_feature_ratio_exceeded:{telemetry.missing_feature_ratio:.3f}>{state.max_missing_ratio:.3f}",
        )
    if online_outcome is None or online_outcome.status_code != "OK" or not online_outcome.items:
        code = "NO_ONLINE_OUTCOME" if online_outcome is None else online_outcome.status_code
        return True, f"online_ranking_unavailable:{code}"
    return False, "online_healthy"


def should_trigger_fallback(
    state: CushionState,
    telemetry: FeatureFetchTelemetry,
    online_outcome: RankingOutcome | None,
) -> tuple[bool, str, bool]:
    """Backward-compatible wrapper: (degrade_now, reason, counts_as_failure).

    Honours persisted open/forced modes without relying on the cooldown clock, matching
    the original M6 contract used by the legacy unit tests.
    """
    if state.mode == "forced_fallback":
        return True, f"switch_forced_fallback:{state.reason}", False
    if state.mode in {"circuit_open", "half_open"}:
        return True, f"circuit_breaker_open:{state.reason}", False
    failed, reason = evaluate_online_failure(state, telemetry, online_outcome)
    if failed:
        return True, reason, True
    return False, reason, False


def select_static_fallback_items(
    catalog: Iterable[StaticFallbackSku],
    region: str,
    tier: str,
    top_k: int,
    schema_version: str = "static_fallback",
) -> tuple[ScoredSkuItem, ...]:
    """Filter and deterministically rank static hot-selling fallback SKUs for degraded mode."""
    if top_k <= 0:
        raise ValueError(f"top_k must be positive, got {top_k}")
    pool = list(catalog)
    regional = [
        item
        for item in pool
        if (item.region == region or item.region == "all")
        and (item.tier == tier or item.tier == "all")
    ]
    chosen = regional if regional else [item for item in pool if item.region == "all"]
    chosen.sort(key=lambda item: (-item.hot_score, item.sku_id))

    return tuple(
        ScoredSkuItem(
            rank=idx,
            sku_id=item.sku_id,
            title=item.title,
            propensity_score=round(item.hot_score, 6),
            raw_logit=round(item.hot_score, 6),
            schema_version=schema_version,
            source="static_hot_fallback",
            feature_contributions={"static_hot_score": round(item.hot_score, 6)},
        )
        for idx, item in enumerate(chosen[:top_k], start=1)
    )


def compute_next_switch_state(
    state: CushionState,
    counts_as_failure: bool,
    reason: str,
    policy: CushionPolicy,
    now_epoch: float = 0.0,
    phase: str = "normal",
    is_probe: bool = False,
) -> tuple[str, int, str, float]:
    """Compute next persisted (mode, consecutive_failures, reason, opened_at_epoch).

    State machine:
      * normal + failure -> accumulate failures; trip to ``circuit_open`` at threshold.
      * half_open probe + success -> close to ``normal`` and reset the failure counter.
      * half_open probe + failure -> re-open with a fresh cooldown (opened_at = now).
      * forced_fallback / open (no probe) -> remain untouched.
    """
    if state.mode == "forced_fallback":
        return state.mode, state.consecutive_failures, state.reason, state.opened_at_epoch

    if is_probe or phase == "half_open":
        if counts_as_failure:
            return (
                "circuit_open",
                state.consecutive_failures + 1,
                f"probe_failed_reopen:{reason}",
                now_epoch,
            )
        return "normal", 0, "recovered_after_half_open_probe", 0.0

    if counts_as_failure:
        next_failures = state.consecutive_failures + 1
        if next_failures >= policy.consecutive_failures_to_open:
            opened = now_epoch if now_epoch > 0.0 else (state.opened_at_epoch or time.time())
            return "circuit_open", next_failures, f"tripped_after_{next_failures}_failures:{reason}", opened
        return "normal", next_failures, reason, state.opened_at_epoch

    if state.mode == "normal" and state.consecutive_failures > 0:
        return "normal", 0, "recovered_online", 0.0
    return state.mode, state.consecutive_failures, state.reason, state.opened_at_epoch
