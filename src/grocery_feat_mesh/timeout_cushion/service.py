"""Service facade for per-region circuit breakers, self-healing probes, and fallback serving."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Iterable

from grocery_feat_mesh.core.mesh_vault import MeshVault, VaultConflictError
from grocery_feat_mesh.repurchase_rank.contracts import RankingOutcome
from grocery_feat_mesh.timeout_cushion.contracts import (
    CushionConflictError,
    CushionPolicy,
    CushionState,
    FallbackDecision,
    FeatureFetchTelemetry,
    StaticFallbackSku,
)
from grocery_feat_mesh.timeout_cushion.cushion_engine import (
    compute_next_switch_state,
    evaluate_online_failure,
    resolve_circuit_phase,
    select_static_fallback_items,
    should_attempt_online,
    validate_switch_mode,
)


@dataclass(frozen=True)
class ServingPlan:
    """Pre-extraction plan: decides whether the region may run extraction/ranking at all."""

    region: str
    switch_key: str
    phase: str
    should_attempt_online: bool
    is_probe: bool
    state: CushionState


class TimeoutCushionService:
    """Persists per-region breaker state with optimistic locking and serves degraded lists."""

    def __init__(self, vault: MeshVault, policy: CushionPolicy | None = None) -> None:
        self._vault = vault
        self._policy = policy or CushionPolicy()
        self._policy.validate()
        # Retain the constructor key for backward compatibility with the legacy global switch.
        self._ensure(self._policy)

    @property
    def policy(self) -> CushionPolicy:
        return self._policy

    def _regional_policy(self, region: str) -> CushionPolicy:
        if self._policy.switch_key.startswith("regional_selection_cushion:"):
            return self._policy
        return self._policy.regional(region)

    def _ensure(self, policy: CushionPolicy, region: str = "") -> CushionState:
        rec = self._vault.ensure_cushion_switch(
            switch_key=policy.switch_key,
            timeout_budget_ms=policy.timeout_budget_ms,
            max_missing_ratio=policy.max_missing_ratio,
            region=region,
        )
        return CushionState.from_record(rec)

    def register_static_fallback(self, items: Iterable[StaticFallbackSku]) -> int:
        payload = [item.to_dict() for item in items]
        if not payload:
            return 0
        return self._vault.upsert_static_fallback_items(payload)

    # ---- State access -------------------------------------------------

    def get_cushion_state(self, region: str | None = None) -> CushionState:
        policy = self._policy if region is None else self._regional_policy(region)
        return self._ensure(policy, region or "")

    def list_region_states(self) -> list[CushionState]:
        return [CushionState.from_record(rec) for rec in self._vault.list_cushion_switches()]

    def update_switch_state(
        self,
        expected_lock_version: int,
        mode: str,
        reason: str,
        timeout_budget_ms: float | None = None,
        max_missing_ratio: float | None = None,
        consecutive_failures: int = 0,
        region: str | None = None,
        opened_at_epoch: float | None = None,
    ) -> CushionState:
        """Optimistic-lock update of a persisted fallback switch state (TRAP-26)."""
        valid_mode = validate_switch_mode(mode)
        policy = self._policy if region is None else self._regional_policy(region)
        current = self._ensure(policy, region or "")
        budget = current.timeout_budget_ms if timeout_budget_ms is None else float(timeout_budget_ms)
        missing = current.max_missing_ratio if max_missing_ratio is None else float(max_missing_ratio)
        if budget <= 0.0:
            raise ValueError("timeout_budget_ms must be positive")
        if not (0.0 <= missing <= 1.0):
            raise ValueError("max_missing_ratio must be within [0.0, 1.0]")
        next_opened = opened_at_epoch
        if next_opened is None:
            next_opened = current.opened_at_epoch if valid_mode != "circuit_open" else current.opened_at_epoch
        try:
            updated = self._vault.update_cushion_switch_cas(
                switch_key=policy.switch_key,
                expected_lock_version=expected_lock_version,
                mode=valid_mode,
                timeout_budget_ms=budget,
                max_missing_ratio=missing,
                consecutive_failures=max(0, int(consecutive_failures)),
                reason=reason,
                opened_at_epoch=next_opened,
                region=region or current.region,
            )
        except VaultConflictError as exc:
            raise CushionConflictError(str(exc)) from exc
        return CushionState.from_record(updated)

    # ---- Pre-extraction gating ---------------------------------------

    def begin_request(self, region: str, now_epoch: float | None = None) -> ServingPlan:
        """Resolve a region's breaker phase before extraction and claim the single probe.

        Circuit breakers are independent per region: tripping, cooldown and recovery in one
        region never affect another. An open region (or a region placed in forced fallback)
        returns ``should_attempt_online=False`` so the orchestrator skips extraction/ranking
        entirely. When its cooldown elapses, the first caller atomically flips the persisted
        switch to ``half_open`` and owns the one allowed probe; concurrent callers lose the
        CAS race and are told to keep falling back.
        """
        now = time.time() if now_epoch is None else float(now_epoch)
        policy = self._regional_policy(region)
        state = self._ensure(policy, region)
        phase = resolve_circuit_phase(state, now, policy.cooldown_seconds)
        is_probe = False

        if phase == "half_open" and state.mode == "circuit_open":
            # Cooldown just elapsed: claim the single probe by persisting half_open once.
            try:
                state = self._persist(
                    state,
                    mode="half_open",
                    consecutive_failures=state.consecutive_failures,
                    reason=f"cooldown_elapsed_probe_starting:{state.reason}",
                    opened_at_epoch=state.opened_at_epoch,
                    region=region,
                )
                is_probe = True
            except CushionConflictError:
                # Another request already claimed the probe; do not run a second one.
                state = self._ensure(policy, region)
                phase = resolve_circuit_phase(state, now, policy.cooldown_seconds)
                return ServingPlan(
                    region=region,
                    switch_key=policy.switch_key,
                    phase=phase,
                    should_attempt_online=False,
                    is_probe=False,
                    state=state,
                )
        elif phase == "half_open" and state.mode == "half_open":
            # A probe slot is open; treat this caller as the single allowed probe.
            is_probe = True

        should_attempt = should_attempt_online(phase) if phase != "forced_fallback" else False
        return ServingPlan(
            region=region,
            switch_key=policy.switch_key,
            phase=phase,
            should_attempt_online=should_attempt,
            is_probe=is_probe and should_attempt,
            state=state,
        )

    def _persist(
        self,
        state: CushionState,
        mode: str,
        consecutive_failures: int,
        reason: str,
        opened_at_epoch: float,
        region: str,
    ) -> CushionState:
        try:
            rec = self._vault.update_cushion_switch_cas(
                switch_key=state.switch_key,
                expected_lock_version=state.lock_version,
                mode=mode,
                timeout_budget_ms=state.timeout_budget_ms,
                max_missing_ratio=state.max_missing_ratio,
                consecutive_failures=consecutive_failures,
                reason=reason,
                opened_at_epoch=opened_at_epoch,
                region=region or state.region,
            )
        except VaultConflictError as exc:
            raise CushionConflictError(str(exc)) from exc
        return CushionState.from_record(rec)

    # ---- Serving ------------------------------------------------------

    def evaluate_and_serve(
        self,
        captain_id: str,
        telemetry: FeatureFetchTelemetry,
        online_outcome: RankingOutcome | None,
        top_k: int | None = None,
        *,
        now_epoch: float | None = None,
        stale_outcome: RankingOutcome | None = None,
        stale_age_seconds: float = 0.0,
        plan: ServingPlan | None = None,
        online_attempted: bool | None = None,
    ) -> FallbackDecision:
        now = time.time() if now_epoch is None else float(now_epoch)
        region = telemetry.region
        # When a pre-resolved plan is supplied it carries the correct (possibly regional)
        # switch. Legacy direct callers without a plan operate on the constructor's switch,
        # preserving the original global-key behaviour of M6.
        policy = self._policy if plan is None else self._regional_policy(region)
        limit = top_k if top_k is not None else policy.default_top_k

        if plan is not None:
            state = plan.state
            phase = plan.phase
            is_probe = plan.is_probe
            attempted = bool(plan.should_attempt_online) if online_attempted is None else bool(online_attempted)
        else:
            state = self._ensure(policy, region)
            phase = resolve_circuit_phase(state, now, policy.cooldown_seconds)
            is_probe = phase == "half_open"
            # Legacy callers always attempted extraction/ranking before invoking this method.
            attempted = True if online_attempted is None else bool(online_attempted)

        counts_as_failure = False
        failure_reason = "online_healthy"
        if state.mode == "forced_fallback":
            # Operator kill switch: never count as an automatic failure, always degrade.
            attempted = False
            failure_reason = f"switch_forced_fallback:{state.reason}"
        elif attempted:
            counts_as_failure, failure_reason = evaluate_online_failure(state, telemetry, online_outcome)

        next_mode, next_failures, next_reason, next_opened = compute_next_switch_state(
            state=state,
            counts_as_failure=counts_as_failure,
            reason=failure_reason,
            policy=policy,
            now_epoch=now,
            phase=phase,
            is_probe=is_probe,
        )
        if (
            next_mode != state.mode
            or next_failures != state.consecutive_failures
            or next_opened != state.opened_at_epoch
            or (counts_as_failure and next_reason != state.reason)
        ):
            try:
                state = self._persist(
                    state,
                    mode=next_mode,
                    consecutive_failures=next_failures,
                    reason=next_reason,
                    opened_at_epoch=next_opened,
                    region=region,
                )
            except CushionConflictError:
                state = self._ensure(policy, region)

        online_healthy = (
            attempted
            and not counts_as_failure
            and online_outcome is not None
            and online_outcome.status_code == "OK"
            and bool(online_outcome.items)
        )
        if online_healthy:
            return FallbackDecision(
                captain_id=captain_id,
                serving_mode="online_ranked",
                status_code="OK",
                degraded=False,
                reason=failure_reason,
                items=online_outcome.items[:limit],
                switch_mode=state.mode,
                switch_lock_version=state.lock_version,
                fetch_latency_ms=telemetry.fetch_latency_ms,
                missing_feature_ratio=telemetry.missing_feature_ratio,
                region=region,
                circuit_phase=state.mode,
                is_probe=is_probe,
            )

        # Degraded path. Prefer a contract-compatible salvaged snapshot to preserve
        # personalization; otherwise drop to the regional static hot-selling list.
        if stale_outcome is not None and stale_outcome.items:
            return FallbackDecision(
                captain_id=captain_id,
                serving_mode="stale_cache_ranked",
                status_code="DEGRADED_STALE_CACHE",
                degraded=True,
                reason=f"stale_cache_salvaged:{failure_reason}",
                items=stale_outcome.items[:limit],
                switch_mode=state.mode,
                switch_lock_version=state.lock_version,
                fetch_latency_ms=telemetry.fetch_latency_ms,
                missing_feature_ratio=telemetry.missing_feature_ratio,
                region=region,
                circuit_phase=state.mode,
                is_probe=is_probe,
                stale_age_seconds=float(stale_age_seconds),
            )

        raw_pool = self._vault.fetch_static_fallback_items(region=region)
        fallback_catalog = [StaticFallbackSku.from_dict(item) for item in raw_pool]
        fallback_items = select_static_fallback_items(
            catalog=fallback_catalog,
            region=region,
            tier=telemetry.tier,
            top_k=limit,
        )
        reason = failure_reason if attempted else f"switch_forced_fallback:{state.reason}" if state.mode == "forced_fallback" else f"circuit_short_circuit:{phase}:{state.reason}"
        status_code = "DEGRADED_STATIC_FALLBACK" if fallback_items else "DEGRADED_EMPTY_FALLBACK"
        return FallbackDecision(
            captain_id=captain_id,
            serving_mode="static_fallback",
            status_code=status_code,
            degraded=True,
            reason=reason,
            items=fallback_items,
            switch_mode=state.mode,
            switch_lock_version=state.lock_version,
            fetch_latency_ms=telemetry.fetch_latency_ms,
            missing_feature_ratio=telemetry.missing_feature_ratio,
            region=region,
            circuit_phase=state.mode,
            is_probe=is_probe,
            stale_age_seconds=float(stale_age_seconds),
        )
