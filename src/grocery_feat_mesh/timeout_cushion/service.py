"""Service facade for timeout/missing-ratio circuit breaker and persisted fallback switches."""

from __future__ import annotations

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
    select_static_fallback_items,
    should_trigger_fallback,
    validate_switch_mode,
)


class TimeoutCushionService:
    """Persists fallback switch state with optimistic locking and serves degraded hot lists."""

    def __init__(self, vault: MeshVault, policy: CushionPolicy | None = None) -> None:
        self._vault = vault
        self._policy = policy or CushionPolicy()
        self._policy.validate()
        self._vault.ensure_cushion_switch(
            switch_key=self._policy.switch_key,
            timeout_budget_ms=self._policy.timeout_budget_ms,
            max_missing_ratio=self._policy.max_missing_ratio,
        )

    @property
    def policy(self) -> CushionPolicy:
        return self._policy

    def register_static_fallback(self, items: Iterable[StaticFallbackSku]) -> int:
        payload = [item.to_dict() for item in items]
        if not payload:
            return 0
        return self._vault.upsert_static_fallback_items(payload)

    def get_cushion_state(self) -> CushionState:
        rec = self._vault.ensure_cushion_switch(
            switch_key=self._policy.switch_key,
            timeout_budget_ms=self._policy.timeout_budget_ms,
            max_missing_ratio=self._policy.max_missing_ratio,
        )
        return CushionState.from_record(rec)

    def update_switch_state(
        self,
        expected_lock_version: int,
        mode: str,
        reason: str,
        timeout_budget_ms: float | None = None,
        max_missing_ratio: float | None = None,
        consecutive_failures: int = 0,
    ) -> CushionState:
        """Optimistic-lock update of persisted fallback switch state (TRAP-26)."""
        valid_mode = validate_switch_mode(mode)
        current = self.get_cushion_state()
        budget = current.timeout_budget_ms if timeout_budget_ms is None else float(timeout_budget_ms)
        missing = current.max_missing_ratio if max_missing_ratio is None else float(max_missing_ratio)
        if budget <= 0.0:
            raise ValueError("timeout_budget_ms must be positive")
        if not (0.0 <= missing <= 1.0):
            raise ValueError("max_missing_ratio must be within [0.0, 1.0]")
        try:
            updated = self._vault.update_cushion_switch_cas(
                switch_key=self._policy.switch_key,
                expected_lock_version=expected_lock_version,
                mode=valid_mode,
                timeout_budget_ms=budget,
                max_missing_ratio=missing,
                consecutive_failures=max(0, int(consecutive_failures)),
                reason=reason,
            )
        except VaultConflictError as exc:
            raise CushionConflictError(str(exc)) from exc
        return CushionState.from_record(updated)

    def evaluate_and_serve(
        self,
        captain_id: str,
        telemetry: FeatureFetchTelemetry,
        online_outcome: RankingOutcome | None,
        top_k: int | None = None,
    ) -> FallbackDecision:
        state = self.get_cushion_state()
        limit = top_k if top_k is not None else self._policy.default_top_k
        degrade, reason, counts_as_failure = should_trigger_fallback(state, telemetry, online_outcome)

        next_mode, next_failures, next_reason = compute_next_switch_state(
            state=state,
            counts_as_failure=counts_as_failure,
            reason=reason,
            policy=self._policy,
        )
        if (
            next_mode != state.mode
            or next_failures != state.consecutive_failures
            or (counts_as_failure and next_reason != state.reason)
        ):
            try:
                state = self.update_switch_state(
                    expected_lock_version=state.lock_version,
                    mode=next_mode,
                    reason=next_reason,
                    consecutive_failures=next_failures,
                )
            except CushionConflictError:
                state = self.get_cushion_state()

        if not degrade and online_outcome is not None:
            return FallbackDecision(
                captain_id=captain_id,
                serving_mode="online_ranked",
                status_code="OK",
                degraded=False,
                reason=reason,
                items=online_outcome.items[:limit],
                switch_mode=state.mode,
                switch_lock_version=state.lock_version,
                fetch_latency_ms=telemetry.fetch_latency_ms,
                missing_feature_ratio=telemetry.missing_feature_ratio,
            )

        raw_pool = self._vault.fetch_static_fallback_items(region=telemetry.region)
        fallback_catalog = [StaticFallbackSku.from_dict(item) for item in raw_pool]
        fallback_items = select_static_fallback_items(
            catalog=fallback_catalog,
            region=telemetry.region,
            tier=telemetry.tier,
            top_k=limit,
        )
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
        )
