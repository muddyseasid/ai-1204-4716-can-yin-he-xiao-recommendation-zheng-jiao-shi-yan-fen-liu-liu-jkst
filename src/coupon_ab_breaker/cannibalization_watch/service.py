"""M9 service facade: same-domain cross-layer cannibalization monitoring and protection alerts."""

from __future__ import annotations

from typing import Any

from coupon_ab_breaker.cannibalization_watch.contracts import (
    CannibalizationAlert,
    CannibalizationReport,
)
from coupon_ab_breaker.cannibalization_watch.detector import (
    aggregate_user_redemptions,
    detect_cannibalization,
)
from coupon_ab_breaker.core.exp_store import ExperimentStore, load_policy
from coupon_ab_breaker.layer_topology.contracts import LayerDefinition


class CannibalizationWatchService:
    """Detects significant negative cross-layer cannibalization inside one business domain."""

    def __init__(
        self,
        store: ExperimentStore,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._policy = policy if policy is not None else load_policy()

    def _domain_layers(self, domain_id: str) -> list[LayerDefinition]:
        return [
            layer
            for layer in (
                LayerDefinition.from_store_row(row) for row in self._store.list_layers()
            )
            if layer.domain_id == domain_id
        ]

    def evaluate_domain(self, domain_id: str) -> CannibalizationReport:
        """Compare every ordered layer pair sharing domain_id for downstream cannibalization."""
        alpha = float(self._policy.get("cannibalization_alpha", 0.05))
        min_drop = float(self._policy.get("cannibalization_min_relative_drop", 0.03))
        min_sample = int(self._policy.get("cannibalization_min_sample_per_cohort", 50))

        layers = self._domain_layers(domain_id)
        alerts: list[CannibalizationAlert] = []

        for source in layers:
            source_exp = (
                source.allocations[0].experiment_id if source.allocations else "unknown"
            )
            control_variant = source.control_variant_for(source_exp)
            receipts = self._store.list_assignment_receipts(
                layer_id=source.layer_id, experiment_id=source_exp
            )
            # Latest routing decision per user across the source layer.
            user_source_variant: dict[str, str] = {}
            for receipt in receipts:
                user_source_variant[str(receipt["user_id"])] = str(receipt["variant_id"])
            if not user_source_variant:
                continue

            treatment_variants = [
                alloc.variant_id
                for alloc in source.allocations
                if alloc.experiment_id == source_exp and alloc.variant_id != control_variant
            ]
            for impacted in layers:
                if impacted.layer_id == source.layer_id:
                    continue
                impacted_exp = (
                    impacted.allocations[0].experiment_id
                    if impacted.allocations
                    else "unknown"
                )
                impacted_events = self._store.list_redemption_events(
                    layer_id=impacted.layer_id,
                    experiment_id=impacted_exp,
                    since_ts=impacted.experiment_start_ts,
                )
                user_redemptions = aggregate_user_redemptions(
                    impacted_events,
                    layer_id=impacted.layer_id,
                    since_ts=impacted.experiment_start_ts,
                )
                for source_variant in treatment_variants:
                    alerts.append(
                        detect_cannibalization(
                            domain_id=domain_id,
                            source_layer_id=source.layer_id,
                            impacted_layer_id=impacted.layer_id,
                            source_variant_id=source_variant,
                            control_variant_id=control_variant,
                            user_source_variant=user_source_variant,
                            user_redemptions=user_redemptions,
                            alpha=alpha,
                            min_relative_drop=min_drop,
                            min_sample_per_cohort=min_sample,
                        )
                    )
        return CannibalizationReport(domain_id=domain_id, alerts=tuple(alerts))

    def evaluate_all_domains(self) -> list[CannibalizationReport]:
        domain_ids = sorted(
            {
                str(row["domain_id"])
                for row in self._store.list_layers()
            }
        )
        return [self.evaluate_domain(domain_id) for domain_id in domain_ids]
