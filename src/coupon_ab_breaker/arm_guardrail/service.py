"""M8 service facade: per-arm guardrail evaluation, single-arm stop persistence, and reactivation."""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.arm_guardrail.arm_stats import (
    build_arm_metric_snapshots,
    decide_arm_stops,
)
from coupon_ab_breaker.arm_guardrail.contracts import (
    ArmGuardrailReport,
    ArmGuardrailSnapshot,
)
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.cuped_estimator.contracts import RedemptionEventRecord
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition


class ArmGuardrailService:
    """Evaluates every treatment arm independently and stops only the offending arm."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def list_snapshots(self, layer_id: str) -> list[ArmGuardrailSnapshot]:
        return [
            ArmGuardrailSnapshot.from_store_row(row)
            for row in self._store.get_arm_guardrail_states(layer_id)
        ]

    def get_snapshot(self, layer_id: str, variant_id: str) -> ArmGuardrailSnapshot | None:
        row = self._store.get_arm_guardrail_state(layer_id, variant_id)
        return ArmGuardrailSnapshot.from_store_row(row) if row is not None else None

    def stopped_variants(self, layer_id: str) -> frozenset[str]:
        return frozenset(
            snap.variant_id for snap in self.list_snapshots(layer_id) if snap.is_stopped()
        )

    def guardrail_version(self, layer_id: str) -> int:
        return self._store.get_layer_arm_guardrail_version(layer_id)

    def evaluate_layer_from_store(
        self,
        layer_id: str,
        experiment_id: str | None = None,
    ) -> ArmGuardrailReport:
        """Build per-arm metrics and Holm-adjusted stop decisions without persisting."""
        row = self._store.get_layer(layer_id)
        if row is None:
            raise KeyError(f"unknown layer_id: {layer_id}")
        layer = LayerDefinition.from_store_row(row)
        target_exp = experiment_id or (
            layer.allocations[0].experiment_id if layer.allocations else "unknown"
        )
        control = layer.control_variant_for(target_exp)
        treatments = [
            alloc.variant_id
            for alloc in layer.allocations
            if alloc.experiment_id == target_exp and alloc.variant_id != control
        ]
        records = [
            RedemptionEventRecord.from_dict(item)
            for item in self._store.list_redemption_events(
                layer_id=layer_id, experiment_id=target_exp
            )
        ]
        return self.evaluate_events(
            layer_id=layer_id,
            experiment_id=target_exp,
            control_variant=control,
            treatment_variants=treatments,
            experiment_start_ts=layer.experiment_start_ts,
            events=records,
        )

    def evaluate_events(
        self,
        *,
        layer_id: str,
        experiment_id: str,
        control_variant: str,
        treatment_variants: list[str],
        experiment_start_ts: int,
        events: list[RedemptionEventRecord],
    ) -> ArmGuardrailReport:
        alpha = float(self._policy.get("arm_guardrail_alpha", 0.05))
        drop_limit = float(self._policy.get("max_redemption_drop_relative", 0.05))
        min_sample = int(self._policy.get("min_sample_per_arm", 50))
        min_p = float(self._policy.get("min_ips_propensity", 0.05))
        max_w = float(self._policy.get("max_ips_weight", 20.0))

        metrics = build_arm_metric_snapshots(
            experiment_id=experiment_id,
            control_variant=control_variant,
            treatment_variants=treatment_variants,
            events=events,
            experiment_start_ts=experiment_start_ts,
            min_propensity=min_p,
            max_weight=max_w,
            min_sample_per_arm=min_sample,
        )
        decisions = decide_arm_stops(
            metrics=metrics,
            alpha=alpha,
            max_redemption_drop_relative=drop_limit,
        )
        stopped = tuple(d.variant_id for d in decisions if d.should_stop)
        return ArmGuardrailReport(
            layer_id=layer_id,
            control_variant=control_variant,
            alpha=alpha,
            max_redemption_drop_relative=drop_limit,
            min_sample_per_arm=min_sample,
            arm_metrics=metrics,
            stop_decisions=decisions,
            stopped_variants=stopped,
            multiple_testing_method="HOLM_BONFERRONI",
        )

    def enforce_report(self, report: ArmGuardrailReport) -> list[ArmGuardrailSnapshot]:
        """Persist stop/reactivation transitions one arm at a time, never touching healthy arms.

        Control allocation ratios and the other arms' traffic shares are left untouched;
        only the offending arm's state row is version-bumped so route caches invalidate.
        """
        resulting: list[ArmGuardrailSnapshot] = []
        for decision in report.stop_decisions:
            existing = self._store.get_arm_guardrail_state(
                report.layer_id, decision.variant_id
            )
            expected_version = 0 if existing is None else int(existing["version"])
            current_state = "ACTIVE" if existing is None else str(existing["state"])

            # Skip no-op writes so healthy arms do not get spurious version bumps.
            if current_state == decision.state and existing is not None:
                resulting.append(ArmGuardrailSnapshot.from_store_row(existing))
                continue

            saved = self._store.save_arm_guardrail_state(
                layer_id=report.layer_id,
                experiment_id=decision.experiment_id,
                variant_id=decision.variant_id,
                state=decision.state,
                reason_code=decision.reason_code,
                reason_detail=decision.reason_detail,
                redemption_relative_uplift=decision.redemption_relative_uplift,
                ips_relative_uplift=decision.ips_relative_uplift,
                raw_p_value=decision.raw_p_value,
                adjusted_p_value=decision.adjusted_p_value,
                effective_sample_size=decision.effective_sample_size,
                expected_version=expected_version,
            )
            resulting.append(ArmGuardrailSnapshot.from_store_row(saved))
        return resulting

    def reactivate_arm(
        self,
        *,
        layer_id: str,
        variant_id: str,
        expected_version: int,
        reason_detail: str = "manual arm reactivation after guardrail review",
    ) -> ArmGuardrailSnapshot:
        """Manually restore a STOPPED arm to ACTIVE with an optimistic lock (TRAP-26)."""
        existing = self._store.get_arm_guardrail_state(layer_id, variant_id)
        if existing is None:
            raise KeyError(f"no guardrail state for arm {layer_id}:{variant_id}")
        experiment_id = str(existing["experiment_id"])
        saved = self._store.save_arm_guardrail_state(
            layer_id=layer_id,
            experiment_id=experiment_id,
            variant_id=variant_id,
            state="ACTIVE",
            reason_code="ARM_REACTIVATED",
            reason_detail=reason_detail,
            redemption_relative_uplift=existing.get("redemption_relative_uplift"),
            ips_relative_uplift=existing.get("ips_relative_uplift"),
            raw_p_value=existing.get("raw_p_value"),
            adjusted_p_value=existing.get("adjusted_p_value"),
            effective_sample_size=int(existing.get("effective_sample_size", 0)),
            expected_version=expected_version,
        )
        return ArmGuardrailSnapshot.from_store_row(saved)

    def evaluate_and_enforce(self, layer_id: str) -> ArmGuardrailReport:
        """Convenience: evaluate the layer and persist any single-arm transitions."""
        report = self.evaluate_layer_from_store(layer_id)
        self.enforce_report(report)
        return report
